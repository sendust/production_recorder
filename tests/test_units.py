"""Fast unit tests (no ffmpeg, no network)."""
import os
from datetime import datetime

import pytest

from svcr.codecs import CODECS, get_profile
from svcr.config import ConfigError, normalize
from svcr.ffcmd import PreviewPlan, build_command, dropframe_timecode, render_basename
from svcr.osc import decode, encode
from svcr.scheduler import active_window, validate
from svcr.transfer.copy import mxf_partition_regions

CH = {"id": 3, "name": "CAM A", "prefix": "SBS", "device": "DeckLink Duo (1)", "format_code": "Hi59",
      "input_extra": ""}


def test_codec_extensions_and_transfer_rules():
    exp = {"xdcam50": ("mxf", True), "xdcamex": ("mp4", False), "prores_mov": ("mov", False),
           "prores_mxf": ("mxf", True), "mpeg2ts": ("ts", True)}
    for cid, (ext, xfer) in exp.items():
        p = get_profile(cid, "lt")
        assert (p.ext, p.transfer_allowed) == (ext, xfer), cid
    assert set(CODECS) == set(exp)
    assert get_profile("prores_mov", "lt").video_args[3] == "1"
    assert get_profile("prores_mov", "normal").video_args[3] == "2"
    assert get_profile("prores_mov", "hq").video_args[3] == "3"


def test_ts_has_two_quad_ac3_streams():
    cmd = build_command(CH, record=True, test=False, profile=get_profile("mpeg2ts"), output_path="/r/x.ts")
    fc = cmd[cmd.index("-filter_complex") + 1]
    assert fc.count("pan=quad") == 2
    assert cmd[cmd.index("-c:a") + 1] == "ac3"
    assert cmd.count("-map") == 3  # 1 video + 2 audio


def test_mxf_has_8_mono_pcm_tracks_and_timecode():
    cmd = build_command(CH, record=True, test=False, profile=get_profile("xdcam50"),
                        output_path="/r/%H.mxf", segmented=True, segment_sec=600, timecode="10:00:00;00")
    assert cmd.count("-map") == 9
    assert "pcm_s24le" in cmd and "-timecode" in cmd and "-increment_tc" in cmd
    assert cmd[cmd.index("-segment_format") + 1] == "mxf"
    assert cmd[cmd.index("-i") + 1] == "DeckLink Duo (1)"


def test_preview_outputs_are_udp_and_independent_of_record():
    plan = PreviewPlan("127.0.0.1", 25010, "libx264", 360)
    cmd = build_command(CH, record=False, test=True, profile=None, preview=plan)
    outs = [c for c in cmd if c.startswith("udp://")]
    assert outs == [f"udp://127.0.0.1:{25010 + i}?pkt_size=1316" for i in range(5)]
    assert "lavfi" in cmd and "rtsp" not in " ".join(cmd)
    assert "scale=640:360" in cmd[cmd.index("-filter_complex") + 1]


def test_render_basename():
    now = datetime(2026, 11, 26, 9, 5, 7)
    t = "{prefix}{tag}{name}_{date}_{time}"
    assert render_basename(t, CH, "", "H", "xdcam50", False, now) == "SBS_CAM A_20261126_090507"
    assert render_basename(t, CH, "뉴스 9", "H", "xdcam50", True, now) == "SBS_뉴스 9_CAM A_%Y%m%d_%H%M%S"
    assert render_basename(t, {**CH, "prefix": "50%"}, "", "H", "x", True, now).startswith("50%%_")
    assert "/" not in render_basename("{name}", {**CH, "name": "a/b"}, "", "H", "x", False, now)


def test_dropframe_timecode():
    assert dropframe_timecode(datetime(2026, 1, 1, 10, 1, 0, 0)) == "10:01:00;02"
    assert dropframe_timecode(datetime(2026, 1, 1, 10, 10, 0, 0)) == "10:10:00;00"
    assert dropframe_timecode(datetime(2026, 1, 1, 23, 59, 59, 990000)) == "23:59:59;29"


def test_config_validation():
    good = normalize({"channels": [{"id": 1, "device": "A"}, {"id": 2, "device": "B"}]})
    assert good["channels"][0]["preview_port"] != good["channels"][1]["preview_port"]
    with pytest.raises(ConfigError, match="already used"):
        normalize({"channels": [{"id": 1, "device": "A"}, {"id": 2, "device": "A"}]})
    with pytest.raises(ConfigError, match="duplicate"):
        normalize({"channels": [{"id": 1}, {"id": 1}]})
    with pytest.raises(ConfigError, match="unknown codec"):
        normalize({"channels": [{"id": 1, "codec": "h265"}]})
    # same device allowed when one of them is disabled
    normalize({"channels": [{"id": 1, "device": "A"}, {"id": 2, "device": "A", "enabled": False}]})


def test_osc_roundtrip_and_bundle():
    msg = encode("/svcr/ch/1/rec", 1, "tag", 0.5, True)
    assert decode(msg) == [("/svcr/ch/1/rec", [1, "tag", 0.5, True])]
    import struct
    bundle = b"#bundle\0" + b"\0" * 8 + struct.pack(">i", len(msg)) + msg
    assert decode(bundle)[0][0] == "/svcr/ch/1/rec"


def test_schedule_windows():
    e = validate({"channel": 1, "start": "23:00", "end": "01:00", "date": "2026-11-26"})
    assert active_window(e, datetime(2026, 11, 26, 23, 30))
    assert active_window(e, datetime(2026, 11, 27, 0, 30))
    assert not active_window(e, datetime(2026, 11, 27, 1, 0))
    w = validate({"channel": 1, "start": "09:00", "end": "10:00", "days": [3]})  # Thursday
    assert active_window(w, datetime(2026, 11, 26, 9, 30))   # 2026-11-26 is a Thursday
    assert not active_window(w, datetime(2026, 11, 27, 9, 30))


def test_mxf_rip_parser(tmp_path):
    import struct
    part = bytes.fromhex("060e2b34020501010d01020101020400") + bytes([0x83, 0, 0, 4]) + b"ABCD"
    body_off = 100
    data = bytearray(part + b"\0" * (body_off - len(part)))
    data += bytes.fromhex("060e2b34020501010d01020101030400") + bytes([0x04]) + b"WXYZ"
    entries = struct.pack(">IQ", 0, 0) + struct.pack(">IQ", 1, body_off)
    rip_len = 16 + 1 + len(entries) + 4
    data += bytes.fromhex("060e2b34020501010d01020101110100") + bytes([len(entries) + 4]) + entries
    data += struct.pack(">I", rip_len)
    p = tmp_path / "x.mxf"
    p.write_bytes(bytes(data))
    with open(p, "rb") as f:
        assert mxf_partition_regions(f, os.path.getsize(p)) == [(0, 24), (100, 21)]


def test_audio_depth_option():
    assert normalize({"channels": [{"id": 1}]})["channels"][0]["audio_depth"] == 16
    cmd = build_command({**CH, "audio_depth": 32}, record=True, test=False,
                        profile=get_profile("xdcam50"), output_path="/r/x.mxf")
    assert cmd[cmd.index("-audio_depth") + 1] == "32"
    with pytest.raises(ConfigError, match="audio_depth"):
        normalize({"channels": [{"id": 1, "audio_depth": 24}]})


def test_fragmented_only_for_mp4_mov():
    assert normalize({"channels": [{"id": 1}]})["channels"][0]["fragmented"] is False
    seg = build_command(CH, record=True, test=False, profile=get_profile("prores_mov"),
                        output_path="/r/%H.mov", segmented=True, fragmented=True)
    assert "movflags=+frag_keyframe+empty_moov+default_base_moof" in seg[seg.index("-segment_format_options") + 1]
    one = build_command(CH, record=True, test=False, profile=get_profile("xdcamex"),
                        output_path="/r/x.mp4", fragmented=True)
    assert "-movflags" in one
    off = build_command(CH, record=True, test=False, profile=get_profile("xdcamex"), output_path="/r/x.mp4")
    assert "-movflags" not in off
    mxf = build_command(CH, record=True, test=False, profile=get_profile("xdcam50"),
                        output_path="/r/x.mxf", fragmented=True)
    assert "-movflags" not in mxf and "-segment_format_options" not in mxf


def test_schedule_stop_only_and_validation():
    from svcr.scheduler import stop_time_for
    e = validate({"channel": 1, "end": "18:00", "date": "2026-11-26", "stop_only": True, "title": "x"})
    assert e["start"] == "18:00" and e["title"] == "" and e["transfer"] is None
    assert stop_time_for(e, datetime(2026, 11, 26).date()) == datetime(2026, 11, 26, 18, 0)
    assert not active_window(e, datetime(2026, 11, 26, 18, 0))   # never "records"
    with pytest.raises(ValueError):
        validate({"channel": 1, "start": "10:00", "end": "10:00", "date": "2026-11-26"})
    with pytest.raises(ValueError):
        validate({"channel": 1, "start": "10:00", "end": "11:00"})   # no date and no days


def test_batch_mode_validation():
    assert normalize({})["control"]["batch_mode"] == "delayed"
    assert normalize({"control": {"batch_mode": "synchronized"}})["control"]["batch_mode"] == "synchronized"
    with pytest.raises(ConfigError, match="batch_mode"):
        normalize({"control": {"batch_mode": "sometimes"}})


def test_wait_for_signal_option():
    # only passed when the (patched) ffmpeg supports it; an input option, so before -i
    cmd = build_command(CH, record=True, test=False, profile=get_profile("xdcam50"), output_path="/r/x.mxf")
    assert "-wait_for_signal" not in cmd
    cmd = build_command(CH, record=True, test=False, profile=get_profile("xdcam50"),
                        output_path="/r/x.mxf", wait_for_signal=2.0)
    i = cmd.index("-wait_for_signal")
    assert cmd[i + 1] == "2" and i < cmd.index("-i")
    # never for the lavfi test source
    cmd = build_command(CH, record=True, test=True, profile=get_profile("xdcam50"),
                        output_path="/r/x.mxf", wait_for_signal=2.0)
    assert "-wait_for_signal" not in cmd


def test_ntp_start_target_and_args():
    from datetime import datetime
    from svcr import ntpstart
    base = datetime(2026, 11, 29, 12, 0, 0, 300000).timestamp()
    t = ntpstart.target(base, 2.0, 1.0)                     # 12:00:02.3 -> 12:00:03.000
    assert ntpstart.fmt(t) == "12:00:03.000"
    assert ntpstart.fmt(ntpstart.target(base, 2.0, 0)) == "12:00:02.300"   # no rounding
    assert ntpstart.fmt(ntpstart.target(base, 2.0, 5.0)) == "12:00:05.000"
    # commands a few ms apart pick the same start
    assert ntpstart.target(base + 0.004, 2.0, 1.0) == t
    exact = datetime(2026, 11, 29, 12, 0, 1).timestamp()     # already on a boundary: kept
    assert ntpstart.target(exact - 2.0, 2.0, 1.0) == exact
    cmd = build_command(CH, record=True, test=False, profile=get_profile("xdcam50"), output_path="/r/x.mxf",
                        wait_for_ntp="12:00:03.000", ntp_timeout=4.5)
    i = cmd.index("-wait_for_ntp")
    assert cmd[i + 1] == "12:00:03.000" and cmd[cmd.index("-wait_for_ntp_timeout") + 1] == "4.5"
    assert i < cmd.index("-i")
    assert "-wait_for_ntp" not in build_command(CH, record=True, test=True, profile=get_profile("xdcam50"),
                                                output_path="/r/x.mxf", wait_for_ntp="12:00:03.000")
    assert "-wait_for_ntp" not in build_command(CH, record=True, test=False, profile=get_profile("xdcam50"),
                                                output_path="/r/x.mxf")
    assert normalize({"channels": [], "recording": {"ntp_start": True}})["recording"]["ntp_lead_sec"] == 2.0
    with pytest.raises(ConfigError, match="ntp_lead_sec"):
        normalize({"channels": [], "recording": {"ntp_lead_sec": 0.1}})
    assert normalize({"channels": []})["recording"]["ntp_timeout_sec"] == 3.0
    with pytest.raises(ConfigError, match="ntp_timeout_sec"):
        normalize({"channels": [], "recording": {"ntp_timeout_sec": 0}})


def test_mediamtx_paths_only_for_running_channels():
    """Preview paths exist only while the channel's ffmpeg runs (an idle udp source makes
    MediaMTX log "i/o timeout" every 10 s), and reachability uses the API, not an RTSP
    connect (which MediaMTX logs as "conn opened / closed: EOF")."""
    import json
    import threading
    import types
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from svcr import mediamtx

    paths, calls = {"other": "publisher"}, []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _reply(self, obj=None, code=200):
            body = json.dumps(obj or {}).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            calls.append(("GET", self.path))
            if self.path.startswith("/v3/config/paths/list"):
                return self._reply({"pageCount": 1, "items": [{"name": k, "source": v} for k, v in paths.items()]})
            self._reply({})

        def do_POST(self):
            n = self.path.rsplit("/", 1)[1]
            paths[n] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["source"]
            calls.append(("POST", n))
            self._reply()

        def do_DELETE(self):
            n = self.path.rsplit("/", 1)[1]
            calls.append(("DELETE", n))
            self._reply(code=200 if paths.pop(n, None) else 404)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        cfg = normalize({"mediamtx": {"api_url": f"http://127.0.0.1:{srv.server_port}",
                                      "rtsp_url": "rtsp://127.0.0.1:1"},   # RTSP port closed
                         "channels": [{"id": 1, "preview_port": 25000}, {"id": 2, "preview_port": 25010}]})
        ch1 = types.SimpleNamespace(id=1, proc=None, preview=None)
        ch2 = types.SimpleNamespace(id=2, proc=None, preview=None)
        eng = types.SimpleNamespace(config=types.SimpleNamespace(get=lambda: cfg), channels={1: ch1, 2: ch2})
        sync = mediamtx.MediaMTXSync(eng)
        sync._tick()
        assert sync.reachable and sync.api_ok                  # via the API although RTSP is closed
        assert set(paths) == {"other"}                         # idle channels: no paths
        sync.reset_channel(1)                                  # ffmpeg about to start
        assert set(paths) == {"other"} | {f"svcr_1_{s}" for s in mediamtx.STREAMS}
        sync._tick()                                           # starting (grace): kept
        assert "svcr_1_v" in paths
        ch1.proc, ch1.preview = object(), object()
        sync._launched.clear()
        sync._tick()                                           # running: kept
        assert "svcr_1_v" in paths and "svcr_2_v" not in paths
        ch1.proc = ch1.preview = None                          # stopped
        sync._tick()
        assert set(paths) == {"other"}                         # removed, foreign path untouched
        assert all(m in ("GET", "POST", "DELETE") for m, _ in calls)
    finally:
        srv.shutdown()


def test_timesync_parsers_grades_and_settings(tmp_path):
    import socket
    import struct
    import threading
    import time as _t
    from svcr import timesync as ts

    tr = ts.parse_tracking("1B609EFC,27.96.158.252,4,1795996247.8,-0.000035635,-0.000010081,"
                           "0.000606354,-8.037,0.001,0.327,0.009069270,0.002454940,519.5,Normal\n")
    src = ts.parse_sources("^,*,27.96.158.252,3,9,377,378,-0.000343521,-0.000353602,0.006304690\n"
                           "^,?,10.0.0.9,0,6,0,-,0,0,0\n")
    st = ts.parse_sourcestats("27.96.158.252,10,7,6701,0.001,0.308,0.000000212,0.000352135\n")
    assert src[0]["reach_ok"] == 8 and src[1]["reach"] == 0
    s = ts.summarize(tr, src, st, True, now=1795996250.0)
    assert s["grade"] == "good" and s["synced"] and 0.9 < s["precision_ms"] < 1.1
    assert abs(s["root_dist_ms"] - 6.99) < 0.01
    assert s["stratum"] == 4 and s["source_stratum"] == 3
    assert ts.source_quality(src[0], st[src[0]["name"]])["grade"] == "good"
    assert ts.source_quality(src[1], None)["grade"] == "unsync"
    # not synchronised / local reference / chrony down
    assert ts.summarize({**tr, "leap": "Not synchronised"}, src, st, True)["grade"] == "unsync"
    assert ts.summarize({**tr, "ref_id": "7F7F0101", "ref_name": "LOCAL"}, [], {}, True)["grade"] == "local"
    assert ts.summarize(None, [], {}, False)["grade"] == "unknown"
    assert [ts.grade_of(v) for v in (0.3, 1.5, 5, 20)] == ["excellent", "good", "fair", "poor"]

    # validation refuses config injection and bad networks
    for bad in ({"sources": [{"host": "1.2.3.4\nallow all"}]},
                {"sources": [{"host": "a", "minpoll": 8, "maxpoll": 4}]},
                {"server": {"enabled": True, "allow": ["10.0.0.0/33"]}},
                {"server": {"enabled": True, "allow": []}}):
        with pytest.raises(ValueError):
            ts.validate(bad)

    # chrony files: sources + server role written, other sources switched off and back on
    etc = tmp_path / "chrony"
    (etc / "sources.d").mkdir(parents=True)
    (etc / "conf.d").mkdir()
    (etc / "sources.d" / "kriss.sources").write_text("server time.kriss.re.kr iburst\n")
    conf = etc / "chrony.conf"
    conf.write_text(f"pool 2.ubuntu.pool.ntp.org iburst\nsourcedir /run/chrony-dhcp\n"
                    f"sourcedir {etc}/sources.d\nconfdir {etc}/conf.d\n")
    calls = []

    def run(args, timeout=5):
        calls.append(args)
        return __import__("subprocess").CompletedProcess(args, 0, "", "")

    t = ts.TimeSync(conf=str(conf), run=run)
    t.can_write = lambda: True
    want = {"sources": [{"host": "10.10.108.103", "iburst": True, "prefer": True, "minpoll": 4, "maxpoll": 6}],
            "exclusive": True,
            "server": {"enabled": True, "allow": ["10.10.108.0/24"], "local": True, "local_stratum": 8, "orphan": True}}
    r = t.apply(want)
    assert r["changed"] and r["restarted"] and ["systemctl", "restart", "chrony"] in calls
    assert (etc / "sources.d" / "svcr.sources").read_text().endswith(
        "server 10.10.108.103 iburst prefer minpoll 4 maxpoll 6\n")
    assert (etc / "conf.d" / "svcr-server.conf").read_text().endswith(
        "allow 10.10.108.0/24\nlocal stratum 8 orphan\n")
    assert not (etc / "sources.d" / "kriss.sources").exists()
    got = t.settings()
    assert got["sources"] == want["sources"] and got["exclusive"] and got["server"] == want["server"]
    others = t.other_sources()
    assert {o["line"] for o in others} == {"pool 2.ubuntu.pool.ntp.org iburst", "server time.kriss.re.kr iburst"}
    assert [o["disabled"] for o in others if "kriss" in o["line"]] == [True]
    # same settings again: nothing to do
    calls.clear()
    assert not t.apply(want)["changed"] and calls == []
    # back: no exclusive, no server role -> files restored/removed, sources reloaded (no restart)
    r = t.apply({**want, "exclusive": False, "server": {"enabled": False, "local": False}})
    assert r["restarted"] and (etc / "sources.d" / "kriss.sources").exists()
    assert not (etc / "conf.d" / "svcr-server.conf").exists()
    calls.clear()
    r = t.apply({"sources": [], "exclusive": False, "server": {}})
    assert not r["restarted"] and ["chronyc", "reload", "sources"] in calls
    assert not (etc / "sources.d" / "svcr.sources").exists()
    t.can_write = lambda: False
    with pytest.raises(PermissionError):
        t.apply(want)

    # SNTP probe against a tiny fake NTP server
    srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    srv.bind(("127.0.0.1", 0))

    def serve():
        data, addr = srv.recvfrom(512)
        now = _t.time() + ts.NTP_EPOCH
        stamp = struct.pack("!II", int(now), int((now % 1) * 2 ** 32))
        reply = bytes([0x24, 2, 6, 0xEC]) + struct.pack("!iI", 65, 131) + bytes([10, 0, 0, 1]) \
            + stamp + data[40:48] + stamp + stamp
        srv.sendto(reply, addr)

    th = threading.Thread(target=serve, daemon=True)
    th.start()
    p = ts.sntp_probe("127.0.0.1", port=srv.getsockname()[1])
    srv.close()
    assert p["ok"] and p["stratum"] == 2 and p["ref"] == "10.0.0.1" and abs(p["offset_ms"]) < 50


def test_proxy_encoder_follows_growing_mxf(tmp_path):
    import logging
    import shutil
    import subprocess
    import threading
    import time as _t
    from types import SimpleNamespace
    from svcr import proxy as px

    ff = shutil.which("ffmpeg")
    if not ff:
        pytest.skip("ffmpeg not installed")
    # 6 s 1080i-like MPEG-2 MXF with 8 mono PCM tracks and a hard cut at 3 s
    src_full = tmp_path / "full.mxf"
    audio = [a for i in range(8) for a in ("-f", "lavfi", "-i", f"sine=f={300 + 100 * i}:r=48000:d=6")]
    graph = ("color=c=red:s=1920x1080:r=30000/1001:d=3[a];color=c=blue:s=1920x1080:r=30000/1001:d=3[b];"
             "[a][b]concat=n=2:v=1:a=0,format=yuv422p[v]")
    r = subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-filter_complex", graph, *audio,
                        "-map", "[v]", *[x for i in range(8) for x in ("-map", f"{i}:a")],
                        "-c:v", "mpeg2video", "-b:v", "8M", "-g", "12", "-c:a", "pcm_s24le",
                        "-timecode", "10:00:00;00", "-f", "mxf", "-y", str(src_full)], capture_output=True)
    assert r.returncode == 0, r.stderr.decode()[-500:]

    cfg = px.validate({"interval_sec": 2, "scene_threshold": 0.3, "min_gap_sec": 0.5,
                       "height": 180, "catalog_height": 90}, [])
    errs = []
    px.validate({"audio_tracks": "0", "x264_preset": "slowest"}, errs)
    assert len(errs) == 2
    ctx = SimpleNamespace(ffmpeg=ff, config=SimpleNamespace(section=lambda name: cfg),
                          nvenc=SimpleNamespace(acquire=lambda k: False, release=lambda k: None))
    enc = px.ProxyEncoder("T1", 1, logging.getLogger("test.proxy"), ctx)

    rec = tmp_path / "rec"
    rec.mkdir()
    src = rec / "CH1_20261130_120000.mxf"
    data = src_full.read_bytes()

    def grow():   # the "recording": the file grows in pieces over ~1.5 s
        with open(src, "wb") as f:
            for i in range(0, len(data), len(data) // 15 + 1):
                f.write(data[i:i + len(data) // 15 + 1])
                f.flush()
                _t.sleep(0.1)

    th = threading.Thread(target=grow)
    th.start()
    _t.sleep(0.05)
    out_root = tmp_path / "target"
    enc.segment_opened(str(src), str(out_root))
    assert enc.has(str(src))
    th.join()
    enc.segment_closed(str(src))
    deadline = _t.time() + 60
    while enc.status()["active"] and _t.time() < deadline:
        _t.sleep(0.2)
    job = enc.status()["jobs"][-1]
    assert job["state"] == "done", job
    out = out_root / "CH1_20261130_120000"
    jpgs = sorted(p.name for p in out.glob("*.jpg"))
    # frame numbers: first frame, every 2 s (60 frames), the cut at frame 90 (3 s)
    assert jpgs[:2] == ["00000000.jpg", "00000060.jpg"] and "00000090.jpg" in jpgs, jpgs
    assert job["images"] == len(jpgs) and job["read"] == len(data)
    pr = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,height,channels,start_time:"
                         "format=duration", "-of", "json", str(out / "CH1_20261130_120000.mp4")],
                        capture_output=True, text=True)
    info = __import__("json").loads(pr.stdout)
    st = {s.get("codec_name"): s for s in info["streams"]}
    assert st["h264"]["height"] == 180 and st["aac"]["channels"] == 2
    assert float(st["h264"]["start_time"]) == 0.0
    assert abs(float(info["format"]["duration"]) - 6.0) < 0.2


def test_file_search_recursive_filters_and_confinement(tmp_path):
    import time
    from svcr.files import FileError, FileManager, name_matcher

    root = tmp_path / "rec"
    (root / "a" / "b").mkdir(parents=True)
    (root / ".hid").mkdir()
    for p in ("NEWS_0930.mxf", "a/news_1000.MXF", "a/b/sports.mov", "a/b/news_old.mxf", ".hid/news.mxf"):
        (root / p).write_bytes(b"x")
    old = time.time() - 3 * 86400
    os.utime(root / "a/b/news_old.mxf", (old, old))
    (root / "a" / "loop").symlink_to("/")          # never followed

    class Cfg:
        def get(self):
            return {"channels": [{"name": "c1", "rec_path": str(root)}]}

        def section(self, k):
            return {"favorites": []}

    class Eng:
        config, copier = Cfg(), None

        def channels_snapshot(self):
            return []

        def resolve_ids(self, ids):
            return []

    fm = FileManager(Eng())
    names = lambda r: sorted(e["name"] for e in r["entries"])
    assert names(fm.search(str(root), "news")) == ["NEWS_0930.mxf", "a/b/news_old.mxf", "a/news_1000.MXF"]
    assert names(fm.search(str(root), "news 09")) == ["NEWS_0930.mxf"]
    assert names(fm.search(str(root), "*.mov")) == ["a/b/sports.mov"]
    assert names(fm.search(str(root), "", ext="mxf")) == ["NEWS_0930.mxf", "a/b/news_old.mxf", "a/news_1000.MXF"]
    assert names(fm.search(str(root), "", kind="dir")) == ["a", "a/b"]
    assert names(fm.search(str(root), "news", since=time.time() - 86400)) == ["NEWS_0930.mxf", "a/news_1000.MXF"]
    assert names(fm.search(str(root / "a"), "news")) == ["b/news_old.mxf", "news_1000.MXF"]
    r = fm.search(str(root), "", limit=2)
    assert len(r["entries"]) == 2 and r["search"]["truncated"]
    with pytest.raises(FileError):
        fm.search("/etc", "passwd")
    m = name_matcher("ch? *.mxf")
    assert m("CH1.MXF") is False and name_matcher("ch* .mxf")("CH1_0930.mxf")


def test_ntp_port_check_parsers():
    from svcr import timesync as t
    ufw = """Status: active
Default: deny (incoming), allow (outgoing), deny (routed)

To                         Action      From
--                         ------      ----
22/tcp                     ALLOW IN    Anywhere
123/udp                    ALLOW IN    10.9.0.0/16
1234/udp                   ALLOW IN    Anywhere
"""
    u = t.parse_ufw_status(ufw)
    assert u["active"] and u["open"] is True and [r["to"] for r in u["rules"]] == ["123/udp"]
    u = t.parse_ufw_status(ufw.replace("123/udp ", "5000/udp"))
    assert u["open"] is False and not u["rules"]
    assert t.parse_ufw_status(ufw.replace("deny (incoming)", "allow (incoming)").replace("123/udp ", "5000/udp"))["open"] is True
    assert t.parse_ufw_status("Status: inactive\n")["open"] is None
    assert t.parse_ufw_status(ufw.replace("123/udp ", "Anywhere"))["open"] is True   # host allowed on every port

    ss = 'UNCONN 0 0 0.0.0.0:123 0.0.0.0:* users:(("chronyd",pid=5,fd=7))\nUNCONN 0 0 [::]:123 [::]:*\nUNCONN 0 0 127.0.0.1:1234 0.0.0.0:*'
    assert t.parse_ss_udp(ss) == [{"addr": "0.0.0.0", "proc": "chronyd"}, {"addr": "::", "proc": ""}]

    nft = "table inet filter {\n chain input {\n  type filter hook input priority filter; policy drop;\n  udp dport { 53, 123 } accept\n }\n}"
    assert t.parse_nft_ruleset(nft) == {"filtering": True, "open": True}
    assert t.parse_nft_ruleset(nft.replace("53, 123", "53, 1234"))["open"] is False
    assert t.parse_nft_ruleset("") == {"filtering": False, "open": True}


def test_safe_tag_filename():
    from svcr.ffcmd import safe_tag, render_basename
    assert safe_tag("12시 뉴스") == "12시 뉴스"
    assert safe_tag('뉴스/특보: "속보"*') == "뉴스_특보_속보"
    assert safe_tag("A&B; rm -rf $HOME") == "A_B_rm -rf_HOME"
    assert safe_tag("[LIVE] {test} ~^+=,@") == "LIVE_test"
    assert safe_tag("(주)SBS 8시-뉴스.final") == "(주)SBS 8시-뉴스.final"
    assert safe_tag("😀 이모지") == "이모지"
    assert safe_tag("탭\t줄\n바꿈") == "탭_줄_바꿈"
    assert safe_tag("!!!") == "" and safe_tag(None) == ""
    assert safe_tag("한글") == "한글"      # NFD (macOS) -> NFC
    assert len(safe_tag("a" * 200)) == 80
    assert safe_tag(safe_tag("뉴스/특보: 1%")) == safe_tag("뉴스/특보: 1%")
    # segmented names are strftime patterns: no stray % from the tag
    assert render_basename("{tag}{name}_{date}", {"name": "CAM-A", "id": 1}, "뉴스 100%!", "h", "x", True) \
        == "뉴스 100_CAM-A_%Y%m%d"


def test_grow_tracker_hold():
    """A file written in bursts (bmxtranswrap --gf-delay 2 into an SMB share) stays 'being
    written' between bursts; it is released `hold` seconds after the last change seen."""
    import os
    from svcr.files import GrowTracker

    def st(size, mtime):
        return os.stat_result((0o100644, 0, 0, 1, 0, 0, size, mtime, mtime, mtime))

    g, hold = GrowTracker(), 10.0
    t0 = 1_000_000.0
    assert g.growing("/f", st(100, t0 - 60), t0, hold) is False          # old file, first sight
    assert g.growing("/f", st(100, t0 - 60), t0 + 2, hold) is False      # unchanged
    # the remote writer appends, but the mtime the client sees lags (SMB): size alone counts
    assert g.growing("/f", st(500, t0 - 60), t0 + 4, hold) is True
    for k in (6, 8, 10, 12):                                             # quiet refreshes between bursts
        assert g.growing("/f", st(500, t0 - 60), t0 + k, hold) is True
    assert g.growing("/f", st(500, t0 - 60), t0 + 14.5, hold) is False   # 10 s after the last change
    # mtime recent on first sight (a file that is written right now)
    assert g.growing("/g", st(1, t0 - 3), t0, hold) is True
    assert g.growing("/g", st(1, t0 - 3), t0 + 7.5, hold) is False


def test_usb_discovery_mount_unmount(tmp_path):
    """USB disks are found from sysfs links only (300 fake SAN LUNs are never passed to lsblk),
    mounts get rw options per filesystem, non-USB devices are refused."""
    import json as _json
    import types
    from svcr import usbmount as um

    sysr = tmp_path / "sys"
    (sysr / "block").mkdir(parents=True)
    devs = sysr / "devices"
    def disk(name, path):
        d = devs / path / name
        d.mkdir(parents=True)
        os.symlink(os.path.relpath(d, sysr / "block"), sysr / "block" / name)
    disk("sda", "pci0000:00/0000:00:17.0/ata1/host0/target0:0:0/0:0:0:0/block")
    for i in range(300):   # SAN LUNs behind an FC HBA
        disk(f"sd{chr(98 + i // 26)}{chr(97 + i % 26)}", f"pci0000:00/0000:3b:00.0/host7/rport-7:0-{i}/target7:0:{i}/block")
    disk("sdz", "pci0000:00/0000:00:14.0/usb2/2-1/2-1:1.0/host9/target9:0:0/9:0:0:0/block")
    disk("sdy", "pci0000:00/0000:00:14.0/usb2/2-2/2-2:1.0/host10/target10:0:0/10:0:0:0/block")
    (sysr / "class" / "block" / "sdy1" / "holders" / "md5").mkdir(parents=True)   # RAID member

    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text("29 1 8:2 / / rw,relatime shared:1 - ext4 /dev/sda2 rw\n")
    base = tmp_path / "media"
    calls = []
    lsblk = {"blockdevices": [
        {"name": "sdy", "path": "/dev/sdy", "size": 1000, "children": [
            {"name": "sdy1", "path": "/dev/sdy1", "size": 900, "fstype": "linux_raid_member"}]},
        {"name": "sdz", "path": "/dev/sdz", "size": 64e9, "vendor": "SanDisk ", "model": "Ultra", "children": [
            {"name": "sdz1", "path": "/dev/sdz1", "size": 63e9, "fstype": "exfat", "label": "CARD 1/A"},
            {"name": "sdz2", "path": "/dev/sdz2", "size": 1e9, "fstype": "ntfs", "label": ""},
            {"name": "sdz3", "path": "/dev/sdz3", "size": 1e8, "fstype": "ext4"}]}]}

    def runner(cmd, timeout=None):
        calls.append(cmd)
        if cmd[0] == "lsblk":
            return types.SimpleNamespace(returncode=0, stdout=_json.dumps(lsblk), stderr="")
        if cmd[0] == "mount":
            dev, mp = cmd[-2], cmd[-1]
            with open(mountinfo, "a") as f:
                f.write(f"40 29 8:9 / {mp.replace(' ', chr(92) + '040')} rw,nosuid - {cmd[2]} {dev} rw\n")
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[0] == "umount":
            lines = [l for l in mountinfo.read_text().splitlines() if f" {cmd[-1].replace(' ', chr(92) + '040')} " not in l]
            mountinfo.write_text("\n".join(lines) + "\n")
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        raise AssertionError(cmd)

    m = um.UsbManager(lambda: str(base), sys_root=str(sysr), mountinfo=str(mountinfo), runner=runner, is_root=True)
    assert m.usb_disks() == ["sdy", "sdz"]
    scan = m.scan()
    assert calls[0] == ["lsblk", "-J", "-b", "-o", calls[0][4], "/dev/sdy", "/dev/sdz"]   # only the USB disks
    parts = {p["dev"]: p for d in scan["devices"] for p in d["parts"]}
    assert not parts["/dev/sdy1"]["supported"] and "RAID" in parts["/dev/sdy1"]["reason"]
    assert not parts["/dev/sdz3"]["supported"] and parts["/dev/sdz1"]["supported"] and parts["/dev/sdz2"]["fs"] == "NTFS"

    with pytest.raises(um.UsbError):
        m.mount("/dev/sda2")                      # system / SAN disk: not a USB partition
    with pytest.raises(um.UsbError):
        m.mount("/dev/sdz3")                      # ext4: unsupported
    r = m.mount("/dev/sdz1")
    assert r["mountpoint"] == str(base / "CARD 1_A") and not r["ro"]
    mcmd = calls[-1]
    assert mcmd[:3] == ["mount", "-t", "exfat"] and "rw," in mcmd[4] and "umask=000" in mcmd[4] and "iocharset=utf8" in mcmd[4]
    r2 = m.mount("/dev/sdz2")
    assert calls[-1][2] == "ntfs3" and r2["mountpoint"] == str(base / "sdz2")
    with pytest.raises(um.UsbError):
        m.mount("/dev/sdz1")                      # already mounted
    vols = m.mounted_volumes()
    assert {v["mountpoint"] for v in vols} == {str(base / "CARD 1_A"), str(base / "sdz2")}

    with pytest.raises(um.UsbError) as e:
        m.unmount(r["mountpoint"], lambda mp: "복사 작업")
    assert e.value.status == 409
    m.unmount(r["mountpoint"])
    assert calls[-1] == ["umount", r["mountpoint"]] and not os.path.exists(r["mountpoint"])

    # pulled out without unmounting -> listed as stale, cleaned up with a lazy unmount
    lsblk["blockdevices"].pop()
    scan = m.scan(force=True)
    assert [s["mountpoint"] for s in scan["stale"]] == [str(base / "sdz2")]
    m.unmount(str(base / "sdz2"))
    assert calls[-1] == ["umount", "-l", str(base / "sdz2")]

    assert um.parse_mountinfo("1 2 3:4 / /a\\040b rw - vfat /dev/sdc1 rw\n")[0]["mountpoint"] == "/a b"
    assert [t for t, _ in um.mount_options("hfsplus", 0, 0)] == ["hfsplus"]
    assert "utf8=1" in um.mount_options("vfat", 0, 0)[0][1]


def test_take_number_in_filename():
    ch = {"id": 3, "name": "DST", "prefix": ""}
    now = datetime(2026, 12, 4, 10, 0, 0)
    t = "{prefix}{tag}{name}_{date}_{time}"
    assert render_basename(t, ch, "NEWS", "h", "x", False, now, take=3) == "NEWS_[3]_DST_20261204_100000"
    assert render_basename(t, ch, "", "h", "x", False, now, take=1) == "[1]_DST_20261204_100000"
    assert render_basename(t, ch, "NEWS", "h", "x", False, now) == "NEWS_DST_20261204_100000"
    assert render_basename("{name}_{take}_{tag}{time}", ch, "A", "h", "x", False, now, take=12) == "DST_[12]_A_100000"
    assert render_basename("{name}{take}", ch, "", "h", "x", False, now) == "DST"
