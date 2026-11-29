"""Gang controller: monitor and control channels of other SVCR hosts on the LAN.

Each registered host gets its own poller thread (GET /api/v1/status every second),
so one slow or unreachable host never delays the others. Commands fan out as one
POST /api/v1/batch per host, all sent in parallel.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict
from typing import Dict, List

from . import ntpstart

log = logging.getLogger("svcr.gang")


def http_json(method: str, url: str, body=None, timeout: float = 3.0):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"null")


class HostPoller(threading.Thread):
    def __init__(self, host: dict, interval: float = 1.0):
        super().__init__(name=f"gang-{host['label'] or host['url']}", daemon=True)
        self.host = host
        self.interval = interval
        self.active = True
        self.result: dict = {"online": False, "ts": 0, "error": "not polled yet"}

    def run(self) -> None:
        was_online = None
        while self.active:
            t0 = time.monotonic()
            try:
                data = http_json("GET", f"{self.host['url']}/api/v1/status", timeout=2.0)
                self.result = {"online": True, "ts": time.time(), "data": data,
                               "latency_ms": round((time.monotonic() - t0) * 1000), "error": ""}
            except Exception as e:
                self.result = {**self.result, "online": False, "error": str(e)[:200]}
            if was_online is not None and was_online != self.result["online"]:
                (log.info if self.result["online"] else log.warning)(
                    "gang host %s %s", self.host["label"] or self.host["url"],
                    "online" if self.result["online"] else f"OFFLINE ({self.result['error']})")
            was_online = self.result["online"]
            time.sleep(max(0.1, self.interval - (time.monotonic() - t0)))


class GangController:
    def __init__(self, engine):
        self.engine = engine
        self.pollers: Dict[str, HostPoller] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()

    def start(self) -> None:
        self.reload()
        threading.Thread(target=self._publish_loop, name="gang-publish", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            for p in self.pollers.values():
                p.active = False

    def reload(self) -> None:
        hosts = self.engine.config.section("gang").get("hosts", [])
        with self._lock:
            want = {h["id"]: h for h in hosts}
            for hid in list(self.pollers):
                if hid not in want or self.pollers[hid].host["url"] != want[hid]["url"]:
                    self.pollers.pop(hid).active = False
            for hid, h in want.items():
                if hid in self.pollers:
                    self.pollers[hid].host = h
                else:
                    p = HostPoller(h)
                    self.pollers[hid] = p
                    p.start()

    def _publish_loop(self) -> None:
        # publish an empty list once after the last host was removed: the hub replays the
        # last "gang" message to new subscribers, so skipping it would keep showing the
        # deleted host (also after a page reload)
        was_empty = True
        while not self._stop.wait(1.0):
            if self.pollers or not was_empty:
                st = self.state()
                self.engine.hub.publish("gang", st)
                was_empty = not st

    def state(self) -> List[dict]:
        out = []
        with self._lock:
            pollers = list(self.pollers.values())
        for p in pollers:
            h, r = p.host, p.result
            data = r.get("data") or {}
            chans = data.get("channels", [])
            if h.get("channels"):
                sel = {int(c) for c in h["channels"]}
                chans = [c for c in chans if c["id"] in sel]
            out.append({"id": h["id"], "label": h["label"] or data.get("host", {}).get("name") or h["url"],
                        "url": h["url"], "online": r.get("online", False), "error": r.get("error", ""),
                        "age": time.time() - r["ts"] if r.get("ts") else None,
                        "latency_ms": r.get("latency_ms"), "host": data.get("host"),
                        "sys": data.get("sys"), "channels": chans})
        return out

    def command(self, targets: List[dict], action: str, value=None, client: str = "") -> List[dict]:
        hosts = {h["id"]: h for h in self.engine.config.section("gang").get("hosts", [])}
        groups = defaultdict(list)
        for t in targets:
            if t.get("host") in hosts:
                groups[t["host"]].append(int(t["channel"]))
        results: List[dict] = []
        lock = threading.Lock()
        # NTP start: one start time for every host, so all channels begin on the same frame
        # (each host uses it when its own NTP start is on). The lead also covers the hosts'
        # own batch stagger.
        start_at = None
        if action in ("rec_start", "rec_toggle") and groups:
            ctl = self.engine.config.section("control")
            stagger = 0.0 if ctl.get("batch_mode", "delayed") == "synchronized" \
                else float(ctl.get("batch_stagger_ms", 300)) / 1000
            start_at = self.engine.ntp_start_at(stagger * (max(len(v) for v in groups.values()) - 1))

        def send(hid: str, ids: List[int]):
            h = hosts[hid]
            try:
                body = {"channels": ids, "action": action, "value": value,
                        "source": f"gang:{self.engine.host_name}" + (f"/{client}" if client else "")}
                if start_at:
                    body["start_at"] = start_at
                r = http_json("POST", f"{h['url']}/api/v1/batch", body, timeout=5.0)
                res = {"host": hid, "ok": True, "result": r}
            except urllib.error.HTTPError as e:
                res = {"host": hid, "ok": False, "error": f"HTTP {e.code}: {e.read()[:200].decode(errors='replace')}"}
            except Exception as e:
                res = {"host": hid, "ok": False, "error": str(e)[:200]}
            with lock:
                results.append(res)

        threads = [threading.Thread(target=send, args=(hid, ids), daemon=True) for hid, ids in groups.items()]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=8)
        log.info("gang %s -> %s (client %s)%s", action, {hid: ids for hid, ids in groups.items()},
                 client or "?", f" NTP start {ntpstart.fmt(start_at)}" if start_at else "")
        return results

    def browse(self, host_id: str, path: str, check_write: bool = False) -> dict:
        """Folder listing on a registered host (reference host for the target-path picker)."""
        import urllib.parse
        hosts = {h["id"]: h for h in self.engine.config.section("gang").get("hosts", [])}
        h = hosts.get(host_id)
        if h is None:
            raise KeyError(host_id)
        q = urllib.parse.urlencode({"path": path or "/", "check_write": "true" if check_write else "false"})
        return http_json("GET", f"{h['url']}/api/v1/fs/browse?{q}", timeout=5.0)

    @staticmethod
    def probe(url: str) -> dict:
        url = url.rstrip("/")
        return http_json("GET", f"{url}/api/v1/status", timeout=3.0)
