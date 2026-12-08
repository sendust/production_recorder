"""Configuration and persistent runtime state.

config.json  - operator-editable settings (Settings UI writes it through ConfigStore)
state.json   - runtime intent per channel (record/monitor/test/transfer) so a server
               restart resumes what was running.

Both files are written atomically (tmp + os.replace) under a lock, so concurrent
writers from different threads never interleave.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import tempfile
import threading
from typing import Any, Callable, Dict, List, Optional

from .codecs import CODECS, PRORES_PROFILES
from . import proxy as proxy_mod

log = logging.getLogger("svcr.config")


class ConfigError(ValueError):
    pass


DEFAULTS: Dict[str, Any] = {
    "server": {"name": "SVCR", "host": "0.0.0.0", "port": 8100},
    "mediamtx": {
        "rtsp_url": "rtsp://127.0.0.1:8554",
        "api_url": "http://127.0.0.1:9997",
        "whep_port": 8889,
        "path_prefix": "svcr_",
        "udp_host": "127.0.0.1",
        "udp_base_port": 25000,
    },
    "preview": {"enabled": True, "prefer_nvenc": True, "nvenc_max_sessions": 3, "height": 360},
    "recording": {
        "filename_template": "{prefix}{tag}{name}_{date}_{time}",
        "min_free_gb": 20,
        "transfer_method": "copy",
        "graceful_stop_sec": 20,
        # transfer switched on while a recording is already running has to catch up the
        # recorded part: cap that copy so it does not starve the recording disk
        "transfer_limit_mbps": 300,
        # NTP-synchronised record start (patched ffmpeg -wait_for_ntp): REC picks a start time
        # lead seconds ahead, rounded up to a multiple of align seconds
        "ntp_start": False,
        "ntp_lead_sec": 2.0,
        "ntp_align_sec": 1.0,
        # extra time ffmpeg may wait after the start time before capturing anyway (no frame
        # reached the start time: no signal, card not locked, clock jump); svcr passes
        # -wait_for_ntp_timeout = (start time - now) + this
        "ntp_timeout_sec": 3.0,
        # take numbering: file names get "_[N]" after the tag (or at {take}); N goes up by one
        # each time a recording is stopped and is reset to 1 with RESET TAKE (action take_reset)
        "take_enabled": True,
    },
    "watchdog": {
        "progress_timeout_sec": 8,
        "stagnation_timeout_sec": 10,
        "restart_hold_sec": 3,
        "max_backoff_sec": 120,
        # encoder slower than real time (CPU starved): restart when the measured speed stays
        # below slow_speed for slow_timeout_sec; reset the restart backoff once it has run
        # at real time for realtime_reset_sec
        "slow_speed": 0.97,
        "slow_timeout_sec": 20,
        "realtime_reset_sec": 60,
    },
    # batch_mode: "delayed" = channels start one after another (batch_stagger_ms apart) to spread
    # DeckLink init load; "synchronized" = all channels act at the same moment
    "control": {"batch_mode": "delayed", "batch_stagger_ms": 300, "osc_enabled": True, "osc_port": 9000},
    "sysinfo": {"interval_sec": 1.0, "history_sec": 600, "disk_interval_sec": 5},
    # sel_timeout_min: the shared Gang page selection is cleared after this many minutes without
    #   a change (0 = never)
    "gang": {"hosts": [], "sel_timeout_min": 30},
    # file explorer favourites (lower pane): [{"name": "NAS", "path": "/mnt/nas"}]
    # copy_limit_mbps: explorer copy speed cap (0 = unlimited)
    # growing_hold_sec: a file that grew / changed within this many seconds is "being written"
    #   (REC / 수신중 mark, open-end playback, protected from move/delete)
    # usb_mount_base: USB volumes mounted from the Media browser go to <base>/<label>
    "files": {"favorites": [], "copy_limit_mbps": 0, "growing_hold_sec": 10, "usb_mount_base": "/media/svcr"},
    # proxy encoder (per channel switch channels[].proxy): low-res H.264 + catalog JPEGs
    "proxy": dict(proxy_mod.PROXY_DEFAULTS),
    "channels": [],
}

CHANNEL_DEFAULTS: Dict[str, Any] = {
    "id": 0,
    "name": "",
    "enabled": True,
    "device": "",
    "format_code": "Hi59",
    "input_extra": "",
    "audio_depth": 16,          # DeckLink audio capture bit depth: 16 | 32
    "codec": "xdcam50",
    "prores_profile": "hq",
    "rec_path": "/tmp/svcr_rec",
    "target_path": "",
    "prefix": "",
    "segment_enabled": True,
    "segment_minutes": 60,
    "fragmented": False,        # MP4/MOV only: fragmented file survives a crash
    "proxy": False,             # MXF only: proxy encoder (see the "proxy" section)
    "preview_port": 0,
}

# the file explorer runs as root: never let a favourite expose the system itself
FAVORITE_DENY = ("/bin", "/boot", "/dev", "/etc", "/lib", "/lib32", "/lib64", "/proc", "/root",
                 "/run", "/sbin", "/snap", "/sys", "/usr", "/var")

GANG_HOST_DEFAULTS = {"id": "", "label": "", "url": "", "channels": None}


def _merge(defaults: dict, value: dict) -> dict:
    out = copy.deepcopy(defaults)
    for k, v in (value or {}).items():
        if isinstance(out.get(k), dict) and isinstance(v, dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def normalize(raw: dict) -> dict:
    """Fill defaults, coerce types and validate. Raises ConfigError with a readable message."""
    cfg = _merge(DEFAULTS, raw or {})
    cfg["channels"] = [_merge(CHANNEL_DEFAULTS, c) for c in (raw or {}).get("channels", [])]
    cfg["gang"]["hosts"] = [_merge(GANG_HOST_DEFAULTS, h) for h in cfg["gang"].get("hosts", [])]

    errors: List[str] = []
    ids, devices = set(), {}
    for idx, ch in enumerate(cfg["channels"]):
        where = f"channels[{idx}]"
        try:
            ch["id"] = int(ch["id"])
        except (TypeError, ValueError):
            errors.append(f"{where}: id must be an integer")
            continue
        if ch["id"] <= 0:
            errors.append(f"{where}: id must be > 0")
        if ch["id"] in ids:
            errors.append(f"{where}: duplicate channel id {ch['id']}")
        ids.add(ch["id"])
        ch["name"] = str(ch["name"] or f"CH{ch['id']}").strip()
        ch["enabled"] = bool(ch["enabled"])
        ch["segment_enabled"] = bool(ch["segment_enabled"])
        ch["fragmented"] = bool(ch["fragmented"])
        ch["proxy"] = bool(ch["proxy"])
        try:
            ch["audio_depth"] = int(ch["audio_depth"])
        except (TypeError, ValueError):
            ch["audio_depth"] = 0
        if ch["audio_depth"] not in (16, 32):
            errors.append(f"{where} ({ch['name']}): audio_depth must be 16 or 32")
        if ch["codec"] not in CODECS:
            errors.append(f"{where} ({ch['name']}): unknown codec '{ch['codec']}'")
        if ch["prores_profile"] not in PRORES_PROFILES:
            errors.append(f"{where} ({ch['name']}): prores_profile must be one of {list(PRORES_PROFILES)}")
        try:
            ch["segment_minutes"] = float(ch["segment_minutes"])
            if ch["segment_minutes"] <= 0:
                raise ValueError
        except (TypeError, ValueError):
            errors.append(f"{where} ({ch['name']}): segment_minutes must be > 0")
        if not str(ch["rec_path"]).startswith("/"):
            errors.append(f"{where} ({ch['name']}): rec_path must be an absolute path")
        if ch["target_path"] and not str(ch["target_path"]).startswith("/"):
            errors.append(f"{where} ({ch['name']}): target_path must be an absolute path or empty")
        if ch["enabled"] and ch["device"]:
            other = devices.get(ch["device"])
            if other is not None:
                errors.append(f"{where} ({ch['name']}): DeckLink '{ch['device']}' already used by channel {other}")
            devices[ch["device"]] = ch["id"]

    # Assign stable preview UDP port blocks (5 ports each) to channels that have none.
    base = int(cfg["mediamtx"]["udp_base_port"])
    used = {c["preview_port"] for c in cfg["channels"] if c.get("preview_port")}
    for ch in cfg["channels"]:
        if not ch.get("preview_port"):
            port = base
            while port in used:
                port += 10
            ch["preview_port"] = port
            used.add(port)
    if len(used) != len(cfg["channels"]):
        errors.append("preview_port collision between channels")

    if cfg["control"].get("batch_mode") not in ("synchronized", "delayed"):
        errors.append("control.batch_mode must be 'synchronized' or 'delayed'")

    if cfg["recording"].get("transfer_method") not in ("copy", "bmx"):
        errors.append("recording.transfer_method must be 'copy' (binary copy) or 'bmx' (bmxtranswrap)")

    try:
        cfg["recording"]["transfer_limit_mbps"] = float(cfg["recording"]["transfer_limit_mbps"])
        if cfg["recording"]["transfer_limit_mbps"] < 0:
            raise ValueError
    except (TypeError, ValueError):
        errors.append("recording.transfer_limit_mbps must be >= 0 (0 = unlimited)")

    r = cfg["recording"]
    r["ntp_start"] = bool(r.get("ntp_start"))
    r["take_enabled"] = bool(r.get("take_enabled", True))
    try:
        r["ntp_lead_sec"] = float(r.get("ntp_lead_sec"))
        if not 0.5 <= r["ntp_lead_sec"] <= 10:
            raise ValueError
    except (TypeError, ValueError):
        errors.append("recording.ntp_lead_sec must be between 0.5 and 10 seconds")
    try:
        r["ntp_align_sec"] = float(r.get("ntp_align_sec"))
        if not 0 <= r["ntp_align_sec"] <= 60:
            raise ValueError
    except (TypeError, ValueError):
        errors.append("recording.ntp_align_sec must be between 0 and 60 seconds (0 = no rounding)")
    try:
        r["ntp_timeout_sec"] = float(r.get("ntp_timeout_sec"))
        if not 0.5 <= r["ntp_timeout_sec"] <= 20:
            raise ValueError
    except (TypeError, ValueError):
        errors.append("recording.ntp_timeout_sec must be between 0.5 and 20 seconds")

    try:
        cfg["files"]["copy_limit_mbps"] = float(cfg["files"].get("copy_limit_mbps") or 0)
        if cfg["files"]["copy_limit_mbps"] < 0:
            raise ValueError
    except (TypeError, ValueError):
        errors.append("files.copy_limit_mbps must be >= 0 (0 = unlimited)")
    try:
        cfg["files"]["growing_hold_sec"] = float(cfg["files"].get("growing_hold_sec", 10))
        if not 2 <= cfg["files"]["growing_hold_sec"] <= 120:
            raise ValueError
    except (TypeError, ValueError):
        errors.append("files.growing_hold_sec must be between 2 and 120 seconds")
    base = os.path.normpath(str(cfg["files"].get("usb_mount_base") or "/media/svcr").strip())
    if not base.startswith("/") or base == "/" or any(base == d or base.startswith(d + "/") for d in FAVORITE_DENY):
        errors.append(f"files.usb_mount_base: '{base}' must be an absolute folder outside system folders (e.g. /media/svcr)")
    cfg["files"]["usb_mount_base"] = base

    cfg["proxy"] = proxy_mod.validate(cfg["proxy"], errors)

    favs = []
    for idx, f in enumerate(cfg["files"].get("favorites") or []):
        path = os.path.normpath(str((f or {}).get("path", "")).strip() or ".")
        if not path.startswith("/"):
            errors.append(f"files.favorites[{idx}]: path must be absolute")
            continue
        if path == "/" or any(path == d or path.startswith(d + "/") for d in FAVORITE_DENY):
            errors.append(f"files.favorites[{idx}]: system folder '{path}' cannot be a favourite")
            continue
        favs.append({"name": str(f.get("name") or os.path.basename(path) or path).strip(), "path": path})
    cfg["files"]["favorites"] = favs

    try:
        cfg["gang"]["sel_timeout_min"] = int(cfg["gang"].get("sel_timeout_min", 30))
        if not 0 <= cfg["gang"]["sel_timeout_min"] <= 1440:
            raise ValueError
    except (TypeError, ValueError):
        errors.append("gang.sel_timeout_min must be 0 (never) .. 1440 minutes")

    for idx, h in enumerate(cfg["gang"]["hosts"]):
        if not str(h.get("url", "")).startswith("http"):
            errors.append(f"gang.hosts[{idx}]: url must start with http:// or https://")
        h["url"] = str(h["url"]).rstrip("/")
        h["id"] = h.get("id") or h["url"]

    if errors:
        raise ConfigError("; ".join(errors))
    return cfg


def atomic_write_json(path: str, data: Any) -> None:
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class ConfigStore:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        self._cfg: dict = {}
        self.version = 0
        self._listeners: List[Callable[[dict], None]] = []

    def load(self) -> dict:
        with self._lock:
            raw = {}
            if os.path.exists(self.path):
                with open(self.path, encoding="utf-8") as f:
                    raw = json.load(f)
            else:
                log.warning("config %s not found, starting with defaults", self.path)
            self._cfg = normalize(raw)
            self.version += 1
            return copy.deepcopy(self._cfg)

    def get(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._cfg)

    def section(self, name: str) -> dict:
        with self._lock:
            return copy.deepcopy(self._cfg.get(name, {}))

    def channel(self, ch_id: int) -> Optional[dict]:
        with self._lock:
            for ch in self._cfg["channels"]:
                if ch["id"] == ch_id:
                    return copy.deepcopy(ch)
        return None

    def on_change(self, fn: Callable[[dict], None]) -> None:
        self._listeners.append(fn)

    def replace(self, new_raw: dict) -> dict:
        with self._lock:
            cfg = normalize(new_raw)
            atomic_write_json(self.path, cfg)
            self._cfg = cfg
            self.version += 1
            snapshot = copy.deepcopy(cfg)
        for fn in self._listeners:
            try:
                fn(snapshot)
            except Exception:
                log.exception("config listener failed")
        return snapshot

    def update(self, mutate: Callable[[dict], None]) -> dict:
        """Read-modify-write under the lock (no lost updates between threads)."""
        with self._lock:
            cfg = copy.deepcopy(self._cfg)
            mutate(cfg)
            return self.replace(cfg)


class StateStore:
    """Per-channel runtime intent persisted across restarts."""

    FIELDS = {"record": False, "monitor": False, "test": False, "transfer": False, "tag": "",
              "session_tag": "", "take": 1, "take_hold": False}

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._data: Dict[str, dict] = {}
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    self._data = json.load(f)
            except Exception:
                log.exception("state file unreadable, ignoring: %s", path)

    def get(self, ch_id: int) -> dict:
        with self._lock:
            return {**self.FIELDS, **self._data.get(str(ch_id), {})}

    def set(self, ch_id: int, **fields) -> None:
        with self._lock:
            cur = {**self.FIELDS, **self._data.get(str(ch_id), {})}
            new = {**cur, **{k: v for k, v in fields.items() if k in self.FIELDS}}
            if new == cur and str(ch_id) in self._data:
                return
            self._data[str(ch_id)] = new
            try:
                atomic_write_json(self.path, self._data)
            except Exception:
                log.exception("failed to save state file")

    def forget(self, ch_id: int) -> None:
        with self._lock:
            if self._data.pop(str(ch_id), None) is not None:
                atomic_write_json(self.path, self._data)
