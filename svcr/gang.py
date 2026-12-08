"""Gang controller: monitor and control channels of other SVCR hosts on the LAN.

Each registered host gets its own poller thread (GET /api/v1/status every second),
so one slow or unreachable host never delays the others. Commands fan out as one
POST /api/v1/batch per host, all sent in parallel.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict
from typing import Dict, List, Optional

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


GANG_VERBS = ("rec", "stop", "monitor", "test", "transfer", "take_reset")


def sel_key(host_id: str, ch_id) -> str:
    return f"{host_id}|{int(ch_id)}"


class GangController:
    """Also owns the shared channel selection of the Gang page ("hostId|channelId" keys).

    The selection is kept here (gang_sel.json) instead of in each browser, so every Gang page,
    OSC client and Companion button sees and acts on the same selection. It is cleared after
    gang.sel_timeout_min minutes without a change (0 = never), so a forgotten selection does
    not silently narrow later "all" commands."""

    def __init__(self, engine, sel_path: Optional[str] = None):
        self.engine = engine
        self.pollers: Dict[str, HostPoller] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.sel_path = sel_path
        self._sel_lock = threading.Lock()
        self.sel: dict = {"keys": [], "ts": 0.0, "by": "", "cid": "", "seq": 0}
        if sel_path and os.path.exists(sel_path):
            try:
                with open(sel_path, encoding="utf-8") as f:
                    d = json.load(f)
                self.sel.update({"keys": [str(k) for k in d.get("keys", [])], "ts": float(d.get("ts", 0)),
                                 "by": str(d.get("by", ""))})
            except Exception:
                log.exception("gang selection file unreadable, ignoring: %s", sel_path)

    def start(self) -> None:
        self.reload()
        self._publish_sel()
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
            try:
                self._sel_housekeeping()
            except Exception:
                log.exception("gang selection housekeeping failed")

    def state(self) -> List[dict]:
        """Registered hosts in the order of the gang config (host number = index + 1)."""
        out = []
        order = {h["id"]: i for i, h in enumerate(self.engine.config.section("gang").get("hosts", []))}
        with self._lock:
            pollers = sorted(self.pollers.values(), key=lambda p: order.get(p.host["id"], 1 << 30))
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

    # ------------------------------------------------------------- shared selection
    def sel_timeout(self) -> float:
        try:
            return max(0.0, float(self.engine.config.section("gang").get("sel_timeout_min", 30))) * 60
        except (TypeError, ValueError):
            return 1800.0

    def selection(self) -> dict:
        with self._sel_lock:
            s = dict(self.sel)
            s["keys"] = sorted(s["keys"], key=self._key_order)
        to = self.sel_timeout()
        s["timeout_min"] = to / 60
        s["expires_at"] = s["ts"] + to if (to and s["keys"]) else None
        return s

    def _key_order(self, k: str):
        order = {h["id"]: i for i, h in enumerate(self.engine.config.section("gang").get("hosts", []))}
        hid, _, cid = k.rpartition("|")
        return (order.get(hid, 1 << 30), int(cid) if cid.isdigit() else 0)

    def select(self, op: str, keys: Optional[List[str]] = None, client: str = "", cid: str = "") -> dict:
        """op: set | add | remove | toggle | clear. keys: "hostId|channelId" (registered hosts only)."""
        if op not in ("set", "add", "remove", "toggle", "clear"):
            raise ValueError(f"unknown selection op '{op}'")
        hosts = {h["id"] for h in self.engine.config.section("gang").get("hosts", [])}
        clean = []
        for k in keys or []:
            hid, _, ch = str(k).rpartition("|")
            if hid in hosts and ch.strip().isdigit():
                clean.append(sel_key(hid, ch))
        with self._sel_lock:
            cur = set(self.sel["keys"])
            if op == "clear":
                new = set()
            elif op == "set":
                new = set(clean)
            elif op == "add":
                new = cur | set(clean)
            elif op == "remove":
                new = cur - set(clean)
            else:
                new = cur ^ set(clean)
            changed = new != cur
            self.sel.update({"keys": sorted(new), "ts": time.time(), "by": client, "cid": cid,
                             "seq": self.sel["seq"] + 1})
            self._save_sel()
        if changed:
            log.info("gang selection %s%s by %s -> %d selected", op, (" " + ",".join(clean)) if op != "clear" else "",
                     client or "?", len(new))
        self._publish_sel()
        return self.selection()

    def _save_sel(self) -> None:
        if not self.sel_path:
            return
        try:
            tmp = self.sel_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"keys": self.sel["keys"], "ts": self.sel["ts"], "by": self.sel["by"]}, f)
            os.replace(tmp, self.sel_path)
        except OSError as e:
            log.warning("cannot save gang selection: %s", e)

    def _publish_sel(self) -> None:
        self.engine.hub.publish("gang_sel", self.selection())

    def _sel_housekeeping(self) -> None:
        """Drop keys of removed hosts / channels; clear an idle selection after the timeout."""
        with self._sel_lock:
            keys = list(self.sel["keys"])
        if not keys:
            return
        to = self.sel_timeout()
        if to and time.time() - self.sel["ts"] > to:
            log.info("gang selection cleared after %d min without change (%d channels)", to // 60, len(keys))
            self.select("clear", client="timeout")
            return
        hosts = {h["id"]: h for h in self.state()}
        stale = []
        for k in keys:
            hid, _, cid = k.rpartition("|")
            h = hosts.get(hid)
            # an offline host reports no channels: keep its keys while it is still registered
            if h is None or (h["online"] and h["channels"] and not any(str(c["id"]) == cid for c in h["channels"])):
                stale.append(k)
        if stale:
            with self._sel_lock:
                self.sel["keys"] = [k for k in self.sel["keys"] if k not in stale]
                self.sel["seq"] += 1
                self._save_sel()
            self._publish_sel()

    # ------------------------------------------------------------- scoped commands (OSC)
    def resolve(self, scope: str, host_no: Optional[int] = None, ch_id: Optional[int] = None) -> List[tuple]:
        """[(host dict, channel dict)] of ONLINE hosts for a scope:
        all | host (host_no, 1-based in config order) | ch (host_no + ch_id) | sel."""
        hosts = self.state()
        out = []
        if scope == "sel":
            keys = set(self.selection()["keys"])
            for h in hosts:
                out += [(h, c) for c in h["channels"] if sel_key(h["id"], c["id"]) in keys]
        elif scope == "all":
            for h in hosts:
                out += [(h, c) for c in h["channels"]]
        elif scope in ("host", "ch"):
            if host_no is None or not 1 <= host_no <= len(hosts):
                raise ValueError(f"no gang host #{host_no}")
            h = hosts[host_no - 1]
            out = [(h, c) for c in h["channels"] if scope == "host" or c["id"] == ch_id]
            if scope == "ch" and not out and h["online"]:
                raise ValueError(f"gang host #{host_no} has no channel {ch_id}")
        return [(h, c) for h, c in out if h["online"]]

    def command_scope(self, scope: str, action: str, value=None, host_no: Optional[int] = None,
                      ch_id: Optional[int] = None, client: str = "") -> dict:
        """Run an action on every channel of a scope (see resolve). transfer_on only goes to channels
        that allow transfer; transfer_off skips recording channels (the host would refuse it);
        a *_toggle needs exactly one channel."""
        pairs = self.resolve(scope, host_no, ch_id)
        skipped = 0
        if action == "transfer_on":
            pairs = [(h, c) for h, c in pairs if c.get("transfer_allowed")]
        elif action == "transfer_off":
            keep = [(h, c) for h, c in pairs if c.get("state") != "RECORDING"]
            skipped = len(pairs) - len(keep)
            pairs = keep
        if action.endswith("_toggle") and len(pairs) != 1:
            return {"ok": False, "error": "toggle needs exactly one channel (send 1 or 0)"}
        if not pairs:
            return {"ok": False, "error": "no channel in scope" + (f" ({skipped} recording)" if skipped else "")}
        targets = [{"host": h["id"], "channel": c["id"]} for h, c in pairs]
        res = self.command(targets, action, value, client=client)
        bad = [r for r in res if not r.get("ok")] + [
            y for r in res if r.get("ok") for y in ((r.get("result") or {}).get("results") or []) if not y.get("ok")]
        return {"ok": not bad, "channels": len(targets), "skipped_recording": skipped, "results": res}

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
