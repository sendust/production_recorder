"""Engine: owns the channel threads and the shared services.

Threads at runtime
  ch<N>             one supervisor per channel (+2 pipe readers per ffmpeg, +1 transfer)
  supervisor        restarts dead channel threads, publishes channel status (2 Hz / on change)
  sysinfo           host metrics (+ gpu reader, + one disk probe per path)
  mediamtx-sync     preview path registration / reachability
  scheduler         timed recordings
  gang-<host>       one poller per remote host
  timesync          chrony status / clock quality (chronyc every 5 s)
  osc               UDP control server
HTTP requests are served by uvicorn's thread pool and only enqueue commands.
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import shutil
import socket
import subprocess
import threading
import time
from typing import Dict, Iterable, List, Optional, Union

from .ffcmd import safe_tag
from . import ntpstart
from . import transfer as transfer_mod
from .buildinfo import BUILD
from .transfer.bmx import BmxTranswrapTransfer
from .channel import Channel
from .config import ConfigError, ConfigStore, StateStore
from .events import EventHub
from .mediamtx import MediaMTXSync

log = logging.getLogger("svcr.engine")
VERSION = "2.0.0"

ACTIONS = {
    "rec_start": {"record": True}, "rec_stop": {"record": False},
    "monitor_on": {"monitor": True}, "monitor_off": {"monitor": False},
    "test_on": {"test": True}, "test_off": {"test": False},
    "transfer_on": {"transfer": True}, "transfer_off": {"transfer": False},
}
TOGGLES = {"rec_toggle": "record", "monitor_toggle": "monitor", "test_toggle": "test",
           "transfer_toggle": "transfer"}
CONFIG_ACTIONS = ("set_target_path",)
# acknowledge the watchdog warning of a channel (restart counter back to 0, card stops blinking)
# take_reset: take number back to 1 (from the next recording when one is running)
ALL_ACTIONS = sorted(list(ACTIONS) + list(TOGGLES) + list(CONFIG_ACTIONS) + ["set_tag", "wd_reset", "take_reset"])
# actions spread over time in "delayed" batch mode (REC ALL / STOP ALL / 입력확인 ALL)
STAGGERED = ("rec_start", "rec_stop", "rec_toggle", "monitor_on", "monitor_off", "monitor_toggle")


# Seconds the patched DeckLink input waits for the card to lock before it starts
# capturing (drops the colour-bar "no input source" frames at record start).
DECKLINK_WAIT_FOR_SIGNAL = 2.0


def _decklink_help(ffmpeg: str) -> str:
    try:
        return subprocess.run([ffmpeg, "-hide_banner", "-h", "demuxer=decklink"],
                              capture_output=True, text=True, timeout=20).stdout
    except Exception:
        return ""


def probe_decklink_wait_for_ntp(ffmpeg: str, help_text: Optional[str] = None) -> bool:
    """Does this ffmpeg's DeckLink input have the local `wait_for_ntp` option (NTP start)?"""
    ok = "wait_for_ntp" in (help_text if help_text is not None else _decklink_help(ffmpeg))
    if ok:
        log.info("DeckLink wait_for_ntp supported: NTP-synchronised record start available")
    else:
        log.info("DeckLink wait_for_ntp not supported by %s - NTP-synchronised record start unavailable", ffmpeg)
    return ok


def probe_decklink_wait_for_signal(ffmpeg: str, help_text: Optional[str] = None) -> bool:
    """Does this ffmpeg's DeckLink input have the local `wait_for_signal` option?
    (Our patched build; stock ffmpeg would reject the option and fail to start.)"""
    ok = "wait_for_signal" in (help_text if help_text is not None else _decklink_help(ffmpeg))
    if ok:
        log.info("DeckLink wait_for_signal supported: record starts without colour-bar frames "
                 "(waits up to %gs for input lock)", DECKLINK_WAIT_FOR_SIGNAL)
    else:
        # the wait_for_signal patch was rolled back in favour of wait_for_ntp, whose wait also
        # drops the no-signal (colour bar) frames when the lead is >= ~1.5 s
        log.info("DeckLink wait_for_signal not in %s (colour-bar frames at start are dropped only "
                 "by the NTP start wait)", ffmpeg)
    return ok


class NvencAllocator:
    def __init__(self):
        self.available = False
        self._lock = threading.Lock()
        self._holders: set = set()
        self.cap = 3
        self.prefer = True

    def probe(self, ffmpeg: str) -> bool:
        try:
            r = subprocess.run([ffmpeg, "-hide_banner", "-v", "error", "-f", "lavfi", "-i",
                                "nullsrc=s=256x256:d=0.1", "-c:v", "h264_nvenc", "-f", "null", "-"],
                               capture_output=True, timeout=20)
            self.available = r.returncode == 0
        except Exception:
            self.available = False
        log.info("NVENC %s", "available" if self.available else "not available (preview uses libx264)")
        return self.available

    def acquire(self, ch_id: int) -> bool:
        if not (self.available and self.prefer):
            return False
        with self._lock:
            if ch_id in self._holders:
                return True
            if len(self._holders) < self.cap:
                self._holders.add(ch_id)
                return True
        log.info("NVENC session cap (%d) reached, ch%s preview falls back to libx264", self.cap, ch_id)
        return False

    def release(self, ch_id: int) -> None:
        with self._lock:
            self._holders.discard(ch_id)

    def status(self) -> dict:
        with self._lock:
            return {"available": self.available, "cap": self.cap, "in_use": sorted(self._holders)}


class Engine:
    def __init__(self, config_path: str, base_dir: str):
        self.base_dir = base_dir
        self.log_dir = os.path.join(base_dir, "log")
        os.makedirs(self.log_dir, exist_ok=True)
        self.config = ConfigStore(config_path)
        self.config.load()
        self.state = StateStore(os.path.join(base_dir, "state.json"))
        self.hub = EventHub()
        self.ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
        self.nvenc = NvencAllocator()
        self.wait_for_signal = 0.0   # set by start() when ffmpeg supports it
        self.ntp_supported = False   # ffmpeg has -wait_for_ntp (set by start())
        self.channels: Dict[int, Channel] = {}
        self._ch_lock = threading.RLock()
        self._poke = threading.Event()
        self._stop = threading.Event()
        self._ff_loggers: Dict[int, logging.Logger] = {}
        self.started_at = time.time()
        self.mtx = MediaMTXSync(self)
        from .sysinfo import SysMonitor
        from .scheduler import Scheduler
        from .gang import GangController
        from .osc import OscServer
        from .timesync import TimeSync
        self.timesync = TimeSync(self)
        self.sysinfo = SysMonitor(self)
        self.scheduler = Scheduler(self, os.path.join(base_dir, "schedule.json"))
        self.gang = GangController(self, os.path.join(base_dir, "gang_sel.json"))
        self.osc = OscServer(self)
        from .files import FileManager
        self.files = FileManager(self)
        from .filecopy import FileCopier
        self.copier = FileCopier(self)
        self.config.on_change(self._on_config_change)

    # ------------------------------------------------------------------ context for channels
    @property
    def host_name(self) -> str:
        return self.config.section("server").get("name", "SVCR")

    def mediamtx_reachable(self) -> bool:
        return self.mtx.reachable

    def poke(self) -> None:
        self._poke.set()

    def ffmpeg_logger(self, ch_id: int) -> logging.Logger:
        lg = self._ff_loggers.get(ch_id)
        if lg is None:
            lg = logging.getLogger(f"svcr.ffmpeg.ch{ch_id}")
            lg.propagate = False
            lg.setLevel(logging.DEBUG)
            h = logging.handlers.RotatingFileHandler(
                os.path.join(self.log_dir, f"ffmpeg_ch{ch_id}.log"), maxBytes=5_000_000,
                backupCount=3, encoding="utf-8")
            h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            lg.addHandler(h)
            # ffmpeg errors also go to the main log (and the web log panel)
            fwd = logging.getLogger(f"svcr.ch{ch_id}")
            class _Fwd(logging.Handler):
                def emit(self, record):
                    if record.levelno >= logging.WARNING:
                        fwd.handle(record)
            lg.addHandler(_Fwd())
            self._ff_loggers[ch_id] = lg
        return lg

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        prev = self.config.section("preview")
        self.nvenc.cap = int(prev.get("nvenc_max_sessions", 3))
        self.nvenc.prefer = bool(prev.get("prefer_nvenc", True))
        self.nvenc.probe(self.ffmpeg)
        dl_help = _decklink_help(self.ffmpeg)
        self.wait_for_signal = DECKLINK_WAIT_FOR_SIGNAL if probe_decklink_wait_for_signal(self.ffmpeg, dl_help) else 0.0
        self.ntp_supported = probe_decklink_wait_for_ntp(self.ffmpeg, dl_help)
        self._last_ntp = tuple(self.config.section("recording").get(k)
                               for k in ("ntp_start", "ntp_lead_sec", "ntp_align_sec", "ntp_timeout_sec"))
        self._warn_ntp()
        transfer_mod.probe_all(log)
        self._last_method = self.config.section("recording").get("transfer_method", "copy")
        self._warn_transfer_method()
        self.mtx.start()
        for _ in range(20):  # give the first reachability check a moment
            if self.mtx.reachable:
                break
            time.sleep(0.1)
        self._sync_channels(self.config.get())
        threading.Thread(target=self._supervise, name="supervisor", daemon=True).start()
        self.timesync.start()
        self.sysinfo.start()
        self.scheduler.start()
        self.gang.start()
        self.osc.start()
        log.info("engine started: %d channel(s)", len(self.channels))

    def shutdown(self) -> None:
        log.info("engine shutting down (stopping ffmpeg processes gracefully)")
        self._stop.set()
        for svc in (self.osc, self.scheduler, self.gang, self.sysinfo, self.timesync, self.mtx, self.copier):
            try:
                svc.stop()
            except Exception:
                pass
        with self._ch_lock:
            chans = list(self.channels.values())
        for ch in chans:
            ch.submit("shutdown")
        grace = float(self.config.section("recording").get("graceful_stop_sec", 20)) + 15
        deadline = time.monotonic() + grace
        for ch in chans:
            ch.join(timeout=max(0.1, deadline - time.monotonic()))

    # ------------------------------------------------------------------ NTP record start
    def ntp_active(self) -> bool:
        return bool(self.config.section("recording").get("ntp_start")) and self.ntp_supported

    def ntp_status(self) -> dict:
        r = self.config.section("recording")
        enabled = bool(r.get("ntp_start"))
        warn = ""
        if enabled and not self.ntp_supported:
            warn = f"ffmpeg ({self.ffmpeg}) 에 -wait_for_ntp 옵션이 없음 → 동기 시작 없이 바로 녹화"
        elif enabled and ntpstart.clock_synced() is False:
            warn = "시스템 시계가 NTP 동기화되지 않음 (timedatectl) → 호스트 간 시작 프레임이 어긋날 수 있음"
        return {"enabled": enabled, "supported": self.ntp_supported, "active": enabled and self.ntp_supported,
                "lead_sec": r.get("ntp_lead_sec"), "align_sec": r.get("ntp_align_sec"),
                "timeout_sec": r.get("ntp_timeout_sec"),
                "clock_synced": ntpstart.clock_synced(), "clock": self.timesync.summary, "warning": warn}

    def _warn_ntp(self) -> None:
        st = self.ntp_status()
        if st["warning"]:
            log.warning("NTP record start: %s", st["warning"])
        elif st["active"]:
            log.info("NTP record start ON: REC starts on the frame at now + %gs rounded up to %gs",
                     st["lead_sec"], st["align_sec"])

    def ntp_start_at(self, extra: float = 0.0) -> Optional[float]:
        """Start time for a REC issued now (None when NTP start is off / unsupported).
        extra: added to the lead, e.g. the stagger of a delayed batch."""
        if not self.ntp_active():
            return None
        r = self.config.section("recording")
        return ntpstart.target(time.time(), float(r["ntp_lead_sec"]) + extra, float(r["ntp_align_sec"]))

    def transfer_warning(self) -> str:
        """Non-empty when the configured transfer method cannot be used (tool missing)."""
        method = self.config.section("recording").get("transfer_method", "copy")
        eff = transfer_mod.effective(method)
        if eff == method:
            return ""
        detail = next((m["detail"] for m in transfer_mod.available_methods() if m["method"] == method), "")
        return f"전송 방식 '{method}' 사용 불가 ({detail or 'not available'}) → '{eff}' 로 전송"

    def _warn_transfer_method(self) -> None:
        w = self.transfer_warning()
        if w:
            log.warning("transfer_method '%s' is configured but cannot be used - transfers use '%s' (%s)",
                        self.config.section("recording").get("transfer_method"),
                        transfer_mod.effective(self.config.section("recording").get("transfer_method")),
                        w)

    def _on_config_change(self, cfg: dict) -> None:
        method = cfg["recording"].get("transfer_method", "copy")
        if method != getattr(self, "_last_method", None):
            self._last_method = method
            self._warn_transfer_method()
        ntp = tuple(cfg["recording"].get(k) for k in ("ntp_start", "ntp_lead_sec", "ntp_align_sec", "ntp_timeout_sec"))
        if ntp != getattr(self, "_last_ntp", ntp):
            self._warn_ntp()
            if not ntp[0]:
                log.info("NTP record start OFF")
        self._last_ntp = ntp
        prev = cfg["preview"]
        self.nvenc.cap = int(prev.get("nvenc_max_sessions", 3))
        self.nvenc.prefer = bool(prev.get("prefer_nvenc", True))
        self._sync_channels(cfg)
        self.mtx.kick()
        self.gang.reload()
        self.osc.reload()
        self.poke()

    def _sync_channels(self, cfg: dict) -> None:
        with self._ch_lock:
            want = {c["id"]: c for c in cfg["channels"] if c["enabled"]}
            all_ids = {c["id"] for c in cfg["channels"]}
            for ch_id in list(self.channels):
                if ch_id not in want:
                    ch = self.channels.pop(ch_id)
                    ch.submit("shutdown")
                    log.info("channel %s removed/disabled", ch_id)
                    if ch_id not in all_ids:
                        self.state.forget(ch_id)
            for ch_id in want:
                if ch_id in self.channels:
                    self.channels[ch_id].submit("config")
                else:
                    ch = Channel(ch_id, self)
                    self.channels[ch_id] = ch
                    ch.start()

    def _supervise(self) -> None:
        while not self._stop.is_set():
            self._poke.wait(0.5)
            self._poke.clear()
            with self._ch_lock:
                items = list(self.channels.items())
            for ch_id, ch in items:
                if not ch.is_alive() and not ch.stop_evt.is_set():
                    log.error("channel %s thread died; respawning", ch_id)
                    orphan = ch.proc
                    if orphan and orphan.alive():
                        threading.Thread(target=orphan.stop, args=(5.0,), daemon=True).start()
                    new = Channel(ch_id, self)
                    with self._ch_lock:
                        if self.channels.get(ch_id) is ch:
                            self.channels[ch_id] = new
                            new.start()
            self.hub.publish("channels", self.channels_snapshot())

    # ------------------------------------------------------------------ queries
    def channels_snapshot(self) -> List[dict]:
        with self._ch_lock:
            items = sorted(self.channels.items())
        out = []
        now = time.monotonic()
        for _, ch in items:
            s = ch.snapshot()
            s["alive"] = ch.is_alive()
            s["responsive"] = now - ch.heartbeat < 60
            out.append(s)
        return out

    def channel(self, ch_id: int) -> Optional[Channel]:
        with self._ch_lock:
            return self.channels.get(ch_id)

    def info(self) -> dict:
        srv = self.config.section("server")
        m = self.config.section("mediamtx")
        return {"name": srv["name"], "host": socket.gethostname(), "version": VERSION, "build": BUILD,
                "uptime": time.time() - self.started_at,
                "nvenc": self.nvenc.status(), "mediamtx": {**self.mtx.status(), "whep_port": m["whep_port"]},
                "transfer_method": self.config.section("recording").get("transfer_method", "copy"),
                "transfer_effective": transfer_mod.effective(
                    self.config.section("recording").get("transfer_method", "copy")),
                "transfer_warning": self.transfer_warning(),
                "bmx": {"available": BmxTranswrapTransfer.available, "detail": BmxTranswrapTransfer.detail},
                "ntp_start": self.ntp_status(),
                "osc": {"enabled": self.osc.enabled, "port": self.osc.port}}

    def status_compact(self) -> dict:
        """Small status document used by gang controllers and simple clients."""
        chans = [{k: s.get(k) for k in ("id", "name", "state", "reason", "record", "monitor", "test",
                                         "transfer", "transfer_allowed", "codec", "codec_label",
                                         "target_path", "rec_started", "rec_elapsed", "current_file",
                                         "tag", "session_tag", "take", "take_hold", "owner", "pid", "preview")}
                 for s in self.channels_snapshot()]
        sysi = self.sysinfo.summary()
        return {"host": {"name": self.host_name, "version": VERSION, "build": BUILD,
                         "whep_port": self.config.section("mediamtx")["whep_port"]}, "channels": chans,
                "sys": {"cpu": sysi.get("cpu"), "mem": sysi.get("mem"), "clock": self.timesync.summary,
                        "gpus": [{"util": g.get("util"), "enc": g.get("enc")} for g in (sysi.get("gpus") or [])],
                        "disks": [{"paths": d["paths"], "roles": d.get("roles", []), "free": d["free"],
                                   "rec_paths": d.get("rec_paths", []), "target_paths": d.get("target_paths", []),
                                   "total": d["total"], "est_sec": d["est_sec"], "ok": d.get("ok")}
                                  for d in (sysi.get("disks") or [])]}}

    # ------------------------------------------------------------------ control
    def resolve_ids(self, ids: Union[str, Iterable, None]) -> List[int]:
        with self._ch_lock:
            known = sorted(self.channels)
        if ids in (None, "all", "*"):
            return known
        out = []
        for i in ([ids] if isinstance(ids, (int, str)) else ids):
            try:
                n = int(i)
            except (TypeError, ValueError):
                continue
            if n in known:
                out.append(n)
        return out

    def command(self, ch_id: int, action: str, value=None, source: str = "api",
                delay: float = 0.0, transfer: Optional[bool] = None, client: str = "",
                start_at: Optional[float] = None) -> dict:
        """transfer: with rec_start, the transfer setting of the new recording (scheduler).
        client: IP address of the HTTP/OSC client that sent the command (logged).
        start_at: NTP start time (epoch) shared by a batch / gang command; computed here for a
        single REC when NTP start is on."""
        r = self._command(ch_id, action, value, source, delay, transfer, start_at)
        who = f"{source}, client {client}" if client else source
        if r.get("ok"):
            log.info("ch%s %s%s (%s)", ch_id, action,
                     f" value={value!r}" if value not in (None, "") else "", who)
        else:
            log.warning("ch%s %s refused (%s): %s", ch_id, action, who, r.get("error"))
        return r

    def _command(self, ch_id: int, action: str, value, source: str, delay: float,
                 transfer: Optional[bool], start_at: Optional[float] = None) -> dict:
        ch = self.channel(ch_id)
        if ch is None:
            return {"id": ch_id, "ok": False, "error": "no such channel"}
        if action in ACTIONS:
            kw = dict(ACTIONS[action])
        elif action in TOGGLES:
            key = TOGGLES[action]
            kw = {key: not ch.want[key]}
        elif action == "set_tag":
            kw = {"tag": safe_tag(value)}
        elif action == "set_target_path":
            return self.set_target_path([ch_id], value, log_it=False)
        elif action in ("wd_reset", "take_reset"):
            ch.submit(action)
            self.poke()
            return {"id": ch_id, "ok": True, "action": action}
        else:
            return {"id": ch_id, "ok": False, "error": f"unknown action '{action}'"}
        if kw.get("record") is True:
            kw["owner"] = source if source.startswith("sched:") else "manual"
            if not ch.want["record"] and self.ntp_active():
                kw["start_at"] = start_at if start_at else self.ntp_start_at()
            if action in ("rec_start", "rec_toggle"):
                kw["session_tag"] = "" if value in (None, "") else safe_tag(value)
        if kw.get("record") is True and transfer is not None and not ch.want["record"]:
            kw["transfer"] = bool(transfer) and ch.transfer_allowed()
        if kw.get("transfer") and not ch.transfer_allowed():
            return {"id": ch_id, "ok": False, "error": "transfer is disabled for this codec"}
        if kw.get("transfer") is False and ch.want["record"] and ch.want["transfer"] and "record" not in kw:
            return {"id": ch_id, "ok": False,
                    "error": "녹화 중에는 전송을 끌 수 없습니다 (recording in progress: transfer stays on)"}
        ch.submit("set", source=source, delay=delay, **kw)
        self.poke()
        if action == "set_tag":       # the tag actually stored (special characters replaced)
            return {"id": ch_id, "ok": True, "action": action, "value": kw["tag"]}
        return {"id": ch_id, "ok": True, "action": action}

    def batch(self, ids, action: str, value=None, source: str = "api", client: str = "",
              start_at: Optional[float] = None) -> List[dict]:
        """start_at: NTP start time chosen by a gang controller (same for every host)."""
        targets = self.resolve_ids(ids)
        if action == "set_target_path":
            return [self.set_target_path(targets, value, source=source, client=client)]
        ctl = self.config.section("control")
        stagger = 0.0 if ctl.get("batch_mode", "delayed") == "synchronized" \
            else float(ctl.get("batch_stagger_ms", 300)) / 1000
        if action in ("rec_start", "rec_toggle") and self.ntp_active():
            # one start time for the whole batch: every channel begins on the same frame even
            # when the ffmpeg starts are staggered (the lead covers the stagger)
            if start_at:
                if start_at < time.time() + stagger * (len(targets) - 1) + 0.3:
                    log.warning("NTP start %s from %s leaves little time for %d channel(s)",
                                ntpstart.fmt(start_at), source, len(targets))
            else:
                start_at = self.ntp_start_at(stagger * max(0, len(targets) - 1))
        else:
            start_at = None
        if action not in STAGGERED or stagger <= 0 or len(targets) < 2:
            return [self.command(ch_id, action, value, source=source, client=client, start_at=start_at)
                    for ch_id in targets]
        # delayed: the first channel acts now, the others one by one. The command itself is
        # deferred (not just the ffmpeg start), so STOP ALL is staggered too and a channel
        # in input-monitor keeps its preview until its own turn.
        out = [self.command(targets[0], action, value, source=source, client=client, start_at=start_at)]
        for i, ch_id in enumerate(targets[1:], start=1):
            ch = self.channel(ch_id)
            if ch is None:
                out.append({"id": ch_id, "ok": False, "error": "no such channel"})
                continue
            if action in ACTIONS and ACTIONS[action].get("transfer") and not ch.transfer_allowed():
                out.append({"id": ch_id, "ok": False, "error": "transfer is disabled for this codec"})
                continue
            t = threading.Timer(i * stagger, self.command, args=(ch_id, action, value),
                                kwargs={"source": source, "client": client, "start_at": start_at})
            t.daemon = True
            t.start()
            out.append({"id": ch_id, "ok": True, "action": action, "delay": round(i * stagger, 3)})
        return out

    def set_target_path(self, ids: List[int], path, source: str = "api", client: str = "",
                        log_it: bool = True) -> dict:
        path = str(path or "").strip()
        if path and not path.startswith("/"):
            return {"ok": False, "error": "target path must be absolute"}

        def mutate(cfg):
            for c in cfg["channels"]:
                if c["id"] in ids:
                    c["target_path"] = path
        try:
            self.config.update(mutate)
        except ConfigError as e:
            return {"ok": False, "error": str(e)}
        if log_it:
            log.info("target path of channels %s set to '%s' (%s%s)", ids, path, source,
                     f", client {client}" if client else "")
        return {"ok": True, "ids": ids, "target_path": path}
