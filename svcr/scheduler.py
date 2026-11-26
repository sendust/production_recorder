"""Timed recordings (one-shot or weekly), checked once per second on its own thread.

Entry: {id, channel, title, start "HH:MM", end "HH:MM", date "YYYY-MM-DD" | "",
        days [0..6] (Mon=0, empty = one-shot), transfer true|false|null, enabled}
end <= start means the window runs past midnight.
A schedule only stops a recording it started itself (owner "sched:<id>"), so a
manual recording is never cut by a schedule.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple

from .config import atomic_write_json

log = logging.getLogger("svcr.scheduler")


def _hm(s: str) -> Tuple[int, int]:
    h, m = s.split(":")
    h, m = int(h), int(m)
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError
    return h, m


def window_for(entry: dict, d: date) -> Optional[Tuple[datetime, datetime]]:
    if entry.get("days"):
        if d.weekday() not in entry["days"]:
            return None
    elif entry.get("date") != d.isoformat():
        return None
    sh, sm = _hm(entry["start"])
    eh, em = _hm(entry["end"])
    start = datetime.combine(d, datetime.min.time()).replace(hour=sh, minute=sm)
    end = start.replace(hour=eh, minute=em)
    if end <= start:
        end += timedelta(days=1)
    return start, end


def active_window(entry: dict, now: datetime) -> Optional[Tuple[datetime, datetime]]:
    for d in (now.date(), now.date() - timedelta(days=1)):
        w = window_for(entry, d)
        if w and w[0] <= now < w[1]:
            return w
    return None


def validate(entry: dict) -> dict:
    e = {
        "id": entry.get("id") or uuid.uuid4().hex[:8],
        "channel": int(entry["channel"]),
        "title": str(entry.get("title", "")).strip(),
        "start": entry["start"], "end": entry["end"],
        "date": entry.get("date", "") or "",
        "days": sorted({int(x) for x in entry.get("days", []) or []}),
        "transfer": entry.get("transfer"),
        "enabled": bool(entry.get("enabled", True)),
    }
    _hm(e["start"])
    _hm(e["end"])
    if not e["days"]:
        datetime.strptime(e["date"], "%Y-%m-%d")
    if any(not 0 <= x <= 6 for x in e["days"]):
        raise ValueError("days must be 0..6")
    return e


class Scheduler(threading.Thread):
    def __init__(self, engine, path: str):
        super().__init__(name="scheduler", daemon=True)
        self.engine = engine
        self.path = path
        self._lock = threading.Lock()
        self._halt = threading.Event()
        self.entries: List[dict] = []
        self.running: Dict[str, str] = {}   # entry id -> window key it started
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    self.entries = [validate(e) for e in json.load(f)]
            except Exception:
                log.exception("schedule file unreadable: %s", path)

    def stop(self) -> None:
        self._halt.set()

    # ------------------------------------------------------------------ CRUD
    def list(self) -> List[dict]:
        now = datetime.now()
        with self._lock:
            out = []
            for e in self.entries:
                w = active_window(e, now)
                status = "disabled" if not e["enabled"] else "active" if w else (
                    "done" if not e["days"] and self._past(e, now) else "waiting")
                out.append({**e, "status": status})
            return out

    @staticmethod
    def _past(e: dict, now: datetime) -> bool:
        w = window_for(e, datetime.strptime(e["date"], "%Y-%m-%d").date())
        return bool(w and now >= w[1])

    def _overlaps(self, new: dict) -> Optional[dict]:
        today = date.today()
        for e in self.entries:
            if e["id"] == new["id"] or e["channel"] != new["channel"] or not e["enabled"]:
                continue
            for k in range(0, 8):
                d = today + timedelta(days=k)
                for dd in (d, d - timedelta(days=1)):
                    a, b = window_for(e, dd), window_for(new, d)
                    if a and b and a[0] < b[1] and b[0] < a[1]:
                        return e
        return None

    def upsert(self, raw: dict) -> dict:
        e = validate(raw)
        with self._lock:
            clash = self._overlaps(e) if e["enabled"] else None
            if clash:
                raise ValueError(f"overlaps schedule '{clash['title'] or clash['id']}' "
                                 f"({clash['start']}-{clash['end']})")
            self.entries = [x for x in self.entries if x["id"] != e["id"]] + [e]
            atomic_write_json(self.path, self.entries)
        log.info("schedule saved: ch%s %s-%s %s", e["channel"], e["start"], e["end"], e["title"])
        self.engine.hub.publish("schedules", self.list())
        return e

    def delete(self, sid: str) -> bool:
        with self._lock:
            n = len(self.entries)
            self.entries = [x for x in self.entries if x["id"] != sid]
            atomic_write_json(self.path, self.entries)
            found = len(self.entries) != n
        if found:
            self.engine.hub.publish("schedules", self.list())
        return found

    # ------------------------------------------------------------------ tick
    def run(self) -> None:
        n = 0
        while not self._halt.wait(1.0):
            try:
                self._tick(datetime.now())
                n += 1
                if n % 5 == 0:   # status (waiting/active/done) changes with time
                    self.engine.hub.publish("schedules", self.list())
            except Exception:
                log.exception("scheduler tick failed")

    def _tick(self, now: datetime) -> None:
        with self._lock:
            entries = list(self.entries)
        for e in entries:
            w = active_window(e, now) if e["enabled"] else None
            key = w[0].isoformat() if w else None
            owner = f"sched:{e['id']}"
            ch = self.engine.channel(e["channel"])
            if ch is None:
                continue
            if key and self.running.get(e["id"]) != key:
                self.running[e["id"]] = key
                if ch.want["record"] and ch.owner != owner:
                    log.warning("schedule %s: ch%s already recording (%s), not taking over",
                                e["title"], e["channel"], ch.owner)
                    continue
                log.info("schedule start: ch%s '%s' until %s", e["channel"], e["title"], w[1].strftime("%H:%M"))
                if e["transfer"] is not None:
                    self.engine.command(e["channel"], "transfer_on" if e["transfer"] else "transfer_off",
                                        source=owner)
                self.engine.command(e["channel"], "rec_start", e["title"] or None, source=owner)
            elif not key and e["id"] in self.running:
                self.running.pop(e["id"])
                if ch.want["record"] and ch.owner == owner:
                    log.info("schedule stop: ch%s '%s'", e["channel"], e["title"])
                    self.engine.command(e["channel"], "rec_stop", source=owner)
