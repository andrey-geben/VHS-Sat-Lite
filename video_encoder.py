"""Platform-aware FFmpeg H.264 encoder selection.

Windows builds historically used Intel Quick Sync (h264_qsv). On Linux/Ubuntu
(dexp) neither QSV nor VAAPI is usable, so software libx264 is the working
fallback. Set VHS_SAT_VIDEO_ENCODER=libx264 or h264_qsv to override.
"""
from __future__ import annotations

import os
import platform


def encoder_name() -> str:
    override = os.environ.get("VHS_SAT_VIDEO_ENCODER", "").strip().lower()
    if override in ("libx264", "h264_qsv"):
        return override
    return "h264_qsv" if platform.system() == "Windows" else "libx264"


def encoder_pix_fmt() -> str:
    return "nv12" if encoder_name() == "h264_qsv" else "yuv420p"


def video_encode_args(*, include_profile: bool = True) -> list[str]:
    """Codec/rate-control arguments shared by folder and network sources."""
    args = ["-c:v", encoder_name(), "-preset", "veryfast"]
    if include_profile:
        args += ["-profile:v", "main"]
    args += [
        "-pix_fmt", encoder_pix_fmt(),
        "-b:v", "2000k", "-maxrate", "2500k", "-bufsize", "5000k", "-g", "50",
        "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
    ]
    return args


def overlay_video_graph(overlay: str) -> str:
    """Append encoder-compatible pixel format conversion to a [vout] graph."""
    return (
        overlay.replace("[vout]", "[vout_enc]")
        + f"; [vout_enc]format={encoder_pix_fmt()}[vout]"
    )
