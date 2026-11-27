"""ffmpeg subprocess wrapper. Each process gets two dedicated reader threads
(stdout = -progress key/value blocks, stderr = log lines), so pipe buffers are
always drained and a stalled channel never blocks anything else."""
from __future__ import annotations

import collections
import logging
import os
import re
import signal
import subprocess
import threading
import time
from typing import Callable, Deque, List, Optional

_OPENING = re.compile(r"Opening '(.+?)' for writing")
# Messages ffmpeg prints at [error] level although encoding continues normally: VBV /
# rate-control notices of mpeg2video on hard-to-encode pictures (they come in bursts of
# dozens per second on busy scenes). Logged, but never counted toward the watchdog's
# "error burst" restart - restarting for them only cut the recording into short files.
_BENIGN_ERRORS = (
    "rc buffer underflow",
    "max bitrate possibly too small",
)


class FFmpegProcess:
    def __init__(self, cmd: List[str], name: str, logger: logging.Logger,
                 on_progress: Optional[Callable[[dict], None]] = None,
                 on_open_file: Optional[Callable[[str], None]] = None,
                 tail_lines: int = 300):
        self.cmd = cmd
        self.name = name
        self.log = logger
        self.on_progress = on_progress
        self.on_open_file = on_open_file
        self.tail: Deque[str] = collections.deque(maxlen=tail_lines)
        self.proc: Optional[subprocess.Popen] = None
        self.started_at = 0.0
        self.last_progress_at = 0.0
        self.got_progress = False
        self.error_lines: Deque[float] = collections.deque(maxlen=50)
        self._threads: List[threading.Thread] = []

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self.log.info("[%s] exec: %s", self.name, self.command_line())
        self.proc = subprocess.Popen(
            self.cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True,  # Ctrl+C on the server must not hit ffmpeg directly
            bufsize=0)
        self.started_at = self.last_progress_at = time.monotonic()
        for target, label in ((self._read_stdout, "out"), (self._read_stderr, "err")):
            t = threading.Thread(target=target, name=f"{self.name}-{label}", daemon=True)
            t.start()
            self._threads.append(t)

    def command_line(self) -> str:
        return " ".join(_q(c) for c in self.cmd)

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    @property
    def returncode(self) -> Optional[int]:
        return None if self.proc is None else self.proc.poll()

    @property
    def pid(self) -> Optional[int]:
        return self.proc.pid if self.proc else None

    def stop(self, graceful_timeout: float = 10.0) -> Optional[int]:
        """'q' on stdin lets muxers write their trailer (MXF footer, MOV moov).
        Escalates to SIGTERM / SIGKILL if ffmpeg does not exit in time."""
        p = self.proc
        if p is None or p.poll() is not None:
            return self.returncode
        try:
            p.stdin.write(b"q")
            p.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass
        for sig, wait in ((None, graceful_timeout), (signal.SIGTERM, 5.0), (signal.SIGKILL, 5.0)):
            if sig is not None:
                self.log.warning("[%s] ffmpeg did not exit, sending %s", self.name, sig.name)
                try:
                    os.killpg(p.pid, sig)
                except (ProcessLookupError, PermissionError):
                    pass
            try:
                p.wait(timeout=wait)
                break
            except subprocess.TimeoutExpired:
                continue
        for t in self._threads:
            t.join(timeout=2)
        return p.poll()

    # ------------------------------------------------------------------ readers
    def _read_stdout(self) -> None:
        block: dict = {}
        try:
            for raw in iter(self.proc.stdout.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if "=" not in line:
                    continue
                k, v = line.split("=", 1)
                block[k] = v
                if k == "progress":
                    self.last_progress_at = time.monotonic()
                    self.got_progress = True
                    if self.on_progress:
                        try:
                            self.on_progress(block)
                        except Exception:
                            self.log.exception("[%s] progress callback failed", self.name)
                    block = {}
        except Exception:
            self.log.exception("[%s] stdout reader crashed", self.name)

    def _read_stderr(self) -> None:
        try:
            for raw in iter(self.proc.stderr.readline, b""):
                line = raw.decode("utf-8", "replace").rstrip()
                if not line:
                    continue
                self.tail.append(line)
                if "[error]" in line or "[fatal]" in line:
                    if not any(b in line for b in _BENIGN_ERRORS):
                        self.error_lines.append(time.monotonic())
                    self.log.warning("[%s] %s", self.name, line)
                else:
                    self.log.debug("[%s] %s", self.name, line)
                m = _OPENING.search(line)
                if m and self.on_open_file:
                    try:
                        self.on_open_file(m.group(1))
                    except Exception:
                        self.log.exception("[%s] open-file callback failed", self.name)
        except Exception:
            self.log.exception("[%s] stderr reader crashed", self.name)

    def recent_errors(self, window: float = 1.0) -> int:
        now = time.monotonic()
        return sum(1 for t in self.error_lines if now - t <= window)


def _q(s: str) -> str:
    return s if s and all(c.isalnum() or c in "-_./:=+,[];|@%" for c in s) else repr(s)
