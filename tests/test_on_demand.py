"""Tests for on-demand channel startup and idle shutdown."""
from __future__ import annotations

import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import on_demand  # noqa: E402
import supervisor as supervisor_module  # noqa: E402
from supervisor import Supervisor  # noqa: E402


class FakeSupervisor:
    def __init__(self, clock):
        self.clock = clock
        self.active: set[int] = set()
        self.last: dict[int, float] = {}
        self.start_calls: list[int] = []
        self.full = False

    def touch(self, cid):
        if cid not in self.active:
            return False
        self.last[cid] = self.clock()
        return True

    def is_active(self, cid):
        return cid in self.active

    def active_ids(self):
        return sorted(self.active)

    def capacity_reached(self):
        return self.full

    def start(self, ch):
        cid = ch["id"]
        self.start_calls.append(cid)
        if self.full or cid in self.active:
            return False
        self.active.add(cid)
        self.last[cid] = self.clock()
        return True

    def stop_if_idle(self, cid, idle_seconds, now=None):
        moment = self.clock() if now is None else now
        if cid not in self.active or moment - self.last.get(cid, 0) < idle_seconds:
            return False
        self.active.remove(cid)
        self.last.pop(cid, None)
        return True


class DummyRunner:
    def __init__(self):
        self.ended = threading.Event()
        self.state = {"running": True}

    def is_alive(self):
        return not self.ended.is_set()

    def start(self):
        return None

    def stop(self):
        self.ended.set()

    def join(self, timeout=None):
        return None


class OnDemandServiceTest(unittest.TestCase):
    def setUp(self):
        self.clock_value = [100.0]
        self.sup = FakeSupervisor(lambda: self.clock_value[0])
        self.channels = {
            1: {"id": 1, "enabled": 1, "hls_enabled": 1},
            2: {"id": 2, "enabled": 1, "hls_enabled": 1},
            3: {"id": 3, "enabled": 0, "hls_enabled": 1},
            4: {"id": 4, "enabled": 1, "hls_enabled": 0},
        }
        self.svc = on_demand.OnDemandService(
            self.sup, idle_timeout=30.0, poll_interval=0.2,
            get_channel_fn=lambda cid: self.channels.get(cid),
            clock=lambda: self.clock_value[0],
        )
        self.patches = [
            patch.object(on_demand.events, "info"),
            patch.object(on_demand.events, "warn"),
            patch.object(on_demand.events, "error"),
        ]
        for p in self.patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self.patches])

    def test_only_requested_channel_starts_and_repeat_request_reuses_it(self):
        self.assertEqual(self.svc.ensure_started(1), "started")
        self.assertEqual(self.sup.start_calls, [1])
        self.assertEqual(self.sup.active_ids(), [1], "idle channel 2 must not start")
        self.clock_value[0] += 5
        self.assertEqual(self.svc.ensure_started(1), "active")
        self.assertEqual(self.sup.start_calls, [1])
        self.assertEqual(self.sup.last[1], 105.0, "playlist/segment request refreshes activity")
        self.assertEqual(self.svc.ensure_started(2), "started")
        self.assertEqual(self.sup.active_ids(), [1, 2])

    def test_default_grace_period_is_ninety_seconds(self):
        service = on_demand.OnDemandService(
            self.sup, get_channel_fn=lambda cid: self.channels.get(cid),
        )
        self.assertEqual(service.idle_timeout, 90.0)

    def test_unavailable_or_hls_disabled_channel_does_not_start(self):
        for cid in (3, 4, 999):
            self.assertEqual(self.svc.ensure_started(cid), "unavailable")
        self.assertEqual(self.sup.start_calls, [])

    def test_concurrency_limit_does_not_start_and_warns_once(self):
        self.sup.full = True
        with patch.object(on_demand.events, "warn") as warn:
            self.assertEqual(self.svc.ensure_started(1), "limit")
            self.assertEqual(self.svc.ensure_started(1), "limit")
        self.assertEqual(self.sup.start_calls, [])
        self.assertEqual(self.sup.active_ids(), [])
        self.assertEqual(warn.call_count, 1)

    def test_touch_keeps_channel_alive_then_idle_reap_stops_it(self):
        self.svc.ensure_started(1)
        self.clock_value[0] = 129.0
        self.assertEqual(self.svc.reap_once(), [], "29s idle is below 30s TTL")
        self.assertTrue(self.svc.touch(1))
        self.clock_value[0] = 158.0
        self.assertEqual(self.svc.reap_once(), [], "29s after last HLS request")
        self.clock_value[0] = 160.0
        self.assertEqual(self.svc.reap_once(), [1], "31s after last HLS request")
        self.assertEqual(self.sup.active_ids(), [])
        self.assertFalse(self.svc.touch(1))

    def test_reaper_stops_only_channel_whose_own_ttl_expired(self):
        self.svc.ensure_started(1)          # active since t=100
        self.clock_value[0] = 120.0
        self.svc.ensure_started(2)          # active since t=120
        self.clock_value[0] = 135.0
        self.assertEqual(self.svc.reap_once(), [1])
        self.assertEqual(self.sup.active_ids(), [2])
        self.clock_value[0] = 151.0
        self.assertEqual(self.svc.reap_once(), [2])
        self.assertEqual(self.sup.active_ids(), [])

    def test_pause_resume_restarts_channel_on_next_request(self):
        self.svc.ensure_started(1)
        self.clock_value[0] = 131.0
        self.assertEqual(self.svc.reap_once(), [1])
        self.assertEqual(self.svc.ensure_started(1), "started")
        self.assertEqual(self.sup.start_calls, [1, 1])
        self.assertEqual(self.sup.active_ids(), [1])

    def test_reaper_thread_stops_and_is_idempotent(self):
        self.svc.ensure_started(1)
        self.svc.start()
        self.svc.start()  # must not create a second thread
        self.assertTrue(self.svc._thread.is_alive())
        self.svc.stop()
        self.assertFalse(self.svc._thread.is_alive())
        self.svc.stop()


class SupervisorTrackingTest(unittest.TestCase):
    def test_touch_and_stop_if_idle_use_activity_timestamp(self):
        sup = Supervisor()
        runner = DummyRunner()
        sup.runners[1] = runner
        sup._last_used[1] = 500.0
        self.assertTrue(sup.is_active(1))
        self.assertEqual(sup.active_ids(), [1])
        self.assertFalse(sup.stop_if_idle(1, 30.0, now=510.0))
        self.assertTrue(runner.is_alive())
        self.assertTrue(sup.touch(1))
        last = sup._last_used[1]
        self.assertFalse(sup.stop_if_idle(1, 30.0, now=last + 29.0))
        self.assertTrue(sup.stop_if_idle(1, 30.0, now=last + 31.0))
        self.assertFalse(runner.is_alive())
        self.assertEqual(sup.active_ids(), [])
        self.assertNotIn(1, sup.runners)
        self.assertNotIn(1, sup._last_used)
        self.assertFalse(sup.touch(1))

    def test_regular_stop_removes_finished_runner(self):
        sup = Supervisor()
        sup.runners[7] = DummyRunner()
        sup._last_used[7] = 1.0
        self.assertTrue(sup.stop(7))
        self.assertNotIn(7, sup.runners)
        self.assertFalse(sup.stop(7))

    def test_start_clears_stale_hls_before_new_runner_starts(self):
        sup = Supervisor()
        with tempfile.TemporaryDirectory() as td:
            hls_dir = Path(td) / "data" / "hls" / "1"
            hls_dir.mkdir(parents=True)
            (hls_dir / "index.m3u8").write_text("stale playlist", encoding="utf-8")
            (hls_dir / "seg_00000.ts").write_bytes(b"old segment")
            runner = DummyRunner()
            with patch.object(supervisor_module, "APP_ROOT", Path(td)), \
                 patch.object(supervisor_module, "ChannelRunner", return_value=runner), \
                 patch.object(supervisor_module, "set_channel_running"), \
                 patch("db.get_active_ticker", return_value=None):
                self.assertTrue(sup.start({
                    "id": 1, "hls_enabled": 1, "source_type": "folder",
                }))
            self.assertEqual(list(hls_dir.iterdir()), [])
            self.assertTrue(sup.is_active(1))
            self.assertTrue(sup.stop(1))


if __name__ == "__main__":
    unittest.main()
