"""Probe IPTV/camera source codecs so ``auto`` can avoid needless transcoding.

The provider's HLS streams are mostly H.264 with MP2/AC3/MP3 audio. Copying
the H.264 video and transcoding only the audio (copy_video) is dramatically
cheaper than a full H.264 encode. Successful results are cached by URL for
5 minutes, failures for 30 seconds. At most 8 ffprobe processes run at once.
"""
from __future__ import annotations

import json
import subprocess
import threading
import time

from frozen_utils import ffprobe_path

_TTL_SEC = 300.0
_FAIL_TTL_SEC = 30.0
_cache: dict[str, tuple[float, tuple[str | None, tuple[str, ...]]]] = {}
_lock = threading.Lock()
_in_flight: dict[str, threading.Event] = {}
# Bulk start can launch dozens of channel threads at once; probe them in small
# batches so ffprobe does not overwhelm the IPTV provider or the CPU.
_probe_slots = threading.BoundedSemaphore(8)


def clear_cache() -> None:
    with _lock:
        _cache.clear()
        _in_flight.clear()


def probe_stream_codecs(
    url: str, timeout: float = 20.0,
) -> tuple[str | None, tuple[str, ...]]:
    """Return (first video codec, all audio codecs); (None, ()) on failure."""
    now = time.monotonic()
    while True:
        with _lock:
            hit = _cache.get(url)
            ttl = _TTL_SEC if hit and hit[1][0] else _FAIL_TTL_SEC
            if hit and now - hit[0] < ttl:
                return hit[1]
            wait_event = _in_flight.get(url)
            if wait_event is None:
                wait_event = threading.Event()
                _in_flight[url] = wait_event
                owner = True
            else:
                owner = False
        if owner:
            break
        # Another channel thread is already probing the same URL.
        wait_event.wait(timeout + 1.0)
        now = time.monotonic()

    result: tuple[str | None, tuple[str, ...]] = (None, ())
    try:
        with _probe_slots:
            proc = subprocess.run(
                [
                    ffprobe_path(), "-v", "error",
                    "-rw_timeout", str(int(timeout * 1_000_000)),
                    "-show_entries", "stream=codec_type,codec_name",
                    "-of", "json", url,
                ],
                capture_output=True, text=True, timeout=timeout,
            )
        if proc.returncode == 0:
            streams = json.loads(proc.stdout or "{}").get("streams", [])
            videos = [
                str(s.get("codec_name") or "").lower()
                for s in streams if s.get("codec_type") == "video"
            ]
            audios = [
                str(s.get("codec_name") or "").lower()
                for s in streams if s.get("codec_type") == "audio"
            ]
            result = (
                next((c for c in videos if c), None),
                tuple(sorted({a for a in audios if a})),
            )
    except (subprocess.TimeoutExpired, OSError, ValueError, TypeError):
        pass
    finally:
        with _lock:
            _cache[url] = (time.monotonic(), result)
            _in_flight.pop(url, None)
        wait_event.set()
    return result


def auto_strategy_for_stream(url: str) -> str:
    """Pick the cheapest browser-compatible strategy for a network source."""
    video, audios = probe_stream_codecs(url)
    if video == "h264":
        if not audios or all(a == "aac" for a in audios):
            return "copy"
        return "copy_video"
    # HEVC/MPEG-2/unknown: full software H.264 + AAC transcode.
    return "encode"
