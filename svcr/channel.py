"""One supervisor thread per channel.

The channel thread is the only thread that changes this channel's state.
Other threads (HTTP handlers, OSC, scheduler, gang) only enqueue commands.
A crash, hang or slow disk in one channel therefore cannot block another channel.

Intent (persisted in state.json):   record / monitor / test / transfer / tag
Resulting mode of the ffmpeg process:
    record=True                 -> "record"  (file + preview)          state RECORDING
    record=False, monitor=True  -> "monitor" (preview only, no file)   state MONITOR
    both False                  -> no process                           state STOPPED
"""
from __future__ import annotations

import collections
import logging
import os
import queue
import shutil
import threading
import time
from typing import Optional

from . import transfer as transfer_mod
from .codecs import get_profile
from .ffcmd import PreviewPlan, build_command, dropframe_timecode, render_basename
from .proc import FFmpegProcess

INPUT_KEYS = ("device", "format_code", "input_extra", "audio_depth", "preview_port")
RECORD_KEYS = INPUT_KEYS + ("codec", "prores_profile", "rec_path", "segment_enabled",
                            "segment_minutes", "fragmented", "name", "prefix")


class Channel(threading.Thread):
    def __init__(self, ch_id: int, ctx):
        super().__init__(name=f"ch{ch_id}", daemon=True)
        self.id = ch_id
        self.ctx = ctx
        self.log = logging.getLogger(f"svcr.ch{ch_id}")
        self.cmdq: "queue.Queue[tuple]" = queue.Queue()
        self.stop_evt = threading.Event()
        self.heartbeat = time.monotonic()
        self._lock = threading.Lock()

        st = ctx.state.get(ch_id)
        self.want = {k: st[k] for k in ("record", "monitor", "test", "transfer", "tag")}
        self.owner = "restored" if st["record"] else ""
        self.session_tag = st["session_tag"] if st["record"] else ""  # per-recording tag
        self.cfg: dict = ctx.config.channel(ch_id) or {}

        self.state, self.reason = "STOPPED", ""
        self.proc: Optional[FFmpegProcess] = None
        self.mode: Optional[str] = None
        self.proc_test = False
        self.proc_sig: tuple = ()
        self.preview: Optional[PreviewPlan] = None
        self.nvenc_held = False

        self.rec_started = 0.0
        self.current_file: Optional[str] = None
        self.files: collections.deque = collections.deque(maxlen=8)
        self.progress: dict = {}
        self.restarts = 0
        self.next_start = 0.0
        self.last_size, self.size_changed_at = -1, 0.0
        self.last_size_check = self.last_rollover = self.last_disk_check = 0.0
        self.disk_free_gb: Optional[float] = None
        self.transfer: Optional[transfer_mod.TransferStrategy] = None
        self.pending_note = ""
        self.force_restart = ""     # e.g. stop+start queued together -> new file/session
        self._snap: dict = {}
        self._build_snapshot()

    # ================================================================ public API
    def submit(self, cmd: str, **kw) -> None:
        self.cmdq.put((cmd, kw))

    def snapshot(self) -> dict:
        with self._lock:
            snap = dict(self._snap)
            snap["progress"] = dict(self.progress)
        if snap.get("rec_started"):
            snap["rec_elapsed"] = time.time() - snap["rec_started"]
        return snap

    def ffmpeg_tail(self, n: int = 100) -> list:
        p = self.proc
        return list(p.tail)[-n:] if p else []

    # ================================================================ thread loop
    def run(self) -> None:
        self.log.info("[%s] channel thread started", self.cfg.get("name", self.id))
        failures = 0
        while not self.stop_evt.is_set():
            self.heartbeat = time.monotonic()
            try:
                self._drain_commands(timeout=0.25)
                if self.stop_evt.is_set():
                    break
                self._reconcile()
                self._watchdog()
                failures = 0
            except Exception as e:
                failures += 1
                self.log.exception("[ch%s] loop error: %s", self.id, e)
                self._set_state("ERROR", f"internal error: {e}")
                time.sleep(min(5, failures))
            finally:
                self._build_snapshot()
        self._stop_proc("channel shutdown")
        if self.transfer:
            self.transfer.shutdown()
        self._set_state("STOPPED", "shutdown")
        self._build_snapshot()

    def _drain_commands(self, timeout: float) -> None:
        try:
            item = self.cmdq.get(timeout=timeout)
        except queue.Empty:
            return
        while True:
            self._handle(*item)
            try:
                item = self.cmdq.get_nowait()
            except queue.Empty:
                return

    def _handle(self, cmd: str, kw: dict) -> None:
        if cmd == "set":
            self._handle_set(kw)
        elif cmd == "config":
            self.cfg = self.ctx.config.channel(self.id) or self.cfg
        elif cmd == "opened":
            self._file_opened(kw["path"])
        elif cmd == "shutdown":
            self.stop_evt.set()

    def _handle_set(self, kw: dict) -> None:
        before = dict(self.want)
        for k in ("record", "monitor", "test", "transfer"):
            if k in kw and kw[k] is not None:
                self.want[k] = bool(kw[k])
        if "tag" in kw and kw["tag"] is not None:
            self.want["tag"] = str(kw["tag"])
        if kw.get("owner") is not None:
            self.owner = kw["owner"]
        if kw.get("session_tag") is not None:
            self.session_tag = str(kw["session_tag"])
        if kw.get("delay"):
            self.next_start = max(self.next_start, time.monotonic() + float(kw["delay"]))
        if self.want["record"] and not before["record"]:
            if self.mode == "record":
                # a STOP and a new REC arrived before the old recording was closed
                # (back-to-back schedules, fast clicks): start a fresh file/session
                self.force_restart = "new recording session"
            self.restarts = 0
            self.next_start = max(self.next_start, time.monotonic())
            self.log.info("[%s] REC requested (%s)", self.name_, self.owner or "manual")
        if before["record"] and not self.want["record"]:
            self.log.info("[%s] STOP requested (%s)", self.name_, kw.get("source", "manual"))
            self.owner = ""
            self.session_tag = ""
        if self.want["monitor"] != before["monitor"]:
            self.log.info("[%s] input monitor %s", self.name_, "ON" if self.want["monitor"] else "OFF")
        if self.want["test"] != before["test"] and self.mode == "record":
            self.pending_note = "TEST change applies from the next recording"
        if self.want["transfer"] and not before["transfer"] and self.current_file:
            self._transfer_open(self.current_file)
        self.ctx.state.set(self.id, session_tag=self.session_tag, **self.want)

    @property
    def name_(self) -> str:
        return self.cfg.get("name") or f"ch{self.id}"

    # ================================================================ state machine
    def _desired_mode(self) -> Optional[str]:
        if not self.cfg or not self.cfg.get("enabled", True):
            return None
        if self.want["record"]:
            return "record"
        if self.want["monitor"]:
            return "monitor"
        return None

    def _sig(self, mode: str) -> tuple:
        keys = RECORD_KEYS if mode == "record" else INPUT_KEYS
        prev = self.ctx.config.section("preview")
        return tuple(self.cfg.get(k) for k in keys) + (prev.get("enabled"), prev.get("height"))

    def _reconcile(self) -> None:
        if self.proc and not self.proc.alive():
            self._on_unexpected_exit()
        target = self._desired_mode()
        if target is None:
            if self.proc:
                self._stop_proc("stop requested")
            self.rec_started = 0.0
            self.restarts = 0
            self.next_start = 0.0
            if self.state not in ("STOPPED", "ERROR"):
                self._set_state("STOPPED", "")
            return

        if self.proc:
            restart_reason = ""
            if self.mode != target:
                restart_reason = f"mode {self.mode} -> {target}"
            elif self.mode == "monitor":
                if self.proc_test != self.want["test"]:
                    restart_reason = "test source changed"
                elif self.proc_sig != self._sig("monitor"):
                    restart_reason = "input settings changed"
                elif self.preview is None and self._preview_wanted() and self.ctx.mediamtx_reachable():
                    restart_reason = "preview server is back"
            elif self.mode == "record" and self.force_restart:
                restart_reason = self.force_restart
                self.rec_started = 0.0
            elif self.mode == "record":
                if self.proc_sig != self._sig("record") or self.proc_test != self.want["test"]:
                    self.pending_note = "settings changed: applied from the next recording"
                else:
                    self.pending_note = ""
            if not restart_reason:
                return
            self._stop_proc(restart_reason)
            if target != "record":
                self.rec_started = 0.0

        if time.monotonic() < self.next_start:
            return
        self._start_proc(target)

    def _preview_wanted(self) -> bool:
        return bool(self.ctx.config.section("preview").get("enabled", True))

    def _start_proc(self, mode: str) -> None:
        self.cfg = self.ctx.config.channel(self.id) or self.cfg
        cfg, test = self.cfg, self.want["test"]
        rec_cfg = self.ctx.config.section("recording")
        try:
            preview = None
            if self._preview_wanted() and self.ctx.mediamtx_reachable():
                use_nvenc = self.ctx.nvenc.acquire(self.id)
                self.nvenc_held = use_nvenc
                preview = PreviewPlan(self.ctx.config.section("mediamtx")["udp_host"], cfg["preview_port"],
                                      "h264_nvenc" if use_nvenc else "libx264",
                                      int(self.ctx.config.section("preview").get("height", 360)))
            elif mode == "monitor" and self._preview_wanted():
                self._schedule_retry("preview server (MediaMTX) unreachable", count=False)
                return
            profile = out = None
            segmented = False
            if mode == "record":
                profile = get_profile(cfg["codec"], cfg["prores_profile"])
                os.makedirs(cfg["rec_path"], exist_ok=True)
                free_gb = shutil.disk_usage(cfg["rec_path"]).free / 1e9
                if free_gb < float(rec_cfg["min_free_gb"]):
                    self._disk_low_stop(free_gb)
                    return
                segmented = bool(cfg["segment_enabled"])
                base = render_basename(rec_cfg["filename_template"], cfg, self.session_tag or self.want["tag"],
                                       self.ctx.host_name, cfg["codec"], segmented)
                out = os.path.join(cfg["rec_path"], f"{base}.{profile.ext}")
                if not segmented:
                    n = 1
                    while os.path.exists(out):
                        out = os.path.join(cfg["rec_path"], f"{base}_{n}.{profile.ext}")
                        n += 1
            if mode == "monitor" and preview is None:
                raise RuntimeError("monitor mode needs preview enabled")
            cmd = build_command(cfg, record=(mode == "record"), test=test, profile=profile,
                                output_path=out or "", segmented=segmented,
                                segment_sec=float(cfg["segment_minutes"]) * 60, preview=preview,
                                timecode=dropframe_timecode(), ffmpeg=self.ctx.ffmpeg,
                                fragmented=bool(cfg.get("fragmented")))
        except Exception as e:
            self._release_nvenc()
            self._schedule_retry(f"cannot start: {e}")
            return

        self.preview = preview
        if preview is not None:
            self.ctx.mtx.reset_channel(self.id)
        self.proc = FFmpegProcess(cmd, self.name_, self.ctx.ffmpeg_logger(self.id),
                                  on_progress=self._on_progress,
                                  on_open_file=lambda p: self.submit("opened", path=p))
        try:
            self.proc.start()
        except Exception as e:
            self.proc = None
            self._release_nvenc()
            self._schedule_retry(f"cannot exec ffmpeg: {e}")
            return
        self.mode, self.proc_test, self.proc_sig = mode, test, self._sig(mode)
        self.force_restart = ""
        self.pending_note = ""
        with self._lock:
            self.progress = {}
        now = time.monotonic()
        self.last_size, self.size_changed_at, self.last_size_check = -1, now, now
        if mode == "record":
            if not self.rec_started:
                self.rec_started = time.time()
            if not segmented:
                self._file_opened(out)
        self._set_state("STARTING", f"{mode}{' (TEST)' if test else ''}")
        if mode == "record":
            self.log.info("[%s] ffmpeg command: %s", self.name_, self.proc.command_line())
        self.log.info("[%s] ffmpeg started pid=%s mode=%s test=%s preview=%s", self.name_,
                      self.proc.pid, mode, test, preview.vcodec if preview else "off")

    def _stop_proc(self, reason: str, graceful: Optional[float] = None) -> None:
        p = self.proc
        if p is None:
            return
        if graceful is None:
            graceful = float(self.ctx.config.section("recording").get("graceful_stop_sec", 20)) \
                if self.mode == "record" else 3.0
        self._set_state("STOPPING", reason)
        self._build_snapshot()
        rc = p.stop(graceful)
        self.log.info("[%s] ffmpeg stopped (%s) rc=%s", self.name_, reason, rc)
        self._after_proc_end()

    def _after_proc_end(self) -> None:
        self._close_current_file()
        self._release_nvenc()
        self.proc, self.mode, self.preview = None, None, None

    def _release_nvenc(self) -> None:
        if self.nvenc_held:
            self.ctx.nvenc.release(self.id)
            self.nvenc_held = False

    def _on_unexpected_exit(self) -> None:
        p = self.proc
        tail = list(p.tail)[-8:]
        self.log.error("[%s] ffmpeg exited unexpectedly rc=%s; last lines:\n  %s",
                       self.name_, p.returncode, "\n  ".join(tail))
        p.stop(0.1)
        self._after_proc_end()
        self._schedule_retry(f"ffmpeg exited (rc={p.returncode})")

    def _schedule_retry(self, reason: str, count: bool = True) -> None:
        wd = self.ctx.config.section("watchdog")
        if count:
            self.restarts += 1
        hold = min(float(wd["max_backoff_sec"]),
                   float(wd["restart_hold_sec"]) * (2 ** min(max(self.restarts - 1, 0), 4)))
        self.next_start = time.monotonic() + hold
        self._set_state("RETRY", f"{reason}; retry in {hold:.0f}s")
        self.log.warning("[AUTO-RESTART][%s] %s (attempt %d, hold %.0fs)",
                         self.name_, reason, self.restarts, hold)

    def _restart(self, reason: str) -> None:
        self._stop_proc(reason, graceful=3.0)
        self._schedule_retry(reason)

    def _disk_low_stop(self, free_gb: float) -> None:
        self.log.error("[%s] rec_path free space %.1f GB below minimum -> recording stopped",
                       self.name_, free_gb)
        self.want["record"] = False
        self.owner = ""
        self.ctx.state.set(self.id, record=False)
        self._set_state("ERROR", f"disk full ({free_gb:.1f} GB free)")

    # ================================================================ watchdog
    def _watchdog(self) -> None:
        p = self.proc
        if p is None or not p.alive():
            return
        now = time.monotonic()
        wd = self.ctx.config.section("watchdog")
        if p.got_progress and self.state == "STARTING":
            self._set_state("RECORDING" if self.mode == "record" else "MONITOR", "")
        if p.got_progress and self.restarts and now - p.started_at > 60:
            self.restarts = 0
        in_grace = (not p.got_progress) or (now - self.last_rollover < 15)
        mult = 3 if in_grace else 1
        if now - p.last_progress_at > float(wd["progress_timeout_sec"]) * mult:
            return self._restart("progress timeout (no frames from ffmpeg)")
        if p.recent_errors(1.0) >= 15:
            return self._restart("ffmpeg error burst")
        if self.mode != "record":
            return
        if self.current_file and now - self.last_size_check >= 1.0:
            self.last_size_check = now
            try:
                size = os.path.getsize(self.current_file)
            except OSError:
                size = -1
            if size != self.last_size:
                self.last_size, self.size_changed_at = size, now
            elif now - self.size_changed_at > float(wd["stagnation_timeout_sec"]) * mult:
                return self._restart("recording file stopped growing")
        if now - self.last_disk_check >= 10:
            self.last_disk_check = now
            try:
                free_gb = shutil.disk_usage(self.cfg["rec_path"]).free / 1e9
                self.disk_free_gb = free_gb
            except OSError as e:
                self.log.error("[%s] disk check failed: %s", self.name_, e)
                return
            if free_gb < float(self.ctx.config.section("recording")["min_free_gb"]):
                self._disk_low_stop(free_gb)

    # ================================================================ files & transfer
    def _file_opened(self, path: str) -> None:
        rec_path = self.cfg.get("rec_path", "")
        if not path or not os.path.abspath(path).startswith(os.path.abspath(rec_path)):
            return
        if path == self.current_file:
            return
        self._close_current_file()
        self.current_file = path
        self.last_rollover = time.monotonic()
        self.files.appendleft({"path": path, "opened": time.time()})
        self.log.info("[%s] writing %s", self.name_, path)
        if self.want["transfer"]:
            self._transfer_open(path)

    def _close_current_file(self) -> None:
        if not self.current_file:
            return
        if self.transfer:
            self.transfer.segment_closed(self.current_file)
        try:
            size = os.path.getsize(self.current_file)
        except OSError:
            size = 0
        for f in self.files:
            if f["path"] == self.current_file:
                f["size"] = size
                f["closed"] = time.time()
        self.current_file = None

    def transfer_allowed(self) -> bool:
        try:
            return get_profile(self.cfg.get("codec", ""), self.cfg.get("prores_profile", "hq")).transfer_allowed
        except ValueError:
            return False

    def _transfer_open(self, path: str) -> None:
        cfg = self.ctx.config.channel(self.id) or self.cfg
        if not self.transfer_allowed():
            return
        if not cfg.get("target_path"):
            self.log.warning("[%s] transfer enabled but target_path is empty", self.name_)
            return
        if self.transfer is None:
            rec = self.ctx.config.section("recording")
            self.transfer = transfer_mod.create(rec.get("transfer_method", "copy"), self.name_,
                                                logging.getLogger(f"svcr.ch{self.id}.xfer"),
                                                float(rec.get("min_free_gb", 20)))
        self.transfer.segment_opened(path, cfg["target_path"])

    # ================================================================ status
    def _on_progress(self, block: dict) -> None:
        def num(k, cast=float):
            try:
                return cast(block.get(k))
            except (TypeError, ValueError):
                return None
        with self._lock:
            self.progress = {
                "frame": num("frame", int), "fps": num("fps"), "speed": block.get("speed", "").strip(),
                "drop": num("drop_frames", int), "dup": num("dup_frames", int),
                "out_time": (block.get("out_time") or "")[:11], "bitrate": block.get("bitrate", ""),
                "ts": time.time(),
            }

    def _set_state(self, state: str, reason: str = "") -> None:
        changed = (state, reason) != (self.state, self.reason)
        self.state, self.reason = state, reason
        if changed:
            self.ctx.poke()

    def _build_snapshot(self) -> None:
        cfg = self.cfg or {}
        mtx = self.ctx.config.section("mediamtx")
        prefix = mtx.get("path_prefix", "svcr_")
        try:
            prof = get_profile(cfg.get("codec", "xdcam50"), cfg.get("prores_profile", "hq"))
            codec_label, transfer_ok, mbps = prof.label, prof.transfer_allowed, prof.nominal_mbps
        except ValueError:
            codec_label, transfer_ok, mbps = cfg.get("codec"), False, 0
        snap = {
            "id": self.id, "name": cfg.get("name", f"CH{self.id}"), "enabled": cfg.get("enabled", True),
            "device": cfg.get("device", ""), "codec": cfg.get("codec"), "codec_label": codec_label,
            "prores_profile": cfg.get("prores_profile"), "nominal_mbps": mbps,
            "rec_path": cfg.get("rec_path"), "target_path": cfg.get("target_path"),
            "segment_enabled": cfg.get("segment_enabled"), "segment_minutes": cfg.get("segment_minutes"),
            "audio_depth": cfg.get("audio_depth", 16), "fragmented": bool(cfg.get("fragmented")),
            "state": self.state, "reason": self.reason, "mode": self.mode,
            "record": self.want["record"], "monitor": self.want["monitor"], "test": self.want["test"],
            "transfer": self.want["transfer"], "tag": self.want["tag"], "owner": self.owner,
            "session_tag": self.session_tag,
            "transfer_allowed": transfer_ok, "pending": self.pending_note,
            "rec_started": self.rec_started, "current_file": self.current_file,
            "files": list(self.files)[:5], "restarts": self.restarts,
            "pid": self.proc.pid if self.proc else None,
            "preview": {
                "active": self.preview is not None and self.proc is not None,
                "vcodec": self.preview.vcodec if self.preview else None,
                "paths": {k: f"{prefix}{self.id}_{k}" for k in ("v", "a12", "a34", "a56", "a78")},
            },
            "transfer_status": self.transfer.status() if self.transfer else None,
            "alive": True,
        }
        with self._lock:
            self._snap = snap
