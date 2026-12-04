"""Removable USB storage for the Media browser: find, mount (read-write) and unmount.

Supported filesystems: FAT (vfat), exFAT, NTFS (kernel ntfs3, else ntfs-3g), HFS+ / HFS.

SAN safety — a SAN host can expose hundreds of block devices (LUNs, multipath maps):
- discovery reads only the /sys/block symlinks and keeps disks whose device path runs
  through a USB controller; nothing else is opened or probed (no blkid / lsblk over all disks)
- lsblk is then run with the USB disks named explicitly, with a timeout
- caps: MAX_DISKS USB disks, MAX_PARTS partitions per disk
- scans happen only on demand (API call), are cached and serialised by one lock
- mount / unmount requests are checked against a fresh scan: a device that is not a USB
  partition (SAN LUN, system disk, md/LVM member) is refused whatever the client sends

The server normally runs as root and calls mount/umount directly. Without root it falls back
to `udisksctl` (polkit decides; mount point chosen by udisks).
"""
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from typing import Callable, Dict, List, Optional

log = logging.getLogger("svcr.usb")

MAX_DISKS = 32
MAX_PARTS = 32
SCAN_TTL = 2.0
CMD_TIMEOUT = 20
DEFAULT_BASE = "/media/svcr"

FS_LABEL = {"vfat": "FAT32", "exfat": "exFAT", "ntfs": "NTFS", "ntfs3": "NTFS",
            "hfsplus": "HFS+", "hfs": "HFS"}
SUPPORTED = set(FS_LABEL)
_COMMON = "rw,nosuid,nodev,noexec,noatime"
_NAME_OK = re.compile(r"[^0-9A-Za-z가-힣._ -]+")


class UsbError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _unescape(s: str) -> str:
    """mountinfo escapes space, tab, newline and backslash as \\ooo."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)


def parse_mountinfo(text: str) -> List[dict]:
    """[{source, mountpoint, fstype, ro}] from /proc/self/mountinfo."""
    out = []
    for line in text.splitlines():
        left, sep, right = line.partition(" - ")
        if not sep:
            continue
        a, b = left.split(), right.split()
        if len(a) < 6 or len(b) < 2:
            continue
        opts = set(a[5].split(","))
        out.append({"source": _unescape(b[1]), "mountpoint": _unescape(a[4]), "fstype": b[0],
                    "ro": "ro" in opts})
    return out


def mount_options(fstype: str, uid: int, gid: int) -> List[tuple]:
    """Candidate (mount type, options) in order of preference for a filesystem."""
    own = f"uid={uid},gid={gid},umask=000"
    if fstype == "vfat":
        return [("vfat", f"{_COMMON},{own},utf8=1,shortname=mixed,flush")]
    if fstype == "exfat":
        return [("exfat", f"{_COMMON},{own},iocharset=utf8")]
    if fstype in ("ntfs", "ntfs3"):
        return [("ntfs3", f"{_COMMON},{own},iocharset=utf8"),
                ("ntfs-3g", f"{_COMMON},{own},big_writes")]
    if fstype == "hfsplus":
        return [("hfsplus", f"{_COMMON},{own}")]
    if fstype == "hfs":
        return [("hfs", f"{_COMMON},{own}")]
    return []


def safe_dirname(label: str, fallback: str) -> str:
    name = _NAME_OK.sub("_", (label or "").strip()).strip(" ._")[:48]
    return name or fallback


class UsbManager:
    def __init__(self, base_fn: Callable[[], str] = lambda: DEFAULT_BASE, sys_root: str = "/sys",
                 mountinfo: str = "/proc/self/mountinfo", runner=None, is_root: Optional[bool] = None):
        self.base_fn = base_fn
        self.sys_root = sys_root
        self.mountinfo = mountinfo
        self.run = runner or self._run
        self.is_root = os.geteuid() == 0 if is_root is None else is_root
        self._lock = threading.Lock()      # one scan / mount / unmount at a time
        self._disks_t = 0.0
        self._disks: List[str] = []
        self._scan_t = 0.0
        self._scan: Optional[dict] = None
        self.ours: Dict[str, str] = {}     # mountpoint -> device, mounted by this server

    @staticmethod
    def _run(cmd: List[str], timeout: float = CMD_TIMEOUT):
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)

    # ------------------------------------------------------------------ discovery
    def usb_disks(self) -> List[str]:
        """Names of whole disks attached through USB (sysfs symlinks only, cached)."""
        now = time.monotonic()
        if now - self._disks_t < SCAN_TTL:
            return self._disks
        out = []
        blk = os.path.join(self.sys_root, "block")
        try:
            names = sorted(os.listdir(blk))
        except OSError:
            names = []
        for n in names:
            if not n.startswith("sd"):       # USB mass storage (usb-storage / uas) is always sdX
                continue
            try:
                target = os.readlink(os.path.join(blk, n))
            except OSError:
                continue
            if "/usb" in target:
                out.append(n)
                if len(out) >= MAX_DISKS:
                    log.warning("usb: more than %d USB disks, ignoring the rest", MAX_DISKS)
                    break
        self._disks, self._disks_t = out, now
        return out

    def _mounts(self) -> List[dict]:
        try:
            with open(self.mountinfo, encoding="utf-8", errors="replace") as f:
                return parse_mountinfo(f.read())
        except OSError:
            return []

    def _holders(self, name: str) -> bool:
        try:
            return bool(os.listdir(os.path.join(self.sys_root, "class", "block", name, "holders")))
        except OSError:
            return False

    def scan(self, force: bool = False) -> dict:
        with self._lock:
            return self._scan_locked(force)

    def _scan_locked(self, force: bool = False) -> dict:
        now = time.monotonic()
        if not force and self._scan and now - self._scan_t < SCAN_TTL:
            return self._scan
        if force:
            self._disks_t = 0.0
        disks = self.usb_disks()
        mounts = self._mounts()
        by_dev: Dict[str, List[dict]] = {}
        for m in mounts:
            by_dev.setdefault(m["source"], []).append(m)
        devices = []
        if disks:
            cols = "NAME,PATH,SIZE,TYPE,FSTYPE,LABEL,UUID,VENDOR,MODEL,SERIAL,RO"
            try:
                r = self.run(["lsblk", "-J", "-b", "-o", cols] + [f"/dev/{d}" for d in disks], timeout=5)
                data = json.loads(r.stdout or "{}")
            except (OSError, subprocess.TimeoutExpired, ValueError) as e:
                log.warning("usb: lsblk failed: %s", e)
                data = {}
            for d in data.get("blockdevices") or []:
                devices.append(self._disk_entry(d, by_dev))
        base = self.base_fn()
        live = {p["dev"] for d in devices for p in d["parts"]}
        # mounted by us (or under our base) but the device is gone: pulled out without unmounting
        stale = [{"mountpoint": m["mountpoint"], "source": m["source"]} for m in mounts
                 if (m["mountpoint"] in self.ours or m["mountpoint"].startswith(base.rstrip("/") + "/"))
                 and m["source"] not in live]
        self._scan = {"devices": devices, "stale": stale, "base": base, "root": self.is_root,
                      "can_mount": self.is_root or bool(shutil.which("udisksctl")),
                      "limit": MAX_DISKS, "truncated": len(disks) >= MAX_DISKS}
        self._scan_t = now
        return self._scan

    def _disk_entry(self, d: dict, by_dev: Dict[str, List[dict]]) -> dict:
        kids = (d.get("children") or [])[:MAX_PARTS]
        parts = [self._part_entry(c, by_dev) for c in kids] if kids else [self._part_entry(d, by_dev)]
        return {"name": d.get("name"), "dev": d.get("path"), "size": int(d.get("size") or 0),
                "vendor": (d.get("vendor") or "").strip(), "model": (d.get("model") or "").strip(),
                "serial": (d.get("serial") or "").strip(), "parts": parts}

    def _part_entry(self, p: dict, by_dev: Dict[str, List[dict]]) -> dict:
        dev = p.get("path") or f"/dev/{p.get('name')}"
        fs = (p.get("fstype") or "").lower()
        ms = by_dev.get(dev, [])
        reason = ""
        if self._holders(p.get("name") or ""):
            reason = "RAID/LVM 구성원"
        elif not fs:
            reason = "파일시스템 없음"
        elif fs not in SUPPORTED:
            reason = f"{fs} 지원 안 함 (FAT32 / exFAT / NTFS / HFS+ 만)"
        mp = ms[0]["mountpoint"] if ms else ""
        return {"dev": dev, "name": p.get("name"), "size": int(p.get("size") or 0), "fstype": fs,
                "fs": FS_LABEL.get(fs, fs or "-"), "label": p.get("label") or "", "uuid": p.get("uuid") or "",
                "mounted": bool(ms), "mountpoint": mp, "ro": bool(ms and ms[0]["ro"]),
                "ours": mp in self.ours or mp.startswith(self.base_fn().rstrip("/") + "/"),
                "supported": not reason, "reason": reason}

    def mounted_volumes(self) -> List[dict]:
        """Mounted USB partitions (cheap: sysfs + mountinfo, no lsblk). For the Media browser roots."""
        disks = self.usb_disks()
        if not disks:
            return []
        out = []
        pat = re.compile(r"^/dev/(%s)\d*$" % "|".join(map(re.escape, disks)))
        for m in self._mounts():
            if pat.match(m["source"]) and m["mountpoint"] != "/":
                out.append({"dev": m["source"], "mountpoint": m["mountpoint"], "fstype": m["fstype"], "ro": m["ro"]})
        return out

    def _find(self, dev: str) -> dict:
        for d in self._scan_locked(force=True)["devices"]:
            for p in d["parts"]:
                if p["dev"] == dev:
                    return p
        raise UsbError(f"USB 장치가 아닙니다 (또는 분리됨): {dev}", 404)

    # ------------------------------------------------------------------ mount / unmount
    def mount(self, dev: str) -> dict:
        with self._lock:
            p = self._find(dev)
            if p["mounted"]:
                raise UsbError(f"이미 마운트됨: {p['mountpoint']}", 409)
            if not p["supported"]:
                raise UsbError(f"마운트할 수 없음: {p['reason']}")
            if not self.is_root:
                return self._udisks_mount(p)
            base = self.base_fn()
            name = safe_dirname(p["label"], p["name"])
            mp = os.path.join(base, name)
            i = 2
            while os.path.ismount(mp) or (os.path.exists(mp) and os.listdir(mp)):
                mp = os.path.join(base, f"{name}_{i}")
                i += 1
            os.makedirs(mp, exist_ok=True)
            errors = []
            for fstype, opts in mount_options(p["fstype"], os.getuid(), os.getgid()):
                if fstype == "ntfs-3g" and not shutil.which("ntfs-3g"):
                    continue
                r = self.run(["mount", "-t", fstype, "-o", opts, dev, mp])
                if r.returncode == 0:
                    self.ours[mp] = dev
                    self._scan = None
                    ro = self._is_ro(mp)
                    warn = ""
                    if ro:
                        warn = ("읽기 전용으로 마운트됨 — 저널링 HFS+ 는 리눅스에서 쓰기 불가 (macOS 에서 저널링 끄기)"
                                if p["fstype"] == "hfsplus" else "읽기 전용으로 마운트됨 (장치 쓰기 보호 또는 파일시스템 오류)")
                    log.info("usb: mounted %s (%s %s) at %s%s", dev, p["fs"], p["label"], mp, " READ-ONLY" if ro else "")
                    return {"dev": dev, "mountpoint": mp, "ro": ro, "warning": warn, "fs": p["fs"], "label": p["label"]}
                errors.append(f"{fstype}: {(r.stderr or r.stdout).strip()}")
            try:
                os.rmdir(mp)
            except OSError:
                pass
            msg = "; ".join(errors) or "지원하는 마운트 방법 없음"
            if p["fstype"] in ("ntfs", "ntfs3") and re.search(r"dirty|hibernat|unclean", msg, re.I):
                msg += " — Windows 에서 '안전하게 제거' 하지 않았거나 빠른 시작(최대 절전) 상태입니다. Windows 에서 chkdsk 후 다시 시도"
            raise UsbError(f"마운트 실패: {msg}", 500)

    def _udisks_mount(self, p: dict) -> dict:
        r = self.run(["udisksctl", "mount", "--no-user-interaction", "-b", p["dev"]])
        if r.returncode != 0:
            raise UsbError(f"마운트 실패 (root 아님, udisksctl): {(r.stderr or r.stdout).strip()}", 500)
        self._scan = None
        mp = ""
        m = re.search(r" at (.+?)\.?\s*$", r.stdout.strip())
        if m:
            mp = m.group(1)
        ro = bool(mp) and self._is_ro(mp)
        log.info("usb: mounted %s at %s (udisksctl)", p["dev"], mp)
        return {"dev": p["dev"], "mountpoint": mp, "ro": ro, "fs": p["fs"], "label": p["label"],
                "warning": "읽기 전용으로 마운트됨" if ro else ""}

    def _is_ro(self, mp: str) -> bool:
        return any(m["mountpoint"] == mp and m["ro"] for m in self._mounts())

    def unmount(self, mountpoint: str, check_busy: Callable[[str], Optional[str]] = lambda mp: None) -> dict:
        """Unmount a USB volume (or a stale svcr mount whose device was pulled out)."""
        with self._lock:
            scan = self._scan_locked(force=True)
            part = next((p for d in scan["devices"] for p in d["parts"] if p["mounted"] and p["mountpoint"] == mountpoint), None)
            stale = next((s for s in scan["stale"] if s["mountpoint"] == mountpoint), None)
            if not part and not stale:
                raise UsbError(f"USB 마운트가 아닙니다: {mountpoint}", 404)
            busy = check_busy(mountpoint)
            if busy:
                raise UsbError(f"사용 중이라 꺼낼 수 없습니다: {busy}", 409)
            if part:
                try:
                    os.sync()
                except OSError:
                    pass
            if not self.is_root:
                r = self.run(["udisksctl", "unmount", "--no-user-interaction", "-b", (part or stale)["dev" if part else "source"]])
            else:
                r = self.run(["umount", mountpoint] if part else ["umount", "-l", mountpoint])
            if r.returncode != 0:
                msg = (r.stderr or r.stdout).strip()
                if "busy" in msg.lower():
                    msg += " — 이 볼륨의 파일을 열고 있는 프로그램(재생, 공유 등)을 닫고 다시 시도"
                raise UsbError(f"꺼내기 실패: {msg}", 409 if "busy" in msg.lower() else 500)
            self.ours.pop(mountpoint, None)
            base = self.base_fn().rstrip("/") + "/"
            if mountpoint.startswith(base):
                try:
                    os.rmdir(mountpoint)
                except OSError:
                    pass
            self._scan = None
            log.info("usb: unmounted %s%s", mountpoint, " (device was already removed)" if stale else "")
            return {"mountpoint": mountpoint, "dev": part["dev"] if part else stale["source"], "stale": bool(stale)}
