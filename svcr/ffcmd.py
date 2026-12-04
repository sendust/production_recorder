"""ffmpeg command construction (pure functions, unit-testable).

One ffmpeg process per channel. It always produces the preview (when enabled)
and, in record mode, the recording output as well.

Preview goes out as MPEG-TS over UDP to 127.0.0.1 and MediaMTX pulls it
(path source udp+mpegts://). UDP output cannot fail when the receiver is gone, so a
MediaMTX crash or restart never kills an ongoing recording (RTSP push would).
"""
from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional

from .codecs import CodecProfile

AUDIO_PAIRS = ("12", "34", "56", "78")
# Fragmented MP4/MOV: a moof every second, no moov needed at the end -> playable after a crash.
FRAG_MOVFLAGS = "+frag_keyframe+empty_moov+default_base_moof"
FRAG_DURATION_US = "1000000"
_UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


@dataclass
class PreviewPlan:
    udp_host: str
    port_base: int          # video = base, a12..a78 = base+1..base+4
    vcodec: str             # h264_nvenc | libx264
    height: int = 360


def sanitize(text: str) -> str:
    return _UNSAFE.sub("_", text or "").strip(" .")


TAG_MAX = 80
_TAG_KEEP = set(" -_.()")


def safe_tag(text) -> str:
    """File-name-safe tag: letters of any script (Hangul, CJK, Latin...), digits, space and
    - _ . ( ) are kept; every other character (shell/URL/SMB specials such as ' " ` $ & ; # % !
    [ ] { } ~ ^ + = , @, path separators, control characters, emoji) becomes "_".
    NFC first: a decomposed Hangul syllable (macOS input) would otherwise lose its jamo.
    Runs of "_" / spaces collapse, and "_ - ." are trimmed from both ends."""
    import unicodedata
    t = unicodedata.normalize("NFC", str(text or ""))
    t = "".join(c if (c.isalnum() or c in _TAG_KEEP) else "_" for c in t)
    t = re.sub(r"\s+", " ", t)
    t = re.sub(r"[ _]*_[ _]*", "_", t)          # "a_ _b", "a _b", "a__b" -> "a_b"
    return t.strip(" _-.")[:TAG_MAX].strip(" _-.")


def render_basename(template: str, ch: dict, tag: str, host: str, codec: str,
                    segmented: bool, now: Optional[datetime] = None, take: Optional[int] = None) -> str:
    """Expand the filename template. Tokens: {prefix} {tag} {name} {id} {host} {codec} {date} {time} {take}.
    {prefix}/{tag} expand to "value_" when set, otherwise to nothing.
    take (take numbering on): "[N]". Without a {take} token in the template it follows the tag:
    "NEWS_[3]_" ("[3]_" without a tag). take=None: numbering off, {take} expands to nothing.
    For segmented recordings {date}/{time} become strftime codes evaluated by ffmpeg per segment."""
    now = now or datetime.now()

    def lit(s: str) -> str:
        s = sanitize(s)
        return s.replace("%", "%%") if segmented else s

    values = {
        "prefix": lit(ch.get("prefix", "")) + "_" if ch.get("prefix") else "",
        "tag": lit(safe_tag(tag)) + "_" if safe_tag(tag) else "",
        "name": lit(ch.get("name", "")),
        "id": str(ch.get("id", "")),
        "host": lit(host),
        "codec": lit(codec),
        "date": "%Y%m%d" if segmented else now.strftime("%Y%m%d"),
        "time": "%H%M%S" if segmented else now.strftime("%H%M%S"),
        "take": f"[{int(take)}]" if take else "",
    }
    if take and "{take}" not in template:
        values["tag"] += values["take"] + "_"
    out = template
    for k, v in values.items():
        out = out.replace("{" + k + "}", v)
    out = out.replace("/", "_")
    return out or f"ch{ch.get('id')}_{values['date']}_{values['time']}"


def dropframe_timecode(now: Optional[datetime] = None) -> str:
    """Wall-clock based 29.97 drop-frame timecode (HH:MM:SS;FF)."""
    now = now or datetime.now()
    ff = int(now.microsecond / 1_000_000 * 30)
    if now.second == 0 and now.minute % 10 != 0 and ff < 2:
        ff = 2
    return f"{now.hour:02d}:{now.minute:02d}:{now.second:02d};{ff:02d}"


def input_args(ch: dict, test: bool, wait_for_signal: float = 0.0, wait_for_ntp: str = "",
               ntp_timeout: float = 0.0) -> List[str]:
    if test:
        return ["-re", "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=60000/1001",
                "-re", "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000:beep_factor=4"]
    if not ch.get("device"):
        raise ValueError(f"channel {ch.get('id')} has no DeckLink device configured")
    depth = str(ch.get("audio_depth") or 16)
    return (["-f", "decklink", "-format_code", ch.get("format_code") or "Hi59", "-channels", "8",
             "-audio_depth", depth]
            # patched ffmpeg only: drop the card's "no input" frames (colour bars) at start
            + (["-wait_for_signal", f"{wait_for_signal:g}"] if wait_for_signal > 0 else [])
            # patched ffmpeg only: start on the frame at this NTP time of day (ntpstart.py)
            + (["-wait_for_ntp", wait_for_ntp, "-wait_for_ntp_timeout", f"{ntp_timeout:g}"]
               if wait_for_ntp else [])
            + shlex.split(ch.get("input_extra") or "")
            + ["-i", ch["device"]])


def _preview_video_args(plan: PreviewPlan) -> List[str]:
    if plan.vcodec == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p1", "-tune", "ll", "-g", "30", "-bf", "0",
                "-b:v", "1500k", "-pix_fmt", "yuv420p"]
    return ["-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-g", "30",
            "-bf", "0", "-b:v", "1500k", "-pix_fmt", "yuv420p"]


def build_command(ch: dict, *, record: bool, test: bool, profile: Optional[CodecProfile],
                  output_path: str = "", segmented: bool = False, segment_sec: float = 3600,
                  preview: Optional[PreviewPlan] = None, timecode: str = "",
                  ffmpeg: str = "ffmpeg", fragmented: bool = False,
                  wait_for_signal: float = 0.0, wait_for_ntp: str = "",
                  ntp_timeout: float = 0.0) -> List[str]:
    if not record and preview is None:
        raise ValueError("nothing to do: neither record nor preview")
    vin = "[0:v]"
    ain = "[1:a]" if test else "[0:a]"

    graph: List[str] = []
    vsrc = "vsrc"
    if test:
        # 59.94p test pattern -> 1080i59.94 TFF (same shape as the DeckLink Hi59 input)
        graph.append(f"{vin}tinterlace=4,setfield=tff[{vsrc}]")
    else:
        graph.append(f"{vin}setfield=tff[{vsrc}]")

    v_outs, a_outs = [], []
    if record:
        v_outs.append("vrec")
    if preview:
        v_outs.append("vpv0")
    if len(v_outs) == 1:
        graph.append(f"[{vsrc}]null[{v_outs[0]}]")
    else:
        graph.append(f"[{vsrc}]split={len(v_outs)}" + "".join(f"[{o}]" for o in v_outs))
    if preview:
        # Keep only the top field (540 lines): no combing, nearly free compared to a deinterlacer.
        pw = int(round(preview.height * 16 / 9 / 2)) * 2   # field=top gives 1920x540; force 16:9
        graph.append(f"[vpv0]field=top,scale={pw}:{preview.height},setsar=1,format=yuv420p[vprev]")

    # Audio. Test source is mono -> duplicate to 8 channels so every meter moves.
    pans: List[str] = []
    if record and profile:
        if profile.audio == "ac3_quad2":
            pans += ["quad|c0=c0|c1=c1|c2=c2|c3=c3", "quad|c0=c4|c1=c5|c2=c6|c3=c7"]
            a_outs += ["arec0", "arec1"]
        else:
            pans += [f"mono|c0=c{i}" for i in range(8)]
            a_outs += [f"arec{i}" for i in range(8)]
    if preview:
        for i, pair in enumerate(AUDIO_PAIRS):
            pans.append(f"stereo|c0=c{2 * i}|c1=c{2 * i + 1}")
            a_outs.append(f"apv{pair}")
    if a_outs:
        if test:
            graph.append(f"{ain}pan=7.1|" + "|".join(f"c{i}=c0" for i in range(8)) + "[a8]")
            asrc = "[a8]"
        else:
            asrc = ain
        if len(a_outs) == 1:
            graph.append(f"{asrc}pan={pans[0]}[{a_outs[0]}]")
        else:
            graph.append(f"{asrc}asplit={len(a_outs)}" + "".join(f"[s_{o}]" for o in a_outs))
            for o, p in zip(a_outs, pans):
                graph.append(f"[s_{o}]pan={p}[{o}]")

    cmd = [ffmpeg, "-hide_banner", "-y", "-loglevel", "level+info",
           "-nostats", "-stats_period", "0.5", "-progress", "pipe:1"]
    cmd += input_args(ch, test, wait_for_signal, wait_for_ntp, ntp_timeout)
    cmd += ["-filter_complex", ";".join(graph)]

    if record and profile:
        cmd += ["-map", "[vrec]"] + [x for o in a_outs if o.startswith("arec") for x in ("-map", f"[{o}]")]
        cmd += profile.video_args
        if profile.audio == "ac3_quad2":
            cmd += ["-c:a", "ac3", "-b:a", "384k"]
        elif profile.audio == "mono8_pcm16":
            cmd += ["-c:a", "pcm_s16le"]
        else:
            cmd += ["-c:a", "pcm_s24le"]
        cmd += ["-ar", "48000"]
        if profile.timecode and timecode:
            cmd += ["-timecode", timecode]
        cmd += profile.extra_out_args
        frag = fragmented and profile.fragmentable
        if segmented:
            cmd += ["-f", "segment", "-segment_format", profile.muxer,
                    "-segment_time", f"{segment_sec:g}", "-strftime", "1",
                    # every segment is a stand-alone clip starting at 0 (players otherwise show
                    # segment N as minute N.. of one long recording); timecode still continues
                    "-reset_timestamps", "1"]
            if frag:
                cmd += ["-segment_format_options",
                        f"movflags={FRAG_MOVFLAGS}:frag_duration={FRAG_DURATION_US}"]
            if profile.timecode:
                cmd += ["-increment_tc", "1"]
            cmd += [output_path]
        else:
            if frag:
                cmd += ["-movflags", FRAG_MOVFLAGS, "-frag_duration", FRAG_DURATION_US]
            cmd += ["-f", profile.muxer, output_path]

    if preview:
        h, p = preview.udp_host, preview.port_base
        cmd += ["-map", "[vprev]"] + _preview_video_args(preview)
        cmd += ["-f", "mpegts", f"udp://{h}:{p}?pkt_size=1316"]
        for i, pair in enumerate(AUDIO_PAIRS, start=1):
            cmd += ["-map", f"[apv{pair}]", "-c:a", "libopus", "-b:a", "48k", "-ac", "2",
                    "-f", "mpegts", f"udp://{h}:{p + i}?pkt_size=1316"]
    return cmd
