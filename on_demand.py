"""On-demand channel lifecycle for viewer HLS requests.

A channel is started only when a player asks for its HLS manifest. Every HLS
request refreshes its activity timestamp; the reaper stops workers that have
not been requested for ``idle_timeout_sec`` seconds. This avoids pulling and
repackaging every IPTV stream while nobody is watching.
"""
from __future__ import annotations

import threading
import time

from event_writer import events


class OnDemandService:
    def __init__(
        self,
        supervisor,
        *,
        idle_timeout: float = 90.0,
        poll_interval: float = 2.0,
        get_channel_fn=None,
        clock=None,
    ):
        self.supervisor = supervisor
        self.idle_timeout = max(1.0, float(idle_timeout or 90.0))
        self.poll_interval = max(0.2, float(poll_interval or 2.0))
        if get_channel_fn is None:
            from db import get_channel as get_channel_fn
        self._get_channel = get_channel_fn
        self._clock = clock or time.monotonic
        self._start_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_limit_warn: dict[int, float] = {}

    # ---------- request path (viewer) ----------
    def available(self, cid: int) -> bool:
        ch = self._get_channel(cid)
        return bool(ch and ch.get("enabled") and ch.get("hls_enabled"))

    def ensure_started(self, cid: int) -> str:
        """Return started|active|limit|unavailable|failed for a viewer request."""
        ch = self._get_channel(cid)
        if not ch or not ch.get("enabled") or not ch.get("hls_enabled"):
            return "unavailable"
        with self._start_lock:
            self.supervisor.touch(cid)
            if self.supervisor.is_active(cid):
                return "active"
            if self.supervisor.capacity_reached():
                now = self._clock()
                if now - self._last_limit_warn.get(cid, -1e9) >= 10.0:
                    self._last_limit_warn[cid] = now
                    events.warn(
                        "on_demand",
                        f"channel {cid} not started: concurrent channel limit reached",
                    )
                return "limit"
            try:
                started = self.supervisor.start(ch)
            except Exception as exc:  # noqa: BLE001
                events.error("on_demand", f"channel {cid} start failed: {exc}")
                return "failed"
            if started:
                events.info(
                    "on_demand",
                    f"channel {cid} started on viewer request",
                )
                return "started"
            return "active" if self.supervisor.is_active(cid) else "failed"

    def touch(self, cid: int) -> bool:
        """Record HLS activity (manifest or segment request)."""
        return self.supervisor.touch(cid)

    def is_active(self, cid: int) -> bool:
        return self.supervisor.is_active(cid)

    # ---------- idle reaper ----------
    def reap_once(self, now: float | None = None) -> list[int]:
        stopped: list[int] = []
        moment = self._clock() if now is None else now
        for cid in self.supervisor.active_ids():
            if self.supervisor.stop_if_idle(cid, self.idle_timeout, moment):
                stopped.append(cid)
                events.info(
                    "on_demand",
                    f"channel {cid} stopped after {self.idle_timeout:g}s without HLS requests",
                )
        return stopped

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="on-demand-reaper",
        )
        self._thread.start()

    def _run(self) -> None:
        while not self._stop_event.wait(self.poll_interval):
            try:
                self.reap_once()
            except Exception as exc:  # noqa: BLE001
                events.error("on_demand", f"idle reaper failed: {exc}")

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5.0)
