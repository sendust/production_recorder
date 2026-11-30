"""Proxy encoder: low-resolution H.264 + catalog JPEGs made from the MXF being recorded.

Per recorded file (segment) one job:
    <proxy root>/<file name without .mxf>/<file name>.mp4    H.264 proxy (+ AAC, + timecode track)
    <proxy root>/<file name without .mxf>/00012345.jpg        catalog image, name = source frame number
<proxy root> = proxy.path, or the channel's target_path when that is empty.

The source is read while ffmpeg is still writing it: a feeder thread follows the growing file
and pipes the bytes into a separate ffmpeg (`-f mxf -i pipe:0`); at the channel's "file closed"
event it sends the rest (footer included) and closes the pipe, so the proxy ffmpeg finishes on
its own. ffmpeg's MXF demuxer reads an OP1a stream sequentially, no index needed.

Catalog images: one ffmpeg filter graph
    setpts=round(N/FRAME_RATE/TB) pts = frame number in the source file (frame rate time base)
    yadif / scale / select        first frame + scene change (gt(scene,th), at least min_gap apart)
                                  + every interval seconds since the last image
    image2 -frame_pts 1           the file name is the pts = the source frame number
The proxy encoder runs at low CPU priority (nice 10): the recording always wins.
"""
from __future__ import annotations

import collections
import os
import subprocess
import threading
import time
from typing import Dict, List, Optional

PROXY_DEFAULTS = {
    "path": "",                  # proxy root; "" = the channel's target_path
    "video_encoder": "libx264",  # libx264 | h264_nvenc (NVENC session cap shared with previews)
    "height": 360,
    "video_kbps": 1200,
    "x264_preset": "veryfast",
    "gop_sec": 1.0,
    "deinterlace": True,
    "audio_tracks": "1,2",       # source mono tracks in the proxy ("" = no audio); odd -> L, even -> R
    "audio_kbps": 128,
    "fragmented": True,          # fragmented MP4: playable while it grows and after a crash
    "catalog_enabled": True,
    "catalog_height": 270,
    "catalog_quality": 4,        # JPEG qscale 2 (best) .. 31
    "scene_threshold": 0.3,      # 0 = no scene-change images
    "min_gap_sec": 1.0,          # minimum time between two scene-change images
    "interval_sec": 10.0,        # an image at least every N seconds (0 = off)
}
X264_PRESETS = ("ultrafast", "superfast", "veryfast", "faster", "fast", "medium")
SOURCE_WAIT = 120.0      # wait this long for the recording file to appear / get its header
MIN_SOURCE_BYTES = 256 * 1024
STALL_SEC = 600.0        # no growth and no "closed" event for this long: give up following
CHUNK = 4 * 1024 * 1024
NVENC_KEY = 1000         # NvencAllocator key = NVENC_KEY + channel id (previews use the channel id)


def validate(p: dict, errors: List[str]) -> dict:
    out = dict(PROXY_DEFAULTS)
    out.update({k: v for k, v in (p or {}).items() if k in PROXY_DEFAULTS})

    def num(key, lo, hi, cast=float):
        try:
            v = cast(out[key])
            if not lo <= v <= hi:
                raise ValueError
            out[key] = v
        except (TypeError, ValueError):
            errors.append(f"proxy.{key} must be between {lo} and {hi}")

    out["path"] = str(out["path"] or "").strip()
    if out["path"] and not out["path"].startswith("/"):
        errors.append("proxy.path must be an absolute path (or empty = channel target_path)")
    if out["video_encoder"] not in ("libx264", "h264_nvenc"):
        errors.append("proxy.video_encoder must be libx264 or h264_nvenc")
    if out["x264_preset"] not in X264_PRESETS:
        errors.append(f"proxy.x264_preset must be one of {', '.join(X264_PRESETS)}")
    num("height", 144, 1080, int)
    num("video_kbps", 100, 20000, int)
    num("gop_sec", 0.2, 10)
    num("audio_kbps", 32, 512, int)
    num("catalog_height", 72, 1080, int)
    num("catalog_quality", 2, 31, int)
    num("scene_threshold", 0, 1)
    num("min_gap_sec", 0, 600)
    num("interval_sec", 0, 3600)
    for k in ("deinterlace", "fragmented", "catalog_enabled"):
        out[k] = bool(out[k])
    if isinstance(out["height"], int):
        out["height"] -= out["height"] % 2
    tracks = str(out["audio_tracks"] or "").replace(" ", "")
    try:
        nums = [int(t) for t in tracks.split(",") if t]
        if any(not 1 <= n <= 8 for n in nums) or len(set(nums)) != len(nums):
            raise ValueError
        out["audio_tracks"] = ",".join(map(str, nums))
    except ValueError:
        errors.append("proxy.audio_tracks: comma separated track numbers 1-8 (e.g. 1,2), empty = no audio")
    return out


def proxy_dir(root: str, src: str) -> str:
    return os.path.join(root, os.path.splitext(os.path.basename(src))[0])


def select_expr(p: dict) -> str:
    terms = ["eq(n,0)"]
    if p["scene_threshold"] > 0:
        terms.append(f"gt(scene,{p['scene_threshold']:g})*gte(t-prev_selected_t,{p['min_gap_sec']:g})")
    if p["interval_sec"] > 0:
        # 10 ms tolerance: t is a double (frame 150 at 30000/1001 = 5.00499.. s)
        terms.append(f"gte(t-prev_selected_t,{max(0.0, p['interval_sec'] - 0.01):g})")
    return "+".join(terms)


def build_command(ffmpeg: str, p: dict, out_dir: str, base: str, nvenc: bool) -> List[str]:
    """ffmpeg command reading the MXF from stdin. Outputs: <out_dir>/<base>.mp4 (+ JPEGs)."""
    deint = "yadif=0," if p["deinterlace"] else ""
    cat = p["catalog_enabled"]
    g = [f"[0:v:0]setpts=round(N/FRAME_RATE/TB),{deint}" + ("split=2[v0][c0]" if cat else "null[v0]"),
         f"[v0]scale=-2:{p['height']},format=yuv420p[pv]"]
    if cat:
        g.append(f"[c0]scale=-2:{p['catalog_height']},select='{select_expr(p)}'[cat]")
    tracks = [int(t) - 1 for t in str(p["audio_tracks"]).split(",") if t]
    if len(tracks) == 1:
        g.append(f"[0:a:{tracks[0]}]pan=stereo|c0=c0|c1=c0[aout]")
    elif tracks:
        ins = "".join(f"[0:a:{t}]" for t in tracks)
        left = "+".join(f"c{i}" for i in range(0, len(tracks), 2))
        right = "+".join(f"c{i}" for i in range(1, len(tracks), 2))
        g.append(f"{ins}amerge=inputs={len(tracks)},pan=stereo|c0<{left}|c1<{right}[aout]")
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostats", "-progress", "pipe:1", "-y",
           "-f", "mxf", "-i", "pipe:0", "-filter_complex", ";".join(g), "-map", "[pv]"]
    if tracks:
        cmd += ["-map", "[aout]", "-c:a", "aac", "-b:a", f"{p['audio_kbps']}k"]
    gop = f"{p['gop_sec']:g}"
    kbps = p["video_kbps"]
    rate = ["-b:v", f"{kbps}k", "-maxrate", f"{int(kbps * 1.5)}k", "-bufsize", f"{kbps * 2}k"]
    if nvenc:
        cmd += ["-c:v", "h264_nvenc", "-preset", "p4", "-profile:v", "high", *rate,
                "-force_key_frames", f"expr:gte(t,n_forced*{gop})", "-g", "300"]
    else:
        cmd += ["-c:v", "libx264", "-preset", p["x264_preset"], "-profile:v", "high", *rate,
                "-force_key_frames", f"expr:gte(t,n_forced*{gop})", "-sc_threshold", "0"]
    cmd += ["-movflags", "+frag_keyframe+empty_moov+default_base_moof+delay_moov" if p["fragmented"] else "+faststart",
            os.path.join(out_dir, base + ".mp4")]
    if cat:
        cmd += ["-map", "[cat]", "-fps_mode", "passthrough", "-frame_pts", "1",
                "-c:v", "mjpeg", "-q:v", str(p["catalog_quality"]), "-f", "image2",
                os.path.join(out_dir, "%08d.jpg")]
    return cmd


class _Job:
    def __init__(self, src: str, out_dir: str, limit_mbps: float):
        self.src, self.out_dir = src, out_dir
        self.base = os.path.splitext(os.path.basename(src))[0]
        self.limit = max(0.0, float(limit_mbps or 0)) * 1e6 / 8
        self.closed = False
        self.state = "waiting"     # waiting | encoding | finalizing | done | error | stopped
        self.error = ""
        self.read = 0
        self.size = 0
        self.out_sec = 0.0         # proxy duration encoded so far
        self.speed = ""
        self.images = 0
        self.encoder = ""
        self.started = time.time()
        self.finished = 0.0
        self.proc: Optional[subprocess.Popen] = None
        self.tail: collections.deque = collections.deque(maxlen=20)
        self.stop = threading.Event()

    @property
    def active(self) -> bool:
        return self.state in ("waiting", "encoding", "finalizing")

    def as_dict(self) -> dict:
        return {"file": os.path.basename(self.src), "dir": self.out_dir, "state": self.state,
                "error": self.error, "read": self.read, "size": self.size, "closed": self.closed,
                "pct": round(min(100.0, self.read / self.size * 100), 1) if self.size else 0.0,
                "out_sec": round(self.out_sec, 1), "speed": self.speed, "images": self.images,
                "encoder": self.encoder, "limit_mbps": round(self.limit * 8 / 1e6)}


class ProxyEncoder:
    """One per channel. segment_opened / segment_closed are called from the channel thread
    and never block; each job runs on its own threads."""

    def __init__(self, channel_name: str, ch_id: int, logger, ctx):
        self.channel_name, self.ch_id, self.log, self.ctx = channel_name, ch_id, logger, ctx
        self._lock = threading.Lock()
        self._jobs: List[_Job] = []
        self._by_src: Dict[str, _Job] = {}

    def has(self, src: str) -> bool:
        with self._lock:
            return src in self._by_src

    def segment_opened(self, src: str, root: str, limit_mbps: float = 0.0) -> None:
        with self._lock:
            if src in self._by_src:
                return
            job = _Job(src, proxy_dir(root, src), limit_mbps)
            self._by_src[src] = job
            self._jobs.append(job)
            self._jobs = [j for j in self._jobs if j.active or time.time() - j.finished < 3600][-20:]
            self._by_src = {j.src: j for j in self._jobs}
        self.log.info("[%s] proxy queued %s -> %s%s", self.channel_name, src, job.out_dir,
                      f" (catch-up limited to {limit_mbps:g} Mbps)" if limit_mbps else "")
        threading.Thread(target=self._run, args=(job,), name=f"proxy-{self.ch_id}", daemon=True).start()

    def segment_closed(self, src: str) -> None:
        with self._lock:
            job = self._by_src.get(src)
        if job:
            job.closed = True

    def status(self) -> Optional[dict]:
        with self._lock:
            jobs = [j.as_dict() for j in self._jobs[-3:]]
        if not jobs:
            return None
        return {"jobs": jobs, "active": sum(1 for j in jobs if j["state"] in ("waiting", "encoding", "finalizing"))}

    def clear_finished(self) -> None:
        with self._lock:
            self._jobs = [j for j in self._jobs if j.active]
            self._by_src = {j.src: j for j in self._jobs}

    def shutdown(self, wait: float = 20.0) -> None:
        with self._lock:
            jobs = [j for j in self._jobs if j.active]
        for j in jobs:
            j.closed = True
            j.stop.set()
        deadline = time.monotonic() + wait
        for j in jobs:
            while j.active and time.monotonic() < deadline:
                time.sleep(0.1)

    # ------------------------------------------------------------------ job
    def _count_images(self, job: _Job) -> None:
        try:
            job.images = sum(1 for e in os.scandir(job.out_dir) if e.name.endswith(".jpg"))
        except OSError:
            pass

    def _run(self, job: _Job) -> None:
        nvenc_key = None
        try:
            p = self.ctx.config.section("proxy")
            deadline = time.monotonic() + SOURCE_WAIT
            while not job.stop.is_set():
                try:
                    if os.path.getsize(job.src) >= MIN_SOURCE_BYTES or job.closed:
                        break
                except OSError:
                    pass
                if time.monotonic() > deadline:
                    raise RuntimeError("녹화 파일이 생기지 않음")
                time.sleep(0.5)
            os.makedirs(job.out_dir, exist_ok=True)
            use_nvenc = False
            if p["video_encoder"] == "h264_nvenc":
                nvenc_key = NVENC_KEY + self.ch_id
                use_nvenc = self.ctx.nvenc.acquire(nvenc_key)
                if not use_nvenc:
                    nvenc_key = None
                    self.log.info("[%s] proxy: NVENC not available, using libx264", self.channel_name)
            job.encoder = "h264_nvenc" if use_nvenc else "libx264"
            cmd = build_command(self.ctx.ffmpeg, p, job.out_dir, job.base, use_nvenc)
            self.log.debug("[%s] proxy cmd: %s", self.channel_name, " ".join(cmd))
            job.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, preexec_fn=lambda: os.nice(10))
            threading.Thread(target=self._read_progress, args=(job,), daemon=True).start()
            threading.Thread(target=self._read_err, args=(job,), daemon=True).start()
            job.state = "encoding"
            self._feed(job)
            job.state = "finalizing"
            try:
                job.proc.stdin.close()
            except OSError:
                pass
            try:
                rc = job.proc.wait(timeout=120)
            except subprocess.TimeoutExpired:
                job.proc.kill()
                rc = job.proc.wait()
            self._count_images(job)
            if job.stop.is_set() and not job.closed:
                job.state = "stopped"
            elif rc != 0:
                raise RuntimeError(f"ffmpeg rc={rc}: {' / '.join(list(job.tail)[-2:])[:300]}")
            else:
                job.state = "done"
                self.log.info("[%s] proxy done %s (%.0f s, %d catalog images)", self.channel_name,
                              job.out_dir, job.out_sec, job.images)
        except Exception as e:
            job.state, job.error = "error", str(e)[:300]
            self.log.warning("[%s] proxy failed for %s: %s", self.channel_name, job.src, job.error)
            if job.proc and job.proc.poll() is None:
                job.proc.kill()
        finally:
            job.finished = time.time()
            if nvenc_key is not None:
                self.ctx.nvenc.release(nvenc_key)

    def _feed(self, job: _Job) -> None:
        """Follow the growing source into ffmpeg's stdin until the file is closed."""
        idle_since, last_count = None, 0.0
        t0 = time.monotonic()
        with open(job.src, "rb") as f:
            while True:
                if job.proc.poll() is not None:
                    raise RuntimeError(f"ffmpeg ended early (rc={job.proc.returncode}): "
                                       f"{' / '.join(list(job.tail)[-2:])[:300]}")
                buf = f.read(CHUNK)
                if buf:
                    idle_since = None
                    try:
                        job.proc.stdin.write(buf)
                    except (BrokenPipeError, OSError):
                        raise RuntimeError(f"ffmpeg pipe closed: {' / '.join(list(job.tail)[-2:])[:300]}")
                    job.read += len(buf)
                    if job.limit:
                        ahead = job.read / job.limit - (time.monotonic() - t0)
                        if ahead > 0:
                            time.sleep(min(ahead, 1.0))
                else:
                    try:
                        job.size = os.fstat(f.fileno()).st_size
                    except OSError:
                        pass
                    if job.closed and job.read >= job.size:
                        time.sleep(0.3)                     # last write of the closing ffmpeg
                        if os.fstat(f.fileno()).st_size <= job.read:
                            return
                        continue
                    if job.stop.is_set():
                        return
                    idle_since = idle_since or time.monotonic()
                    if time.monotonic() - idle_since > STALL_SEC:
                        self.log.warning("[%s] proxy: %s stopped growing for %d s, finishing",
                                         self.channel_name, job.src, STALL_SEC)
                        return
                    job.limit = 0.0                         # caught up with the recording
                    time.sleep(0.2)
                job.size = max(job.size, job.read)
                if time.monotonic() - last_count > 2:
                    last_count = time.monotonic()
                    self._count_images(job)

    @staticmethod
    def _read_progress(job: _Job) -> None:
        for line in iter(job.proc.stdout.readline, b""):
            k, _, v = line.decode(errors="replace").strip().partition("=")
            if k == "out_time_us":
                try:
                    job.out_sec = max(0.0, int(v) / 1e6)
                except ValueError:
                    pass
            elif k == "speed":
                job.speed = v

    @staticmethod
    def _read_err(job: _Job) -> None:
        for line in iter(job.proc.stderr.readline, b""):
            s = line.decode(errors="replace").strip()
            if s:
                job.tail.append(s)
