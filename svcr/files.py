"""File manager for the recording folders (rec_path of the channels) and the
operator's favourite folders (config files.favorites).

Safety rules (the server runs as root):
- Every path is resolved (realpath) and must stay inside one of the configured roots
  (rec_path folders + favourites); the roots themselves cannot be renamed, moved or deleted.
  System folders cannot be favourites (config.FAVORITE_DENY).
- Files that are being written (a channel's current file, or a file that grew / changed within
  files.growing_hold_sec, e.g. a transfer from another host into a shared folder) or read by an
  active transfer are "busy" and cannot be moved/renamed/deleted.
- Moves use rename only (same filesystem), so a request never turns into a long copy.
- Directories are deleted only when empty.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import threading
import time
from typing import Dict, List, Optional

from .usbmount import DEFAULT_BASE as USB_BASE, UsbManager

log = logging.getLogger("svcr.files")
GROWING_HOLD_DEFAULT = 10.0   # s: a file that changed this recently is still being written (config files.growing_hold_sec)


class GrowTracker:
    """Remembers size + mtime of the files that were listed, so a file counts as being written
    while it changed within `hold` seconds - by size or mtime, whichever was seen last.

    The mtime alone is not enough for files written by another host into a shared folder:
    bmxtranswrap --gf-delay 2 writes in bursts about every 2 s, and SMB/NFS clients update the
    mtime late, so a short mtime window turned the REC mark on and off on every refresh."""

    def __init__(self):
        self._d: Dict[str, tuple] = {}      # path -> (size, mtime, last change seen, last seen)
        self._lock = threading.Lock()
        self._pruned = 0.0

    def growing(self, path: str, st: os.stat_result, now: float, hold: float) -> bool:
        with self._lock:
            prev = self._d.get(path)
            changed = prev[2] if prev else 0.0
            # writing changes the size or moves the mtime forward (an mtime set back by touch /
            # a copy that keeps times is not writing)
            if prev and (prev[0] != st.st_size or st.st_mtime > prev[1]):
                changed = now
            self._d[path] = (st.st_size, st.st_mtime, changed, now)
            if now - self._pruned > 30:
                self._pruned = now
                for k in [k for k, v in self._d.items() if now - v[3] > 120]:
                    del self._d[k]
        return now - max(st.st_mtime, changed) < hold
# MXF picture essence coding label MPEG-2 422P@HL Long GOP (XDCAM HD422), any UL version byte:
# the essence bmxtranswrap -t rdd9 accepts from our recordings. It sits in the header
# metadata, so reading the first RDD9_SCAN bytes is enough even for a 100 GB file.
RDD9_LABEL = re.compile(rb"\x06\x0e\x2b\x34\x04\x01\x01.\x04\x01\x02\x02\x01\x04\x03\x00", re.S)
RDD9_SCAN = 256 * 1024
SEARCH_LIMIT = 1000      # recursive search: max matches returned
SEARCH_MAX_SEC = 5.0     # recursive search: time budget (NAS favourites can be huge)


def name_matcher(q: str):
    """Name filter shared with the explorer UI (files.js fxMatcher): words separated by
    spaces must all match, case-insensitive; a word containing * or ? is a wildcard pattern
    on the whole name ("*.mxf", "NEWS*"), otherwise a substring."""
    import fnmatch
    words = [w.lower() for w in (q or "").split()]
    pats = [re.compile(fnmatch.translate(w)) if ("*" in w or "?" in w) else w for w in words]

    def match(name: str) -> bool:
        n = name.lower()
        return all(p.match(n) if hasattr(p, "match") else p in n for p in pats)
    return match


class FileError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _valid_name(name: str) -> str:
    name = (name or "").strip()
    if not name or name in (".", "..") or "/" in name or "\x00" in name:
        raise FileError(f"잘못된 이름: '{name}'")
    if len(name.encode()) > 255:
        raise FileError("이름이 너무 깁니다")
    return name


def who(client: str) -> str:
    """Audit suffix for file-operation log lines: which client asked."""
    return f"(client {client or '?'})"



class FileManager:
    def __init__(self, engine):
        self.engine = engine
        self.grow = GrowTracker()
        self.usb = UsbManager(lambda: self.engine.config.section("files").get("usb_mount_base") or USB_BASE)
        self._rdd9: Dict[str, tuple] = {}    # realpath -> (size, mtime, ok)

    def rdd9_ok(self, real: str, st: Optional[os.stat_result] = None) -> bool:
        """Can `bmxtranswrap -t rdd9` rewrap this file? MXF with MPEG-2 422P@HL Long GOP video.
        Cached per (size, mtime), so the 2 s explorer refresh doesn't re-read the headers."""
        if not real.lower().endswith(".mxf"):
            return False
        try:
            st = st or os.stat(real)
        except OSError:
            return False
        hit = self._rdd9.get(real)
        if hit and hit[0] == st.st_size and hit[1] == st.st_mtime:
            return hit[2]
        try:
            with open(real, "rb") as f:
                ok = bool(RDD9_LABEL.search(f.read(RDD9_SCAN)))
        except OSError:
            ok = False
        if len(self._rdd9) > 5000:
            self._rdd9.clear()
        self._rdd9[real] = (st.st_size, st.st_mtime, ok)
        return ok

    # ------------------------------------------------------------------ roots / paths
    def roots(self) -> List[dict]:
        out: Dict[str, dict] = {}
        for ch in self.engine.config.get()["channels"]:
            p = os.path.realpath(ch["rec_path"])
            r = out.setdefault(p, {"path": p, "channels": [], "exists": os.path.isdir(p)})
            r["channels"].append(ch["name"])
        return sorted(out.values(), key=lambda r: r["path"])

    def favorites(self) -> List[dict]:
        """Configured favourites, then mounted USB volumes (usb: true, not stored in config)."""
        out = []
        for f in self.engine.config.section("files").get("favorites", []):
            out.append({"name": f["name"], "path": f["path"], "real": os.path.realpath(f["path"]),
                        "exists": os.path.isdir(f["path"])})
        for v in self.usb.mounted_volumes():
            mp = v["mountpoint"]
            out.append({"name": os.path.basename(mp) or mp, "path": mp, "real": os.path.realpath(mp),
                        "exists": os.path.isdir(mp), "usb": True, "dev": v["dev"], "ro": v["ro"]})
        return out

    def usb_busy(self, mountpoint: str) -> Optional[str]:
        """Why a USB volume can't be unmounted now (None = free)."""
        mp = mountpoint.rstrip("/") + "/"
        inside = lambda p: bool(p) and (os.path.realpath(p) + "/").startswith(mp)
        for ch in self.engine.config.get()["channels"]:
            if inside(ch.get("rec_path")) or inside(ch.get("target_path")):
                return f"채널 '{ch['name']}' 의 녹화/전송 경로"
        if any(inside(p) for p in self._rec_paths()):
            return "녹화 중인 파일"
        if any(inside(p) for p in self.engine.copier.active_paths()):
            return "복사 / 변환 작업 진행 중"
        return None

    def _all_roots(self) -> List[str]:
        roots = [r["path"] for r in self.roots()] + [f["real"] for f in self.favorites()]
        # longest first: a favourite inside a rec_path resolves to the more specific root
        return sorted(set(roots), key=len, reverse=True)

    def _resolve(self, path: str, must_exist: bool = True) -> tuple:
        """Return (realpath, root). Raise FileError if outside every root
        (rec_path of the channels + file-explorer favourites)."""
        real = os.path.realpath(path or "/")
        for root in self._all_roots():
            if real == root or real.startswith(root.rstrip("/") + "/"):
                if must_exist and not os.path.exists(real):
                    raise FileError(f"없는 경로: {path}", 404)
                return real, root
        raise FileError("녹화 폴더(rec_path)나 즐겨찾기 밖의 경로는 다룰 수 없습니다", 403)

    def _rec_paths(self) -> set:
        """Files this host is recording right now (the channels' current files)."""
        return {os.path.realpath(s["current_file"]) for s in self.engine.channels_snapshot()
                if s.get("current_file")}

    def hold_sec(self) -> float:
        try:
            return float(self.engine.config.section("files").get("growing_hold_sec") or GROWING_HOLD_DEFAULT)
        except (TypeError, ValueError):
            return GROWING_HOLD_DEFAULT

    def _growing(self, real: str, st: Optional[os.stat_result] = None, now: Optional[float] = None) -> bool:
        try:
            st = st or os.stat(real)
        except OSError:
            return False
        return self.grow.growing(real, st, now or time.time(), self.hold_sec())

    def _busy_paths(self) -> set:
        busy = self._rec_paths()
        for ch_id in self.engine.resolve_ids("all"):
            ch = self.engine.channel(ch_id)
            xs = ch.transfer.status() if ch and ch.transfer else None
            for j in (xs or {}).get("jobs", []):
                if j["state"] in ("waiting", "copying", "finalizing"):
                    busy.add(os.path.realpath(os.path.join(ch.cfg.get("rec_path", ""), j["file"])))
        copier = getattr(self.engine, "copier", None)
        if copier is not None:
            busy |= copier.active_paths()
        return busy

    def _check_not_busy(self, real: str, busy: Optional[set] = None) -> None:
        busy = self._busy_paths() if busy is None else busy
        if real in busy:
            raise FileError(f"녹화/전송 중인 파일입니다: {os.path.basename(real)}", 409)
        if os.path.isfile(real) and self._growing(real):
            raise FileError(f"지금 기록 중인 파일입니다: {os.path.basename(real)}", 409)
        if os.path.isdir(real):
            for b in busy:
                if b.startswith(real.rstrip("/") + "/"):
                    raise FileError(f"폴더 안에 녹화/전송 중인 파일이 있습니다: {os.path.basename(b)}", 409)

    # ------------------------------------------------------------------ list
    def _entry(self, full: str, name: str, st: os.stat_result, is_dir: bool, busy: set,
               copying: set, now: float, rec_here: frozenset = frozenset()) -> dict:
        # rec_local: this host records it; incoming: written by something else (a transfer from
        # another host into a shared folder, this host's own transfer target...), detected by
        # growth within files.growing_hold_sec. recording = either (open-end playback, locked).
        rec_local = (not is_dir) and full in rec_here
        incoming = (not is_dir) and not rec_local and full not in copying and \
            self.grow.growing(full, st, now, self.hold_sec())
        recording = rec_local or incoming
        return {"name": name, "type": "dir" if is_dir else "file",
                "size": 0 if is_dir else st.st_size, "mtime": st.st_mtime,
                "recording": recording, "rec_local": rec_local, "incoming": incoming,
                "busy": full in busy, "copying": full in copying,
                # finished XDCAM HD422 MXF: the explorer's "RDD9 변환" button
                "rdd9": (not is_dir and not recording and full not in busy
                         and self.rdd9_ok(full, st))}

    def _state_sets(self) -> tuple:
        copier = getattr(self.engine, "copier", None)
        return (self._busy_paths(), (copier.active_paths() if copier is not None else set()),
                frozenset(self._rec_paths()))

    @staticmethod
    def _disk(real: str) -> Optional[dict]:
        try:
            u = shutil.disk_usage(real)
            return {"free": u.free, "total": u.total}
        except OSError:
            return None

    def list(self, path: str) -> dict:
        real, root = self._resolve(path)
        if not os.path.isdir(real):
            raise FileError("폴더가 아닙니다")
        busy, copying, rec_here = self._state_sets()
        now = time.time()
        entries = []
        with os.scandir(real) as it:
            for e in it:
                if e.name.startswith("."):
                    continue
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                entries.append(self._entry(os.path.join(real, e.name), e.name, st,
                                           e.is_dir(follow_symlinks=False), busy, copying, now, rec_here))
        return {"path": real, "root": root, "parent": None if real == root else os.path.dirname(real),
                "entries": entries, "now": now, "disk": self._disk(real)}

    # ------------------------------------------------------------------ search
    def search(self, path: str, q: str = "", kind: str = "", ext: str = "", since: float = 0,
               limit: int = SEARCH_LIMIT, max_sec: float = SEARCH_MAX_SEC) -> dict:
        """Recursive name search below `path` (inside the roots). Same entry format as list(),
        but `name` is the path relative to `path` ("2026-11-30/NEWS9.mxf"), so the explorer's
        operations (path + "/" + name) work on results unchanged.
        q: words separated by spaces, all must match (case-insensitive); a word with * or ?
        is a wildcard pattern on the whole name, otherwise a substring.
        kind: "" | "dir" | "file" | "active" (recording/transfer/copy). ext: "mxf" (files only).
        since: only entries modified at or after this epoch time.
        Symlinked folders are not followed (results stay inside the root); hidden names skipped.
        Stops after `limit` matches or `max_sec` seconds -> truncated=True."""
        real, root = self._resolve(path)
        if not os.path.isdir(real):
            raise FileError("폴더가 아닙니다")
        match = name_matcher(q)
        ext = ext.lower().lstrip(".")
        busy, copying, rec_here = self._state_sets()
        now = t0 = time.time()
        entries: List[dict] = []
        stack, dirs_scanned, truncated = [real], 0, False
        while stack and not truncated:
            d = stack.pop()
            dirs_scanned += 1
            try:
                it = os.scandir(d)
            except OSError:
                continue
            with it:
                for e in it:
                    if e.name.startswith("."):
                        continue
                    try:
                        is_dir = e.is_dir(follow_symlinks=False)
                    except OSError:
                        continue
                    full = os.path.join(d, e.name)
                    if is_dir:
                        stack.append(full)
                    if not match(e.name) or (kind == "dir" and not is_dir) or (kind == "file" and is_dir) \
                            or (ext and (is_dir or os.path.splitext(e.name)[1].lower() != "." + ext)):
                        continue
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if since and st.st_mtime < since:
                        continue
                    ent = self._entry(full, os.path.relpath(full, real), st, is_dir, busy, copying, now, rec_here)
                    if kind == "active" and not (ent["recording"] or ent["busy"] or ent["copying"]):
                        continue
                    entries.append(ent)
                    if len(entries) >= limit:
                        truncated = True
                        break
            if time.time() - t0 > max_sec:
                truncated = truncated or bool(stack)
                break
        return {"path": real, "root": root, "parent": None if real == root else os.path.dirname(real),
                "entries": entries, "now": now, "disk": self._disk(real),
                "search": {"q": q, "kind": kind, "ext": ext, "since": since, "count": len(entries),
                           "truncated": truncated, "dirs": dirs_scanned,
                           "elapsed": round(time.time() - t0, 3)}}

    # ------------------------------------------------------------------ mutations
    def mkdir(self, path: str, name: str, client: str = "") -> str:
        try:
            return self._mkdir(path, name, client)
        except (FileError, OSError) as e:
            log.warning("files: mkdir '%s' in %s refused %s: %s", name, path, who(client), e)
            raise

    def _mkdir(self, path: str, name: str, client: str) -> str:
        parent, _ = self._resolve(path)
        target = os.path.join(parent, _valid_name(name))
        self._resolve(target, must_exist=False)
        if os.path.exists(target):
            raise FileError("같은 이름이 이미 있습니다", 409)
        os.mkdir(target)
        log.info("files: mkdir %s %s", target, who(client))
        return target

    def rename(self, path: str, new_name: str, client: str = "") -> str:
        try:
            return self._rename(path, new_name, client)
        except (FileError, OSError) as e:
            log.warning("files: rename %s -> '%s' refused %s: %s", path, new_name, who(client), e)
            raise

    def _rename(self, path: str, new_name: str, client: str) -> str:
        real, root = self._resolve(path)
        if real == root:
            raise FileError("녹화 폴더 자체는 바꿀 수 없습니다", 403)
        self._check_not_busy(real)
        target = os.path.join(os.path.dirname(real), _valid_name(new_name))
        self._resolve(target, must_exist=False)
        if os.path.exists(target):
            raise FileError("같은 이름이 이미 있습니다", 409)
        os.rename(real, target)
        log.info("files: rename %s -> %s %s", real, target, who(client))
        return target

    def move(self, paths: List[str], dest: str, client: str = "") -> List[dict]:
        try:
            dest_real, _ = self._resolve(dest)
            if not os.path.isdir(dest_real):
                raise FileError("이동할 위치가 폴더가 아닙니다")
        except FileError as e:
            log.warning("files: move %d item(s) -> %s refused %s: %s", len(paths), dest, who(client), e)
            raise
        busy = self._busy_paths()
        results = []
        for p in paths:
            try:
                real, root = self._resolve(p)
                if real == root:
                    raise FileError("녹화 폴더 자체는 옮길 수 없습니다", 403)
                if dest_real == real or dest_real.startswith(real.rstrip("/") + "/"):
                    raise FileError("폴더를 자기 안으로 옮길 수 없습니다")
                self._check_not_busy(real, busy)
                target = os.path.join(dest_real, os.path.basename(real))
                if os.path.exists(target):
                    raise FileError(f"이동할 위치에 같은 이름이 있습니다: {os.path.basename(real)}", 409)
                if os.stat(real).st_dev != os.stat(dest_real).st_dev:
                    raise FileError("다른 디스크로는 이동할 수 없습니다 (전송 기능을 사용하세요)")
                os.rename(real, target)
                log.info("files: move %s -> %s %s", real, target, who(client))
                results.append({"path": p, "ok": True, "to": target})
            except (FileError, OSError) as e:
                log.warning("files: move %s -> %s refused %s: %s", p, dest, who(client), e)
                results.append({"path": p, "ok": False, "error": str(e)})
        return results

    def delete(self, paths: List[str], client: str = "") -> List[dict]:
        busy = self._busy_paths()
        results = []
        for p in paths:
            try:
                real, root = self._resolve(p)
                if real == root:
                    raise FileError("녹화 폴더 자체는 지울 수 없습니다", 403)
                self._check_not_busy(real, busy)
                if os.path.isdir(real) and not os.path.islink(real):
                    if any(True for _ in os.scandir(real)):
                        raise FileError(f"비어 있지 않은 폴더는 지울 수 없습니다: {os.path.basename(real)}", 409)
                    os.rmdir(real)
                else:
                    os.unlink(real)
                log.info("files: delete %s %s", real, who(client))
                results.append({"path": p, "ok": True})
            except (FileError, OSError) as e:
                log.warning("files: delete %s refused %s: %s", p, who(client), e)
                results.append({"path": p, "ok": False, "error": str(e)})
        return results

    def open_for_read(self, path: str) -> str:
        """Path of a regular file inside the roots, for HTTP (Range) playback."""
        real, _ = self._resolve(path)
        if not os.path.isfile(real):
            raise FileError("파일이 아닙니다", 404)
        return real

    def is_growing(self, real: str) -> bool:
        """Still being written: a channel's current recording, or changed within
        files.growing_hold_sec (e.g. a transfer target). Copy jobs write hidden part files."""
        return real in self._rec_paths() or self._growing(real)

    # ------------------------------------------------------------------ browse (folders only)
    @staticmethod
    def write_test(path: str) -> tuple:
        """Really create and delete a file: os.access() is meaningless for root on NFS
        (root_squash) and does not catch every read-only mount."""
        import tempfile
        try:
            with tempfile.NamedTemporaryFile(dir=path, prefix=".svcr_wtest_"):
                pass
            return True, ""
        except OSError as e:
            return False, e.strerror or str(e)

    @staticmethod
    def browse_dirs(path: str, check_write: bool = False) -> dict:
        """Folder picker for any path (used by settings and the gang target-path picker)."""
        path = os.path.abspath(path or "/")
        try:
            dirs = sorted(e.name for e in os.scandir(path) if e.is_dir(follow_symlinks=True)
                          and not e.name.startswith("."))
        except OSError as e:
            raise FileError(str(e))
        out = {"path": path, "parent": os.path.dirname(path) if path != "/" else None, "dirs": dirs}
        if check_write:
            out["writable"], out["write_error"] = FileManager.write_test(path)
        return out
