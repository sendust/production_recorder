"""Low-overhead host monitor.

One sampling thread (default 1 s) using cheap psutil counters:
- CPU % / RAM: psutil (no subprocess)
- GPU: a single long-running `nvidia-smi -lms` process streams one CSV line per
  interval, read by its own thread (not one fork per sample)
- NIC: byte counter deltas
- Disk free: one probe thread per path, so a hung NFS mount only freezes its own
  value (shown as stale) and never the sampler
History is a fixed ring buffer; clients fetch it once and then get 1 sample per second via SSE.
"""
from __future__ import annotations

import collections
import logging
import os
import shutil
import subprocess
import threading
import time
from typing import Dict, List, Optional

import socket

import psutil

log = logging.getLogger("svcr.sysinfo")
_SKIP_NIC = ("lo", "docker", "veth", "br-", "virbr", "vnet", "tailscale")


class DiskProbe(threading.Thread):
    def __init__(self, path: str, interval: float):
        super().__init__(name=f"disk:{path}", daemon=True)
        self.path, self.interval = path, interval
        self.latest: dict = {"path": path, "ok": False, "ts": 0}
        self.active = True

    def run(self) -> None:
        while self.active:
            try:
                u = shutil.disk_usage(self.path)
                dev = os.stat(self.path).st_dev
                self.latest = {"path": self.path, "ok": True, "ts": time.time(), "dev": dev,
                               "total": u.total, "used": u.used, "free": u.free}
            except OSError as e:
                self.latest = {"path": self.path, "ok": False, "ts": time.time(), "error": str(e)}
            time.sleep(self.interval)


class GpuReader(threading.Thread):
    FIELDS = ("index", "name", "util", "enc", "mem_used", "mem_total", "temp", "sessions")

    def __init__(self, interval_ms: int):
        super().__init__(name="gpu-reader", daemon=True)
        self.interval_ms = interval_ms
        self.latest: Dict[int, dict] = {}
        self.available = shutil.which("nvidia-smi") is not None
        self.proc: Optional[subprocess.Popen] = None
        self.active = True

    def run(self) -> None:
        while self.active and self.available:
            try:
                self.proc = subprocess.Popen(
                    ["nvidia-smi", "--query-gpu=index,name,utilization.gpu,utilization.encoder,"
                     "memory.used,memory.total,temperature.gpu,encoder.stats.sessionCount",
                     "--format=csv,noheader,nounits", f"-lms={self.interval_ms}"],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
                for line in self.proc.stdout:
                    parts = [p.strip() for p in line.split(",")]
                    if len(parts) != len(self.FIELDS):
                        continue
                    rec = dict(zip(self.FIELDS, parts))
                    for k in ("index", "util", "enc", "mem_used", "mem_total", "temp", "sessions"):
                        try:
                            rec[k] = float(rec[k])
                        except ValueError:
                            rec[k] = None
                    rec["ts"] = time.time()
                    self.latest[int(rec["index"] or 0)] = rec
            except Exception as e:
                log.warning("nvidia-smi reader failed: %s", e)
            if self.active:
                time.sleep(30)

    def stop(self) -> None:
        self.active = False
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


class SysMonitor(threading.Thread):
    def __init__(self, engine):
        super().__init__(name="sysinfo", daemon=True)
        self.engine = engine
        cfg = engine.config.section("sysinfo")
        self.interval = float(cfg.get("interval_sec", 1.0))
        self.disk_interval = float(cfg.get("disk_interval_sec", 5))
        self.history: collections.deque = collections.deque(
            maxlen=max(10, int(cfg.get("history_sec", 600) / self.interval)))
        self.gpu = GpuReader(int(self.interval * 1000))
        self.disks: Dict[str, DiskProbe] = {}
        self._halt = threading.Event()
        self.latest: dict = {}

    def stop(self) -> None:
        self._halt.set()
        self.gpu.stop()
        for p in self.disks.values():
            p.active = False

    def run(self) -> None:
        self.gpu.start()
        psutil.cpu_percent(None)
        psutil.cpu_percent(None, percpu=True)
        prev_net, prev_t = psutil.net_io_counters(pernic=True), time.monotonic()
        nic_stats, nic_ips, nic_refresh = {}, {}, 0.0
        while not self._halt.wait(self.interval):
            try:
                now = time.monotonic()
                if now - nic_refresh > 10:
                    nic_stats = {n: s for n, s in psutil.net_if_stats().items()
                                 if s.isup and not n.startswith(_SKIP_NIC)}
                    nic_ips = {n: [a.address for a in addrs if a.family == socket.AF_INET]
                               for n, addrs in psutil.net_if_addrs().items()}
                    nic_refresh = now
                net = psutil.net_io_counters(pernic=True)
                dt = max(now - prev_t, 1e-3)
                nics = {}
                for n, st in nic_stats.items():
                    if n in net and n in prev_net:
                        nics[n] = {"rx": (net[n].bytes_recv - prev_net[n].bytes_recv) * 8 / dt,
                                   "tx": (net[n].bytes_sent - prev_net[n].bytes_sent) * 8 / dt,
                                   "speed": st.speed * 1e6 if st.speed else 0,
                                   "ipv4": nic_ips.get(n, [])}
                prev_net, prev_t = net, now
                vm = psutil.virtual_memory()
                gpus = [dict(g) for _, g in sorted(self.gpu.latest.items())
                        if time.time() - g["ts"] < 10]
                sample = {"t": time.time(), "cpu": psutil.cpu_percent(None),
                          "percpu": psutil.cpu_percent(None, percpu=True), "mem": vm.percent,
                          "mem_used": vm.total - vm.available, "mem_total": vm.total,
                          "load": os.getloadavg()[0], "cores": psutil.cpu_count(),
                          "gpus": gpus, "nics": nics, "clock": self.engine.timesync.summary}
                self.history.append({"t": round(sample["t"], 1), "cpu": sample["cpu"], "mem": sample["mem"],
                                     "gpu": gpus[0]["util"] if gpus else None,
                                     "enc": gpus[0]["enc"] if gpus else None,
                                     "net": {n: [round(v["rx"]), round(v["tx"])] for n, v in nics.items()}})
                sample["disks"] = self._disk_report()
                self.latest = sample
                self.engine.hub.publish("sysinfo", sample)
            except Exception:
                log.exception("sysinfo sample failed")

    # ------------------------------------------------------------------ disks
    def _sync_probes(self, paths: List[str]) -> None:
        for p in paths:
            if p not in self.disks:
                probe = DiskProbe(p, self.disk_interval)
                self.disks[p] = probe
                probe.start()
        for p in list(self.disks):
            if p not in paths:
                self.disks.pop(p).active = False

    def _disk_report(self) -> List[dict]:
        cfg = self.engine.config.get()
        chans = [c for c in cfg["channels"] if c["enabled"]]
        snaps = {s["id"]: s for s in self.engine.channels_snapshot()}
        paths = sorted({c["rec_path"] for c in chans} | {c["target_path"] for c in chans if c["target_path"]})
        self._sync_probes(paths)

        groups: Dict[object, dict] = {}
        for p in paths:
            d = self.disks[p].latest
            key = d.get("dev", p) if d.get("ok") else p
            g = groups.setdefault(key, {"paths": [], "roles": set(), "ok": d.get("ok"),
                                        "stale": time.time() - d.get("ts", 0) > self.disk_interval * 3 + 5,
                                        "free": d.get("free", 0), "total": d.get("total", 0),
                                        "error": d.get("error", ""), "rec_now": [], "all": [],
                                        "rec_paths": [], "target_paths": []})
            g["paths"].append(p)
        for c in chans:
            s = snaps.get(c["id"], {})
            mbps = s.get("nominal_mbps", 0) or 0
            recording = s.get("state") in ("RECORDING", "STARTING", "RETRY") and s.get("record")
            for key, g in groups.items():
                if c["rec_path"] in g["paths"]:
                    g["roles"].add("rec")
                    if c["rec_path"] not in g["rec_paths"]:
                        g["rec_paths"].append(c["rec_path"])
                    g["all"].append(mbps)
                    if recording:
                        g["rec_now"].append((c["name"], s.get("codec"), mbps))
                if c["target_path"] and c["target_path"] in g["paths"] and s.get("transfer_allowed"):
                    g["roles"].add("target")
                    if c["target_path"] not in g["target_paths"]:
                        g["target_paths"].append(c["target_path"])
                    if s.get("transfer"):
                        g["all"].append(mbps)
                        if recording:
                            g["rec_now"].append((c["name"], s.get("codec"), mbps))
        out = []
        for g in groups.values():
            rate_now = sum(m for _, _, m in g["rec_now"])
            rate_all = sum(g["all"])
            out.append({
                "paths": g["paths"], "roles": sorted(g["roles"]), "ok": g["ok"],
                "rec_paths": sorted(g["rec_paths"]), "target_paths": sorted(g["target_paths"]), "stale": g["stale"],
                "error": g["error"], "free": g["free"], "total": g["total"],
                "recording": [{"name": n, "codec": c, "mbps": m} for n, c, m in g["rec_now"]],
                "rate_mbps": rate_now,
                "est_sec": (g["free"] * 8 / (rate_now * 1e6)) if rate_now and g["ok"] else None,
                "est_all_sec": (g["free"] * 8 / (rate_all * 1e6)) if rate_all and g["ok"] else None,
                "channels_all": len(g["all"]),
            })
        return out

    def summary(self) -> dict:
        s = self.latest or {}
        return {k: s.get(k) for k in ("t", "cpu", "mem", "mem_used", "mem_total", "load", "gpus", "nics", "disks", "clock")}
