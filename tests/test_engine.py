"""Integration tests: real ffmpeg with the lavfi TEST source (no DeckLink, no MediaMTX)."""
import filecmp
import json
import os
import shutil
import subprocess
import time
from datetime import datetime

import pytest

from svcr.engine import Engine

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


def wait_for(fn, timeout=20.0, step=0.2):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return fn()


@pytest.fixture
def engine(tmp_path):
    rec, nas = tmp_path / "rec", tmp_path / "nas"
    cfg = {
        "server": {"name": "T"},
        "mediamtx": {"rtsp_url": "rtsp://127.0.0.1:1", "api_url": ""},
        "preview": {"enabled": False, "prefer_nvenc": False},
        "recording": {"min_free_gb": 0.1, "graceful_stop_sec": 10},
        "watchdog": {"restart_hold_sec": 0.5},
        "control": {"osc_enabled": False, "batch_stagger_ms": 0},
        "channels": [
            {"id": 1, "name": "A", "device": "X1", "codec": "xdcam50", "rec_path": str(rec),
             "target_path": str(nas), "segment_minutes": 0.05},
            {"id": 2, "name": "B", "device": "X2", "codec": "mpeg2ts", "rec_path": "/proc/no_such_dir",
             "segment_enabled": False},
        ],
    }
    (tmp_path / "config.json").write_text(json.dumps(cfg))
    eng = Engine(str(tmp_path / "config.json"), str(tmp_path))
    eng.start()
    yield eng, rec, nas
    eng.shutdown()


def test_record_segments_transfer_and_isolation(engine):
    eng, rec, nas = engine
    for ch in (1, 2):
        assert eng.command(ch, "test_on")["ok"]
    eng.command(1, "transfer_on")
    eng.batch("all", "rec_start", "T1")

    st = lambda i: eng.channel(i).snapshot()
    assert wait_for(lambda: st(1)["state"] == "RECORDING")
    # channel 2 cannot create its rec_path -> retries on its own, channel 1 unaffected
    assert wait_for(lambda: st(2)["state"] == "RETRY", 10)
    time.sleep(7)  # > 2 segments of 3 s
    assert st(1)["state"] == "RECORDING"
    eng.command(1, "rec_stop")
    eng.command(2, "rec_stop")
    assert wait_for(lambda: st(1)["state"] == "STOPPED" and st(2)["state"] == "STOPPED")

    files = sorted(os.listdir(rec))
    assert len(files) >= 2 and all(f.startswith("T1_[1]_A_") and f.endswith(".mxf") for f in files)
    assert wait_for(lambda: sorted(os.listdir(nas)) == files, 15)
    xs = st(1)["transfer_status"]
    assert wait_for(lambda: all(j["state"] == "done" for j in st(1)["transfer_status"]["jobs"]), 15), xs
    for f in files:
        assert filecmp.cmp(rec / f, nas / f, shallow=False), f"transfer differs: {f}"


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_dead_channel_thread_is_respawned(engine):
    eng, _, _ = engine
    old = eng.channel(1)

    def boom():
        raise SystemExit("simulated thread death")
    old._watchdog = boom
    assert wait_for(lambda: eng.channel(1) is not old and eng.channel(1).is_alive(), 10)
    assert eng.channel(2).is_alive()


@pytest.mark.parametrize("codec,fragmented", [("prores_mov", False), ("xdcamex", False), ("xdcamex", True)])
def test_mov_mp4_transfer_binary_copy(engine, codec, fragmented):
    """MOV/MP4 transfer only with the binary copy method; the copy must be byte-identical
    (moov at the end + mdat size patched in the header on close)."""
    import subprocess
    eng, rec, nas = engine
    eng.config.update(lambda c: c["channels"][0].update(codec=codec, prores_profile="lt", fragmented=fragmented))
    wait_for(lambda: eng.channel(1).cfg.get("codec") == codec, 5)
    eng.config.update(lambda c: c["recording"].update(transfer_method="bmx"))
    r = eng.command(1, "transfer_on")
    assert not r["ok"] and "disabled" in r["error"]
    assert wait_for(lambda: eng.channel(1).snapshot()["transfer_allowed"] is False, 3)
    eng.config.update(lambda c: c["recording"].update(transfer_method="copy"))
    assert wait_for(lambda: eng.channel(1).snapshot()["transfer_allowed"] is True, 3)
    eng.command(1, "test_on")
    assert eng.command(1, "transfer_on")["ok"]
    st = lambda: eng.channel(1).snapshot()
    assert eng.command(1, "rec_start", "MV")["ok"]
    assert wait_for(lambda: st()["state"] == "RECORDING")
    time.sleep(5)
    eng.command(1, "rec_stop")
    assert wait_for(lambda: st()["state"] == "STOPPED")
    files = sorted(os.listdir(rec))
    assert files and all(f.endswith("." + ("mov" if codec == "prores_mov" else "mp4")) for f in files)
    assert wait_for(lambda: st()["transfer_status"]["jobs"]
                    and all(j["state"] == "done" for j in st()["transfer_status"]["jobs"]), 20), \
        (json.dumps(st()["transfer_status"], indent=1), {f: os.path.getsize(rec / f) for f in files})
    for f in files:
        assert filecmp.cmp(rec / f, nas / f, shallow=False), f"transfer differs: {f}"
        p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                            str(nas / f)], capture_output=True, text=True)
        assert p.returncode == 0 and float(p.stdout) > 0, (f, p.stderr)
        # each segment is its own clip starting at 0, not minute N of the session
        st = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                             "stream=start_time", "-of", "csv=p=0", str(rec / f)], capture_output=True, text=True)
        starts = [float(x.strip(",")) for x in st.stdout.split() if x.strip(",")]
        assert starts and max(starts) < 0.5, (f, st.stdout)


@pytest.mark.parametrize("codec,fragmented", [("prores_mov", True), ("xdcamex", True), ("xdcamex", False)])
def test_fragmented_survives_sigkill(tmp_path, codec, fragmented):
    import signal
    import subprocess
    from svcr.codecs import get_profile
    from svcr.ffcmd import build_command
    prof = get_profile(codec, "lt")
    out = str(tmp_path / f"%H%M%S.{prof.ext}")
    cmd = build_command({"id": 1}, record=True, test=True, profile=prof, output_path=out,
                        segmented=True, segment_sec=600, fragmented=fragmented)
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(5)
    p.send_signal(signal.SIGKILL)
    p.wait()
    (f,) = os.listdir(tmp_path)
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                        str(tmp_path / f)], capture_output=True, text=True)
    playable = r.returncode == 0 and r.stdout.strip() not in ("", "N/A") and float(r.stdout) > 2
    assert playable == fragmented


def test_scheduler_crud_extend_and_back_to_back(engine):
    from datetime import datetime, timedelta
    eng, rec, _ = engine
    sch = eng.scheduler
    sch.stop()                      # drive ticks manually with simulated time only
    sch.join(timeout=3)
    eng.command(1, "test_on")
    now = datetime.now()
    hm = lambda d: d.strftime("%H:%M")
    # A runs now..+1min, B starts +1min: back-to-back on the same channel
    a = sch.upsert({"channel": 1, "title": "AAA", "start": hm(now - timedelta(minutes=1)),
                    "end": hm(now + timedelta(minutes=1)), "date": now.date().isoformat()})
    b = sch.upsert({"channel": 1, "title": "BBB", "start": hm(now + timedelta(minutes=1)),
                    "end": hm(now + timedelta(minutes=3)), "date": now.date().isoformat()})
    with pytest.raises(ValueError, match="겹칩"):
        sch.upsert({"channel": 1, "title": "X", "start": hm(now), "end": hm(now + timedelta(minutes=2)),
                    "date": now.date().isoformat()})
    sch._tick(now)
    ch = eng.channel(1)
    assert wait_for(lambda: ch.snapshot()["state"] == "RECORDING", 15)
    assert ch.owner == f"sched:{a['id']}"
    file_a = wait_for(lambda: ch.snapshot()["current_file"], 5)
    assert "AAA_" in os.path.basename(file_a)
    # simulate the minute boundary: A ends and B starts in the same tick -> new file with B's title
    sch._tick(now + timedelta(minutes=1, seconds=1))
    assert wait_for(lambda: (ch.snapshot()["current_file"] or "").find("BBB_") >= 0, 20), ch.snapshot()
    assert ch.owner == f"sched:{b['id']}" and ch.snapshot()["state"] in ("RECORDING", "STARTING")
    # extend / pause / stop-only
    assert sch.extend(b["id"])["end"] == hm(now + timedelta(minutes=13))
    # pausing an active schedule ends the recording it started
    assert sch.patch(b["id"], {"enabled": False})["enabled"] is False
    sch._tick(now + timedelta(minutes=1, seconds=10))
    assert wait_for(lambda: not ch.want["record"] and ch.snapshot()["state"] == "STOPPED", 20)
    # stop-only cuts even a manual recording at its end time
    eng.command(1, "rec_start")
    assert wait_for(lambda: ch.snapshot()["state"] == "RECORDING", 15)
    so = sch.upsert({"channel": 1, "end": hm(now + timedelta(minutes=2)), "date": now.date().isoformat(),
                     "stop_only": True})
    sch._tick(now + timedelta(minutes=2, seconds=5))
    assert wait_for(lambda: not ch.want["record"] and ch.snapshot()["state"] == "STOPPED", 20)
    assert so["id"] and sch.delete_completed() >= 0


@pytest.mark.parametrize("mode", ["delayed", "synchronized"])
def test_batch_mode_timing(engine, mode):
    eng, _, _ = engine
    eng.config.update(lambda c: c["control"].update(batch_mode=mode, batch_stagger_ms=1500))
    seen = {}
    for i in (1, 2):
        ch = eng.channel(i)
        orig = ch.submit
        def spy(cmd, _i=i, _orig=orig, **kw):
            if cmd == "set" and "monitor" in kw:
                seen[_i] = time.monotonic()
            _orig(cmd, **kw)
        ch.submit = spy
    t0 = time.monotonic()
    res = eng.batch("all", "monitor_off")
    assert all(r["ok"] for r in res)
    wait_for(lambda: len(seen) == 2, 5)
    gap = seen[2] - seen[1]
    if mode == "delayed":
        assert 1.3 < gap < 2.5 and res[1]["delay"] == 1.5
    else:
        assert gap < 0.3 and seen[2] - t0 < 0.3


def test_file_manager_rules(engine, tmp_path):
    from svcr.files import FileError
    eng, rec, _ = engine
    fm = eng.files
    rec.mkdir(exist_ok=True)
    old = rec / "old.mxf"
    old.write_bytes(b"x" * 10)
    os.utime(old, (time.time() - 60, time.time() - 60))
    live = rec / "live.mxf"
    live.write_bytes(b"y")                                  # mtime = now -> "recording"
    listing = {e["name"]: e for e in fm.list(str(rec))["entries"]}
    assert listing["live.mxf"]["recording"] and not listing["old.mxf"]["recording"]
    # outside the recording roots / root itself / traversal
    for bad in ("/etc", str(tmp_path), str(rec) + "/../"):
        with pytest.raises(FileError):
            fm.list(bad)
    with pytest.raises(FileError):
        fm.rename(str(rec), "x")
    with pytest.raises(FileError):
        fm.mkdir(str(rec), "../escape")
    # recording file is protected
    with pytest.raises(FileError, match="기록 중"):
        fm.rename(str(live), "z.mxf")
    assert not fm.delete([str(live)])[0]["ok"]
    # mkdir / rename / move / delete
    sub = fm.mkdir(str(rec), "2026-11-26")
    new = fm.rename(str(old), "renamed.mxf")
    r = fm.move([new], sub)
    assert r[0]["ok"] and os.path.exists(os.path.join(sub, "renamed.mxf"))
    assert not fm.delete([sub])[0]["ok"]                    # not empty
    assert fm.delete([os.path.join(sub, "renamed.mxf"), sub]) == [
        {"path": os.path.join(sub, "renamed.mxf"), "ok": True}, {"path": sub, "ok": True}]


def test_slow_encoder_restart_backoff_and_reset(engine, monkeypatch):
    """Encoder that cannot keep up with real time is restarted with a growing wait;
    once it runs at real time again the backoff resets."""
    import svcr.ffcmd as ffcmd
    from svcr.channel import Channel
    eng, _, _ = engine
    monkeypatch.setattr(Channel, "START_GRACE", 1.0)
    monkeypatch.setattr(Channel, "SPEED_WINDOW", 2.0)
    eng.config.update(lambda c: c["watchdog"].update(
        slow_speed=0.9, slow_timeout_sec=2, realtime_reset_sec=3, restart_hold_sec=1, max_backoff_sec=60))
    # long segments: speed checks pause for 15 s after every segment rollover
    eng.config.update(lambda c: c["channels"][0].update(segment_minutes=10))
    real_input = ffcmd.input_args

    def half_speed(ch, test, *_, **__):     # simulate a CPU-starved encoder: input delivered at 0.5x
        return ["-readrate", "0.5"] + real_input(ch, True)[1:3] + ["-i", "testsrc2=size=1920x1080:rate=60000/1001",
                "-readrate", "0.5", "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000"]
    monkeypatch.setattr(ffcmd, "input_args", half_speed)
    eng.command(1, "test_on")
    eng.command(1, "rec_start")
    ch = eng.channel(1)
    assert wait_for(lambda: ch.restarts >= 2, 40), ch.snapshot()
    snap = ch.snapshot()
    assert "slower than real time" in snap["reason"] or snap["state"] in ("RETRY", "STARTING", "RECORDING")
    assert ch._next_hold(1) == 1 and ch._next_hold(2) == 2 and ch._next_hold(3) == 4   # doubling
    # CPU is fine again -> real time -> restart counter / wait reset
    monkeypatch.setattr(ffcmd, "input_args", real_input)
    assert wait_for(lambda: ch.restarts == 0 and ch.snapshot()["state"] == "RECORDING", 60), ch.snapshot()
    assert ch.rt_speed and ch.rt_speed > 0.9
    # the UI warning counter is cumulative: it stays after the backoff reset until acknowledged
    snap = ch.snapshot()
    assert snap["wd_restarts"] >= 2 and "slower than real time" in snap["wd_last"]["reason"]
    assert eng.command(1, "wd_reset")["ok"]
    assert wait_for(lambda: ch.snapshot()["wd_restarts"] == 0 and ch.snapshot()["wd_last"] is None, 5)
    eng.command(1, "rec_stop")


def test_transfer_midrecording_limited_and_locked(engine):
    """Transfer switched on during a recording: allowed and rate-limited. Switching it off
    during the recording is refused. The next REC (transfer off) clears the old results."""
    eng, rec, nas = engine
    eng.config.update(lambda c: (c["channels"][0].update(segment_enabled=False),
                                 c["recording"].update(transfer_limit_mbps=40)))
    wait_for(lambda: not eng.channel(1).cfg.get("segment_enabled"), 5)
    st = lambda: eng.channel(1).snapshot()
    eng.command(1, "test_on")
    eng.command(1, "rec_start")
    assert wait_for(lambda: st()["state"] == "RECORDING" and st()["current_file"])
    time.sleep(3)
    assert eng.command(1, "transfer_on")["ok"]
    assert wait_for(lambda: st()["transfer_status"] and st()["transfer_status"]["jobs"], 5)
    job = st()["transfer_status"]["jobs"][-1]
    assert job["limit_mbps"] == 40 and st()["transfer_limited"]
    r = eng.command(1, "transfer_off")
    assert not r["ok"] and "녹화 중" in r["error"]
    assert not eng.command(1, "transfer_toggle")["ok"]
    assert st()["transfer"] is True
    time.sleep(2)
    rates = [j["rate_mbps"] for j in st()["transfer_status"]["jobs"] if j["state"] == "copying"]
    assert all(x <= 40 * 1.3 for x in rates), rates
    eng.command(1, "rec_stop")
    assert wait_for(lambda: st()["state"] == "STOPPED")
    assert wait_for(lambda: st()["transfer_status"]["jobs"][-1]["state"] == "done", 60)
    f = st()["transfer_status"]["jobs"][-1]["file"]
    assert filecmp.cmp(rec / f, nas / f, shallow=False)
    # stopped: transfer can be switched off; a new REC without transfer drops the old results
    assert eng.command(1, "transfer_off")["ok"]
    wait_for(lambda: st()["transfer"] is False, 3)
    eng.command(1, "rec_start")
    assert wait_for(lambda: st()["state"] == "RECORDING")
    assert st()["transfer_status"]["jobs"] == [] and not st()["transfer_limited"]
    eng.command(1, "rec_stop")
    assert wait_for(lambda: st()["state"] == "STOPPED")


def test_favorites_and_range_streaming(engine, tmp_path):
    from fastapi.testclient import TestClient
    from svcr.api import create_app
    eng, rec, _ = engine
    fav = tmp_path / "fav"
    fav.mkdir()
    (fav / "clip.ts").write_bytes(bytes(range(256)) * 40)
    os.utime(fav / "clip.ts", (time.time() - 60, time.time() - 60))   # not "being recorded"
    c = TestClient(create_app(eng))
    assert c.put("/api/v1/files/favorites", json=[{"name": "/etc", "path": "/etc"}]).status_code == 400
    r = c.put("/api/v1/files/favorites", json=[{"name": "즐겨찾기", "path": str(fav)}])
    assert r.status_code == 200 and r.json()[0]["name"] == "즐겨찾기"
    listing = c.get("/api/v1/files/list", params={"path": str(fav)}).json()
    assert [e["name"] for e in listing["entries"]] == ["clip.ts"] and listing["root"] == str(fav)
    url = "/api/v1/files/raw" + str(fav / "clip.ts")
    r = c.get(url, headers={"Range": "bytes=256-511"})
    assert r.status_code == 206 and r.content == bytes(range(256))
    assert r.headers["content-range"] == f"bytes 256-511/{256 * 40}"
    assert c.get("/api/v1/files/raw/etc/passwd").status_code == 403
    assert c.post("/api/v1/files/rename", json={"path": str(fav / "clip.ts"), "new_name": "b.ts"}).status_code == 200
    assert c.put("/api/v1/files/favorites", json=[]).status_code == 200
    assert c.get("/api/v1/files/list", params={"path": str(fav)}).status_code == 403


def test_explorer_copy_jobs(engine, tmp_path):
    from fastapi.testclient import TestClient
    from svcr.api import create_app
    eng, rec, _ = engine
    fav = tmp_path / "fav"
    fav.mkdir()
    rec.mkdir(exist_ok=True)
    old = time.time() - 60
    big = os.urandom(3 * 1024 * 1024)
    (rec / "a.mxf").write_bytes(big)
    (rec / "dir" / "sub").mkdir(parents=True)
    (rec / "dir" / "x.ts").write_bytes(b"x" * 1000)
    (rec / "dir" / "sub" / "y.ts").write_bytes(b"y" * 2000)
    for p in (rec / "a.mxf", rec / "dir" / "x.ts", rec / "dir" / "sub" / "y.ts"):
        os.utime(p, (old, old))
    (rec / "live.mxf").write_bytes(b"z" * 100)            # fresh mtime = being recorded
    c = TestClient(create_app(eng))
    assert c.put("/api/v1/files/favorites", json=[{"name": "F", "path": str(fav)}]).status_code == 200
    done = lambda jid: next(j for j in c.get("/api/v1/files/copy").json() if j["id"] == jid)

    r = c.post("/api/v1/files/copy", json={"paths": [str(rec / "a.mxf"), str(rec / "dir")], "dest": str(fav)})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["files_total"] == 3 and j["total"] == len(big) + 3000
    assert wait_for(lambda: done(j["id"])["state"] == "done", 10), done(j["id"])
    assert (fav / "a.mxf").read_bytes() == big
    assert (fav / "dir" / "sub" / "y.ts").read_bytes() == b"y" * 2000
    assert abs(os.path.getmtime(fav / "a.mxf") - old) < 1          # mtime kept
    assert eng.hub.latest("filecopy")[-1]["state"] == "done"

    # never overwrite, never copy a file being recorded, never outside the roots
    assert c.post("/api/v1/files/copy", json={"paths": [str(rec / "a.mxf")], "dest": str(fav)}).status_code == 409
    assert c.post("/api/v1/files/copy", json={"paths": [str(rec / "live.mxf")], "dest": str(fav)}).status_code == 409
    assert c.post("/api/v1/files/copy", json={"paths": ["/etc/passwd"], "dest": str(fav)}).status_code == 403
    assert c.post("/api/v1/files/copy", json={"paths": [str(rec / "dir")], "dest": str(rec / "dir" / "sub")}).status_code == 400

    # cancel a slow (rate-limited) copy: the partial file is removed, source is busy meanwhile
    eng.config.update(lambda cfg: cfg["files"].update(copy_limit_mbps=8))   # 1 MB/s
    (fav / "a.mxf").unlink()
    j = c.post("/api/v1/files/copy", json={"paths": [str(rec / "a.mxf")], "dest": str(fav)}).json()
    assert wait_for(lambda: done(j["id"])["state"] == "copying" and done(j["id"])["copied"] > 0, 5)
    assert c.post("/api/v1/files/delete", json={"paths": [str(rec / "a.mxf")]}).json()["results"][0]["ok"] is False
    listing = c.get("/api/v1/files/list", params={"path": str(rec)}).json()
    a = next(e for e in listing["entries"] if e["name"] == "a.mxf")
    assert a["copying"] and not a["recording"]
    assert c.post(f"/api/v1/files/copy/{j['id']}/cancel").status_code == 200
    assert wait_for(lambda: done(j["id"])["state"] == "cancelled", 5)
    assert sorted(os.listdir(fav)) == ["dir"]                       # no a.mxf, no .part left
    assert c.post("/api/v1/files/copy/clear").json()["cleared"] == 2


def test_rc_underflow_is_not_an_error_burst(tmp_path):
    """mpeg2video 'rc buffer underflow' bursts must not trigger the error-burst restart."""
    import logging
    import sys
    from svcr.proc import FFmpegProcess
    msg = "[mpeg2video @ 0x1] [error] rc buffer underflow"
    msg2 = "[mpeg2video @ 0x1] [error] max bitrate possibly too small or try trellis with large lmax or increase qmax"
    script = ("import sys,time\n" + f"for _ in range(30): sys.stderr.write({msg!r}+'\\n'+{msg2!r}+'\\n')\n"
              + "sys.stderr.write('[out#0 @ 0x2] [error] Error muxing a packet\\n'*3); sys.stderr.flush(); time.sleep(2)\n")
    p = FFmpegProcess([sys.executable, "-c", script], "T", logging.getLogger("t"))
    p.start()
    time.sleep(1.0)
    assert p.recent_errors(5.0) == 3          # only the real errors count
    p.stop(1)


def test_control_commands_log_client_ip(engine, caplog):
    """Every control command (and a refused one) is logged with the client address."""
    import logging
    from fastapi.testclient import TestClient
    from svcr.api import create_app
    eng, _, _ = engine
    c = TestClient(create_app(eng))      # TestClient's client address is "testclient"
    with caplog.at_level(logging.INFO, logger="svcr.engine"):
        assert c.post("/api/v1/channels/1/test_on").status_code == 200
        assert c.get("/api/v1/ctl/1/monitor_on").status_code == 200
        assert c.post("/api/v1/batch", json={"channels": [1], "action": "set_tag", "value": "x"}).status_code == 200
        eng.command(1, "rec_start")
        assert c.post("/api/v1/channels/1/transfer_off").status_code in (200, 409)
        assert c.post("/api/v1/channels/1/wd_reset").status_code == 200
    msgs = [r.getMessage() for r in caplog.records]
    for needle in ("ch1 test_on (http, client testclient)", "ch1 monitor_on (http-get, client testclient)",
                   "ch1 set_tag value='x' (http, client testclient)", "ch1 wd_reset (http, client testclient)"):
        assert any(needle in m for m in msgs), (needle, msgs)
    eng.command(1, "rec_stop")


def test_file_operations_audit_log_client_ip(engine, tmp_path, caplog):
    """mkdir / rename / move / delete / copy / favourites are logged with the client address,
    refused requests too."""
    import logging
    from fastapi.testclient import TestClient
    from svcr.api import create_app
    eng, rec, _ = engine
    rec.mkdir(exist_ok=True)
    clip = rec / "a.mxf"
    clip.write_bytes(b"x" * 1000)
    old = time.time() - 60
    os.utime(clip, (old, old))
    fav = tmp_path / "fav"
    fav.mkdir()
    c = TestClient(create_app(eng))
    with caplog.at_level(logging.INFO):
        assert c.put("/api/v1/files/favorites", json=[{"name": "F", "path": str(fav)}]).status_code == 200
        assert c.post("/api/v1/files/mkdir", json={"path": str(rec), "name": "sub"}).status_code == 200
        assert c.post("/api/v1/files/mkdir", json={"path": str(rec), "name": "sub"}).status_code == 409
        assert c.post("/api/v1/files/rename", json={"path": str(clip), "new_name": "b.mxf"}).status_code == 200
        assert c.post("/api/v1/files/move", json={"paths": [str(rec / "b.mxf")], "dest": str(rec / "sub")}).status_code == 200
        r = c.post("/api/v1/files/copy", json={"paths": [str(rec / "sub" / "b.mxf")], "dest": str(fav)})
        assert r.status_code == 200
        assert wait_for(lambda: (fav / "b.mxf").exists(), 10)
        assert wait_for(lambda: c.get("/api/v1/files/copy").json()[-1]["state"] == "done", 10)
        assert c.post("/api/v1/files/copy/clear").status_code == 200
        assert c.post("/api/v1/files/delete", json={"paths": [str(rec / "sub")]}).json()["results"][0]["ok"] is False
        assert c.post("/api/v1/files/delete", json={"paths": [str(rec / "sub" / "b.mxf")]}).json()["results"][0]["ok"]
    msgs = [r.getMessage() for r in caplog.records]
    for needle in ("favourites set to", "files: mkdir", "mkdir 'sub'", "files: rename", "files: move",
                   "queued (client testclient)", "done:", "cleared (client testclient)",
                   "delete " + str(rec / "sub") + " refused", "files: delete"):
        hits = [m for m in msgs if needle in m]
        assert hits and all("client testclient" in m for m in hits), (needle, msgs)


@pytest.mark.skipif(shutil.which("bmxtranswrap") is None, reason="bmxtranswrap not installed")
def test_bmx_transfer_rewrap(engine, monkeypatch):
    """transfer_method bmx: every segment is rewrapped (few partitions, same duration);
    non-MXF codecs cannot transfer with bmx; transfer switched on mid-recording gets --rt."""
    import struct
    import subprocess
    import svcr.transfer.bmx as bmx
    monkeypatch.setattr(bmx, "START_DELAY", (0.2, 0.5))
    eng, rec, nas = engine
    eng.config.update(lambda c: c["recording"].update(transfer_method="bmx", transfer_limit_mbps=300))
    eng.config.update(lambda c: c["channels"][0].update(segment_minutes=0.1))   # 6 s segments
    assert eng.command(2, "transfer_on")["ok"] is False          # mpeg2ts: copy only
    eng.command(1, "test_on")
    eng.command(1, "rec_start")
    st = lambda: eng.channel(1).snapshot()
    assert wait_for(lambda: st()["state"] == "RECORDING")
    time.sleep(3)
    assert eng.command(1, "transfer_on")["ok"]                     # mid-recording: limited
    assert wait_for(lambda: any(j.get("rt") for j in (st()["transfer_status"] or {}).get("jobs", [])), 15), st()
    time.sleep(9)
    eng.command(1, "rec_stop")
    assert wait_for(lambda: st()["state"] == "STOPPED")
    xs = lambda: st()["transfer_status"]["jobs"]
    assert wait_for(lambda: xs() and all(j["state"] in ("done", "error") for j in xs()), 60), xs()
    assert all(j["state"] == "done" and j["method"] == "bmx" for j in xs()), xs()
    out = sorted(os.listdir(nas))
    assert len(out) >= 2 and set(out) <= set(os.listdir(rec))

    def probe(p):
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(p)],
                           capture_output=True, text=True)
        return float(r.stdout.strip())

    def rip_entries(p):
        with open(p, "rb") as f:
            f.seek(-4, 2)
            n = struct.unpack(">I", f.read(4))[0]
        return (n - 24) // 12
    for name in out:
        assert abs(probe(rec / name) - probe(nas / name)) <= 1.0, name
        assert rip_entries(nas / name) <= 5, name                  # header, body, index, footer


def test_bmx_probe_and_missing_tool_warning(engine, monkeypatch, caplog):
    """Server start probes bmxtranswrap; a configured but unusable 'bmx' is warned about
    (log + /api/v1/info + meta) and transfers fall back to binary copy."""
    import logging
    import svcr.transfer as transfer_mod
    from svcr.transfer.bmx import BmxTranswrapTransfer as B
    eng, _, _ = engine
    monkeypatch.setattr(B, "available", B.available)
    monkeypatch.setattr(B, "binary", B.binary)
    monkeypatch.setattr(B, "detail", B.detail)
    monkeypatch.setattr("shutil.which", lambda name, *a, **k: None if name == "bmxtranswrap" else "/usr/bin/" + name)
    with caplog.at_level(logging.INFO):
        assert B.probe(logging.getLogger("svcr.engine")) is False
        eng.config.update(lambda c: c["recording"].update(transfer_method="bmx"))
    msgs = [r.getMessage() for r in caplog.records]
    assert any("bmxtranswrap NOT available: bmxtranswrap not found in PATH" in m for m in msgs), msgs
    assert any("transfer_method 'bmx' is configured but cannot be used - transfers use 'copy'" in m for m in msgs), msgs
    info = eng.info()
    assert info["transfer_effective"] == "copy" and "bmx" in info["transfer_warning"]
    meta = {m["method"]: m for m in transfer_mod.available_methods()}
    assert meta["bmx"]["available"] is False and "not found" in meta["bmx"]["detail"]
    assert transfer_mod.create("bmx", "T", logging.getLogger("t"), 1).method == "copy"


def test_growing_file_open_end_streaming(engine, tmp_path, monkeypatch):
    """A file that is still written is served without Content-Length and the body keeps
    growing until writing stops; seeks get 206 with a placeholder total (ffmpeg reads '*' as 0)."""
    import threading
    from fastapi.testclient import TestClient
    from svcr import files as files_mod, growstream
    from svcr.api import create_app
    eng, _, _ = engine
    monkeypatch.setattr(growstream, "GROW_IDLE", 0.6)
    monkeypatch.setattr(growstream, "POLL", 0.05)
    monkeypatch.setattr(eng.files, "hold_sec", lambda: 0.8)
    fav = tmp_path / "fav"
    fav.mkdir()
    clip = fav / "grow.ts"
    first = bytes(range(256)) * 4
    clip.write_bytes(first)
    c = TestClient(create_app(eng))
    assert c.put("/api/v1/files/favorites", json=[{"name": "F", "path": str(fav)}]).status_code == 200
    url = "/api/v1/files/raw" + str(clip)
    more = [bytes([i]) * 3000 for i in range(1, 4)]

    def writer():
        for m in more:
            time.sleep(0.3)
            with open(clip, "ab") as f:
                f.write(m)
    h = c.head(url)
    assert h.status_code == 200 and "content-length" not in h.headers and h.headers["accept-ranges"] == "bytes"
    t = threading.Thread(target=writer)
    t.start()
    r = c.get(url, headers={"Range": "bytes=0-"})          # what ffmpeg / mpv send first
    t.join()
    full = first + b"".join(more)
    assert r.status_code == 200 and "content-length" not in r.headers
    assert r.content == full                                # data written after the request started

    # seek while still growing
    os.utime(clip, None)
    with open(clip, "ab") as f:
        f.write(b"Z" * 100)
    full += b"Z" * 100
    r = c.get(url, headers={"Range": "bytes=1000-"})
    assert r.status_code == 206 and r.content == full[1000:]
    assert r.headers["content-range"] == f"bytes 1000-{growstream.BIG - 1}/{growstream.BIG}"

    # finished: an ordinary file response again (size known, closed ranges) once the last
    # change seen is older than the hold
    old = time.time() - 60
    os.utime(clip, (old, old))
    time.sleep(0.9)
    r = c.get(url)
    assert r.status_code == 200 and int(r.headers["content-length"]) == len(full)
    r = c.get(url + "?download=1")
    assert r.headers["content-disposition"].startswith("attachment") and r.content == full
    assert growstream.parse_range("bytes=5-9") == (5, 9) and growstream.parse_range("bytes=-5") == (None, None)


def test_rdd9_detection_and_rewrap_job(engine, tmp_path):
    from fastapi.testclient import TestClient
    from svcr.api import create_app
    from svcr.transfer.bmx import BmxTranswrapTransfer as Bmx
    eng, rec, _ = engine
    fm = eng.files
    rec.mkdir(exist_ok=True)
    label = bytes.fromhex("060e2b34040101030401020201040300")
    prores = bytes.fromhex("060e2b34040101030401020203060400")
    (rec / "x.mxf").write_bytes(b"\0" * 5000 + label + b"\0" * 100)
    (rec / "p.mxf").write_bytes(b"\0" * 5000 + prores + b"\0" * 100)
    (rec / "x.ts").write_bytes(label)
    late = rec / "late.mxf"                                   # label beyond the header scan
    late.write_bytes(b"\0" * (300 * 1024) + label)
    old = time.time() - 60
    for f in ("x.mxf", "p.mxf", "x.ts", "late.mxf"):
        os.utime(rec / f, (old, old))
    assert fm.rdd9_ok(str(rec / "x.mxf")) and not fm.rdd9_ok(str(rec / "p.mxf"))
    assert not fm.rdd9_ok(str(rec / "x.ts")) and not fm.rdd9_ok(str(late))
    flags = {e["name"]: e["rdd9"] for e in fm.list(str(rec))["entries"]}
    assert flags["x.mxf"] and not flags["p.mxf"] and not flags["x.ts"]
    if not Bmx.available:
        pytest.skip("bmxtranswrap not installed")
    fav = tmp_path / "fav"
    fav.mkdir()
    c = TestClient(create_app(eng))
    assert c.put("/api/v1/files/favorites", json=[{"name": "F", "path": str(fav)}]).status_code == 200
    r = c.post("/api/v1/files/rdd9", json={"paths": [str(rec / "p.mxf")], "dest": str(fav)})
    assert r.status_code == 400 and "RDD9" in r.json()["detail"]
    # a real recording (TEST source through the recorder's XDCAM50 pipeline): bmx is strict
    # about the audio layout, and a hand-made lavfi clip with one track is refused by it
    eng.command(1, "test_on")
    eng.command(1, "rec_start")
    assert wait_for(lambda: len([p for p in rec.glob("*.mxf") if p.name not in ("x.mxf", "p.mxf", "late.mxf")]) >= 2, 40)
    eng.command(1, "rec_stop")
    assert wait_for(lambda: eng.channel(1).snapshot()["state"] in ("STOPPED", "MONITOR"), 20)
    clip = sorted(p for p in rec.glob("*.mxf") if p.name not in ("x.mxf", "p.mxf", "late.mxf"))[0]
    os.utime(clip, (old, old))
    assert fm.rdd9_ok(str(clip))
    r = c.post("/api/v1/files/rdd9", json={"paths": [str(clip)], "dest": str(fav)})
    assert r.status_code == 200 and r.json()["kind"] == "rdd9", r.text
    assert wait_for(lambda: c.get("/api/v1/files/copy").json()[-1]["state"] in ("done", "error"), 30)
    job = c.get("/api/v1/files/copy").json()[-1]
    assert job["state"] == "done", job
    out = fav / clip.name
    assert out.exists() and not any(p.name.endswith(".svcr-part") for p in fav.iterdir())
    pr = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format_tags=product_name:stream=codec_name",
                         "-of", "compact", str(out)], capture_output=True, text=True).stdout
    assert "mpeg2video" in pr and "bmx" in pr
    # same name already there -> refused, nothing overwritten
    r = c.post("/api/v1/files/rdd9", json={"paths": [str(clip)], "dest": str(fav)})
    assert r.status_code == 409


def test_build_info_in_info_and_status(engine):
    from svcr.buildinfo import BUILD
    eng, _, _ = engine
    assert eng.info()["build"] is BUILD and eng.status_compact()["host"]["build"] is BUILD
    assert set(BUILD) >= {"commit", "short", "date", "dirty", "started"}
    if BUILD["commit"]:
        assert len(BUILD["commit"]) == 40 and BUILD["date"][:2] == "20"
    st = eng.status_compact()
    assert "whep_port" in st["host"] and all("preview" in ch and "pid" in ch for ch in st["channels"])


def test_gang_last_host_removal_is_published(engine):
    """The hub replays the last 'gang' message to new subscribers: after the last host is
    removed an empty list must be published, or the deleted host keeps showing."""
    eng, _, _ = engine
    eng.config.update(lambda c: c["gang"].update(hosts=[{"id": "h1", "label": "x", "url": "http://127.0.0.1:9"}]))
    assert wait_for(lambda: [h["id"] for h in (eng.hub.latest("gang") or [])] == ["h1"], 10)
    eng.config.update(lambda c: c["gang"].update(hosts=[]))
    assert wait_for(lambda: eng.hub.latest("gang") == [], 10)


def test_sigterm_stops_ffmpeg(tmp_path):
    """`kill <svcr pid>` (SIGTERM) must stop the encoders. uvicorn re-raises SIGTERM after its
    own shutdown; with the default handler the process died before engine.shutdown() and the
    ffmpeg children (own session) kept recording as orphans."""
    import signal
    import socket
    import sys
    import urllib.request
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    cfg = {"server": {"name": "T", "host": "127.0.0.1", "port": port},
           "mediamtx": {"rtsp_url": "rtsp://127.0.0.1:1", "api_url": ""},
           "preview": {"enabled": False}, "control": {"osc_enabled": False},
           "recording": {"min_free_gb": 0.1},
           "channels": [{"id": 1, "name": "A", "device": "X1", "codec": "mpeg2ts",
                         "rec_path": str(tmp_path / "rec"), "segment_enabled": False}]}
    (tmp_path / "config.json").write_text(json.dumps(cfg))
    base = f"http://127.0.0.1:{port}"
    srv = subprocess.Popen([sys.executable, "-m", "svcr", "-c", str(tmp_path / "config.json")],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    pid = None
    try:
        def get(path):
            return json.loads(urllib.request.urlopen(base + path, timeout=2).read())

        def post(path):
            urllib.request.urlopen(urllib.request.Request(base + path, method="POST"), timeout=2).read()

        def up():
            try:
                get("/api/v1/info")
                return True
            except OSError:
                return False
        assert wait_for(up, 20)
        post("/api/v1/channels/1/test_on")
        post("/api/v1/channels/1/rec_start")
        assert wait_for(lambda: get("/api/v1/channels/1").get("current_file"), 20)
        pid = get("/api/v1/channels/1")["pid"]
        assert pid
        srv.send_signal(signal.SIGTERM)
        srv.wait(timeout=40)

        def gone():
            try:
                os.kill(pid, 0)
                with open(f"/proc/{pid}/stat") as f:      # a zombie counts as gone
                    return f.read().split(") ")[1][0] == "Z"
            except (ProcessLookupError, FileNotFoundError):
                return True
        assert wait_for(gone, 10), "ffmpeg survived SIGTERM of the server"
        log = (tmp_path / "log" / "svcr.log").read_text()
        assert "engine shutting down" in log and "bye" in log
    finally:
        if srv.poll() is None:
            srv.kill()
        if pid:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_ntp_start_shared_by_batch(engine, caplog):
    """REC with NTP start on: every channel of one batch gets the same -wait_for_ntp time
    (now + lead [+ stagger] rounded up), watchdog restarts don't wait, a gang-chosen time is
    used as given, and the option is never passed when ffmpeg lacks it."""
    import logging
    import re
    from svcr import ntpstart
    eng, rec, _ = engine
    eng.config.update(lambda c: (c["recording"].update(ntp_start=True, ntp_lead_sec=2.0, ntp_align_sec=1.0,
                                                       ntp_timeout_sec=4.0),
                                 c["channels"][0].update(segment_enabled=False),
                                 c["channels"][1].update(rec_path=c["channels"][0]["rec_path"] + "2"),
                                 c["control"].update(batch_mode="synchronized")))
    eng.ntp_supported = False
    with caplog.at_level(logging.INFO, logger="svcr"):
        eng.batch("all", "rec_start")
        assert wait_for(lambda: "ffmpeg command:" in caplog.text and caplog.text.count("ffmpeg command:") >= 2, 15)
    assert "-wait_for_ntp" not in caplog.text                      # unsupported ffmpeg: never passed
    eng.batch("all", "rec_stop")
    assert wait_for(lambda: all(eng.channel(i).snapshot()["state"] in ("STOPPED", "RETRY", "ERROR") for i in (1, 2)), 20)
    eng.ntp_supported = True                                       # pretend the patched ffmpeg
    caplog.clear()
    t0 = time.time()
    with caplog.at_level(logging.INFO, logger="svcr"):
        eng.batch("all", "rec_start")
        assert wait_for(lambda: len(re.findall(r"-wait_for_ntp (\S+)", caplog.text)) >= 2, 15)
    targets = set(re.findall(r"-wait_for_ntp (\S+)", caplog.text))
    assert len(targets) == 1, targets                              # one start time for the batch
    want = ntpstart.fmt(ntpstart.target(t0, 2.0, 1.0))
    assert targets == {want} or targets == {ntpstart.fmt(ntpstart.target(t0, 2.0, 1.0) + 1)}
    assert eng.info()["ntp_start"]["active"] is True and eng.info()["ntp_start"]["timeout_sec"] == 4.0
    # -wait_for_ntp_timeout = wait until the start time (2..3 s here) + the 4 s setting
    tos = [float(x) for x in re.findall(r"-wait_for_ntp_timeout (\S+)", caplog.text)]
    assert tos and all(5.5 < x <= 7.1 for x in tos), tos
    # the fake DeckLink devices fail -> watchdog/retry restarts must start at once (no wait)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="svcr"):
        assert wait_for(lambda: "ffmpeg command:" in caplog.text, 20)
    assert "-wait_for_ntp" not in caplog.text
    eng.batch("all", "rec_stop")
    assert wait_for(lambda: all(not eng.channel(i).snapshot()["record"] for i in (1, 2)), 10)
    # gang: the controller's start time is used as given
    caplog.clear()
    at = ntpstart.target(time.time(), 4.0, 1.0)
    with caplog.at_level(logging.INFO, logger="svcr"):
        eng.batch([1], "rec_start", start_at=at)
        assert wait_for(lambda: "-wait_for_ntp" in caplog.text, 15)
    assert f"-wait_for_ntp {ntpstart.fmt(at)}" in caplog.text
    # an unsegmented file is named after the start time, not after the ffmpeg launch
    assert datetime.fromtimestamp(at).strftime("_%Y%m%d_%H%M%S.") in caplog.text
    eng.batch("all", "rec_stop")


def test_gang_shared_selection_and_osc_paths(engine, monkeypatch):
    """Gang selection lives on the server (persisted, pruned, auto-cleared) and OSC /svcr/gang/...
    addresses resolve to the right targets: all / selection / host number / one channel."""
    eng, _, _ = engine
    hosts = [{"id": "http://a:8100", "label": "A", "url": "http://a:8100"},
             {"id": "http://b:8100", "label": "B", "url": "http://b:8100"}]
    eng.config.update(lambda c: c["gang"].update(hosts=hosts, sel_timeout_min=30))
    gang = eng.gang
    fake = [
        {"id": "http://a:8100", "label": "A", "online": True, "channels": [
            {"id": 1, "name": "A1", "state": "RECORDING", "rec_started": 1, "rec_elapsed": 75, "transfer_allowed": True},
            {"id": 2, "name": "A2", "state": "STOPPED", "transfer_allowed": False}]},
        {"id": "http://b:8100", "label": "B", "online": True, "channels": [
            {"id": 1, "name": "B1", "state": "STOPPED", "transfer_allowed": True}]},
    ]
    monkeypatch.setattr(gang, "state", lambda: fake)
    sent = []
    monkeypatch.setattr(gang, "command", lambda targets, action, value=None, client="":
                        sent.append((sorted((t["host"][7], t["channel"]) for t in targets), action, value)) or
                        [{"host": "x", "ok": True, "result": {"results": []}}])

    # selection: unknown hosts dropped, per-key ops, persisted, published
    s = gang.select("add", ["http://a:8100|2", "http://zzz|1", "http://b:8100|1"], client="1.2.3.4", cid="t1")
    assert s["keys"] == ["http://a:8100|2", "http://b:8100|1"] and s["by"] == "1.2.3.4" and s["expires_at"]
    assert eng.hub.latest("gang_sel")["keys"] == s["keys"]
    assert json.load(open(gang.sel_path))["keys"] == s["keys"]
    assert gang.select("toggle", ["http://b:8100|1"])["keys"] == ["http://a:8100|2"]

    osc = eng.osc
    osc.gang_async = False
    d = lambda addr, *args: osc.dispatch(addr, list(args), ("9.9.9.9", 5000))
    # all channels, NTP start handled by gang.command
    assert d("/svcr/gang/rec", 1)["ok"]
    assert sent[-1] == ([("a", 1), ("a", 2), ("b", 1)], "rec_start", None)
    # selection scope
    assert d("/svcr/gang/sel/rec", 1, "NEWS")["ok"]
    assert sent[-1] == ([("a", 2)], "rec_start", "NEWS")
    # host number (config order) and one channel; toggles only for one channel
    assert d("/svcr/gang/2/stop")["ok"] and sent[-1] == ([("b", 1)], "rec_stop", None)
    assert d("/svcr/gang/1/ch/2/monitor")["ok"] and sent[-1] == ([("a", 2)], "monitor_toggle", None)
    assert not d("/svcr/gang/monitor")["ok"]
    assert not d("/svcr/gang/3/rec", 1)["ok"]
    # transfer: off skips the recording channel, on skips channels without transfer
    assert d("/svcr/gang/transfer", 0)["ok"] and sent[-1] == ([("a", 2), ("b", 1)], "transfer_off", None)
    assert d("/svcr/gang/transfer", 1)["ok"] and sent[-1] == ([("a", 1), ("b", 1)], "transfer_on", None)
    assert d("/svcr/gang/take_reset")["ok"] and sent[-1][1] == "take_reset"
    # selection over OSC
    d("/svcr/gang/sel/clear")
    assert gang.selection()["keys"] == []
    n = len(sent)
    assert not d("/svcr/gang/sel/rec", 1)["ok"] and len(sent) == n      # empty selection: nothing done
    d("/svcr/gang/1/sel")                                                # host toggle -> all of host 1
    assert gang.selection()["keys"] == ["http://a:8100|1", "http://a:8100|2"]
    d("/svcr/gang/1/ch/1/sel", 0)
    assert gang.selection()["keys"] == ["http://a:8100|2"]

    # feedback
    m = osc._messages()
    assert m["/svcr/gang/state"] == "PART" and m["/svcr/gang/rec_count"] == 1 and m["/svcr/gang/ch_count"] == 3
    assert m["/svcr/gang/1/ch/1/state"] == "REC" and m["/svcr/gang/1/ch/1/time"] == "00:01:15"
    assert m["/svcr/gang/1/ch/2/sel"] == 1 and m["/svcr/gang/sel/count"] == 1 and m["/svcr/gang/sel/state"] == "STOP"
    assert m["/svcr/gang/2/label"] == "B" and m["/svcr/gang/2/online"] == 1
    fake[1]["online"] = False
    assert osc._messages()["/svcr/gang/2/ch/1/state"] == "OFF"

    # housekeeping: removed channel pruned, idle selection cleared after the timeout
    gang.select("add", ["http://a:8100|9"])
    gang._sel_housekeeping()
    assert gang.selection()["keys"] == ["http://a:8100|2"]
    gang.sel["ts"] -= 31 * 60
    gang._sel_housekeeping()
    assert gang.selection()["keys"] == [] and eng.hub.latest("gang_sel")["by"] == "timeout"
