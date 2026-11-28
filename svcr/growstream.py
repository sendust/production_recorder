"""HTTP playback of a file that is still being recorded ("open end").

A normal FileResponse announces the size the file had when the player connected, so
mpv / VLC stop there even though the recording keeps growing. For a growing file the
response instead carries no Content-Length and keeps sending new data as it is written,
until the recorder has released the file and nothing was appended for GROW_IDLE seconds.

  Range absent or "bytes=0-"  -> 200, no Content-Length, Accept-Ranges: bytes
                                 (ffmpeg/mpv: size unknown but seekable, reads until close)
  "bytes=N-" (N > 0, a seek)  -> 206, Content-Range "bytes N-(BIG-1)/BIG"
                                 ffmpeg reads "*" as size 0 and stops at once, so a large
                                 placeholder total is announced; the body still ends when
                                 the recording ends
  "bytes=N-M" (closed range)  -> handled by the caller (FileResponse on the current file)
"""
from __future__ import annotations

import asyncio
import os
import re
import time
from typing import AsyncIterator, Callable, Optional, Tuple

CHUNK = 1024 * 1024
POLL = 0.25            # seconds between size checks at the end of the file
GROW_IDLE = 10.0       # no growth for this long and released by the recorder -> end of body
BIG = 1 << 50          # placeholder total size for 206 answers (1 PiB)
_RANGE = re.compile(r"^\s*bytes\s*=\s*(\d+)\s*-\s*(\d*)\s*$")


def parse_range(header: Optional[str]) -> Tuple[Optional[int], Optional[int]]:
    """'bytes=N-M' -> (N, M | None); anything else (absent, multi-range, suffix) -> (None, None)."""
    m = _RANGE.match(header or "")
    if not m:
        return None, None
    return int(m.group(1)), (int(m.group(2)) if m.group(2) else None)


async def follow(path: str, start: int, still_writing: Callable[[], bool]) -> AsyncIterator[bytes]:
    """Yield the file from `start`, then keep yielding appended data while it grows."""
    loop = asyncio.get_running_loop()
    f = await loop.run_in_executor(None, open, path, "rb")
    try:
        await loop.run_in_executor(None, f.seek, start)
        idle_since = None
        while True:
            buf = await loop.run_in_executor(None, f.read, CHUNK)
            if buf:
                idle_since = None
                yield buf
                continue
            now = time.monotonic()
            if idle_since is None:
                idle_since = now
            elif now - idle_since >= GROW_IDLE and not await loop.run_in_executor(None, still_writing):
                return
            await asyncio.sleep(POLL)
    finally:
        await loop.run_in_executor(None, f.close)
