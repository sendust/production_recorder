"""MediaMTX preview path management.

Each channel's ffmpeg sends 5 MPEG-TS/UDP streams (video + 4 stereo pairs).
MediaMTX pulls them as `udp+mpegts://` path sources and serves WebRTC (WHEP) to browsers.
Paths are registered through the MediaMTX control API (runtime only, not written to
mediamtx.yml). This thread re-checks every 10 s, so after a MediaMTX restart the paths
come back by themselves. Without the API, yaml_snippet() gives the static config.
"""
from __future__ import annotations

import json
import logging
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, List

log = logging.getLogger("svcr.mediamtx")
STREAMS = ("v", "a12", "a34", "a56", "a78")


def desired_paths(cfg: dict) -> Dict[str, str]:
    m = cfg["mediamtx"]
    out = {}
    for ch in cfg["channels"]:
        if not ch["enabled"]:
            continue
        for i, s in enumerate(STREAMS):
            out[f"{m['path_prefix']}{ch['id']}_{s}"] = f"udp+mpegts://{m['udp_host']}:{ch['preview_port'] + i}"
    return out


def yaml_snippet(cfg: dict) -> str:
    lines = ["paths:"]
    for name, src in desired_paths(cfg).items():
        lines += [f"  {name}:", f"    source: {src}"]
    return "\n".join(lines) + "\n"


class MediaMTXSync(threading.Thread):
    def __init__(self, engine):
        super().__init__(name="mediamtx-sync", daemon=True)
        self.engine = engine
        self.reachable = False
        self.api_ok = False
        self.last_error = ""
        self._wake = threading.Event()
        self._halt = threading.Event()

    def kick(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._halt.set()
        self._wake.set()

    def run(self) -> None:
        while not self._halt.is_set():
            try:
                self._tick()
            except Exception as e:
                self.last_error = str(e)
                log.debug("mediamtx sync failed: %s", e)
            self._wake.wait(10)
            self._wake.clear()

    def _tick(self) -> None:
        cfg = self.engine.config.get()
        m = cfg["mediamtx"]
        u = urllib.parse.urlparse(m["rtsp_url"])
        was = self.reachable
        try:
            with socket.create_connection((u.hostname or "127.0.0.1", u.port or 8554), timeout=1.5):
                self.reachable = True
        except OSError:
            self.reachable = False
        if was != self.reachable:
            (log.info if self.reachable else log.warning)(
                "MediaMTX %s", "reachable" if self.reachable else f"unreachable at {m['rtsp_url']}")
        if not (self.reachable and m.get("api_url")):
            return
        api = m["api_url"].rstrip("/")
        existing = {}
        page = 0
        while True:
            data = self._req("GET", f"{api}/v3/config/paths/list?itemsPerPage=1000&page={page}")
            for item in data.get("items", []):
                existing[item["name"]] = item.get("source")
            page += 1
            if page >= data.get("pageCount", 1):
                break
        self.api_ok = True
        prefix = m["path_prefix"]
        want = desired_paths(cfg)
        for name, src in want.items():
            if name not in existing:
                self._req("POST", f"{api}/v3/config/paths/add/{name}", {"source": src})
                log.info("MediaMTX path added %s <- %s", name, src)
            elif existing[name] != src:
                self._req("PATCH", f"{api}/v3/config/paths/patch/{name}", {"source": src})
                log.info("MediaMTX path updated %s <- %s", name, src)
        for name in existing:
            if prefix and name.startswith(prefix) and name not in want:
                self._req("DELETE", f"{api}/v3/config/paths/delete/{name}")
                log.info("MediaMTX path removed %s", name)

    def _req(self, method: str, url: str, body: dict = None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=3) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            if e.code != 404:
                self.api_ok = False
            raise RuntimeError(f"{method} {url}: HTTP {e.code} {e.read()[:200]!r}") from None
        return json.loads(raw) if raw.strip() else {}

    def reset_channel(self, ch_id: int) -> None:
        """Re-create the channel's 5 paths right before a new ffmpeg starts.

        A udp+mpegts source keeps the previous stream's state after ffmpeg restarts
        (monitor -> record and back), so viewers see a frozen frame until MediaMTX times
        the source out (~20 s measured). Deleting and re-adding the paths drops the old
        WebRTC sessions at once; the browser reader reconnects to the new stream within
        a few seconds. Called from the channel's own thread (blocking HTTP is fine there).
        """
        cfg = self.engine.config.get()
        m = cfg["mediamtx"]
        if not (self.reachable and m.get("api_url")):
            return
        api = m["api_url"].rstrip("/")
        prefix = f"{m['path_prefix']}{ch_id}_"
        for name, src in desired_paths(cfg).items():
            if not name.startswith(prefix):
                continue
            try:
                try:
                    self._req("DELETE", f"{api}/v3/config/paths/delete/{name}")
                except RuntimeError:
                    pass  # not registered yet
                self._req("POST", f"{api}/v3/config/paths/add/{name}", {"source": src})
            except Exception as e:
                log.warning("MediaMTX path reset failed for %s: %s", name, e)

    def status(self) -> dict:
        return {"reachable": self.reachable, "api_ok": self.api_ok, "last_error": self.last_error}

    def paths(self) -> List[str]:
        return list(desired_paths(self.engine.config.get()))
