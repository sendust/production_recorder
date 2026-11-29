"""NTP-synchronised record start (patched ffmpeg DeckLink option `-wait_for_ntp`).

At REC the server picks a start time a little in the future and ffmpeg drops everything
until the system clock reaches it, then starts on the frame nearest to it (the frame time
comes from the card's hardware clock). With NTP/PTP-synchronised clocks and genlocked
inputs, all channels started by one command - on one host or, through gang, on several -
begin on the same input frame.

    target = ceil((now + lead [+ batch stagger]) / align) * align

lead covers the ffmpeg start (DeckLink open, wait_for_signal lock). Rounding up to a whole
`align` lets independent commands that arrive a few ms apart pick the same target.
"""
from __future__ import annotations

import math
import subprocess
import time
from datetime import datetime
from typing import Optional

_clock = {"t": 0.0, "v": None}


def target(now: float, lead: float, align: float) -> float:
    t = now + max(0.0, lead)
    if align and align > 0:
        t = math.ceil(t / align - 1e-9) * align
    return t


def fmt(t: float) -> str:
    """Local time of day for -wait_for_ntp: HH:MM:SS.fff (ffmpeg maps it to today, or to
    tomorrow when it lies more than 12 h in the past = across midnight)."""
    d = datetime.fromtimestamp(t)
    return d.strftime("%H:%M:%S.") + f"{d.microsecond // 1000:03d}"


def clock_synced() -> Optional[bool]:
    """systemd's view of the system clock: NTP synchronised? None when unknown. Cached 30 s."""
    now = time.monotonic()
    if _clock["t"] and now - _clock["t"] < 30:
        return _clock["v"]
    v = None
    try:
        r = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                           capture_output=True, text=True, timeout=3)
        if r.returncode == 0 and r.stdout.strip() in ("yes", "no"):
            v = r.stdout.strip() == "yes"
    except Exception:
        pass
    _clock.update(t=now, v=v)
    return v
