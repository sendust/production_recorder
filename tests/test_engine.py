"""Integration tests: real ffmpeg with the lavfi TEST source (no DeckLink, no MediaMTX)."""
import filecmp
import json
import os
import shutil
import time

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
    assert len(files) >= 2 and all(f.startswith("T1_A_") and f.endswith(".mxf") for f in files)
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


def test_transfer_refused_for_mov(engine):
    eng, _, _ = engine
    eng.config.update(lambda c: c["channels"][0].update(codec="prores_mov"))
    wait_for(lambda: eng.channel(1).cfg.get("codec") == "prores_mov", 5)
    r = eng.command(1, "transfer_on")
    assert not r["ok"] and "disabled" in r["error"]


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
