"""Stream source for IPTV and camera URLs (HLS / MPEG-TS / RTSP / RTMP)."""
from __future__ import annotations

from pathlib import Path
from urllib.parse import quote, urlparse

from codec_probe import auto_strategy_for_stream
from frozen_utils import ffmpeg_path
from video_encoder import overlay_video_graph, video_encode_args


def _merge_auth(url: str, user: str, password: str) -> str:
    if not user and not password:
        return url
    parsed = urlparse(url)
    if parsed.username or parsed.password:
        return url  # already embedded
    auth = f"{quote(user, safe='')}:{quote(password, safe='')}@" if user else ""
    netloc = f"{auth}{parsed.hostname or ''}"
    if parsed.port:
        netloc += f":{parsed.port}"
    return parsed._replace(netloc=netloc).geturl()


class StreamSource:
    def __init__(self, channel: dict, base_dir: Path | None = None):
        self.channel = channel
        self.data_dir = (base_dir or Path(__file__).resolve().parent.parent) / "data"

    # ---------- single-process mode (default) ----------
    def build_ffmpeg_cmd(self, output: str) -> list[str]:
        c = self.channel
        url = _merge_auth(
            c.get("stream_url") or "",
            c.get("stream_user") or "",
            c.get("stream_pass") or "",
        )
        if not url:
            raise RuntimeError("stream_url is empty")

        cmd = [ffmpeg_path(), "-hide_banner", "-loglevel", "warning",
               "-progress", "pipe:1", "-nostats"]

        if url.startswith("rtsp://"):
            cmd += ["-rtsp_transport", "tcp"]

        if url.startswith(("http://", "https://")):
            cmd += ["-reconnect", "1",
                    "-reconnect_streamed", "1",
                    "-reconnect_delay_max", "10"]

        cmd += ["-i", url]

        # Overlay extra inputs (PiP PNG) — MUST be right after -i url,
        # before codec options and before -fflags/-avoid_negative_ts.
        from overlays import overlay_extra_inputs
        extra = overlay_extra_inputs(c)
        if extra:
            cmd += extra

        cmd += ["-fflags", "+genpts", "-avoid_negative_ts", "make_zero"]

        from overlays import (build_overlay_filter, overlay_output_args,
                              overlay_forces_encode)
        strategy = (c.get("codec_strategy") or "auto").lower()
        overlay_active = overlay_forces_encode(c)
        if strategy == "auto":
            strategy = "encode" if overlay_active else auto_strategy_for_stream(url)
        elif overlay_active:
            # Overlay filters need raw frames; copy/copy_video cannot work.
            strategy = "encode"

        if strategy == "copy":
            cmd += ["-c", "copy"]
        elif strategy == "encode":
            cmd += video_encode_args()
        elif strategy == "copy_video":
            cmd += [
                "-c:v", "copy",
                "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
            ]
        else:
            cmd += ["-c", "copy"]

        if overlay_active:
            overlay = build_overlay_filter(c)
            if overlay:
                cmd += ["-filter_complex", overlay_video_graph(overlay)]
                cmd += overlay_output_args()

        if output == "multicast":
            addr = c.get("multicast_addr") or "239.1.1.1"
            port = c.get("multicast_port") or 5000
            cmd += ["-muxdelay", "0.1", "-f", "mpegts",
                    f"udp://{addr}:{port}?pkt_size=1316"]
        elif output == "hls":
            hls_dir = self.data_dir / "hls" / str(c["id"])
            hls_dir.mkdir(parents=True, exist_ok=True)
            cmd += [
                "-f", "hls",
                "-hls_time", "6",
                "-hls_list_size", "6",
                "-hls_init_time", "2",
                "-start_number", "0",
                "-hls_flags", "delete_segments+omit_endlist+temp_file",
                "-hls_segment_filename", str(hls_dir / "seg_%05d.ts"),
                str(hls_dir / "index.m3u8"),
            ]
        else:
            raise ValueError(f"unknown output: {output}")

        return cmd

    # ---------- two-process mode (only for active pip_image schedule) ----------
    def build_source_cmd(self, port: int) -> list[str]:
        """FFmpeg #1: read provider URL, copy codecs, write MPEG-TS to TCP."""
        c = self.channel
        url = _merge_auth(
            c.get("stream_url") or "",
            c.get("stream_user") or "",
            c.get("stream_pass") or "",
        )
        if not url:
            raise RuntimeError("stream_url is empty")

        cmd = [ffmpeg_path(), "-hide_banner", "-loglevel", "warning",
               "-nostats"]

        if url.startswith("rtsp://"):
            cmd += ["-rtsp_transport", "tcp"]

        if url.startswith(("http://", "https://")):
            cmd += ["-reconnect", "1",
                    "-reconnect_streamed", "1",
                    "-reconnect_delay_max", "10"]

        cmd += ["-i", url, "-c", "copy", "-f", "mpegts",
                f"tcp://127.0.0.1:{port}?listen=1"]
        return cmd

    def build_overlay_cmd(self, port: int, output: str = "hls") -> list[str]:
        """FFmpeg #2: read TCP, apply overlays, encode, write output."""
        c = self.channel
        cmd = [ffmpeg_path(), "-hide_banner", "-loglevel", "warning",
               "-progress", "pipe:1", "-nostats",
               "-i", f"tcp://127.0.0.1:{port}"]

        from overlays import overlay_extra_inputs
        extra = overlay_extra_inputs(c)
        if extra:
            cmd += extra

        cmd += ["-fflags", "+genpts", "-avoid_negative_ts", "make_zero"]

        cmd += video_encode_args(include_profile=False)

        from overlays import build_overlay_filter, overlay_output_args
        overlay = build_overlay_filter(c)
        if overlay:
            cmd += ["-filter_complex", overlay_video_graph(overlay)]
            cmd += overlay_output_args()

        if output == "multicast":
            addr = c.get("multicast_addr") or "239.1.1.1"
            port_out = c.get("multicast_port") or 5000
            cmd += ["-muxdelay", "0.1", "-f", "mpegts",
                    f"udp://{addr}:{port_out}?pkt_size=1316"]
        elif output == "hls":
            hls_dir = self.data_dir / "hls" / str(c["id"])
            hls_dir.mkdir(parents=True, exist_ok=True)
            cmd += [
                "-sn",
                "-map", "0:v:0", "-map", "0:a:0?",
                "-f", "hls",
                "-hls_time", "6",
                "-hls_list_size", "6",
                "-start_number", "0",
                "-hls_flags", "delete_segments+omit_endlist+temp_file",
                "-hls_segment_filename", str(hls_dir / "seg_%05d.ts"),
                str(hls_dir / "index.m3u8"),
            ]
        else:
            raise ValueError(f"unknown output: {output}")

        return cmd
