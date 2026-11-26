"""Growing-file binary copy.

While ffmpeg writes a segment, newly appended bytes are copied to the target
(so the NAS copy is never far behind). When the segment closes, the regions a
muxer patches on close are copied again:
  - the first 8 MiB (MXF header partition, MOV/MP4 mdat size)
  - MXF only: every partition pack listed in the Random Index Pack (ffmpeg
    updates FooterPartition/status fields of body partitions in place)
MPEG-TS is append-only. Then the tail is copied and sizes are checked.
"""
from __future__ import annotations

import os
import shutil
import struct
import threading
import time
from typing import Dict, List, Optional

from .base import TransferStrategy, register

CHUNK = 8 * 1024 * 1024
PER_TICK_BUDGET = 256 * 1024 * 1024
HEADER_RESYNC = 8 * 1024 * 1024
MIN_GROWTH_TO_COPY = 4 * 1024 * 1024


_RIP_KEY = bytes.fromhex("060e2b34020501010d01020101110100")
_PARTITION_PREFIX = bytes.fromhex("060e2b34020501010d01020101")


def _ber(f) -> int:
    b = f.read(1)[0]
    if b < 0x80:
        return b
    return int.from_bytes(f.read(b & 0x7F), "big")


def mxf_partition_regions(f, size: int) -> List[tuple]:
    """(offset, length) of every partition pack, from the Random Index Pack at EOF."""
    if size < 64:
        return []
    f.seek(size - 4)
    rip_len = struct.unpack(">I", f.read(4))[0]
    if not 20 <= rip_len <= min(size, 1 << 20):
        return []
    f.seek(size - rip_len)
    if f.read(16) != _RIP_KEY:
        return []
    length = _ber(f)
    entries = (length - 4) // 12
    regions = []
    offsets = [struct.unpack(">IQ", f.read(12))[1] for _ in range(entries)]
    for off in offsets:
        if off >= size:
            continue
        f.seek(off)
        key = f.read(16)
        if not key.startswith(_PARTITION_PREFIX):
            continue
        vlen = _ber(f)
        regions.append((off, f.tell() - off + vlen))
    return regions


class _Job:
    def __init__(self, src: str, dst: str, limit_mbps: float = 0.0):
        self.src, self.dst = src, dst
        self.limit = max(0.0, float(limit_mbps or 0)) * 1e6 / 8   # bytes/s, 0 = unlimited
        self.closed = False
        self.copied = 0
        self.size = 0
        self.state = "waiting"
        self.error = ""
        self.started = time.time()
        self.finished = 0.0
        self.rate = 0.0
        self._fin = self._fout = None
        self._rate_mark = (time.monotonic(), 0)

    def as_dict(self) -> dict:
        pct = (self.copied / self.size * 100) if self.size else 0.0
        return {"file": os.path.basename(self.src), "dst": self.dst, "state": self.state,
                "copied": self.copied, "size": self.size, "pct": round(pct, 1),
                "rate_mbps": round(self.rate * 8 / 1e6, 1), "error": self.error,
                "closed": self.closed, "limit_mbps": round(self.limit * 8 / 1e6)}

    def close_files(self) -> None:
        for f in (self._fin, self._fout):
            try:
                if f:
                    f.close()
            except OSError:
                pass
        self._fin = self._fout = None


@register
class CopyTransfer(TransferStrategy):
    method = "copy"
    available = True
    description = "binary growing-file copy with header resync on close"

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._lock = threading.Lock()
        self._jobs: List[_Job] = []
        self._by_src: Dict[str, _Job] = {}
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------- strategy API
    def segment_opened(self, src: str, dst_dir: str, limit_mbps: float = 0.0) -> None:
        dst = os.path.join(dst_dir, os.path.basename(src))
        with self._lock:
            old = self._by_src.get(src)
            if old is not None and old.state not in ("done", "error"):
                return
            job = _Job(src, dst, limit_mbps)
            self._jobs.append(job)
            self._by_src[src] = job
            self._jobs = [j for j in self._jobs if j.state not in ("done", "error")
                          or time.time() - j.finished < 3600][-20:]
        self.log.info("[%s] transfer queued %s -> %s%s", self.channel_name, src, dst,
                      f" (limited to {limit_mbps:g} Mbps)" if limit_mbps else "")
        self._ensure_thread()
        self._wake.set()

    def segment_closed(self, src: str) -> None:
        with self._lock:
            job = self._by_src.get(src)
            if job:
                job.closed = True
        self._wake.set()

    def status(self) -> dict:
        with self._lock:
            jobs = [j.as_dict() for j in self._jobs[-5:]]
            active = sum(1 for j in self._jobs if j.state in ("waiting", "copying", "finalizing"))
        return {"method": self.method, "active": active, "jobs": jobs}

    def clear_finished(self) -> None:
        with self._lock:
            self._jobs = [j for j in self._jobs if j.state not in ("done", "error")]
            self._by_src = {j.src: j for j in self._jobs}

    def shutdown(self, wait: float = 30.0) -> None:
        """Let already-closed files finish (bounded), then stop."""
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            with self._lock:
                busy = any(j.closed and j.state in ("waiting", "copying", "finalizing") for j in self._jobs)
            if not busy or not (self._thread and self._thread.is_alive()):
                break
            self._wake.set()
            time.sleep(0.2)
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=10)

    # ---------------------------------------------------------------- worker
    def _ensure_thread(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, daemon=True,
                                            name=f"{self.channel_name}-xfer")
            self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(timeout=1.0)
            self._wake.clear()
            with self._lock:
                pending = [j for j in self._jobs if j.state in ("waiting", "copying", "finalizing")]
            for job in pending:
                try:
                    self._step(job)
                except Exception as e:  # one bad job must not stop the others
                    job.state, job.error, job.finished = "error", str(e), time.time()
                    job.close_files()
                    self.log.error("[%s] transfer failed %s: %s", self.channel_name, job.src, e)
            if any(j.state in ("copying", "finalizing") and j.closed for j in pending):
                self._wake.set()  # keep draining finished files without waiting a tick

    def _step(self, job: _Job) -> None:
        if job.state == "waiting":
            if not os.path.exists(job.src):
                if time.time() - job.started > 120:
                    raise OSError(f"source never appeared: {job.src}")
                return  # ffmpeg has not created the file yet
            d = os.path.dirname(job.dst)
            os.makedirs(d, exist_ok=True)
            free_gb = shutil.disk_usage(d).free / 1e9
            if free_gb < self.min_free_gb:
                raise OSError(f"target free space {free_gb:.1f} GB < {self.min_free_gb} GB")
            if os.path.exists(job.dst):
                root, ext = os.path.splitext(job.dst)
                job.dst = f"{root}_{int(time.time())}{ext}"
            job._fin = open(job.src, "rb")
            job._fout = open(job.dst, "w+b")
            job.state = "copying"

        size = os.path.getsize(job.src)
        job.size = size
        closed = job.closed
        if not closed and size - job.copied < MIN_GROWTH_TO_COPY:
            return
        budget = PER_TICK_BUDGET
        job._fin.seek(job.copied)
        job._fout.seek(job.copied)
        t_start, sent = time.monotonic(), 0
        chunk = CHUNK if not job.limit else max(256 * 1024, min(CHUNK, int(job.limit / 4)))
        while job.copied < size and budget > 0 and not self._stop.is_set():
            buf = job._fin.read(min(chunk, size - job.copied, budget))
            if not buf:
                break
            job._fout.write(buf)
            job.copied += len(buf)
            budget -= len(buf)
            sent += len(buf)
            if job.limit:
                # pace to the limit: sleep until this many bytes "may" have been sent
                ahead = sent / job.limit - (time.monotonic() - t_start)
                if ahead > 0:
                    self._stop.wait(ahead)
                if sent >= job.limit * 2:
                    break    # give the other jobs of this channel a turn every ~2 s
        t0, c0 = job._rate_mark
        now = time.monotonic()
        if now - t0 >= 1.0:
            job.rate = (job.copied - c0) / (now - t0)
            job._rate_mark = (now, job.copied)

        if closed and job.copied >= size:
            job.state = "finalizing"
            size = os.path.getsize(job.src)
            if job.copied < size:
                return  # file still grew after close notification; copy remainder next pass
            job._fin.seek(0)
            head = job._fin.read(min(HEADER_RESYNC, size))
            job._fout.seek(0)
            job._fout.write(head)
            if job.src.lower().endswith(".mxf"):
                regions = mxf_partition_regions(job._fin, size)
                for off, length in regions:
                    job._fin.seek(off)
                    job._fout.seek(off)
                    job._fout.write(job._fin.read(length))
                if not regions:
                    self.log.warning("[%s] no MXF RIP in %s; only header resynced",
                                     self.channel_name, job.src)
            job._fout.truncate(size)
            job._fout.flush()
            os.fsync(job._fout.fileno())
            job.close_files()
            dsize = os.path.getsize(job.dst)
            if dsize != size:
                raise OSError(f"size mismatch src={size} dst={dsize}")
            job.state, job.finished, job.size = "done", time.time(), size
            self.log.info("[%s] transfer done %s (%.1f MB)", self.channel_name, job.dst, size / 1e6)
