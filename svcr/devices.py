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


_fmt_cache: dict = {}
_FMT_LINE = re.compile(r"^\t(\S+)\s+(\d+x\d+ at .+)$")


def list_formats(ffmpeg: str, device: str) -> list:
    """Input formats a DeckLink model supports (`-list_formats 1`). Only enumerates display
    modes and exits, it does not start capture. Cached per device (the list is fixed)."""
    if not device:
        return []
    with _lock:
        if device in _fmt_cache:
            return _fmt_cache[device]
    try:
        r = subprocess.run([ffmpeg, "-hide_banner", "-f", "decklink", "-list_formats", "1", "-i", device],
                           capture_output=True, text=True, timeout=15)
        text = r.stdout + r.stderr
    except Exception as e:
        raise RuntimeError(str(e))
    out = []
    for line in text.splitlines():
        m = _FMT_LINE.match(line)
        if m and m.group(1) != "format_code":
            out.append({"code": m.group(1), "description": m.group(2)})
    if not out:
        raise RuntimeError(text.strip().splitlines()[-1] if text.strip() else "no output")
    with _lock:
        _fmt_cache[device] = out
    return out
