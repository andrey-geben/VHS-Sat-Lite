"""Tests for VHS-Sat-Lite's UDP LAN auto-discovery beacon."""
from __future__ import annotations

import json
import socket
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lan_discovery import (  # noqa: E402
    DISCOVERY_PORT,
    DISCOVERY_PROTOCOL,
    DISCOVERY_SERVICE,
    DiscoveryBeacon,
    build_beacon,
)


class LanDiscoveryTest(unittest.TestCase):
    def test_beacon_contract(self):
        raw = build_beacon("192.168.1.75", 8301, name="VHS-Sat", version="1.2.0")
        self.assertLessEqual(len(raw), 512)
        packet = json.loads(raw)
        self.assertEqual(packet, {
            "service": DISCOVERY_SERVICE,
            "protocol": DISCOVERY_PROTOCOL,
            "name": "VHS-Sat",
            "version": "1.2.0",
            "url": "http://192.168.1.75:8301",
        })
        self.assertNotIn(b"secret", raw.lower())

    def test_beacon_rejects_bad_values(self):
        with self.assertRaises(ValueError):
            build_beacon("127.0.0.1", 8301)
        with self.assertRaises(ValueError):
            build_beacon("192.168.1.75", 0)
        with self.assertRaises(ValueError):
            DiscoveryBeacon(8301, udp_port=0)
        with self.assertRaises(ValueError):
            DiscoveryBeacon(8301, interval_sec=0)
        with self.assertRaises(ValueError):
            DiscoveryBeacon(8301, advertise_host="not-an-ip")

    def test_udp_beacon_can_be_received_and_stops(self):
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(3.0)
        port = receiver.getsockname()[1]
        beacon = DiscoveryBeacon(
            8301, name="Test Sat", version="1.2.0", udp_port=port,
            interval_sec=0.1, advertise_host="192.168.1.75",
            targets=["127.0.0.1"],
        )
        try:
            beacon.start()
            raw, _ = receiver.recvfrom(2048)
            packet = json.loads(raw)
            self.assertEqual(packet["service"], DISCOVERY_SERVICE)
            self.assertEqual(packet["protocol"], DISCOVERY_PROTOCOL)
            self.assertEqual(packet["url"], "http://192.168.1.75:8301")
            self.assertTrue(beacon.running)
            beacon.stop()
            self.assertFalse(beacon.running)
        finally:
            beacon.stop()
            receiver.close()

    def test_default_port_is_stable(self):
        self.assertEqual(DISCOVERY_PORT, 45678)


if __name__ == "__main__":
    unittest.main()
