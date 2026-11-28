"""File explorer copy jobs (upper pane -> lower pane, or any root -> any root).

One worker thread copies the queued jobs one after another, so several requests never
compete for the disks. Every path goes through FileManager._resolve (inside the
recording folders / favourites only). Rules:
- files being recorded or transferred cannot be copied (the copy would be truncated)
- nothing is overwritten: a request whose target name already exists is refused
- each file is written to a hidden ".<name>.svcr-part" next to the target and renamed
  when complete (mtime preserved), so a half-copied file never shows up under its name
- cancel / error removes only the incomplete part file; files already completed stay
- optional rate limit (config files.copy_limit_mbps, 0 = unlimited) to protect a
  recording disk that is read by the copy
Progress is published on the event hub topic "filecopy".

Job kind "rdd9" (button "RDD9 변환" in the explorer) uses the same queue: each selected MXF
(MPEG-2 422P@HL Long GOP, see FileManager.rdd9_ok) is rewrapped with
`bmxtranswrap -t rdd9` into the destination folder instead of being copied byte for byte.
The output goes to the same hidden part file and is renamed when bmxtranswrap succeeds;
progress is the part file size against the source size (the rewrap is about the same size).
"""
from __future__ import annotations

import itertools
import logging
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections import deque
from typing import Deque, Dict, List, Optional

from .files import FileError, who

log = logging.getLogger("svcr.filecopy")
CHUNK = 8 * 1024 * 1024
FREE_MARGIN = 1 * 1024 ** 3
KEEP_FINISHED = 30


class CopyJob:
    _ids = itertools.count(1)

    def __init__(self, sources: List[str], dest: str, dirs: List[str], files: List[tuple],
                 kind: str = "copy"):
        self.id = next(self._ids)
        self.kind = kind                    # "copy" | "rdd9" (bmxtranswrap rewrap)
        self.sources, self.dest = sources, dest
        self.dirs = dirs                    # target directories to create (in order)
        self.files = files                  # [(src, dst, size)]
        self.total = sum(f[2] for f in files)
        self.copied = 0
        self.files_done = 0
        self.current: Optional[str] = None
        self.state = "queued"               # queued | copying | done | error | cancelled
        self.error = ""
        self.created, self.started, self.finished = time.time(), None, None
        self.rate = 0.0
        self.cancel = threading.Event()
        self.client = ""                    # who queued it (audit log)

    def as_dict(self) -> dict:
        el = (self.finished or time.time()) - self.started if self.started else 0
        left = self.total - self.copied
        return {"id": self.id, "kind": self.kind, "state": self.state, "error": self.error,
                "sources": self.sources, "names": [os.path.basename(s) for s in self.sources],
                "dest": self.dest, "total": self.total, "copied": self.copied,
                "pct": round(100.0 * self.copied / self.total, 1) if self.total else (100.0 if self.state == "done" else 0.0),
                "files_total": len(self.files), "files_done": self.files_done,
                "current": os.path.basename(self.current) if self.current else None,
                "rate_mbps": round(self.rate * 8 / 1e6, 1), "elapsed": round(el, 1),
                "eta": round(left / self.rate) if self.rate > 0 and self.state == "copying" else None,
                "created": self.created, "finished": self.finished}


class FileCopier:
    def __init__(self, engine):
        self.engine = engine
        self.jobs: Deque[CopyJob] = deque()
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_pub = 0.0

    # ------------------------------------------------------------------ public
    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        with self._lock:
            for j in self.jobs:
                j.cancel.set()

    def list(self) -> List[dict]:
        with self._lock:
            return [j.as_dict() for j in self.jobs]

    def active_paths(self) -> set:
        """Sources being read and final targets being written (busy for the file manager)."""
        out = set()
        with self._lock:
            for j in self.jobs:
                if j.state in ("queued", "copying"):
                    for src, dst, _ in j.files:
                        out.add(src)
                        out.add(dst)
        return out

    def submit(self, paths: List[str], dest: str, client: str = "") -> dict:
        try:
            return self._submit(paths, dest, client)
        except (FileError, OSError) as e:
            log.warning("copy of %d item(s) -> %s refused %s: %s", len(paths or []), dest, who(client), e)
            raise

    def _submit(self, paths: List[str], dest: str, client: str) -> dict:
        fm = self.engine.files
        if not paths:
            raise FileError("복사할 항목을 선택하세요")
        dest_real, _ = fm._resolve(dest)
        if not os.path.isdir(dest_real):
            raise FileError("복사할 위치가 폴더가 아닙니다")
        busy = fm._busy_paths()
        pending = self.active_paths()
        sources, dirs, files, clash = [], [], [], []
        for p in paths:
            real, _ = fm._resolve(p)
            if os.path.islink(real):
                raise FileError(f"링크는 복사할 수 없습니다: {os.path.basename(real)}")
            if os.path.isdir(real) and (dest_real == real or dest_real.startswith(real.rstrip("/") + "/")):
                raise FileError(f"폴더를 자기 안으로 복사할 수 없습니다: {os.path.basename(real)}")
            fm._check_not_busy(real, busy)
            target = os.path.join(dest_real, os.path.basename(real))
            if os.path.lexists(target) or target in pending:
                clash.append(os.path.basename(real))
                continue
            sources.append(real)
            if os.path.isdir(real):
                for d, subdirs, names in os.walk(real):
                    subdirs[:] = sorted(s for s in subdirs if not os.path.islink(os.path.join(d, s)))
                    tdir = os.path.join(target, os.path.relpath(d, real)) if d != real else target
                    dirs.append(os.path.normpath(tdir))
                    for n in sorted(names):
                        src = os.path.join(d, n)
                        if os.path.islink(src) or not os.path.isfile(src) or n.startswith("."):
                            continue
                        fm._check_not_busy(src, busy)
                        files.append((src, os.path.join(dirs[-1], n), os.path.getsize(src)))
            else:
                files.append((real, target, os.path.getsize(real)))
        if clash:
            raise FileError("복사할 위치에 같은 이름이 이미 있습니다: " + ", ".join(clash[:5])
                            + (" …" if len(clash) > 5 else ""), 409)
        total = sum(f[2] for f in files)
        free = shutil.disk_usage(dest_real).free
        if total + FREE_MARGIN > free:
            raise FileError(f"여유 공간 부족: 필요 {total / 1e9:.1f} GB, 남은 공간 {free / 1e9:.1f} GB", 507)
        job = CopyJob(sources, dest_real, dirs, files)
        job.client = client
        with self._lock:
            self.jobs.append(job)
            self._trim()
        log.info("copy #%d queued %s: %s (%d file(s), %.1f MB) -> %s", job.id, who(client),
                 ", ".join(sources[:5]) + (" …" if len(sources) > 5 else ""), len(files),
                 total / 1e6, dest_real)
        self._ensure_thread()
        self._wake.set()
        self._publish(force=True)
        return job.as_dict()

    def submit_rdd9(self, paths: List[str], dest: str, client: str = "") -> dict:
        try:
            return self._submit_rdd9(paths, dest, client)
        except (FileError, OSError) as e:
            log.warning("rdd9 rewrap of %d file(s) -> %s refused %s: %s", len(paths or []), dest, who(client), e)
            raise

    def _submit_rdd9(self, paths: List[str], dest: str, client: str) -> dict:
        from .transfer.bmx import BmxTranswrapTransfer as Bmx
        fm = self.engine.files
        if not Bmx.available:
            raise FileError(f"bmxtranswrap 을 쓸 수 없습니다: {Bmx.detail or 'not found'}", 503)
        if not paths:
            raise FileError("변환할 MXF 파일을 선택하세요")
        dest_real, _ = fm._resolve(dest)
        if not os.path.isdir(dest_real):
            raise FileError("변환 파일을 저장할 위치가 폴더가 아닙니다")
        busy, pending = fm._busy_paths(), self.active_paths()
        files, clash = [], []
        for p in paths:
            real, _ = fm._resolve(p)
            if not os.path.isfile(real) or os.path.islink(real):
                raise FileError(f"파일이 아닙니다: {os.path.basename(real)}")
            fm._check_not_busy(real, busy)
            if not fm.rdd9_ok(real):
                raise FileError(f"RDD9 로 변환할 수 없는 파일입니다 (MPEG-2 422P@HL Long GOP MXF 만 가능): "
                                f"{os.path.basename(real)}")
            target = os.path.join(dest_real, os.path.basename(real))
            if target == real:
                raise FileError(f"원본과 같은 폴더에는 변환할 수 없습니다: {os.path.basename(real)}")
            if os.path.lexists(target) or target in pending:
                clash.append(os.path.basename(real))
                continue
            files.append((real, target, os.path.getsize(real)))
        if clash:
            raise FileError("저장할 위치에 같은 이름이 이미 있습니다: " + ", ".join(clash[:5])
                            + (" …" if len(clash) > 5 else ""), 409)
        total = sum(f[2] for f in files)
        free = shutil.disk_usage(dest_real).free
        if total + FREE_MARGIN > free:
            raise FileError(f"여유 공간 부족: 필요 {total / 1e9:.1f} GB, 남은 공간 {free / 1e9:.1f} GB", 507)
        job = CopyJob([f[0] for f in files], dest_real, [], files, kind="rdd9")
        job.client = client
        with self._lock:
            self.jobs.append(job)
            self._trim()
        log.info("rdd9 #%d queued %s: %s (%d file(s), %.1f MB) -> %s", job.id, who(client),
                 ", ".join(job.sources[:5]) + (" …" if len(job.sources) > 5 else ""), len(files),
                 total / 1e6, dest_real)
        self._ensure_thread()
        self._wake.set()
        self._publish(force=True)
        return job.as_dict()

    def cancel(self, job_id: int, client: str = "") -> dict:
        with self._lock:
            job = next((j for j in self.jobs if j.id == job_id), None)
        if job is None:
            raise FileError("없는 복사 작업입니다", 404)
        if job.state in ("queued", "copying"):
            log.info("copy #%d cancel requested %s (%s)", job.id, who(client), job.state)
            job.cancel.set()
            if job.state == "queued":
                job.state, job.finished = "cancelled", time.time()
        self._publish(force=True)
        return job.as_dict()

    def clear_finished(self, client: str = "") -> int:
        with self._lock:
            keep = deque(j for j in self.jobs if j.state in ("queued", "copying"))
            n = len(self.jobs) - len(keep)
            self.jobs = keep
        if n:
            log.info("copy list: %d finished job(s) cleared %s", n, who(client))
        self._publish(force=True)
        return n

    # ------------------------------------------------------------------ worker
    def _trim(self) -> None:
        done = [j for j in self.jobs if j.state not in ("queued", "copying")]
        for j in done[:max(0, len(done) - KEEP_FINISHED)]:
            self.jobs.remove(j)

    def _ensure_thread(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, name="filecopy", daemon=True)
            self._thread.start()

    def _publish(self, force: bool = False) -> None:
        now = time.monotonic()
        if force or now - self._last_pub >= 0.5:
            self._last_pub = now
            self.engine.hub.publish("filecopy", self.list())

    def _next(self) -> Optional[CopyJob]:
        with self._lock:
            return next((j for j in self.jobs if j.state == "queued"), None)

    def _run(self) -> None:
        while not self._stop.is_set():
            job = self._next()
            if job is None:
                self._wake.wait(5)
                self._wake.clear()
                continue
            job.state, job.started = "copying", time.time()
            self._publish(force=True)
            try:
                (self._rdd9 if job.kind == "rdd9" else self._copy)(job)
                job.state = "cancelled" if job.cancel.is_set() else "done"
            except Exception as e:     # one failing job must not kill the worker
                job.state, job.error = "error", str(e)
                log.warning("%s #%d failed %s: %s", job.kind, job.id, who(job.client), e)
            job.finished, job.current = time.time(), None
            if job.state == "done":
                log.info("%s #%d done: %d file(s), %.1f MB in %.1fs -> %s %s", job.kind, job.id,
                         len(job.files), job.total / 1e6, job.finished - job.started, job.dest,
                         who(job.client))
            elif job.state == "cancelled":
                log.info("%s #%d cancelled after %d/%d file(s)", job.kind, job.id, job.files_done, len(job.files))
            self._publish(force=True)

    def _limit(self) -> float:
        try:
            mbps = float(self.engine.config.section("files").get("copy_limit_mbps", 0) or 0)
        except (TypeError, ValueError):
            mbps = 0
        return mbps * 1e6 / 8 if mbps > 0 else 0.0

    def _copy(self, job: CopyJob) -> None:
        for d in job.dirs:
            if job.cancel.is_set():
                return
            os.makedirs(d, exist_ok=True)
        mark_t, mark_b = time.monotonic(), 0
        for src, dst, size in job.files:
            if job.cancel.is_set():
                return
            job.current = src
            if os.path.lexists(dst):
                raise OSError(f"복사할 위치에 같은 이름이 생겼습니다: {os.path.basename(dst)}")
            part = os.path.join(os.path.dirname(dst), f".{os.path.basename(dst)}.svcr-part")
            try:
                with open(src, "rb") as fin, open(part, "wb") as fout:
                    done = 0
                    t0 = time.monotonic()
                    while True:
                        if job.cancel.is_set() or self._stop.is_set():
                            job.cancel.set()
                            raise _Cancelled()
                        limit = self._limit()
                        buf = fin.read(min(CHUNK, int(limit / 4)) if limit else CHUNK)
                        if not buf:
                            break
                        fout.write(buf)
                        done += len(buf)
                        job.copied += len(buf)
                        if limit:
                            ahead = t0 + done / limit - time.monotonic()
                            if ahead > 0:
                                job.cancel.wait(ahead)
                        now = time.monotonic()
                        if now - mark_t >= 1.0:
                            job.rate = (job.copied - mark_b) / (now - mark_t)
                            mark_t, mark_b = now, job.copied
                        self._publish()
                    fout.flush()
                    os.fsync(fout.fileno())
                if done != os.path.getsize(src):
                    raise OSError(f"복사 중 원본 크기가 바뀌었습니다 (기록 중?): {os.path.basename(src)}")
                shutil.copystat(src, part)
                if os.path.lexists(dst):
                    raise OSError(f"복사할 위치에 같은 이름이 생겼습니다: {os.path.basename(dst)}")
                os.rename(part, dst)
            except _Cancelled:
                _unlink(part)
                return
            except BaseException:
                _unlink(part)
                raise
            job.files_done += 1
        for src in job.sources:   # folder mtimes after their content was written
            if os.path.isdir(src):
                try:
                    shutil.copystat(src, os.path.join(job.dest, os.path.basename(src)))
                except OSError:
                    pass


    def _rdd9(self, job: CopyJob) -> None:
        from .transfer.bmx import BmxTranswrapTransfer as Bmx
        mark_t, mark_b = time.monotonic(), 0
        for src, dst, size in job.files:
            if job.cancel.is_set():
                return
            job.current = src
            if os.path.lexists(dst):
                raise OSError(f"저장할 위치에 같은 이름이 생겼습니다: {os.path.basename(dst)}")
            part = os.path.join(os.path.dirname(dst), f".{os.path.basename(dst)}.svcr-part")
            base = job.copied
            cmd = [Bmx.binary or "bmxtranswrap", "-t", "rdd9", "-o", part, src]
            log.info("rdd9 #%d: %s", job.id, " ".join(cmd))
            with tempfile.TemporaryFile() as err:
                proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=err, start_new_session=True)
                try:
                    while proc.poll() is None:
                        if job.cancel.is_set() or self._stop.is_set():
                            job.cancel.set()
                            _terminate(proc)
                            _unlink(part)
                            return
                        try:
                            job.copied = base + min(size, os.path.getsize(part))
                        except OSError:
                            pass
                        now = time.monotonic()
                        if now - mark_t >= 1.0:
                            job.rate = (job.copied - mark_b) / (now - mark_t)
                            mark_t, mark_b = now, job.copied
                        self._publish()
                        job.cancel.wait(0.5)
                except BaseException:
                    _terminate(proc)
                    _unlink(part)
                    raise
                if proc.returncode != 0 or not os.path.isfile(part) or os.path.getsize(part) == 0:
                    err.seek(0)
                    tail = [ln for ln in err.read().decode(errors="replace").splitlines() if ln.strip()][-3:]
                    _unlink(part)
                    raise OSError(f"bmxtranswrap 실패 (rc={proc.returncode}): {' / '.join(tail) or '-'}")
            if os.path.lexists(dst):
                _unlink(part)
                raise OSError(f"저장할 위치에 같은 이름이 생겼습니다: {os.path.basename(dst)}")
            os.rename(part, dst)
            job.copied = base + size
            job.files_done += 1


def _terminate(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(5)
    except (OSError, subprocess.TimeoutExpired):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.wait()


class _Cancelled(Exception):
    pass


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass
