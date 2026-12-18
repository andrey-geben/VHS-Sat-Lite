"""Regression tests for running VHS-Sat-Lite from source on Linux."""
from __future__ import annotations

import importlib
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class LinuxCompatibilityTest(unittest.TestCase):
    def test_posix_tools_fall_back_to_path(self):
        import frozen_utils as fu

        with patch.object(fu.sys, "platform", "linux"), \
             patch.object(fu, "APP_ROOT", Path("/opt/vhs/sat-lite")), \
             patch.object(fu.shutil, "which", side_effect=lambda n: f"/usr/bin/{n}"):
            self.assertEqual(fu.ffmpeg_path(), "/usr/bin/ffmpeg")
            self.assertEqual(fu.ffprobe_path(), "/usr/bin/ffprobe")
            self.assertEqual(fu.detect_lite_tools(),
                             {"ffmpeg": "/usr/bin/ffmpeg", "ffprobe": "/usr/bin/ffprobe"})

    def test_missing_tool_keeps_platform_default_path(self):
        import frozen_utils as fu

        with patch.object(fu.sys, "platform", "linux"), \
             patch.object(fu, "APP_ROOT", Path("/opt/vhs/sat-lite")), \
             patch.object(fu.shutil, "which", return_value=None):
            self.assertEqual(fu.ffmpeg_path(), str(Path("/opt/vhs/sat-lite/bin/ffmpeg")))

    def test_windows_bundled_path_is_kept(self):
        import frozen_utils as fu

        with patch.object(fu.sys, "platform", "win32"), \
             patch.object(fu, "APP_ROOT", Path("C:/VHS-Sat-Lite")), \
             patch.object(fu.shutil, "which", return_value=None):
            self.assertEqual(fu.ffmpeg_path(), str(Path("C:/VHS-Sat-Lite/bin/ffmpeg.exe")))

    def test_runner_initialises_stderr_throttle_state(self):
        supervisor = importlib.import_module("supervisor")
        runner = supervisor.ChannelRunner({"id": 1})
        self.assertEqual(runner._last_err_logged, {})


if __name__ == "__main__":
    unittest.main()
