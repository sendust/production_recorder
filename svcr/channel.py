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
from datetime import datetime
from typing import Optional

from . import ntpstart
from . import transfer as transfer_mod
from .codecs import CODECS, get_profile, transfer_ok
from .proxy import ProxyEncoder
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
        # take number of the next (or the running) recording; +1 when a recording is stopped.
        # take_hold: RESET TAKE came during a recording -> its stop must not count, so the
        # next recording really is take 1
        self.take = max(1, int(st.get("take") or 1))
        self.take_hold = bool(st.get("take_hold"))
        self.cfg: dict = ctx.config.channel(ch_id) or {}

        self.state, self.reason = "STOPPED", ""
        self.proc: Optional[FFmpegProcess] = None
        self.mode: Optional[str] = None
        self.proc_test = False
        self.proc_sig: tuple = ()
        self.proc_gen = 0           # bumped per ffmpeg start; tags its "file opened" events
        self.preview: Optional[PreviewPlan] = None
        self.nvenc_held = False

        self.rec_started = 0.0
        self.current_file: Optional[str] = None
        self.files: collections.deque = collections.deque(maxlen=8)
        self.progress: dict = {}
        self.restarts = 0           # consecutive (backoff), reset after a stable run
        # watchdog restarts of a recording: cumulative, kept until the operator acknowledges
        # them (action wd_reset) - the UI shows the count and blinks the card
        self.wd_restarts = 0
        self.wd_last: Optional[dict] = None
        self.ntp_start_at: Optional[float] = None   # NTP start time of the pending REC
        self.ntp_hold_until = 0.0                   # monotonic: ffmpeg waits for the NTP start until then
        self.next_start = 0.0
        self.last_size, self.size_changed_at = -1, 0.0
        self.last_size_check = self.last_rollover = self.last_disk_check = 0.0
        self.disk_free_gb: Optional[float] = None
        self.transfer: Optional[transfer_mod.TransferStrategy] = None
        self.xfer_limited = False   # transfer switched on mid-recording -> rate-limited catch-up
        self.proxy: Optional[ProxyEncoder] = None   # low-res H.264 + catalog JPEGs (MXF only)
        self._proxy_warned = ""
        self.pending_note = ""
        self.force_restart = ""     # e.g. stop+start queued together -> new file/session
        # real-time speed measured over a sliding window (ffmpeg's own speed= is a run average)
        self._speed_samples: collections.deque = collections.deque(maxlen=64)
        self.rt_speed: Optional[float] = None
        self.slow_since: Optional[float] = None
        self.realtime_since: Optional[float] = None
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
                self._proxy_sync()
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
        if self.proxy:
            self.proxy.shutdown()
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
            self._file_opened(kw["path"], kw.get("gen"))
        elif cmd == "take_reset":
            recording = self.want["record"]
            self.log.info("[%s] take number reset to 1 (was %d)%s", self.name_, self.take,
                          " - applies from the next recording" if recording else "")
            self.take, self.take_hold = 1, recording
            self.ctx.state.set(self.id, take=self.take, take_hold=self.take_hold)
            self.ctx.poke()
        elif cmd == "wd_reset":
            if self.wd_restarts:
                self.log.info("[%s] watchdog warning acknowledged (%d restart(s))",
                              self.name_, self.wd_restarts)
            self.wd_restarts, self.wd_last = 0, None
            self.ctx.poke()
        elif cmd == "shutdown":
            self.stop_evt.set()

    def _handle_set(self, kw: dict) -> None:
        before = dict(self.want)
        new_session = kw.get("record") is True and not before["record"]
        if kw.get("transfer") is False and before["transfer"] and before["record"] and not new_session \
                and kw.get("record") is not False:
            # a running recording keeps its transfer (the copy would be left half done)
            self.log.warning("[%s] transfer OFF refused: recording in progress", self.name_)
            kw = {**kw, "transfer": None}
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
        if new_session:
            # NTP start time of this REC (engine/ntpstart.py); used once, by the first ffmpeg start
            self.ntp_start_at = kw.get("start_at") or None
        if self.want["record"] and not before["record"]:
            if self.mode == "record":
                # a STOP and a new REC arrived before the old recording was closed
                # (back-to-back schedules, fast clicks): start a fresh file/session
                self.force_restart = "new recording session"
            self.restarts = 0
            self.next_start = max(self.next_start, time.monotonic())
            self.xfer_limited = False
            if self.transfer:
                self.transfer.clear_finished()   # previous session's transfer results
            if self.proxy:
                self.proxy.clear_finished()
            self.log.info("[%s] REC requested (%s)", self.name_, self.owner or "manual")
        if before["record"] and not self.want["record"]:
            self.log.info("[%s] STOP requested (%s)", self.name_, kw.get("source", "manual"))
            self.owner = ""
            self.session_tag = ""
            if self.take_hold:
                self.take_hold = False
            elif self.ctx.config.section("recording").get("take_enabled", True):
                self.take += 1
        if self.want["monitor"] != before["monitor"]:
            self.log.info("[%s] input monitor %s", self.name_, "ON" if self.want["monitor"] else "OFF")
        if self.want["test"] != before["test"] and self.mode == "record":
            self.pending_note = "TEST change applies from the next recording"
        if self.want["transfer"] and not before["transfer"] and self.current_file and self.mode == "record" \
                and not new_session:
            # switched on during a recording: the part already recorded is copied at a capped rate
            self.xfer_limited = True
            self._transfer_open(self.current_file)
        self.ctx.state.set(self.id, session_tag=self.session_tag, take=self.take, take_hold=self.take_hold,
                           **self.want)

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
            # NTP-synchronised start: only the first ffmpeg of a REC (not watchdog restarts),
            # only from a DeckLink input, and only while the start time is still ahead
            ntp_at, self.ntp_start_at = (self.ntp_start_at if mode == "record" else None), None
            if ntp_at and (test or time.time() > ntp_at - 0.05):
                if not test:
                    self.log.warning("[%s] NTP start %s already passed - starting at once",
                                     self.name_, ntpstart.fmt(ntp_at))
                ntp_at = None
            tc_time = datetime.fromtimestamp(ntp_at) if ntp_at else None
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
                                       self.ctx.host_name, cfg["codec"], segmented,
                                       # name the file after the first frame (NTP start time),
                                       # not after the ffmpeg launch 1-2 s earlier; segmented
                                       # names are strftime'd by ffmpeg at file open (= start)
                                       now=tc_time,
                                       take=self.take if rec_cfg.get("take_enabled", True) else None)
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
                                timecode=dropframe_timecode(tc_time), ffmpeg=self.ctx.ffmpeg,
                                fragmented=bool(cfg.get("fragmented")),
                                wait_for_signal=getattr(self.ctx, "wait_for_signal", 0.0),
                                wait_for_ntp=ntpstart.fmt(ntp_at) if ntp_at else "",
                                # ffmpeg counts it from opening the input: the wait to the start
                                # time plus the configured margin after it (never fires early)
                                ntp_timeout=(ntp_at - time.time()
                                             + float(rec_cfg.get("ntp_timeout_sec", 3.0))) if ntp_at else 0.0)
        except Exception as e:
            self._release_nvenc()
            self._schedule_retry(f"cannot start: {e}")
            return

        self.preview = preview
        if preview is not None:
            self.ctx.mtx.reset_channel(self.id)
        self.proc_gen += 1
        gen = self.proc_gen
        self.proc = FFmpegProcess(cmd, self.name_, self.ctx.ffmpeg_logger(self.id),
                                  on_progress=self._on_progress,
                                  on_open_file=lambda p: self.submit("opened", path=p, gen=gen))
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
            self._speed_samples.clear()
        self.rt_speed, self.slow_since, self.realtime_since = None, None, None
        now = time.monotonic()
        # no frames before the NTP start time: the watchdog counts from there
        self.ntp_hold_until = now + (ntp_at - time.time()) if ntp_at else 0.0
        now = max(now, self.ntp_hold_until)
        self.last_size, self.size_changed_at, self.last_size_check = -1, now, now
        if mode == "record":
            if not self.rec_started:
                # NTP start: the recording begins at the start time, not when ffmpeg was spawned
                self.rec_started = ntp_at or time.time()
            if not segmented:
                self._file_opened(out)
        self._set_state("STARTING", f"{mode}{' (TEST)' if test else ''}"
                        + (f" — NTP 시작 {ntpstart.fmt(ntp_at)} 대기" if ntp_at else ""))
        if ntp_at:
            self.log.info("[%s] NTP start: recording begins on the frame at %s (in %.2fs)",
                          self.name_, ntpstart.fmt(ntp_at), ntp_at - time.time())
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
        had_preview = self.preview is not None
        self.proc, self.mode, self.preview = None, None, None
        if had_preview:
            self.ctx.mtx.kick()     # drop the idle preview paths now (MediaMTX logs timeouts)

    def _release_nvenc(self) -> None:
        if self.nvenc_held:
            self.ctx.nvenc.release(self.id)
            self.nvenc_held = False

    def _count_wd(self, reason: str) -> None:
        """A running recording was restarted by the watchdog (or ffmpeg died under it)."""
        if self.mode != "record":
            return
        self.wd_restarts += 1
        self.wd_last = {"time": time.time(), "reason": reason}

    def _on_unexpected_exit(self) -> None:
        p = self.proc
        self._count_wd(f"ffmpeg exited (rc={p.returncode})")
        tail = list(p.tail)[-8:]
        self.log.error("[%s] ffmpeg exited unexpectedly rc=%s; last lines:\n  %s",
                       self.name_, p.returncode, "\n  ".join(tail))
        p.stop(0.1)
        self._after_proc_end()
        self._schedule_retry(f"ffmpeg exited (rc={p.returncode})")

    def _next_hold(self, restarts: Optional[int] = None) -> float:
        """Restart wait: restart_hold_sec doubled per consecutive restart, capped."""
        wd = self.ctx.config.section("watchdog")
        n = self.restarts if restarts is None else restarts
        return min(float(wd["max_backoff_sec"]),
                   float(wd["restart_hold_sec"]) * (2 ** min(max(n - 1, 0), 10)))

    def _schedule_retry(self, reason: str, count: bool = True) -> None:
        if count:
            self.restarts += 1
        hold = self._next_hold()
        self.next_start = time.monotonic() + hold
        self._set_state("RETRY", f"{reason}; retry in {hold:.0f}s")
        self.log.warning("[AUTO-RESTART][%s] %s (attempt %d, hold %.0fs)",
                         self.name_, reason, self.restarts, hold)

    def _restart(self, reason: str) -> None:
        self._count_wd(reason)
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
        in_grace = (not p.got_progress) or (now - self.last_rollover < 15)
        if self._check_speed(p, now, wd, in_grace):
            return
        mult = 3 if in_grace else 1
        if now < self.ntp_hold_until:
            return            # ffmpeg is waiting for the NTP start time (no frames yet, by design)
        if now - max(p.last_progress_at, self.ntp_hold_until) > float(wd["progress_timeout_sec"]) * mult:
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
    def _file_opened(self, path: str, gen: Optional[int] = None) -> None:
        rec_path = self.cfg.get("rec_path", "")
        if not path or not os.path.abspath(path).startswith(os.path.abspath(rec_path)):
            return
        if path == self.current_file:
            return
        if gen is not None and (self.proc is None or gen != self.proc_gen):
            # stderr line of an ffmpeg that has already ended (stopped right after starting a
            # new segment): the file is complete, so record it as closed and transfer it now
            # instead of making it the current file (it would never get a close event)
            self._late_file(path)
            return
        self._close_current_file()
        self.current_file = path
        self.last_rollover = time.monotonic()
        self.files.appendleft({"path": path, "opened": time.time()})
        self.log.info("[%s] writing %s", self.name_, path)
        if self.want["transfer"]:
            self._transfer_open(path)

    def _late_file(self, path: str) -> None:
        try:
            size = os.path.getsize(path)
        except OSError:
            return
        now = time.time()
        if not any(f["path"] == path for f in self.files):
            self.files.appendleft({"path": path, "opened": now, "size": size, "closed": now})
        self.log.info("[%s] wrote %s (segment started as ffmpeg stopped, %.1f MB)", self.name_, path, size / 1e6)
        if self.want["transfer"]:
            self._transfer_open(path)
            if self.transfer:
                self.transfer.segment_closed(path)
        if self._proxy_open(path, late=False):
            self.proxy.segment_closed(path)

    def _close_current_file(self) -> None:
        if not self.current_file:
            return
        if self.transfer:
            self.transfer.segment_closed(self.current_file)
        if self.proxy:
            self.proxy.segment_closed(self.current_file)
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
        method = self.ctx.config.section("recording").get("transfer_method", "copy")
        return transfer_ok(self.cfg.get("codec", ""), method)

    def _transfer_open(self, path: str) -> None:
        cfg = self.ctx.config.channel(self.id) or self.cfg
        if not self.transfer_allowed():
            return
        if not cfg.get("target_path"):
            self.log.warning("[%s] transfer enabled but target_path is empty", self.name_)
            return
        rec = self.ctx.config.section("recording")
        method = rec.get("transfer_method", "copy")
        if self.transfer is not None and self.transfer.method != transfer_mod.effective(method):
            # method changed in the settings: new files go to the new method, the old instance
            # finishes the files it already has (the previous segment is closed by now)
            old, self.transfer = self.transfer, None
            self.log.info("[%s] transfer method %s -> %s", self.name_, old.method, method)
            threading.Thread(target=old.shutdown, kwargs={"wait": 3600.0}, daemon=True,
                             name=f"ch{self.id}-xfer-retire").start()
        if self.transfer is None:
            self.transfer = transfer_mod.create(method, self.name_,
                                                logging.getLogger(f"svcr.ch{self.id}.xfer"),
                                                float(rec.get("min_free_gb", 20)))
        limit = float(self.ctx.config.section("recording").get("transfer_limit_mbps", 300) or 0) \
            if self.xfer_limited else 0.0
        self.transfer.segment_opened(path, cfg["target_path"], limit)

    # ================================================================ proxy encoder
    def proxy_allowed(self) -> bool:
        """Proxy encoding reads the MXF being recorded: MXF codecs only."""
        return CODECS.get(self.cfg.get("codec", ""), {}).get("ext") == "mxf"

    def _proxy_sync(self) -> None:
        """Start the proxy of the file being recorded (also when switched on mid-file)."""
        if self.current_file and self.mode == "record" and not (self.proxy and self.proxy.has(self.current_file)):
            late = time.monotonic() - self.last_rollover > 10
            self._proxy_open(self.current_file, late)

    def _proxy_open(self, path: str, late: bool) -> bool:
        cfg = self.ctx.config.channel(self.id) or self.cfg
        if not cfg.get("proxy") or CODECS.get(cfg.get("codec", ""), {}).get("ext") != "mxf":
            return False
        root = self.ctx.config.section("proxy").get("path") or cfg.get("target_path")
        if not root:
            if self._proxy_warned != path:
                self._proxy_warned = path
                self.log.warning("[%s] proxy enabled but neither proxy.path nor target_path is set", self.name_)
            return False
        if self.proxy is None:
            self.proxy = ProxyEncoder(self.name_, self.id, logging.getLogger(f"svcr.ch{self.id}.proxy"), self.ctx)
        # switched on during a recording: catch up the recorded part at the transfer catch-up rate
        limit = float(self.ctx.config.section("recording").get("transfer_limit_mbps", 300) or 0) if late else 0.0
        self.proxy.segment_opened(path, root, limit)
        return True

    # ================================================================ status
    SPEED_WINDOW = 5.0    # seconds of progress used for the real-time speed
    START_GRACE = 10.0    # ignore speed right after start (DeckLink/encoder warm-up)

    def _measure_speed(self) -> Optional[float]:
        with self._lock:
            s = list(self._speed_samples)
        if len(s) < 2:
            return None
        t1, o1 = s[-1]
        for t0, o0 in s:
            if t1 - t0 <= self.SPEED_WINDOW:
                break
        if t1 - t0 < self.SPEED_WINDOW * 0.6:
            return None
        return (o1 - o0) / (t1 - t0)

    def _check_speed(self, p, now: float, wd: dict, in_grace: bool) -> bool:
        """Restart when the encoder cannot keep up with real time (e.g. CPU starved).
        Returns True when a restart was triggered."""
        speed = self._measure_speed()
        self.rt_speed = speed
        if speed is None or not p.got_progress or now - p.started_at < self.START_GRACE or in_grace:
            self.slow_since = None
            return False
        threshold = float(wd.get("slow_speed", 0.97))
        if speed < threshold:
            self.realtime_since = None
            if self.slow_since is None:
                self.slow_since = now
                self.log.warning("[%s] encoder below real time: %.2fx", self.name_, speed)
            elif now - self.slow_since >= float(wd.get("slow_timeout_sec", 20)):
                self._restart(f"encoder slower than real time ({speed:.2f}x for "
                              f"{now - self.slow_since:.0f}s, CPU overload?)")
                return True
            return False
        if self.slow_since is not None:
            self.log.info("[%s] encoder back to real time (%.2fx)", self.name_, speed)
        self.slow_since = None
        if self.realtime_since is None:
            self.realtime_since = now
        elif self.restarts and now - self.realtime_since >= float(wd.get("realtime_reset_sec", 60)):
            self.log.info("[%s] real time for %.0fs: restart backoff reset (was %d restarts)",
                          self.name_, now - self.realtime_since, self.restarts)
            self.restarts = 0
        return False

    def _on_progress(self, block: dict) -> None:
        def num(k, cast=float):
            try:
                return cast(block.get(k))
            except (TypeError, ValueError):
                return None
        out_us = num("out_time_us", int)
        if out_us is None:
            out_us = num("out_time_ms", int)   # older ffmpeg: also microseconds despite the name
        if out_us is not None and out_us >= 0:
            with self._lock:
                self._speed_samples.append((time.monotonic(), out_us / 1e6))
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
            codec_label, mbps = prof.label, prof.nominal_mbps
        except ValueError:
            codec_label, mbps = cfg.get("codec"), 0
        xfer_ok = self.transfer_allowed()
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
            "session_tag": self.session_tag, "take_hold": self.take_hold,
            # take number shown on the cards; None = take numbering is off
            "take": self.take if self.ctx.config.section("recording").get("take_enabled", True) else None,
            "transfer_allowed": xfer_ok, "pending": self.pending_note,
            "transfer_limited": self.xfer_limited,
            "rec_started": self.rec_started, "current_file": self.current_file,
            "files": list(self.files)[:5], "restarts": self.restarts,
            "wd_restarts": self.wd_restarts, "wd_last": self.wd_last,
            "rt_speed": None if self.rt_speed is None else round(self.rt_speed, 3),
            "slow_for": None if self.slow_since is None else round(time.monotonic() - self.slow_since, 1),
            "next_hold": self._next_hold(),
            "pid": self.proc.pid if self.proc else None,
            "preview": {
                "active": self.preview is not None and self.proc is not None,
                "vcodec": self.preview.vcodec if self.preview else None,
                "paths": {k: f"{prefix}{self.id}_{k}" for k in ("v", "a12", "a34", "a56", "a78")},
            },
            "transfer_status": self.transfer.status() if self.transfer else None,
            "proxy": bool(cfg.get("proxy")), "proxy_allowed": self.proxy_allowed(),
            "proxy_status": self.proxy.status() if self.proxy else None,
            "alive": True,
        }
        with self._lock:
            self._snap = snap
