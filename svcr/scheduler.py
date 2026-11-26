"""Timed recordings (one-shot or weekly), checked once per second on its own thread.

Entry: {id, channel, title, start "HH:MM", end "HH:MM", date "YYYY-MM-DD" | "",
        days [0..6] (Mon=0, empty = one-shot), transfer true|false|null, enabled, stop_only}
- end <= start means the window runs past midnight.
- A normal schedule only stops a recording it started itself (owner "sched:<id>"),
  so a manual recording is never cut by it.
- stop_only: no start; at `end` the channel's recording is stopped whoever started it.
Status: active | upcoming | completed | disabled
"""
from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Set, Tuple

from .config import atomic_write_json

log = logging.getLogger("svcr.scheduler")
STOP_GRACE = timedelta(seconds=90)   # a stop-only entry still fires if the server was busy/restarting


def _hm(s: str) -> Tuple[int, int]:
    h, m = str(s).split(":")[:2]
    h, m = int(h), int(m)
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError(f"invalid time {s}")
    return h, m


def _occurs(entry: dict, d: date) -> bool:
    if entry.get("days"):
        return d.weekday() in entry["days"]
    return entry.get("date") == d.isoformat()


def window_for(entry: dict, d: date) -> Optional[Tuple[datetime, datetime]]:
    """Recording window of a normal entry for the occurrence starting on day d."""
    if entry.get("stop_only") or not _occurs(entry, d):
        return None
    sh, sm = _hm(entry["start"])
    eh, em = _hm(entry["end"])
    start = datetime.combine(d, datetime.min.time()).replace(hour=sh, minute=sm)
    end = start.replace(hour=eh, minute=em)
    if end <= start:
        end += timedelta(days=1)
    return start, end


def stop_time_for(entry: dict, d: date) -> Optional[datetime]:
    if not entry.get("stop_only") or not _occurs(entry, d):
        return None
    eh, em = _hm(entry["end"])
    return datetime.combine(d, datetime.min.time()).replace(hour=eh, minute=em)


def active_window(entry: dict, now: datetime) -> Optional[Tuple[datetime, datetime]]:
    for d in (now.date(), now.date() - timedelta(days=1)):
        w = window_for(entry, d)
        if w and w[0] <= now < w[1]:
            return w
    return None


def validate(entry: dict) -> dict:
    stop_only = bool(entry.get("stop_only", False))
    e = {
        "id": entry.get("id") or uuid.uuid4().hex[:8],
        "channel": int(entry["channel"]),
        "title": "" if stop_only else str(entry.get("title", "")).strip(),
        "start": entry["end"] if stop_only else entry["start"],
        "end": entry["end"],
        "date": entry.get("date", "") or "",
        "days": sorted({int(x) for x in entry.get("days", []) or []}),
        "transfer": None if stop_only else entry.get("transfer"),
        "enabled": bool(entry.get("enabled", True)),
        "stop_only": stop_only,
    }
    _hm(e["start"])
    _hm(e["end"])
    if any(not 0 <= x <= 6 for x in e["days"]):
        raise ValueError("days must be 0..6")
    if not e["days"]:
        if not e["date"]:
            raise ValueError("반복 요일을 선택하거나 1회성 날짜를 지정하세요")
        datetime.strptime(e["date"], "%Y-%m-%d")
    if not stop_only and e["start"] == e["end"]:
        raise ValueError("시작과 종료 시각이 같습니다")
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
        self.fired: Set[str] = set()        # stop-only occurrences already executed
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    self.entries = [validate(e) for e in json.load(f)]
            except Exception:
                log.exception("schedule file unreadable: %s", path)

    def stop(self) -> None:
        self._halt.set()

    # ------------------------------------------------------------------ queries
    def _status(self, e: dict, now: datetime) -> str:
        if not e["enabled"]:
            return "disabled"
        if e["stop_only"]:
            if not e["days"]:
                t = stop_time_for(e, datetime.strptime(e["date"], "%Y-%m-%d").date())
                return "completed" if t and now >= t else "upcoming"
            return "upcoming"
        if active_window(e, now):
            return "active"
        if not e["days"]:
            w = window_for(e, datetime.strptime(e["date"], "%Y-%m-%d").date())
            if w and now >= w[1]:
                return "completed"
        return "upcoming"

    def list(self) -> List[dict]:
        now = datetime.now()
        with self._lock:
            return [{**e, "status": self._status(e, now)} for e in self.entries]

    def _overlaps(self, new: dict) -> Optional[dict]:
        if new["stop_only"] or not new["enabled"]:
            return None
        today = date.today()
        for e in self.entries:
            if e["id"] == new["id"] or e["channel"] != new["channel"] or not e["enabled"] or e["stop_only"]:
                continue
            for k in range(-1, 8):
                d = today + timedelta(days=k)
                for dd in (d - timedelta(days=1), d, d + timedelta(days=1)):
                    a, b = window_for(e, dd), window_for(new, d)
                    if a and b and a[0] < b[1] and b[0] < a[1]:
                        return e
        return None

    # ------------------------------------------------------------------ mutations
    def _save_locked(self, e: dict) -> None:
        clash = self._overlaps(e)
        if clash:
            raise ValueError(f"같은 채널의 예약 '{clash['title'] or clash['id']}' "
                             f"({clash['start']}-{clash['end']}) 와 시간이 겹칩니다")
        self.entries = [x for x in self.entries if x["id"] != e["id"]] + [e]
        atomic_write_json(self.path, self.entries)

    def _publish(self) -> None:
        self.engine.hub.publish("schedules", self.list())

    def upsert(self, raw: dict) -> dict:
        e = validate(raw)
        with self._lock:
            self._save_locked(e)
        log.info("schedule saved: ch%s %s%s-%s %s", e["channel"], "[STOP ONLY] " if e["stop_only"] else "",
                 e["start"], e["end"], e["title"])
        self._publish()
        return e

    def patch(self, sid: str, fields: dict) -> dict:
        with self._lock:
            cur = next((x for x in self.entries if x["id"] == sid), None)
            if cur is None:
                raise KeyError(sid)
            e = validate({**cur, **fields, "id": sid})
            self._save_locked(e)
        log.info("schedule %s updated: %s", sid, fields)
        self._publish()
        return e

    def extend(self, sid: str, minutes: int = 10) -> dict:
        with self._lock:
            cur = next((x for x in self.entries if x["id"] == sid), None)
            if cur is None:
                raise KeyError(sid)
            h, m = _hm(cur["end"])
            t = (datetime(2000, 1, 1, h, m) + timedelta(minutes=minutes)).strftime("%H:%M")
            fields = {"end": t}
            if cur["stop_only"]:
                fields["start"] = t
            e = validate({**cur, **fields})
            if not e["stop_only"] and e["end"] == e["start"]:
                raise ValueError("더 이상 연장할 수 없습니다 (24시간)")
            self._save_locked(e)
        log.info("schedule %s extended to %s", sid, e["end"])
        self._publish()
        return e

    def delete(self, sid: str) -> bool:
        with self._lock:
            n = len(self.entries)
            self.entries = [x for x in self.entries if x["id"] != sid]
            atomic_write_json(self.path, self.entries)
            found = len(self.entries) != n
        if found:
            self._publish()
        return found

    def delete_completed(self) -> int:
        now = datetime.now()
        with self._lock:
            keep = [e for e in self.entries if self._status(e, now) != "completed"]
            n = len(self.entries) - len(keep)
            self.entries = keep
            atomic_write_json(self.path, self.entries)
        if n:
            log.info("deleted %d completed schedule(s)", n)
            self._publish()
        return n

    # ------------------------------------------------------------------ tick
    def run(self) -> None:
        n = 0
        while not self._halt.wait(1.0):
            try:
                self._tick(datetime.now())
                n += 1
                if n % 5 == 0:   # status (upcoming/active/completed) changes with time
                    self._publish()
            except Exception:
                log.exception("scheduler tick failed")

    def _tick(self, now: datetime) -> None:
        with self._lock:
            entries = [e for e in self.entries if e["enabled"]]
        stopped: Set[int] = set()

        # 0) a schedule that was paused or deleted while active ends the recording it started
        live_ids = {e["id"] for e in entries}
        for sid in [k for k in self.running if k not in live_ids]:
            self.running.pop(sid)
            owner = f"sched:{sid}"
            for ch_id in self.engine.resolve_ids("all"):
                ch = self.engine.channel(ch_id)
                if ch and ch.want["record"] and ch.owner == owner:
                    log.info("schedule %s paused/deleted while active: ch%s recording stopped", sid, ch_id)
                    self.engine.command(ch_id, "rec_stop", source=owner)
                    stopped.add(ch_id)

        # 1) stops first, so back-to-back schedules on one channel hand over cleanly
        for e in entries:
            ch = self.engine.channel(e["channel"])
            if ch is None:
                continue
            owner = f"sched:{e['id']}"
            if e["stop_only"]:
                for d in (now.date(), now.date() - timedelta(days=1)):
                    t = stop_time_for(e, d)
                    key = f"{e['id']}@{t.isoformat()}" if t else None
                    if t and t <= now < t + STOP_GRACE and key not in self.fired:
                        self.fired.add(key)
                        if ch.want["record"]:
                            log.info("schedule STOP-ONLY: ch%s stopped (was %s)", e["channel"], ch.owner or "manual")
                            self.engine.command(e["channel"], "rec_stop", source=owner)
                            stopped.add(e["channel"])
                continue
            if not active_window(e, now) and e["id"] in self.running:
                self.running.pop(e["id"])
                if ch.want["record"] and ch.owner == owner:
                    log.info("schedule stop: ch%s '%s'", e["channel"], e["title"])
                    self.engine.command(e["channel"], "rec_stop", source=owner)
                    stopped.add(e["channel"])

        # 2) starts
        for e in entries:
            if e["stop_only"]:
                continue
            ch = self.engine.channel(e["channel"])
            w = active_window(e, now)
            if ch is None or not w:
                continue
            key = w[0].isoformat()
            owner = f"sched:{e['id']}"
            if self.running.get(e["id"]) == key:
                continue
            self.running[e["id"]] = key
            if ch.want["record"] and ch.owner != owner and e["channel"] not in stopped:
                log.warning("schedule '%s': ch%s already recording (%s), not taking over",
                            e["title"], e["channel"], ch.owner or "manual")
                continue
            log.info("schedule start: ch%s '%s' until %s", e["channel"], e["title"], w[1].strftime("%H:%M"))
            # the transfer setting travels with rec_start: a separate transfer_off would be
            # refused while the previous (back-to-back) recording is still closing
            self.engine.command(e["channel"], "rec_start", e["title"] or None, source=owner,
                                transfer=e["transfer"])
