"""Recording codec profiles for a 1080i59.94 source.

Each profile owns: container/extension, whether file transfer is allowed,
video encoder args, audio layout and a nominal bitrate (used for the
"recordable time remaining" estimate).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List

PRORES_PROFILES: Dict[str, int] = {"lt": 1, "normal": 2, "hq": 3}
# Apple ProRes white paper, 1920x1080 29.97i (Mbps)
PRORES_MBPS = {"lt": 102.0, "normal": 147.0, "hq": 220.0}

# qmax 20: with qmax 12 hard scenes could not be compressed enough and overshot the rate
# (1 s peaks ~53 Mbps in "25M CBR" TS, ~54 Mbps in 35M XDCAM EX, "rc buffer underflow"
# bursts). 20 is the lowest cap that stayed within VBV on real footage (no underflow,
# TS peak 29 Mbps). non_linear_quant allows qmax <= 28.
_MPEG2_INTERLACED = [
    "-flags", "+ildct+ilme", "-alternate_scan", "1", "-intra_vlc", "1",
    "-non_linear_quant", "1", "-qmin", "1", "-qmax", "20", "-dc", "10",
    "-sc_threshold", "1000000000", "-g", "15", "-bf", "2",
]


@dataclass(frozen=True)
class CodecProfile:
    id: str
    label: str
    ext: str
    muxer: str
    transfer_allowed: bool
    video_args: List[str]
    audio: str              # "mono8_pcm24" | "mono8_pcm16" | "ac3_quad2"
    timecode: bool
    nominal_mbps: float
    extra_out_args: List[str] = field(default_factory=list)

    @property
    def fragmentable(self) -> bool:
        return self.muxer in ("mp4", "mov")


def _prores_args(profile: str) -> List[str]:
    return ["-c:v", "prores_ks", "-profile:v", str(PRORES_PROFILES[profile]), "-vendor", "apl0",
            "-pix_fmt", "yuv422p10le", "-flags", "+ildct+ilme"]


# "transfer": transfer methods that can carry the codec (config recording.transfer_method)
#   copy: binary growing-file copy - any container (MXF / MOV / MP4 / TS); MOV/MP4 get their
#         header region re-synced on close
#   bmx : bmxtranswrap rewrap into a new OP1a MXF (single body partition, index in the footer:
#         opens instantly however long the recording) - MXF sources only
CODECS: Dict[str, Dict] = {
    "xdcam50": {"label": "XDCAM HD422 50 (MXF)", "ext": "mxf", "transfer": ("copy", "bmx")},
    "xdcamex": {"label": "XDCAM EX 35 (MP4)", "ext": "mp4", "transfer": ("copy",)},
    "prores_mov": {"label": "ProRes 422 (MOV)", "ext": "mov", "transfer": ("copy",)},
    "prores_mxf": {"label": "ProRes 422 (MXF)", "ext": "mxf", "transfer": ("copy", "bmx")},
    "mpeg2ts": {"label": "MPEG-2 TS 25M (TS, 2xAC3 4ch)", "ext": "ts", "transfer": ("copy",)},
}


def get_profile(codec: str, prores_profile: str = "hq") -> CodecProfile:
    pcm24 = 8 * 48000 * 24 / 1e6
    pcm16 = 8 * 48000 * 16 / 1e6
    if codec == "xdcam50":
        # Identical to the production parameters of svcr2026 (closed GOP, strict GOP, bt709 tags).
        return CodecProfile(
            "xdcam50", CODECS[codec]["label"], "mxf", "mxf", True,
            ["-flags", "+ildct+ilme+cgop", "-field_order", "tt", "-c:v", "mpeg2video",
             "-pix_fmt", "yuv422p", "-profile:v", "0", "-level:v", "2",
             "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
             "-sc_threshold", "1000000000", "-g", "15", "-bf", "2", "-trellis", "0",
             "-mpv_flags", "strict_gop", "-b:v", "50M", "-maxrate", "50M", "-minrate", "50M",
             "-bufsize", "35000k"],
            "mono8_pcm24", True, 50 + pcm24)
    if codec == "xdcamex":
        return CodecProfile(
            "xdcamex", CODECS[codec]["label"], "mp4", "mp4", False,
            ["-c:v", "mpeg2video", "-pix_fmt", "yuv420p", "-profile:v", "4", "-level:v", "4",
             "-b:v", "35M", "-maxrate", "35M", "-bufsize", "9781248"] + _MPEG2_INTERLACED,
            "mono8_pcm16", True, 35 + pcm16)
    if codec in ("prores_mov", "prores_mxf"):
        p = prores_profile if prores_profile in PRORES_PROFILES else "hq"
        mxf = codec == "prores_mxf"
        return CodecProfile(
            codec, f"{CODECS[codec]['label']} {p.upper()}", "mxf" if mxf else "mov",
            "mxf" if mxf else "mov", mxf, _prores_args(p), "mono8_pcm24", True,
            PRORES_MBPS[p] + pcm24)
    if codec == "mpeg2ts":
        return CodecProfile(
            "mpeg2ts", CODECS[codec]["label"], "ts", "mpegts", True,
            ["-c:v", "mpeg2video", "-pix_fmt", "yuv420p", "-profile:v", "4", "-level:v", "4",
             "-b:v", "25M", "-minrate", "25M", "-maxrate", "25M", "-bufsize", "9781248"]
            + _MPEG2_INTERLACED,
            "ac3_quad2", False, 30.0, extra_out_args=["-muxrate", "30M"])
    raise ValueError(f"unknown codec {codec}")


def transfer_ok(codec: str, method: str) -> bool:
    """Can a channel recording `codec` transfer with the given transfer method?"""
    c = CODECS.get(codec)
    if c is None:
        return False
    return method in c["transfer"]


def codec_catalog(method: str = "copy") -> List[dict]:
    return [{"id": k, "label": v["label"], "ext": v["ext"], "transfer_allowed": transfer_ok(k, method),
             "copy_only": tuple(v["transfer"]) == ("copy",),
             "prores": k.startswith("prores"), "fragmentable": v["ext"] in ("mp4", "mov")}
            for k, v in CODECS.items()]
