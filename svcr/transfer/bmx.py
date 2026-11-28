"""bmxtranswrap rewrap transfer (MXF sources only).

Instead of copying the bytes ffmpeg wrote, every recorded MXF is rewrapped by bmxtranswrap
into a new OP1a file on the target: a single body partition with the complete index table in
the footer. ffmpeg's own MXF muxer starts a body partition (with an index segment) roughly
every 8.5 s, so a long recording has thousands of them - and libavformat (ffmpeg / mpv /
most tools) walks every one of them when it opens a closed file (2967 partitions = ~3000
seeks / HTTP requests for a 7 h file). The bmx output opens with a handful of seeks however
long it is.

One bmxtranswrap process per recorded file, started while ffmpeg is still writing it:
  --gf --gf-retries/--gf-delay  follow the growing source; bmx ends by itself when it reads
                                the footer ffmpeg writes on close (or after the retry budget
                                when ffmpeg died without one)
  --rt <factor>                 only for catch-up transfers (transfer switched on during a
                                recording): caps the read rate like the binary copy does
The channel thread never waits for bmx: each job has its own thread, plus a separate
daemon thread that polls sizes for the progress bar (a hung NFS stat must never block
stopping or reaping the process).
"""
from __future__ import annotations

import collections
import json
import os
import random
import shutil
import signal
import subprocess
import threading
import time
from typing import Dict, List, Optional

from .base import TransferStrategy, register

GF_RETRIES = 30          # x GF_DELAY: how long bmx waits for a stalled growing source
GF_DELAY = 2.0
START_DELAY = (3.0, 6.0)  # stagger: channels rolling a segment together don't start bmx at once
MIN_SOURCE_BYTES = 1024 * 1024   # bmx needs the complete header partition before it opens
SOURCE_WAIT = 120.0
CLOSE_WAIT = 20.0        # bmx finished: wait this long for the channel's "file closed" event
DURATION_TOLERANCE = 1.0  # seconds; bmx may drop a frame of rollout at the very end


def _probe_duration(path: str) -> Optional[float]:
    exe = shutil.which("ffprobe")
    if not exe:
        return None
    try:
        r = subprocess.run([exe, "-v", "error", "-show_entries", "format=duration", "-of", "json", path],
                           capture_output=True, timeout=120)
        return float(json.loads(r.stdout or b"{}").get("format", {}).get("duration"))
    except (OSError, ValueError, TypeError, subprocess.TimeoutExpired):
        return None


class _BmxJob:
    def __init__(self, src: str, dst: str, limit_mbps: float = 0.0):
        self.src, self.dst = src, dst
        self.limit = max(0.0, float(limit_mbps or 0)) * 1e6 / 8   # bytes/s, 0 = unlimited
        self.closed = False
        self.state = "waiting"        # waiting | copying | finalizing | done | error
        self.error = ""
        self.copied = 0               # output size so far
        self.size = 0                 # source size
        self.rate = 0.0
        self.rt: Optional[float] = None
        self.started = time.time()
        self.finished = 0.0
        self.proc: Optional[subprocess.Popen] = None
        self.tail: collections.deque = collections.deque(maxlen=15)
        self.thread: Optional[threading.Thread] = None

    @property
    def active(self) -> bool:
        return self.state in ("waiting", "copying", "finalizing")

    def as_dict(self) -> dict:
        # the output is a rewrap, not a byte copy: its size only approximates the source
        pct = min(100.0, self.copied / self.size * 100) if self.size else 0.0
        if self.state == "done":
            pct = 100.0
        return {"file": os.path.basename(self.src), "dst": self.dst, "state": self.state,
                "copied": self.copied, "size": self.size, "pct": round(pct, 1),
                "rate_mbps": round(self.rate * 8 / 1e6, 1), "error": self.error,
                "closed": self.closed, "limit_mbps": round(self.limit * 8 / 1e6),
                "method": "bmx", "rt": self.rt}


@register
class BmxTranswrapTransfer(TransferStrategy):
    method = "bmx"
    binary = shutil.which("bmxtranswrap")
    available = binary is not None     # refined by probe() at server start
    description = "bmxtranswrap rewrap to OP1a MXF (fast to open, MXF only)"
    detail = ""                        # version, or why it is not available

    @classmethod
    def probe(cls, logger) -> bool:
        """Server start: is bmxtranswrap installed and does it really run? (`bmxtranswrap -v`)"""
        path = shutil.which("bmxtranswrap")
        if not path:
            cls.binary, cls.available, cls.detail = None, False, "bmxtranswrap not found in PATH"
        else:
            try:
                r = subprocess.run([path, "-v"], capture_output=True, text=True, timeout=10)
                out = (r.stdout + r.stderr).strip().splitlines()
                ver = next((l.split(",")[1].strip() for l in out if "bmx v" in l and "," in l), "")
                if r.returncode != 0:
                    raise OSError(f"'{path} -v' exited with rc={r.returncode}: {' / '.join(out[-2:])}")
                cls.binary, cls.available, cls.detail = path, True, f"{ver or 'version ?'} ({path})"
            except (OSError, subprocess.TimeoutExpired) as e:
                cls.binary, cls.available, cls.detail = path, False, f"{path} does not run: {e}"
        if cls.available:
            logger.info("bmxtranswrap available: %s", cls.detail)
        else:
            logger.warning("bmxtranswrap NOT available: %s - transfer method 'bmx' falls back to "
                           "binary copy", cls.detail)
        return cls.available

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._lock = threading.Lock()
        self._jobs: List[_BmxJob] = []
        self._by_src: Dict[str, _BmxJob] = {}
        self._stop = threading.Event()

    # ------------------------------------------------------------- strategy API
    def segment_opened(self, src: str, dst_dir: str, limit_mbps: float = 0.0) -> None:
        dst = os.path.join(dst_dir, os.path.basename(src))
        with self._lock:
            old = self._by_src.get(src)
            if old is not None and old.active:
                return
            job = _BmxJob(src, dst, limit_mbps)
            self._jobs.append(job)
            self._by_src[src] = job
            self._jobs = [j for j in self._jobs if j.active or time.time() - j.finished < 3600][-20:]
        self.log.info("[%s] bmx transfer queued %s -> %s%s", self.channel_name, src, dst,
                      f" (limited to {limit_mbps:g} Mbps)" if limit_mbps else "")
        job.thread = threading.Thread(target=self._run_job, args=(job,), daemon=True,
                                      name=f"{self.channel_name}-bmx")
        job.thread.start()

    def segment_closed(self, src: str) -> None:
        with self._lock:
            job = self._by_src.get(src)
            if job:
                job.closed = True

    def status(self) -> dict:
        with self._lock:
            jobs = [j.as_dict() for j in self._jobs[-5:]]
            active = sum(1 for j in self._jobs if j.active)
        return {"method": self.method, "active": active, "jobs": jobs}

    def clear_finished(self) -> None:
        with self._lock:
            self._jobs = [j for j in self._jobs if j.active]
            self._by_src = {j.src: j for j in self._jobs}

    def shutdown(self, wait: float = 30.0) -> None:
        """Let jobs whose source is closed finish (bmx reads the footer and exits by itself),
        bounded by `wait`; then terminate whatever is still running."""
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            with self._lock:
                busy = [j for j in self._jobs if j.active and j.closed]
            if not busy:
                break
            time.sleep(0.2)
        self._stop.set()
        with self._lock:
            threads = [j.thread for j in self._jobs if j.thread]
        for t in threads:
            t.join(timeout=15)

    # ---------------------------------------------------------------- worker
    def _run_job(self, job: _BmxJob) -> None:
        try:
            self._prepare(job)
            if self._stop.is_set():
                raise OSError("server shutting down before the transfer started")
            self._transwrap(job)
        except Exception as e:     # one failed file must not affect the others
            job.state, job.error, job.finished = "error", str(e)[:300], time.time()
            self.log.error("[%s] bmx transfer failed %s: %s", self.channel_name, job.src, e)

    def _prepare(self, job: _BmxJob) -> None:
        self._stop.wait(random.uniform(*START_DELAY))
        t_end = time.monotonic() + SOURCE_WAIT
        while not self._stop.is_set():
            try:
                if os.path.getsize(job.src) >= MIN_SOURCE_BYTES or job.closed:
                    break
            except OSError:
                pass
            if time.monotonic() > t_end:
                raise OSError(f"source never appeared: {job.src}")
            self._stop.wait(0.5)
        # source data rate (bytes/s of real time) for the catch-up limit: from its growth,
        # or size / duration for a file that is already closed
        rate = None
        if job.limit:
            s0, t0 = os.path.getsize(job.src), time.monotonic()
            self._stop.wait(2.0)
            s1 = os.path.getsize(job.src)
            if s1 > s0:
                rate = (s1 - s0) / (time.monotonic() - t0)
            else:
                dur = _probe_duration(job.src)
                rate = s1 / dur if dur else None
            job.rt = round(max(1.2, job.limit / rate), 2) if rate else 1.5
        d = os.path.dirname(job.dst)
        os.makedirs(d, exist_ok=True)
        free_gb = shutil.disk_usage(d).free / 1e9
        if free_gb < self.min_free_gb:
            raise OSError(f"target free space {free_gb:.1f} GB < {self.min_free_gb} GB")
        if os.path.exists(job.dst):
            root, ext = os.path.splitext(job.dst)
            job.dst = f"{root}_{int(time.time())}{ext}"

    def _transwrap(self, job: _BmxJob) -> None:
        cmd = [self.binary, "-t", "op1a", "--gf", "--gf-retries", str(GF_RETRIES),
               "--gf-delay", f"{GF_DELAY:g}"]
        if job.rt:
            cmd += ["--rt", f"{job.rt:g}"]
        cmd += ["-o", job.dst, job.src]
        self.log.info("[%s] bmx start: %s", self.channel_name, " ".join(cmd))
        job.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, start_new_session=True)
        job.state = "finalizing" if job.closed else "copying"
        done = threading.Event()
        threading.Thread(target=self._read_stderr, args=(job,), daemon=True,
                         name=f"{self.channel_name}-bmx-err").start()
        threading.Thread(target=self._watch_progress, args=(job, done), daemon=True,
                         name=f"{self.channel_name}-bmx-prog").start()
        rc = None
        try:
            while rc is None:
                try:
                    rc = job.proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    if job.closed and job.state == "copying":
                        job.state = "finalizing"
                    if self._stop.is_set():
                        self.log.warning("[%s] server exit: stopping bmx for %s", self.channel_name, job.src)
                        rc = _terminate(job.proc)
                        raise OSError("interrupted by server shutdown (target file incomplete)")
        finally:
            if job.proc.poll() is None:      # any exception: never leave a stray process behind
                _terminate(job.proc)
            done.set()
        if rc != 0:
            raise OSError(f"bmxtranswrap rc={rc}: " + " / ".join(list(job.tail)[-3:]))
        # bmx stops at the source's footer; the channel reports the close around the same time
        t_end = time.monotonic() + CLOSE_WAIT
        while not job.closed and time.monotonic() < t_end and not self._stop.is_set():
            time.sleep(0.2)
        if not job.closed:
            raise OSError(f"bmxtranswrap ended while the recording was still open "
                          f"(source stalled > {GF_RETRIES * GF_DELAY:.0f} s); target is incomplete")
        job.state = "finalizing"
        self._verify(job)
        job.copied = os.path.getsize(job.dst)
        job.size = os.path.getsize(job.src)
        job.state, job.finished = "done", time.time()
        self.log.info("[%s] bmx transfer done %s (%.1f MB)", self.channel_name, job.dst, job.copied / 1e6)

    def _verify(self, job: _BmxJob) -> None:
        a, b = _probe_duration(job.src), _probe_duration(job.dst)
        if a is None or b is None:
            if b is None and shutil.which("ffprobe"):
                raise OSError("rewrapped file cannot be read back")
            return
        if abs(a - b) > DURATION_TOLERANCE:
            raise OSError(f"duration mismatch: source {a:.2f}s, rewrapped {b:.2f}s")
        self.log.info("[%s] bmx verify ok: %.2fs (source %.2fs)", self.channel_name, b, a)

    def _read_stderr(self, job: _BmxJob) -> None:
        buf = b""
        try:
            for chunk in iter(lambda: job.proc.stderr.read(4096), b""):
                buf += chunk
                *lines, buf = buf.replace(b"\r", b"\n").split(b"\n")
                for raw in lines:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line or line.startswith("frame="):
                        continue
                    job.tail.append(line)
                    if line.startswith(("ERROR", "Error")):
                        self.log.warning("[%s] bmx: %s", self.channel_name, line)
                    else:
                        self.log.debug("[%s] bmx: %s", self.channel_name, line)
        except (OSError, ValueError):
            pass

    @staticmethod
    def _watch_progress(job: _BmxJob, done: threading.Event) -> None:
        mark_t, mark_b = time.monotonic(), 0
        while not done.is_set():
            try:
                job.size = os.path.getsize(job.src)
                job.copied = os.path.getsize(job.dst) if os.path.exists(job.dst) else 0
                now = time.monotonic()
                if now - mark_t >= 1.0:
                    job.rate = max(0.0, (job.copied - mark_b) / (now - mark_t))
                    mark_t, mark_b = now, job.copied
            except OSError:
                pass
            done.wait(1.0)


def _terminate(proc: subprocess.Popen) -> Optional[int]:
    for sig, wait in ((signal.SIGTERM, 10.0), (signal.SIGKILL, 5.0)):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            return proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            continue
    return proc.poll()
