"""HTTP API (FastAPI). All handlers are plain `def` → executed in the worker thread
pool; they only read snapshots or enqueue commands, never touch ffmpeg directly.

OpenAPI document: /openapi.json   interactive docs: /docs
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, List, Optional, Union

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import growstream
from . import transfer as transfer_mod
from .codecs import PRORES_PROFILES, codec_catalog
from .config import ConfigError
from .devices import list_decklink, list_formats
from .files import FileError, FileManager, who
from .usbmount import UsbError
from .engine import ALL_ACTIONS, VERSION
from .mediamtx import yaml_snippet
from .osc import short_state

WEB = os.path.join(os.path.dirname(__file__), "web")


class ActionBody(BaseModel):
    value: Any = None


class BatchBody(BaseModel):
    channels: Union[List[int], str] = "all"
    action: str
    value: Any = None
    source: Optional[str] = None
    start_at: Optional[float] = None    # NTP start time (epoch s) chosen by a gang controller


class GangCommand(BaseModel):
    targets: List[dict]
    action: str
    value: Any = None


class GangSelect(BaseModel):
    op: str                       # set | add | remove | toggle | clear
    keys: List[str] = []          # "hostId|channelId"
    cid: str = ""                 # browser tab id, echoed so a page can tell its own changes

log = logging.getLogger("svcr.api")


def _client(request: Request) -> str:
    """Address of the client that sent a control command (for the log)."""
    return request.client.host if request.client else "?"


def create_app(engine) -> FastAPI:
    app = FastAPI(title="SVCR multichannel recorder", version=VERSION,
                  description="Control API. Actions: " + ", ".join(ALL_ACTIONS))
    app.mount("/static", StaticFiles(directory=WEB), name="static")

    @app.on_event("startup")
    def _threads():
        import anyio.to_thread
        anyio.to_thread.current_default_thread_limiter().total_tokens = 200

    # ------------------------------------------------------------------ pages
    def page(name):
        return FileResponse(os.path.join(WEB, name), headers={"Cache-Control": "no-cache"})

    @app.get("/", include_in_schema=False)
    def index():
        return page("index.html")

    @app.get("/settings", include_in_schema=False)
    def settings_page():
        return page("settings.html")

    @app.get("/gang", include_in_schema=False)
    def gang_page():
        return page("gang.html")

    @app.get("/timesync", include_in_schema=False)
    def timesync_page():
        return page("timesync.html")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return FileResponse(os.path.join(WEB, "favicon.ico"))

    # ------------------------------------------------------------------ status
    @app.get("/api/v1/info", tags=["status"])
    def info():
        return engine.info()

    @app.get("/api/v1/status", tags=["status"])
    def status():
        """Compact status of host + all channels (used by gang controllers)."""
        return engine.status_compact()

    @app.get("/api/v1/channels", tags=["status"])
    def channels():
        return engine.channels_snapshot()

    @app.get("/api/v1/channels/{ch_id}", tags=["status"])
    def channel(ch_id: int):
        ch = engine.channel(ch_id)
        if not ch:
            raise HTTPException(404, "no such channel")
        return ch.snapshot()

    @app.get("/api/v1/channels/{ch_id}/ffmpeg-log", tags=["status"])
    def ffmpeg_log(ch_id: int, lines: int = 200):
        ch = engine.channel(ch_id)
        if not ch:
            raise HTTPException(404, "no such channel")
        return {"lines": ch.ffmpeg_tail(lines), "cmd": " ".join(ch.proc.cmd) if ch.proc else ""}

    @app.get("/api/v1/tally", tags=["status"])
    def tally(format: str = Query("text", pattern="^(text|json)$")):
        """Minimal per-channel state for tally lights / MCUs. text: `1=REC` per line."""
        snaps = engine.channels_snapshot()
        if format == "json":
            return {str(s["id"]): short_state(s) for s in snaps}
        return PlainTextResponse("".join(f"{s['id']}={short_state(s)}\n" for s in snaps))

    @app.get("/api/v1/logs", tags=["status"])
    def logs(since: int = 0):
        return engine.hub.logs_since(since)

    @app.get("/api/v1/sysinfo", tags=["status"])
    def sysinfo():
        return engine.sysinfo.latest

    @app.get("/api/v1/sysinfo/history", tags=["status"])
    def sysinfo_history():
        return list(engine.sysinfo.history)

    # ------------------------------------------------------------------ control
    def _check_action(action: str):
        if action not in ALL_ACTIONS:
            raise HTTPException(400, f"unknown action '{action}'. valid: {ALL_ACTIONS}")

    @app.post("/api/v1/channels/{ch_id}/{action}", tags=["control"])
    def channel_action(ch_id: int, action: str, request: Request, body: Optional[ActionBody] = Body(None)):
        _check_action(action)
        r = engine.command(ch_id, action, body.value if body else None, source="http",
                           client=_client(request))
        if not r.get("ok"):
            raise HTTPException(409 if "no such" not in r.get("error", "") else 404, r.get("error"))
        return r

    @app.api_route("/api/v1/ctl/{target}/{action}", methods=["GET", "POST"], tags=["control"])
    def simple_control(target: str, action: str, request: Request, value: Optional[str] = None):
        """Single-line control for Stream Deck (Companion "HTTP GET"), ESP32, curl.
        target = channel id or `all`. Replies `OK <action> <ids>` / `ERR <message>` as text/plain."""
        if action not in ALL_ACTIONS:
            return PlainTextResponse(f"ERR unknown action {action}\n", status_code=400)
        ids = "all" if target == "all" else [t for t in target.split(",") if t]
        res = engine.batch(ids, action, value, source="http-get", client=_client(request))
        bad = [r for r in res if not r.get("ok")]
        if not res or bad:
            msg = bad[0].get("error") if bad else "no matching channel"
            return PlainTextResponse(f"ERR {msg}\n", status_code=409)
        return PlainTextResponse(f"OK {action} {target}\n")

    @app.post("/api/v1/batch", tags=["control"])
    def batch(body: BatchBody, request: Request):
        _check_action(body.action)
        return {"results": engine.batch(body.channels, body.action, body.value,
                                        source=body.source or "http", client=_client(request),
                                        start_at=body.start_at)}

    # ------------------------------------------------------------------ config
    @app.get("/api/v1/config", tags=["config"])
    def get_config():
        return engine.config.get()

    @app.put("/api/v1/config", tags=["config"])
    def put_config(cfg: dict = Body(...)):
        try:
            return engine.config.replace(cfg)
        except ConfigError as e:
            raise HTTPException(400, str(e))

    @app.get("/api/v1/meta", tags=["config"])
    def meta():
        return {"codecs": codec_catalog(), "prores_profiles": list(PRORES_PROFILES),
                "transfer_methods": transfer_mod.available_methods(), "actions": ALL_ACTIONS,
                "ntp_start": engine.ntp_status(),
                "filename_tokens": ["{prefix}", "{tag}", "{name}", "{id}", "{host}", "{codec}", "{date}", "{time}", "{take}"]}

    @app.get("/api/v1/devices/decklink", tags=["config"])
    def decklink(refresh: bool = False):
        return list_decklink(engine.ffmpeg, refresh)

    @app.get("/api/v1/devices/decklink/formats", tags=["config"])
    def decklink_formats(device: str):
        """Input formats (format_code) supported by a DeckLink model."""
        try:
            return list_formats(engine.ffmpeg, device)
        except RuntimeError as e:
            raise HTTPException(502, f"format list failed: {e}")

    @app.get("/api/v1/fs/browse", tags=["config"])
    def browse(path: str = "/", check_write: bool = False):
        """Folder listing. check_write=true also creates/deletes a temp file to test writability."""
        try:
            return FileManager.browse_dirs(path, check_write)
        except FileError as e:
            raise HTTPException(e.status, str(e))

    # ------------------------------------------------------------------ file manager (rec_path)
    def _files(fn, *a):
        try:
            return fn(*a)
        except FileError as e:
            raise HTTPException(e.status, str(e))
        except OSError as e:
            raise HTTPException(400, str(e))

    @app.get("/api/v1/files/roots", tags=["files"])
    def file_roots():
        return engine.files.roots()

    @app.get("/api/v1/files/favorites", tags=["files"])
    def file_favorites():
        return engine.files.favorites()

    @app.put("/api/v1/files/favorites", tags=["files"])
    def put_file_favorites(request: Request, favs: List[dict] = Body(...)):
        """Replace the favourite list: [{"name": "NAS", "path": "/mnt/nas"}]."""
        def mutate(cfg):
            # mounted USB volumes are listed with the favourites but never stored
            cfg.setdefault("files", {})["favorites"] = [f for f in favs if not (isinstance(f, dict) and f.get("usb"))]
        try:
            engine.config.update(mutate)
        except ConfigError as e:
            log.warning("files: favourites change refused %s: %s", who(_client(request)), e)
            raise HTTPException(400, str(e))
        out = engine.files.favorites()
        log.info("files: favourites set to %s %s", [f["path"] for f in out], who(_client(request)))
        return out

    MEDIA_TYPES = {".mxf": "application/mxf", ".mov": "video/quicktime", ".mp4": "video/mp4",
                   ".ts": "video/mp2t", ".m2ts": "video/mp2t", ".wav": "audio/wav"}

    # ------------------------------------------------------------------ removable USB storage
    def _usb(fn, *a, what: str, request: Request):
        try:
            return fn(*a)
        except UsbError as e:
            log.warning("usb: %s refused %s: %s", what, who(_client(request)), e)
            raise HTTPException(e.status, str(e))

    @app.get("/api/v1/usb", tags=["files"])
    def usb_list(force: bool = False):
        """USB disks / partitions (only devices attached through USB are looked at), mount state,
        and stale svcr mounts whose device was pulled out."""
        return engine.files.usb.scan(force)

    @app.post("/api/v1/usb/mount", tags=["files"])
    def usb_mount(request: Request, body: dict = Body(...)):
        """`{"dev": "/dev/sdb1"}` → mounted read-write at `<files.usb_mount_base>/<label>`
        (FAT32 / exFAT / NTFS / HFS+ / HFS)."""
        dev = str(body.get("dev", ""))
        out = _usb(engine.files.usb.mount, dev, what=f"mount {dev}", request=request)
        log.info("usb: mount %s -> %s%s %s", dev, out["mountpoint"], " (ro)" if out["ro"] else "", who(_client(request)))
        return out

    @app.post("/api/v1/usb/unmount", tags=["files"])
    def usb_unmount(request: Request, body: dict = Body(...)):
        """`{"mountpoint": "/media/svcr/CARD"}` → sync + unmount (refused while a channel path,
        a recording or a copy job uses it)."""
        mp = str(body.get("mountpoint", ""))
        out = _usb(engine.files.usb.unmount, mp, engine.files.usb_busy, what=f"unmount {mp}", request=request)
        log.info("usb: unmount %s (%s) %s", mp, out["dev"], who(_client(request)))
        return out

    @app.api_route("/api/v1/files/raw/{path:path}", methods=["GET", "HEAD"], tags=["files"])
    def file_raw(path: str, request: Request, download: bool = False):
        """Stream a clip with HTTP Range support (seekable in mpv / VLC / ffplay).
        Usage: `mpv http://host:port/api/v1/files/raw/mnt/rec/clip.mxf`
        A file that is still being recorded is served "open end": no Content-Length, and
        the body keeps growing with the recording (see growstream.py).
        `?download=1`: Content-Disposition attachment (browser download)."""
        real = _files(engine.files.open_for_read, "/" + path.lstrip("/"))
        ext = os.path.splitext(real)[1].lower()
        mtype = MEDIA_TYPES.get(ext, "application/octet-stream")
        start, end = growstream.parse_range(request.headers.get("range"))
        if not download and end is None and engine.files.is_growing(real) and \
                (start is None or start <= os.path.getsize(real)):
            if request.method == "HEAD":
                r = Response(status_code=200, media_type=mtype, headers={"Accept-Ranges": "bytes"})
                del r.headers["content-length"]     # size unknown, not 0
                return r
            body = growstream.follow(real, start or 0, lambda: engine.files.is_growing(real))
            if not start:
                return StreamingResponse(body, status_code=200, media_type=mtype,
                                         headers={"Accept-Ranges": "bytes", "Cache-Control": "no-store"})
            return StreamingResponse(body, status_code=206, media_type=mtype, headers={
                "Accept-Ranges": "bytes", "Cache-Control": "no-store",
                "Content-Range": f"bytes {start}-{growstream.BIG - 1}/{growstream.BIG}"})
        if download:
            log.info("files: download %s %s", real, who(_client(request)))
        return FileResponse(real, media_type=mtype, filename=os.path.basename(real),
                            content_disposition_type="attachment" if download else "inline")

    @app.get("/api/v1/files/list", tags=["files"])
    def file_list(path: str):
        return _files(engine.files.list, path)

    @app.get("/api/v1/files/search", tags=["files"])
    def file_search(path: str, q: str = "", type: str = Query("", pattern="^(|dir|file|active)$"),
                    ext: str = "", since: float = 0, limit: int = Query(1000, ge=1, le=5000)):
        """Recursive name search below `path`: q = words (all must match, * ? wildcards),
        type = dir|file|active, ext = mxf, since = epoch s. Entry `name` is relative to `path`.
        Stops after `limit` matches or 5 s (`search.truncated`)."""
        return _files(engine.files.search, path, q, type, ext, since, limit)

    @app.post("/api/v1/files/mkdir", tags=["files"])
    def file_mkdir(request: Request, body: dict = Body(...)):
        return {"path": _files(engine.files.mkdir, body.get("path", ""), body.get("name", ""),
                               _client(request))}

    @app.post("/api/v1/files/rename", tags=["files"])
    def file_rename(request: Request, body: dict = Body(...)):
        return {"path": _files(engine.files.rename, body.get("path", ""), body.get("new_name", ""),
                               _client(request))}

    @app.post("/api/v1/files/move", tags=["files"])
    def file_move(request: Request, body: dict = Body(...)):
        return {"results": _files(engine.files.move, list(body.get("paths") or []), body.get("dest", ""),
                                  _client(request))}

    @app.get("/api/v1/files/copy", tags=["files"])
    def file_copy_jobs():
        """Copy jobs (queued / running / recently finished). Live updates: SSE topic `filecopy`."""
        return engine.copier.list()

    @app.post("/api/v1/files/copy", tags=["files"])
    def file_copy(request: Request, body: dict = Body(...)):
        """Queue a copy: `{"paths": [...files or folders...], "dest": "/folder"}`.
        Never overwrites; refuses files being recorded or transferred."""
        return _files(engine.copier.submit, list(body.get("paths") or []), body.get("dest", ""),
                      _client(request))

    @app.post("/api/v1/files/rdd9", tags=["files"])
    def file_rdd9(request: Request, body: dict = Body(...)):
        """Queue an RDD9 rewrap: `{"paths": [...mxf files...], "dest": "/folder"}`.
        Each file (MPEG-2 422P@HL Long GOP MXF, not being recorded) is rewrapped with
        `bmxtranswrap -t rdd9` into dest under the same name. Same queue / SSE topic as copies."""
        return _files(engine.copier.submit_rdd9, list(body.get("paths") or []), body.get("dest", ""),
                      _client(request))

    @app.post("/api/v1/files/copy/{job_id}/cancel", tags=["files"])
    def file_copy_cancel(job_id: int, request: Request):
        return _files(engine.copier.cancel, job_id, _client(request))

    @app.post("/api/v1/files/copy/clear", tags=["files"])
    def file_copy_clear(request: Request):
        return {"cleared": engine.copier.clear_finished(_client(request))}

    @app.post("/api/v1/files/delete", tags=["files"])
    def file_delete(request: Request, body: dict = Body(...)):
        return {"results": _files(engine.files.delete, list(body.get("paths") or []), _client(request))}

    @app.get("/api/v1/mediamtx/yaml", tags=["config"])
    def mediamtx_yaml():
        """Static mediamtx.yml `paths:` block, for setups without the MediaMTX API."""
        return PlainTextResponse(yaml_snippet(engine.config.get()))

    # ------------------------------------------------------------------ schedules
    @app.get("/api/v1/schedules", tags=["schedule"])
    def schedules():
        return engine.scheduler.list()

    @app.post("/api/v1/schedules", tags=["schedule"])
    def add_schedule(entry: dict = Body(...)):
        try:
            return engine.scheduler.upsert(entry)
        except (ValueError, KeyError, TypeError) as e:
            raise HTTPException(400, f"invalid schedule: {e}")

    @app.put("/api/v1/schedules/{sid}", tags=["schedule"])
    def put_schedule(sid: str, entry: dict = Body(...)):
        entry["id"] = sid
        return add_schedule(entry)

    @app.patch("/api/v1/schedules/{sid}", tags=["schedule"])
    def patch_schedule(sid: str, fields: dict = Body(...)):
        """Partial update, e.g. {"enabled": false} to pause."""
        try:
            return engine.scheduler.patch(sid, fields)
        except KeyError:
            raise HTTPException(404, "no such schedule")
        except (ValueError, TypeError) as e:
            raise HTTPException(400, str(e))

    @app.post("/api/v1/schedules/{sid}/extend", tags=["schedule"])
    def extend_schedule(sid: str, minutes: int = 10):
        try:
            return engine.scheduler.extend(sid, minutes)
        except KeyError:
            raise HTTPException(404, "no such schedule")
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.post("/api/v1/schedules/delete_completed", tags=["schedule"])
    def delete_completed_schedules():
        return {"deleted_count": engine.scheduler.delete_completed()}

    @app.delete("/api/v1/schedules/{sid}", tags=["schedule"])
    def del_schedule(sid: str):
        if not engine.scheduler.delete(sid):
            raise HTTPException(404, "no such schedule")
        return {"ok": True}

    # ------------------------------------------------------------------ time sync (chrony)
    @app.get("/api/v1/timesync", tags=["timesync"])
    def timesync_status():
        """chrony state, clock-source quality, svcr-managed sources / NTP server role."""
        return engine.timesync.status()

    @app.put("/api/v1/timesync", tags=["timesync"])
    def timesync_apply(settings: dict = Body(...), request: Request = None):
        log.warning("time sync settings change requested by %s", _client(request))
        try:
            return engine.timesync.apply(settings)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except PermissionError as e:
            raise HTTPException(403, str(e))
        except (RuntimeError, OSError) as e:
            raise HTTPException(500, str(e))

    @app.post("/api/v1/timesync/probe", tags=["timesync"])
    def timesync_probe(host: str = Body(..., embed=True)):
        """One SNTP exchange with `host`: reachable, stratum, offset, delay."""
        from .timesync import sntp_probe
        try:
            return sntp_probe(host)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except OSError as e:
            return {"host": host, "ok": False, "error": f"응답 없음: {e}"}

    @app.post("/api/v1/timesync/makestep", tags=["timesync"])
    def timesync_makestep(request: Request, force: bool = False):
        """Step the system clock to the NTP time now (refused while recording unless force)."""
        busy = [s["name"] for s in engine.channels_snapshot() if s.get("record")]
        if busy and not force:
            raise HTTPException(409, f"녹화 중인 채널이 있음: {', '.join(busy)}")
        log.warning("clock step requested by %s", _client(request))
        try:
            return {"result": engine.timesync.makestep()}
        except PermissionError as e:
            raise HTTPException(403, str(e))
        except RuntimeError as e:
            raise HTTPException(500, str(e))

    # ------------------------------------------------------------------ gang
    @app.get("/api/v1/gang", tags=["gang"])
    def gang_state():
        return {"hosts": engine.gang.state(), "config": engine.config.section("gang")}

    @app.put("/api/v1/gang/hosts", tags=["gang"])
    def gang_hosts(hosts: List[dict] = Body(...)):
        def mutate(cfg):
            cfg["gang"]["hosts"] = hosts
        try:
            engine.config.update(mutate)
        except ConfigError as e:
            raise HTTPException(400, str(e))
        return engine.config.section("gang")

    @app.post("/api/v1/gang/command", tags=["gang"])
    def gang_command(body: GangCommand, request: Request):
        _check_action(body.action)
        return {"results": engine.gang.command(body.targets, body.action, body.value,
                                               client=_client(request))}

    @app.get("/api/v1/gang/selection", tags=["gang"])
    def gang_selection():
        return engine.gang.selection()

    @app.post("/api/v1/gang/selection", tags=["gang"])
    def gang_select(body: GangSelect, request: Request):
        try:
            return engine.gang.select(body.op, body.keys, client=_client(request), cid=body.cid)
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.get("/api/v1/gang/browse", tags=["gang"])
    def gang_browse(host: str, path: str = "/", check_write: bool = False):
        """Browse folders on a registered host (reference host for target-path picking)."""
        try:
            return engine.gang.browse(host, path, check_write)
        except KeyError:
            raise HTTPException(404, "no such host")
        except Exception as e:
            raise HTTPException(502, f"browse failed: {e}")

    @app.get("/api/v1/gang/probe", tags=["gang"])
    def gang_probe(url: str):
        try:
            return engine.gang.probe(url)
        except Exception as e:
            raise HTTPException(502, f"cannot reach {url}: {e}")

    # ------------------------------------------------------------------ events (SSE)
    @app.get("/api/v1/events", tags=["status"])
    def events(topics: str = "channels,sysinfo,log,schedules", log_since: int = -1):
        """Server-Sent Events. Topics: channels, sysinfo, log, schedules, gang, filecopy."""
        wanted = [t for t in topics.split(",") if t]
        hub = engine.hub

        def gen():
            seen: dict = {}
            last_log = hub.last_log_id - 100 if log_since < 0 else log_since
            yield "retry: 2000\n\n"
            # seen starts empty, so the first wait() returns the latest value of every topic
            last_ping = time.monotonic()
            while True:
                changes = hub.wait(seen, wanted, 5.0)
                for t, data in changes:
                    if t == "log":
                        entries = hub.logs_since(last_log)
                        if entries:
                            last_log = entries[-1]["id"]
                            yield f"event: log\ndata: {json.dumps(entries)}\n\n"
                    else:
                        yield f"event: {t}\ndata: {json.dumps(data, default=str)}\n\n"
                if not changes or time.monotonic() - last_ping > 15:
                    last_ping = time.monotonic()
                    yield ": ping\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return app
