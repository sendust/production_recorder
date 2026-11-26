"""OSC 1.0 over UDP control server (Bitfocus Companion / Stream Deck, ESP32, QLab, TouchOSC).

Address space (channel id = number shown on the card):
  /svcr/ch/<id>/rec       [i]   1=start 0=stop, no argument = toggle   (optional s = file tag)
  /svcr/ch/<id>/stop            stop recording
  /svcr/ch/<id>/monitor   [i]   input monitor on/off/toggle
  /svcr/ch/<id>/test      [i]   test source on/off/toggle
  /svcr/ch/<id>/transfer  [i]   target transfer on/off/toggle
  /svcr/all/rec | /svcr/all/stop | /svcr/all/monitor [i]
  /svcr/status                  reply with state of every channel to the sender
  /svcr/subscribe        [i]    push state changes to sender ip:<port arg or source port> for 10 min
Feedback messages:
  /svcr/ch/<id>/state s ("REC"|"MON"|"STOP"|"ERR"|"WAIT")   /svcr/ch/<id>/rec i   /svcr/ch/<id>/monitor i
  /svcr/ch/<id>/time  s ("HH:MM:SS" recording time)
"""
from __future__ import annotations

import logging
import socket
import struct
import threading
import time
from typing import Dict, List, Tuple

log = logging.getLogger("svcr.osc")
SUB_TTL = 600


# ---------------------------------------------------------------- codec
def _pad(b: bytes) -> bytes:
    return b + b"\0" * (4 - len(b) % 4)


def _read_str(data: bytes, i: int) -> Tuple[str, int]:
    end = data.index(b"\0", i)
    s = data[i:end].decode("utf-8", "replace")
    return s, (end + 4) & ~3


def encode(address: str, *args) -> bytes:
    tags, body = ",", b""
    for a in args:
        if isinstance(a, bool):
            tags += "T" if a else "F"
        elif isinstance(a, int):
            tags += "i"
            body += struct.pack(">i", a)
        elif isinstance(a, float):
            tags += "f"
            body += struct.pack(">f", a)
        else:
            tags += "s"
            body += _pad(str(a).encode())
    return _pad(address.encode()) + _pad(tags.encode()) + body


def decode(data: bytes) -> List[Tuple[str, list]]:
    """Return [(address, args)], unpacking bundles recursively."""
    if data.startswith(b"#bundle\0"):
        out, i = [], 16
        while i + 4 <= len(data):
            (n,) = struct.unpack(">i", data[i:i + 4])
            out += decode(data[i + 4:i + 4 + n])
            i += 4 + n
        return out
    addr, i = _read_str(data, 0)
    args: list = []
    if i < len(data) and data[i:i + 1] == b",":
        tags, i = _read_str(data, i)
        for t in tags[1:]:
            if t == "i":
                args.append(struct.unpack(">i", data[i:i + 4])[0]); i += 4
            elif t == "f":
                args.append(struct.unpack(">f", data[i:i + 4])[0]); i += 4
            elif t == "s":
                s, i = _read_str(data, i); args.append(s)
            elif t == "T":
                args.append(True)
            elif t == "F":
                args.append(False)
            elif t == "h":
                args.append(struct.unpack(">q", data[i:i + 8])[0]); i += 8
            elif t == "d":
                args.append(struct.unpack(">d", data[i:i + 8])[0]); i += 8
    return [(addr, args)]


def short_state(s: dict) -> str:
    st = s.get("state")
    if st == "RECORDING":
        return "REC"
    if st == "MONITOR":
        return "MON"
    if st in ("ERROR",):
        return "ERR"
    if st in ("STARTING", "RETRY", "STOPPING"):
        return "WAIT"
    return "STOP"


def hms(sec) -> str:
    sec = int(sec or 0)
    return f"{sec // 3600:02d}:{sec // 60 % 60:02d}:{sec % 60:02d}"


# ---------------------------------------------------------------- server
class OscServer:
    def __init__(self, engine):
        self.engine = engine
        self.sock = None
        self.enabled = False
        self.port = 0
        self.subs: Dict[Tuple[str, int], float] = {}
        self._stop = threading.Event()
        self._last_sent: Dict[Tuple[str, int], Dict[str, object]] = {}

    def start(self) -> None:
        self.reload()
        threading.Thread(target=self._feedback_loop, name="osc-feedback", daemon=True).start()

    def reload(self) -> None:
        c = self.engine.config.section("control")
        enabled, port = bool(c.get("osc_enabled", True)), int(c.get("osc_port", 9000))
        if (enabled, port) == (self.enabled, self.port) and (self.sock or not enabled):
            return
        self._close()
        self.enabled, self.port = enabled, port
        if not enabled:
            return
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("0.0.0.0", port))
            self.sock = s
            threading.Thread(target=self._serve, args=(s,), name="osc", daemon=True).start()
            log.info("OSC listening on udp/%d", port)
        except OSError as e:
            log.error("OSC bind udp/%d failed: %s", port, e)

    def _close(self) -> None:
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def stop(self) -> None:
        self._stop.set()
        self._close()

    def _serve(self, s: socket.socket) -> None:
        while not self._stop.is_set() and self.sock is s:
            try:
                data, addr = s.recvfrom(65535)
            except OSError:
                break
            try:
                for address, args in decode(data):
                    self.dispatch(address, args, addr)
            except Exception as e:
                log.warning("bad OSC packet from %s: %s", addr, e)

    def dispatch(self, address: str, args: list, addr=None) -> dict:
        parts = [p for p in address.split("/") if p]
        if not parts or parts[0] != "svcr":
            return {"ok": False, "error": "unknown address"}
        src = f"osc:{addr[0]}" if addr else "osc"
        flag = None
        tag = None
        for a in args:
            if isinstance(a, bool) or isinstance(a, (int, float)):
                flag = bool(a) if flag is None else flag
            elif isinstance(a, str):
                tag = a
        eng = self.engine
        if parts[1:] == ["status"] and addr:
            self._send_all(addr, force=True)
            return {"ok": True}
        if parts[1:2] == ["subscribe"] and addr:
            port = int(args[0]) if args and isinstance(args[0], int) and not isinstance(args[0], bool) else addr[1]
            key = (addr[0], port)
            self.subs[key] = time.time() + SUB_TTL
            self._send_all(key, force=True)
            log.info("OSC feedback subscriber %s:%d", *key)
            return {"ok": True}
        if len(parts) == 3 and parts[1] == "all":
            verb, ids = parts[2], "all"
        elif len(parts) == 4 and parts[1] == "ch":
            verb, ids = parts[3], [parts[2]]
        else:
            return {"ok": False, "error": "unknown address"}
        if verb == "stop":
            action = "rec_stop"
        elif verb in ("rec", "monitor", "test", "transfer"):
            base = {"rec": "rec"}.get(verb, verb)
            action = f"{base}_toggle" if flag is None else (
                f"{base}_start" if verb == "rec" and flag else
                f"{base}_stop" if verb == "rec" else f"{base}_{'on' if flag else 'off'}")
        else:
            return {"ok": False, "error": f"unknown verb {verb}"}
        if ids == "all" and action.endswith("_toggle"):
            return {"ok": False, "error": "toggle needs a channel"}
        res = eng.batch(ids, action, tag, source=src)
        return {"ok": True, "results": res}

    # ------------------------------------------------------------- feedback
    def _messages(self) -> Dict[str, object]:
        msgs: Dict[str, object] = {}
        for s in self.engine.channels_snapshot():
            b = f"/svcr/ch/{s['id']}"
            msgs[f"{b}/state"] = short_state(s)
            msgs[f"{b}/rec"] = 1 if s.get("state") == "RECORDING" else 0
            msgs[f"{b}/monitor"] = 1 if s.get("monitor") else 0
            msgs[f"{b}/test"] = 1 if s.get("test") else 0
            msgs[f"{b}/transfer"] = 1 if s.get("transfer") else 0
            msgs[f"{b}/time"] = hms(s.get("rec_elapsed")) if s.get("rec_started") else "--:--:--"
            msgs[f"{b}/name"] = s.get("name", "")
        return msgs

    def _send_all(self, dest, force: bool = False) -> None:
        if not self.sock:
            return
        msgs = self._messages()
        last = self._last_sent.setdefault(dest, {})
        for addr, v in msgs.items():
            if force or last.get(addr) != v:
                try:
                    self.sock.sendto(encode(addr, v), dest)
                except OSError:
                    pass
                last[addr] = v

    def _feedback_loop(self) -> None:
        while not self._stop.wait(0.5):
            now = time.time()
            for key, exp in list(self.subs.items()):
                if exp < now:
                    self.subs.pop(key, None)
                    self._last_sent.pop(key, None)
                    continue
                self._send_all(key)
