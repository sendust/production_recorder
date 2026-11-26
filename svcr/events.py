"""Thread-safe publish/subscribe hub used by SSE clients.

Producers (channel threads, sysinfo thread, gang pollers) call publish(topic, data).
Each consumer remembers the last seq it saw per topic and blocks in wait() until
something newer arrives, so idle clients cost nothing.
"""
from __future__ import annotations

import collections
import logging
import threading
import time
from typing import Dict, Iterable, List, Optional, Tuple


class EventHub:
    def __init__(self, log_capacity: int = 1000):
        self._cond = threading.Condition()
        self._seq = 0
        self._topics: Dict[str, Tuple[int, object]] = {}
        self._logs: collections.deque = collections.deque(maxlen=log_capacity)
        self._log_id = 0

    def publish(self, topic: str, data: object) -> None:
        with self._cond:
            self._seq += 1
            self._topics[topic] = (self._seq, data)
            self._cond.notify_all()

    def latest(self, topic: str) -> Optional[object]:
        with self._cond:
            v = self._topics.get(topic)
            return v[1] if v else None

    def add_log(self, entry: dict) -> None:
        with self._cond:
            self._log_id += 1
            entry["id"] = self._log_id
            self._logs.append(entry)
            self._seq += 1
            self._topics["log"] = (self._seq, self._log_id)
            self._cond.notify_all()

    def logs_since(self, since_id: int, limit: int = 500) -> List[dict]:
        with self._cond:
            out = [e for e in self._logs if e["id"] > since_id]
        return out[-limit:]

    @property
    def last_log_id(self) -> int:
        with self._cond:
            return self._log_id

    def wait(self, seen: Dict[str, int], topics: Iterable[str], timeout: float) -> List[Tuple[str, object]]:
        topics = list(topics)

        def changed():
            return [(t, self._topics[t]) for t in topics
                    if t in self._topics and self._topics[t][0] > seen.get(t, 0)]

        with self._cond:
            ch = changed()
            if not ch:
                self._cond.wait(timeout)
                ch = changed()
            for t, (seq, _) in ch:
                seen[t] = seq
            return [(t, data) for t, (seq, data) in ch]


class HubLogHandler(logging.Handler):
    """Mirror application log records (INFO+) into the hub for the web log panel."""

    def __init__(self, hub: EventHub):
        super().__init__(level=logging.INFO)
        self.hub = hub

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.hub.add_log({"ts": record.created, "level": record.levelname,
                              "src": record.name.replace("svcr.", ""),
                              "msg": record.getMessage(),
                              "time": time.strftime("%H:%M:%S", time.localtime(record.created))})
        except Exception:
            pass
