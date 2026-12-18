"""Regression tests for choosing a working encoder and cheap auto strategy."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import codec_probe  # noqa: E402
import video_encoder  # noqa: E402
from sources.folder import FolderSource  # noqa: E402
from sources.stream import StreamSource  # noqa: E402


class VideoPipelineTest(unittest.TestCase):
    def test_linux_uses_software_libx264_not_broken_qsv(self):
        with patch.object(video_encoder.platform, "system", return_value="Linux"), \
             patch.dict(os.environ, {"VHS_SAT_VIDEO_ENCODER": ""}):
            self.assertEqual(video_encoder.encoder_name(), "libx264")
            self.assertEqual(video_encoder.encoder_pix_fmt(), "yuv420p")
            args = video_encoder.video_encode_args()
            self.assertIn("libx264", args)
            self.assertNotIn("h264_qsv", args)
            self.assertNotIn("nv12", args)
            self.assertIn("yuv420p", args)
            self.assertIn("aac", args)

    def test_windows_keeps_qsv_and_env_override_works(self):
        with patch.object(video_encoder.platform, "system", return_value="Windows"), \
             patch.dict(os.environ, {"VHS_SAT_VIDEO_ENCODER": ""}):
            self.assertEqual(video_encoder.encoder_name(), "h264_qsv")
            self.assertEqual(video_encoder.encoder_pix_fmt(), "nv12")
            self.assertIn("h264_qsv", video_encoder.video_encode_args())
        with patch.object(video_encoder.platform, "system", return_value="Windows"), \
             patch.dict(os.environ, {"VHS_SAT_VIDEO_ENCODER": "libx264"}):
            self.assertEqual(video_encoder.encoder_name(), "libx264")

    def test_auto_strategy_by_source_codecs(self):
        cases = [
            (("h264", ("aac",)), "copy"),
            (("h264", ()), "copy"),
            (("h264", ("mp2",)), "copy_video"),
            (("h264", ("aac", "mp2")), "copy_video"),
            (("h264", ("mp3",)), "copy_video"),
            (("mpeg2video", ("mp2",)), "encode"),
            (("hevc", ("aac",)), "encode"),
            ((None, ()), "encode"),
        ]
        for probed, expected in cases:
            with self.subTest(probed=probed), \
                 patch.object(codec_probe, "probe_stream_codecs", return_value=probed):
                self.assertEqual(codec_probe.auto_strategy_for_stream("http://x/y"), expected)

    def test_probe_parses_ffprobe_json_and_caches(self):
        codec_probe.clear_cache()
        payload = json.dumps({"streams": [
            {"codec_type": "video", "codec_name": "h264"},
            {"codec_type": "audio", "codec_name": "mp2"},
            {"codec_type": "audio", "codec_name": "mp2"},
        ]})
        result = types.SimpleNamespace(returncode=0, stdout=payload, stderr="")
        try:
            with patch.object(codec_probe.subprocess, "run", return_value=result) as run:
                first = codec_probe.probe_stream_codecs("http://example.test/live.m3u8")
                second = codec_probe.probe_stream_codecs("http://example.test/live.m3u8")
            self.assertEqual(first, ("h264", ("mp2",)))
            self.assertEqual(second, first)
            self.assertEqual(run.call_count, 1, "second lookup must come from cache")
        finally:
            codec_probe.clear_cache()

    def test_stream_command_encodes_audio_only_for_h264_mp2(self):
        with tempfile.TemporaryDirectory() as td:
            channel = {
                "id": 1, "source_type": "iptv", "codec_strategy": "auto",
                "stream_url": "http://example.test/live.m3u8", "hls_enabled": 1,
            }
            with patch("sources.stream.auto_strategy_for_stream", return_value="copy_video"):
                cmd = StreamSource(channel, base_dir=Path(td)).build_ffmpeg_cmd("hls")
            self.assertEqual(cmd[cmd.index("-c:v") + 1], "copy")
            self.assertEqual(cmd[cmd.index("-c:a") + 1], "aac")
            self.assertNotIn("libx264", cmd)
            self.assertNotIn("h264_qsv", cmd)
            self.assertTrue((Path(td) / "data" / "hls" / "1").is_dir())

    def test_explicit_encode_uses_libx264_on_linux_for_stream_and_folder(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            stream = StreamSource({
                "id": 1, "source_type": "iptv", "codec_strategy": "encode",
                "stream_url": "http://example.test/live.m3u8", "hls_enabled": 1,
            }, base_dir=root)
            clips = root / "clips"
            clips.mkdir()
            (clips / "dummy.mp4").write_bytes(b"not-a-real-video")
            folder = FolderSource({
                "id": 2, "source_type": "folder", "codec_strategy": "encode",
                "folder": str(clips), "rotation": "name", "file_extensions": "mp4",
                "bumper_enabled": 0, "reshuffle_on_loop": 0, "hls_enabled": 1,
            }, base_dir=root)
            with patch.object(video_encoder.platform, "system", return_value="Linux"), \
                 patch.dict(os.environ, {"VHS_SAT_VIDEO_ENCODER": ""}):
                stream_cmd = stream.build_ffmpeg_cmd("hls")
                folder_cmd = folder.build_ffmpeg_cmd("hls")
            for cmd in (stream_cmd, folder_cmd):
                self.assertEqual(cmd[cmd.index("-c:v") + 1], "libx264")
                self.assertEqual(cmd[cmd.index("-pix_fmt") + 1], "yuv420p")
                self.assertNotIn("h264_qsv", cmd)


if __name__ == "__main__":
    unittest.main()
