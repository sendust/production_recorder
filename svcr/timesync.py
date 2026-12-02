"""System clock synchronisation (chrony): status, clock-source quality, managed settings.

Read side (works as any user):
  `chronyc -n -c tracking / sources / sourcestats`, polled every few seconds by one thread.
  serverstats / clients need chronyd's command socket = root (svcr2.service runs as root).

Write side (root only): svcr owns exactly two files and never edits anything else
  <sourcedir>/svcr.sources      server lines (clock sources entered in the web UI)
  <confdir>/svcr-server.conf    NTP server role: allow / local stratum (isolated networks)
"exclusive" renames the other *.sources files in the sourcedir to *.sources.svcr-off (and
back when turned off). Sources changes are applied with `chronyc reload sources`; server
role changes need a chrony restart (allow/local are read at start only).

Quality ("grade") of the host clock = how closely it follows its source:
  precision = |current offset| + RMS offset + std dev of the selected source
The root distance (root delay / 2 + root dispersion) is the bound against UTC; it is shown,
but hosts that follow the same LAN source agree far better than that bound.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import re
import socket
import struct
import subprocess
import threading
import time
from typing import Callable, Dict, List, Optional

log = logging.getLogger("svcr.timesync")

CHRONY_CONF = "/etc/chrony/chrony.conf"
SOURCES_FILE = "svcr.sources"
SERVER_FILE = "svcr-server.conf"
OFF_SUFFIX = ".svcr-off"
HEADER = "# managed by svcr (svcr2026_allnew) - edit in the web UI: 설정 > 시간 동기 (chrony)\n"

GRADES = {  # key: (label, css class)
    "excellent": ("우수", "ok"), "good": ("양호", "ok"), "fair": ("보통", "warn"),
    "poor": ("불량", "bad"), "unsync": ("미동기", "bad"), "local": ("로컬 기준", "ok"),
    "unknown": ("알 수 없음", "warn"),
}
# precision limits (ms) for excellent / good / fair; above = poor
LIMITS = (0.5, 2.0, 8.0)
SOURCE_STATES = {"*": "선택됨 (기준)", "+": "결합 (보조)", "-": "제외 (결합 안 함)",
                 "?": "연결 안 됨 / 확인 중", "x": "오류 (falseticker)", "~": "불안정 (변동 큼)"}
_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.:_-]{0,252}$")


def grade_of(ms: Optional[float]) -> str:
    if ms is None:
        return "unknown"
    for g, lim in zip(("excellent", "good", "fair"), LIMITS):
        if ms <= lim:
            return g
    return "poor"


def _f(v: str) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ chronyc CSV parsers
def parse_tracking(text: str) -> Optional[dict]:
    p = text.strip().split(",")
    if len(p) < 14:
        return None
    return {"ref_id": p[0], "ref_name": p[1], "stratum": int(_f(p[2]) or 0), "ref_time": _f(p[3]),
            "offset": _f(p[4]), "last_offset": _f(p[5]), "rms_offset": _f(p[6]),
            "freq_ppm": _f(p[7]), "resid_freq_ppm": _f(p[8]), "skew_ppm": _f(p[9]),
            "root_delay": _f(p[10]), "root_dispersion": _f(p[11]), "update_interval": _f(p[12]),
            "leap": p[13]}


def parse_sources(text: str) -> List[dict]:
    out = []
    for line in text.splitlines():
        p = line.strip().split(",")
        if len(p) < 10:
            continue
        try:
            reach = int(p[5], 8)
        except ValueError:
            reach = 0
        out.append({"mode": p[0], "state": p[1], "name": p[2], "stratum": int(_f(p[3]) or 0),
                    "poll": int(_f(p[4]) or 0), "reach": reach, "reach_ok": bin(reach).count("1"),
                    "last_rx": _f(p[6]), "offset": _f(p[7]), "measured": _f(p[8]), "error": _f(p[9])})
    return out


def parse_sourcestats(text: str) -> Dict[str, dict]:
    out = {}
    for line in text.splitlines():
        p = line.strip().split(",")
        if len(p) < 8:
            continue
        out[p[0]] = {"samples": int(_f(p[1]) or 0), "span": _f(p[3]), "freq_ppm": _f(p[4]),
                     "skew_ppm": _f(p[5]), "offset": _f(p[6]), "stddev": _f(p[7])}
    return out


def parse_clients(text: str) -> List[dict]:
    out = []
    for line in text.splitlines():
        p = line.strip().split(",")
        if len(p) < 6 or not (_f(p[1]) or 0):
            continue
        out.append({"host": p[0], "ntp_packets": int(_f(p[1]) or 0), "dropped": int(_f(p[2]) or 0),
                    "interval": _f(p[3]), "last_rx": _f(p[5])})
    return out


# ------------------------------------------------------------------ NTP port (UDP 123) check
NTP_PORT = 123


def parse_ss_udp(text: str, port: int = NTP_PORT) -> List[dict]:
    """`ss -H -ulnp` lines -> sockets bound to `port` ({addr, proc}). proc needs root."""
    out = []
    for line in text.splitlines():
        p = line.split()
        if len(p) < 4:
            continue
        local = p[3]
        addr, _, prt = local.rpartition(":")
        if prt != str(port):
            continue
        m = re.search(r'users:\(\("([^"]+)"', line)
        out.append({"addr": addr.strip("[]") or "*", "proc": m.group(1) if m else ""})
    return out


def _port_hit(text: str, port: int) -> bool:
    return bool(re.search(rf"(?<![\d.:/-]){port}(/udp)?(?![\d.])", text)) or (port == 123 and re.search(r"\bntp\b", text, re.I))


def parse_ufw_status(text: str, port: int = NTP_PORT) -> dict:
    """`ufw status verbose` -> {active, default_in, rules: [{to, action, frm}], open}"""
    active = bool(re.search(r"^Status:\s*active", text, re.M))
    m = re.search(r"^Default:\s*(\w+)\s*\(incoming\)", text, re.M)
    default_in = m.group(1).lower() if m else ""
    rules = []
    for line in text.splitlines():
        m = re.match(r"^(\S.*?)\s{2,}(ALLOW|DENY|REJECT|LIMIT)(?: IN)?\s{2,}(.*?)\s*$", line)
        if not m or m.group(1).startswith(("To", "--")):
            continue
        to = m.group(1).strip()
        any_port = to.split()[0] == "Anywhere"          # "Anywhere ALLOW IN 10.0.0.5": every port
        if "/tcp" in to or not (any_port or _port_hit(to, port)):
            continue
        rules.append({"to": to, "action": m.group(2), "frm": m.group(3)})
    allowed = [r for r in rules if r["action"] in ("ALLOW", "LIMIT")]
    if not active:
        state = None
    elif allowed:
        state = True
    elif any(r["action"] in ("DENY", "REJECT") for r in rules):
        state = False
    else:
        state = default_in == "allow"
    return {"active": active, "default_in": default_in, "rules": rules, "open": state}


def parse_nft_ruleset(text: str, port: int = NTP_PORT) -> dict:
    """`nft list ruleset` -> {filtering, open}: filtering = an input-hook chain that drops by
    policy or has drop/reject rules; open = no filtering, or an accept rule for the port."""
    filtering, accept = False, False
    chain, hook_in = [], False
    for line in text.splitlines():
        t = line.strip()
        if t.startswith("chain "):
            chain, hook_in = [], False
            continue
        if "hook input" in t:
            hook_in = True
            if "policy drop" in t:
                filtering = True
            continue
        if hook_in:
            if re.search(r"\b(drop|reject)\b", t):
                filtering = True
            if "accept" in t and re.search(rf"(udp|th) dport (\{{[^}}]*\b{port}\b[^}}]*\}}|{port}\b|ntp\b)", t):
                accept = True
    return {"filtering": filtering, "open": True if (not filtering or accept) else False}


def port_check(run: Callable[..., subprocess.CompletedProcess], port: int = NTP_PORT) -> dict:
    """Is UDP `port` usable from other hosts: a socket bound to it + what the firewall does."""
    import shutil

    def sh(*args: str) -> Optional[subprocess.CompletedProcess]:
        try:
            return run(list(args), timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return None

    res: dict = {"port": port, "listening": False, "binds": [], "firewall": {}}
    r = sh("ss", "-H", "-ulnp", f"sport = :{port}")
    if r is not None and r.returncode == 0:
        res["binds"] = parse_ss_udp(r.stdout, port)
        res["listening"] = bool(res["binds"])
    fw = {"tool": "", "active": False, "open": None, "detail": "", "rules": [], "hint": ""}
    if shutil.which("ufw"):
        r = sh("ufw", "status", "verbose")
        if r is None or r.returncode != 0:
            fw.update(tool="ufw", detail="ufw 상태 확인 실패 (root 필요)")
            res["firewall"] = fw
            return res
        u = parse_ufw_status(r.stdout, port)
        if u["active"]:
            fw.update(tool="ufw", active=True, open=u["open"], rules=u["rules"],
                      detail=f"ufw 활성 · 기본 수신 정책 {u['default_in'] or '?'}",
                      hint="" if u["open"] else f"sudo ufw allow {port}/udp  (대역 제한: sudo ufw allow from 10.0.0.0/24 to any port {port} proto udp)")
            res["firewall"] = fw
            return res
    if shutil.which("firewall-cmd"):
        r = sh("firewall-cmd", "--state")
        if r is not None and r.returncode == 0 and "running" in r.stdout:
            sv = sh("firewall-cmd", "--list-services")
            pt = sh("firewall-cmd", "--list-ports")
            txt = f"{sv.stdout if sv else ''} {pt.stdout if pt else ''}"
            ok = bool(re.search(r"\bntp\b", txt)) or f"{port}/udp" in txt
            fw.update(tool="firewalld", active=True, open=ok, detail=f"firewalld 실행 중 · {txt.strip() or '허용 없음'}",
                      hint="" if ok else "sudo firewall-cmd --permanent --add-service=ntp && sudo firewall-cmd --reload")
            res["firewall"] = fw
            return res
    if shutil.which("nft"):
        r = sh("nft", "list", "ruleset")
        if r is None or r.returncode != 0:
            fw.update(tool="nftables", detail="방화벽 규칙 확인 실패 (root 필요)")
        else:
            n = parse_nft_ruleset(r.stdout, port)
            fw.update(tool="nftables", active=n["filtering"], open=n["open"],
                      detail="입력 필터 규칙 있음" if n["filtering"] else "방화벽 없음 (입력 필터 규칙 없음)",
                      hint="" if n["open"] else f"nftables 입력 체인에 udp dport {port} accept 추가 필요")
    else:
        fw.update(detail="방화벽 도구 없음")
    res["firewall"] = fw
    return res


def summarize(tracking: Optional[dict], sources: List[dict], stats: Dict[str, dict],
              running: bool, now: Optional[float] = None) -> dict:
    """Compact clock quality used by the main page, gang hosts and the timesync page."""
    now = now or time.time()
    if not running or tracking is None:
        return {"grade": "unknown", "label": GRADES["unknown"][0], "cls": GRADES["unknown"][1],
                "running": running, "synced": None,
                "text": "chrony 응답 없음" if not running else "상태 알 수 없음"}
    sel = next((s for s in sources if s["state"] == "*"), None)
    sd = (stats.get(sel["name"]) or {}).get("stddev") if sel else None
    off, rms = abs(tracking["offset"] or 0), tracking["rms_offset"] or 0
    precision_ms = (off + rms + (sd or 0)) * 1000
    root_ms = ((tracking["root_delay"] or 0) / 2 + (tracking["root_dispersion"] or 0)) * 1000
    local = tracking["ref_id"].upper() == "7F7F0101" or tracking["ref_name"].upper() == "LOCAL"
    unsync = tracking["leap"].lower().startswith("not") or tracking["stratum"] in (0, 16) \
        or (sel is None and not local)
    g = "unsync" if unsync else "local" if local else grade_of(precision_ms)
    src = "자체 시계 (local stratum)" if local else (sel["name"] if sel else tracking["ref_name"])
    age = now - tracking["ref_time"] if tracking.get("ref_time") else None
    text = ("동기화되지 않음" if g == "unsync" else
            f"{src} · 정밀도 ±{precision_ms:.2f} ms" if not local else
            f"{src} · stratum {tracking['stratum']}")
    return {"grade": g, "label": GRADES[g][0], "cls": GRADES[g][1], "running": True,
            "synced": not unsync, "source": src, "stratum": tracking["stratum"],
            "source_stratum": sel["stratum"] if sel and not local else None,
            "precision_ms": round(precision_ms, 3), "offset_ms": round((tracking["offset"] or 0) * 1000, 3),
            "rms_ms": round(rms * 1000, 3), "jitter_ms": round(sd * 1000, 3) if sd is not None else None,
            "root_dist_ms": round(root_ms, 3), "update_age": round(age, 1) if age is not None else None,
            "leap": tracking["leap"], "text": text}


def source_quality(s: dict, st: Optional[dict]) -> dict:
    """Grade one source line of `chronyc sources`."""
    if s["state"] in ("?", "x") or not s["reach"]:
        g = "unsync"
    else:
        ms = (abs(s["offset"] or 0) + ((st or {}).get("stddev") or 0)) * 1000
        g = grade_of(ms)
        if s["state"] == "~" and g in ("excellent", "good"):
            g = "fair"
    return {"grade": g, "label": GRADES[g][0], "cls": GRADES[g][1]}


# ------------------------------------------------------------------ SNTP probe
NTP_EPOCH = 2208988800


def _ts(b: bytes) -> float:
    sec, frac = struct.unpack("!II", b)
    return sec - NTP_EPOCH + frac / 2 ** 32


def sntp_probe(host: str, port: int = 123, timeout: float = 2.0) -> dict:
    """One NTP client exchange (no root needed): is `host` usable as a clock source?"""
    if not _HOST_RE.match(host or ""):
        raise ValueError("호스트 이름/IP 형식이 올바르지 않음")
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_DGRAM)
    fam, _, _, _, addr = infos[0]
    with socket.socket(fam, socket.SOCK_DGRAM) as sk:
        sk.settimeout(timeout)
        t1 = time.time()
        sec = int(t1) + NTP_EPOCH
        xmit = struct.pack("!II", sec, int((t1 % 1) * 2 ** 32))
        pkt = bytes([0x23]) + bytes(39) + xmit          # LI 0, version 4, mode 3 (client)
        sk.sendto(pkt, addr)
        data, _ = sk.recvfrom(512)
        t4 = time.time()
    if len(data) < 48:
        raise ValueError("NTP 응답이 너무 짧음")
    if data[24:32] != xmit:
        raise ValueError("NTP 응답이 요청과 맞지 않음 (origin timestamp)")
    li, mode, stratum = data[0] >> 6, data[0] & 7, data[1]
    t2, t3 = _ts(data[32:40]), _ts(data[40:48])
    rdelay = struct.unpack("!i", data[4:8])[0] / 65536
    rdisp = struct.unpack("!I", data[8:12])[0] / 65536
    refid = data[12:16]
    ref = refid.decode("ascii", "replace").strip("\0") if stratum <= 1 else socket.inet_ntoa(refid)
    offset, delay = ((t2 - t1) + (t3 - t4)) / 2, (t4 - t1) - (t3 - t2)
    ok = mode == 4 and li != 3 and 0 < stratum < 16
    return {"host": host, "address": addr[0], "ok": ok, "stratum": stratum, "leap": li, "ref": ref,
            "offset_ms": round(offset * 1000, 3), "delay_ms": round(delay * 1000, 3),
            "root_delay_ms": round(rdelay * 1000, 3), "root_disp_ms": round(rdisp * 1000, 3),
            "error": "" if ok else ("서버가 동기화되지 않음 (leap 3 / stratum 0·16)" if li == 3 or stratum in (0, 16)
                                    else f"예상치 못한 응답 (mode {mode})")}


# ------------------------------------------------------------------ managed settings
def validate(settings: dict) -> dict:
    """Normalise the editable settings; raises ValueError with a Korean message."""
    errs, srcs = [], []
    for i, s in enumerate(settings.get("sources") or []):
        host = str(s.get("host", "")).strip()
        if not host:
            continue
        if not _HOST_RE.match(host):
            errs.append(f"소스 {i + 1}: '{host}' 는 올바른 호스트 이름/IP 가 아님")
            continue
        ent = {"host": host, "iburst": bool(s.get("iburst", True)), "prefer": bool(s.get("prefer", False))}
        for k in ("minpoll", "maxpoll"):
            v = s.get(k)
            if v in (None, ""):
                ent[k] = None
                continue
            try:
                v = int(v)
            except (TypeError, ValueError):
                errs.append(f"소스 {host}: {k} 는 정수")
                continue
            if not -6 <= v <= 24:
                errs.append(f"소스 {host}: {k} 범위 -6 ~ 24")
            ent[k] = v
        if ent.get("minpoll") is not None and ent.get("maxpoll") is not None and ent["minpoll"] > ent["maxpoll"]:
            errs.append(f"소스 {host}: minpoll 은 maxpoll 이하")
        srcs.append(ent)
    if len({s["host"] for s in srcs}) != len(srcs):
        errs.append("같은 소스가 두 번 있음")
    sv = settings.get("server") or {}
    allow = []
    for a in sv.get("allow") or []:
        a = str(a).strip()
        if not a:
            continue
        if a.lower() == "all":
            allow.append("all")
            continue
        try:
            allow.append(str(ipaddress.ip_network(a, strict=False)))
        except ValueError:
            errs.append(f"허용 대역 '{a}' 이 올바르지 않음 (예: 10.10.108.0/24, 10.10.108.5, all)")
    try:
        stratum = int(sv.get("local_stratum", 10))
        if not 1 <= stratum <= 15:
            raise ValueError
    except (TypeError, ValueError):
        errs.append("local stratum 은 1 ~ 15")
        stratum = 10
    server = {"enabled": bool(sv.get("enabled")), "allow": allow, "local": bool(sv.get("local")),
              "local_stratum": stratum, "orphan": bool(sv.get("orphan", True))}
    if server["enabled"] and not allow:
        errs.append("NTP 서버 역할을 켜려면 허용 대역이 하나 이상 필요")
    if errs:
        raise ValueError("; ".join(errs))
    return {"sources": srcs, "exclusive": bool(settings.get("exclusive")), "server": server}


def render_sources(settings: dict) -> str:
    lines = [HEADER]
    for s in settings["sources"]:
        opts = (["iburst"] if s["iburst"] else []) + (["prefer"] if s["prefer"] else [])
        for k in ("minpoll", "maxpoll"):
            if s.get(k) is not None:
                opts += [k, str(s[k])]
        lines.append(" ".join(["server", s["host"]] + opts) + "\n")
    return "".join(lines)


def render_server(settings: dict) -> str:
    sv = settings["server"]
    if not sv["enabled"] and not sv["local"]:
        return ""
    lines = [HEADER]
    if sv["enabled"]:
        lines += [f"allow {a}\n" for a in sv["allow"]]
    if sv["local"]:
        lines.append(f"local stratum {sv['local_stratum']}" + (" orphan" if sv["orphan"] else "") + "\n")
    return "".join(lines)


def parse_managed(sources_text: str, server_text: str) -> dict:
    srcs = []
    for line in sources_text.splitlines():
        p = line.split("#", 1)[0].split()
        if len(p) < 2 or p[0] != "server":
            continue
        ent = {"host": p[1], "iburst": "iburst" in p, "prefer": "prefer" in p, "minpoll": None, "maxpoll": None}
        for k in ("minpoll", "maxpoll"):
            if k in p and p.index(k) + 1 < len(p):
                ent[k] = int(_f(p[p.index(k) + 1]) or 0)
        srcs.append(ent)
    server = {"enabled": False, "allow": [], "local": False, "local_stratum": 10, "orphan": True}
    for line in server_text.splitlines():
        p = line.split("#", 1)[0].split()
        if not p:
            continue
        if p[0] == "allow":
            server["enabled"] = True
            server["allow"].append(p[1] if len(p) > 1 else "all")
        elif p[0] == "local":
            server["local"] = True
            server["orphan"] = "orphan" in p
            if "stratum" in p and p.index("stratum") + 1 < len(p):
                server["local_stratum"] = int(_f(p[p.index("stratum") + 1]) or 10)
    return {"sources": srcs, "server": server}


# ------------------------------------------------------------------ service
class TimeSync(threading.Thread):
    def __init__(self, engine=None, conf: str = CHRONY_CONF, interval: float = 5.0,
                 run: Optional[Callable[..., subprocess.CompletedProcess]] = None):
        super().__init__(name="timesync", daemon=True)
        self.engine, self.conf, self.interval = engine, conf, interval
        self._run = run or (lambda args, timeout=5: subprocess.run(
            args, capture_output=True, text=True, timeout=timeout))
        self._halt = threading.Event()
        self._lock = threading.Lock()
        self.summary: dict = summarize(None, [], {}, False)
        self.raw: dict = {"tracking": None, "sources": [], "stats": {}, "running": False}
        self._port: dict = {}
        self._port_t = -1e9

    # -------------------------------------------------- polling
    def stop(self) -> None:
        self._halt.set()

    def _configured_hosts(self, settings: dict, others: List[dict]) -> List[str]:
        return [s["host"] for s in settings["sources"]] + \
            [o["line"].split()[1] for o in others if len(o["line"].split()) > 1]

    def run(self) -> None:
        try:
            self.host_names(self._configured_hosts(self.settings(), self.other_sources()))
        except Exception:
            pass
        while True:
            try:
                self.refresh()
            except Exception:
                log.exception("chrony poll failed")
            if self._halt.wait(self.interval):
                return

    def _chronyc(self, *args: str) -> Optional[str]:
        try:
            r = self._run(["chronyc", "-n", "-c", *args], timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return r.stdout if r.returncode == 0 else None

    def refresh(self) -> dict:
        tr_txt = self._chronyc("tracking")
        tracking = parse_tracking(tr_txt) if tr_txt else None
        sources = parse_sources(self._chronyc("sources") or "") if tracking else []
        stats = parse_sourcestats(self._chronyc("sourcestats") or "") if tracking else {}
        band = lambda s: s["grade"] if s["grade"] in ("unsync", "unknown") else s["cls"]
        prev = band(self.summary)
        self.raw = {"tracking": tracking, "sources": sources, "stats": stats, "running": tracking is not None}
        self.summary = summarize(tracking, sources, stats, tracking is not None)
        ip = self.summary.get("source")
        if ip in self._names:       # chronyc -n shows addresses; prefer the configured name
            self.summary.update(source=self._names[ip], source_ip=ip,
                                text=self.summary["text"].replace(ip, self._names[ip], 1))
        if band(self.summary) != prev:     # log band changes only (ok / warn / bad / unsync)
            (log.warning if band(self.summary) in ("unsync", "bad", "unknown") else log.info)(
                "system clock: %s (%s)", self.summary["label"], self.summary.get("text", ""))
        return self.summary

    # -------------------------------------------------- chrony files
    def dirs(self) -> dict:
        """sourcedir / confdir from chrony.conf (first entries under /etc)."""
        out = {"sourcedir": None, "confdir": None}
        try:
            with open(self.conf, encoding="utf-8") as f:
                for line in f:
                    p = line.split("#", 1)[0].split()
                    if len(p) >= 2 and p[0] in out and out[p[0]] is None and not p[1].startswith("/run"):
                        out[p[0]] = p[1]
        except OSError:
            pass
        return out

    @staticmethod
    def _read(path: Optional[str]) -> str:
        if not path:
            return ""
        try:
            with open(path, encoding="utf-8") as f:
                return f.read()
        except OSError:
            return ""

    def paths(self) -> dict:
        d = self.dirs()
        return {"sources": os.path.join(d["sourcedir"], SOURCES_FILE) if d["sourcedir"] else None,
                "server": os.path.join(d["confdir"], SERVER_FILE) if d["confdir"] else None, **d}

    def settings(self) -> dict:
        p = self.paths()
        s = parse_managed(self._read(p["sources"]), self._read(p["server"]))
        s["exclusive"] = bool(p["sourcedir"]) and any(
            n.endswith(".sources" + OFF_SUFFIX) for n in self._ls(p["sourcedir"]))
        return s

    @staticmethod
    def _ls(d: Optional[str]) -> List[str]:
        try:
            return sorted(os.listdir(d)) if d else []
        except OSError:
            return []

    def other_sources(self) -> List[dict]:
        """server/pool/peer/refclock lines svcr does not manage (shown read-only)."""
        p = self.paths()
        files = [(self.conf, "conf")]
        files += [(os.path.join(p["confdir"], n), "conf") for n in self._ls(p["confdir"])
                  if n.endswith(".conf") and n != SERVER_FILE]
        files += [(os.path.join(p["sourcedir"], n), "sources") for n in self._ls(p["sourcedir"])
                  if (n.endswith(".sources") or n.endswith(".sources" + OFF_SUFFIX)) and n != SOURCES_FILE]
        out = []
        for path, kind in files:
            for line in self._read(path).splitlines():
                ln = line.split("#", 1)[0].strip()
                if ln.split()[:1] and ln.split()[0] in ("server", "pool", "peer", "refclock"):
                    out.append({"file": path, "line": ln, "kind": kind,
                                "disabled": path.endswith(OFF_SUFFIX)})
        return out

    @staticmethod
    def can_write() -> bool:
        return hasattr(os, "geteuid") and os.geteuid() == 0

    def _write(self, path: str, text: str) -> bool:
        """Atomic write; empty text removes the file. Returns True when the content changed."""
        old = self._read(path) if os.path.exists(path) else None
        if not text:
            if old is None:
                return False
            os.remove(path)
            return True
        if old == text:
            return False
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
        return True

    def apply(self, settings: dict) -> dict:
        s = validate(settings)
        if not self.can_write():
            raise PermissionError("chrony 설정 변경은 root 권한이 필요합니다 (svcr2.service 는 root 로 실행)")
        p = self.paths()
        if not p["sourcedir"]:
            raise RuntimeError(f"{self.conf} 에 sourcedir 가 없음 - 소스 파일을 둘 곳이 없습니다")
        if (s["server"]["enabled"] or s["server"]["local"]) and not p["confdir"]:
            raise RuntimeError(f"{self.conf} 에 confdir 가 없음 - 서버 설정 파일을 둘 곳이 없습니다")
        msgs = []
        src_changed = self._write(p["sources"], render_sources(s) if s["sources"] else "")
        for n in self._ls(p["sourcedir"]):
            full = os.path.join(p["sourcedir"], n)
            if s["exclusive"] and n.endswith(".sources") and n != SOURCES_FILE:
                os.replace(full, full + OFF_SUFFIX)
                msgs.append(f"{n} 끔")
                src_changed = True
            elif not s["exclusive"] and n.endswith(".sources" + OFF_SUFFIX):
                os.replace(full, full[: -len(OFF_SUFFIX)])
                msgs.append(f"{n[: -len(OFF_SUFFIX)]} 다시 켬")
                src_changed = True
        srv_changed = bool(p["server"]) and self._write(p["server"], render_server(s))
        restarted = False
        if srv_changed:
            r = self._run(["systemctl", "restart", "chrony"], timeout=20)
            if r.returncode != 0:
                r = self._run(["systemctl", "restart", "chronyd"], timeout=20)
            if r.returncode != 0:
                raise RuntimeError(f"chrony 재시작 실패: {(r.stderr or r.stdout).strip()[:300]}")
            restarted = True
            msgs.append("chrony 재시작 (서버 역할 변경)")
        elif src_changed:
            r = self._run(["chronyc", "reload", "sources"], timeout=10)
            if r.returncode != 0:
                raise RuntimeError(f"chronyc reload sources 실패: {(r.stderr or r.stdout).strip()[:300]}")
            msgs.append("chronyc reload sources")
        if src_changed or srv_changed:
            log.warning("chrony settings changed: sources=%s exclusive=%s server=%s (%s)",
                        [x["host"] for x in s["sources"]], s["exclusive"], s["server"], ", ".join(msgs))
            time.sleep(1.0)
            self.refresh()
        return {"changed": src_changed or srv_changed, "restarted": restarted, "messages": msgs}

    def makestep(self) -> str:
        if not self.can_write():
            raise PermissionError("chronyc makestep 은 root 권한이 필요합니다")
        r = self._run(["chronyc", "makestep"], timeout=10)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout).strip()[:300])
        log.warning("chronyc makestep (system clock stepped on request)")
        self.refresh()
        return r.stdout.strip()

    # -------------------------------------------------- full status for the page
    _names: Dict[str, str] = {}
    _names_t = 0.0

    def host_names(self, hosts: List[str]) -> Dict[str, str]:
        """IP -> configured host name (chronyc -n shows addresses). Resolved at most every 5 min."""
        if time.monotonic() - self._names_t > 300 or not set(hosts) <= set(self._names.values()):
            names = {}
            for h in hosts:
                try:
                    for info in socket.getaddrinfo(h, 123, type=socket.SOCK_DGRAM):
                        if info[4][0] != h:
                            names[info[4][0]] = h
                except OSError:
                    pass
            TimeSync._names, TimeSync._names_t = names, time.monotonic()
        return self._names

    def status(self) -> dict:
        settings, others = self.settings(), self.other_sources()
        names = self.host_names(self._configured_hosts(settings, others))
        self.refresh()
        raw = self.raw
        srcs = []
        for s in raw["sources"]:
            st = raw["stats"].get(s["name"])
            srcs.append({**s, "host": names.get(s["name"], ""), "state_text": SOURCE_STATES.get(s["state"], s["state"]),
                         "stddev": (st or {}).get("stddev"), "samples": (st or {}).get("samples"),
                         "quality": source_quality(s, st)})
        server = {"stats": None, "clients": None, "note": ""}
        if raw["running"]:
            ss = self._chronyc("serverstats")
            if ss is None:
                server["note"] = "클라이언트 목록은 root 권한 필요 (chronyc 501 Not authorised)"
            else:
                p = ss.strip().split(",")
                server["stats"] = {"ntp_received": int(_f(p[0]) or 0), "ntp_dropped": int(_f(p[1]) or 0)}
                server["clients"] = parse_clients(self._chronyc("clients") or "")
        sync = None
        try:
            r = self._run(["timedatectl", "show", "-p", "NTPSynchronized", "-p", "Timezone"], timeout=3)
            if r.returncode == 0:
                kv = dict(ln.split("=", 1) for ln in r.stdout.splitlines() if "=" in ln)
                sync = {"ntp_synchronized": {"yes": True, "no": False}.get(kv.get("NTPSynchronized")),
                        "timezone": kv.get("Timezone", "")}
        except (OSError, subprocess.TimeoutExpired):
            pass
        # UDP 123: bound socket + firewall, cached (subprocesses; the page polls every 3 s)
        if time.monotonic() - self._port_t > 10:
            self._port, self._port_t = port_check(self._run), time.monotonic()
        server["port"] = self._port
        return {"summary": self.summary, "tracking": raw["tracking"], "sources": srcs, "server": server,
                "timedatectl": sync, "settings": settings, "other_sources": others, "names": names,
                "paths": self.paths(), "can_write": self.can_write(), "grades": GRADES,
                "limits_ms": LIMITS, "now": time.time()}
