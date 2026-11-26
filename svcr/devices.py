"""DeckLink input discovery (`ffmpeg -sources decklink`), cached for 30 s."""
from __future__ import annotations

import re
import subprocess
import threading
import time

_cache = {"ts": 0.0, "data": []}
_lock = threading.Lock()
_LINE = re.compile(r"^\s*(\S+)\s+\[(.+?)\]")


def list_decklink(ffmpeg: str = "ffmpeg", refresh: bool = False) -> list:
    with _lock:
        if not refresh and time.time() - _cache["ts"] < 30:
            return _cache["data"]
        try:
            r = subprocess.run([ffmpeg, "-hide_banner", "-sources", "decklink"],
                               capture_output=True, text=True, timeout=15)
            text = r.stdout + r.stderr
        except Exception as e:
            return [{"name": "", "error": str(e)}]
        devs = []
        for line in text.splitlines():
            m = _LINE.match(line)
            if m and "Auto-detected" not in line:
                devs.append({"name": m.group(2), "id": m.group(1)})
        _cache.update(ts=time.time(), data=devs)
        return devs
