"""LAN auto-discovery beacon for VHS-Sat-Lite clients.

The server sends a tiny JSON announcement to the IPv4 broadcast address of
every active interface. Clients listen on UDP 45678 and open the advertised
viewer URL (``http://<lan-ip>:8301`` by default). No internet, DNS, mDNS stack
or credentials are required — only a normal flat local network.
"""
from __future__ import annotations

import ipaddress
import json
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterable

try:  # Linux interface ioctls; absent on Windows.
    import fcntl
except ImportError:  # pragma: no cover - platform dependent
    fcntl = None  # type: ignore[assignment]

DISCOVERY_SERVICE = "vhs-sat-lite"
DISCOVERY_PROTOCOL = 1
DISCOVERY_PORT = 45678

# Linux ioctl numbers from <linux/sockios.h>.
_SIOCGIFFLAGS = 0x8913
_SIOCGIFADDR = 0x8915
_SIOCGIFNETMASK = 0x891B
_IFF_UP = 0x1
_IFF_LOOPBACK = 0x8
_LIMITED_BROADCAST = "255.255.255.255"


def _valid_lan_ipv4(value: str) -> str | None:
    try:
        ip = ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError:
        return None
    if ip.is_loopback or ip.is_unspecified or ip.is_link_local or ip.is_multicast:
        return None
    return str(ip)


def _linux_interfaces() -> list[tuple[str, str]]:
    """Return ``(interface_ip, subnet_broadcast)`` for UP Linux interfaces."""
    if not sys.platform.startswith("linux") or fcntl is None:
        return []
    result: list[tuple[str, str]] = []
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for _, name in socket.if_nameindex():
            req = struct_ifreq(name)
            try:
                flags = fcntl.ioctl(probe.fileno(), _SIOCGIFFLAGS, req)
            except OSError:
                continue
            flags_value = int.from_bytes(flags[16:18], sys.byteorder)
            if not flags_value & _IFF_UP or flags_value & _IFF_LOOPBACK:
                continue
            try:
                addr_raw = fcntl.ioctl(probe.fileno(), _SIOCGIFADDR, req)[20:24]
                mask_raw = fcntl.ioctl(probe.fileno(), _SIOCGIFNETMASK, req)[20:24]
                address = socket.inet_ntoa(addr_raw)
                mask = socket.inet_ntoa(mask_raw)
            except OSError:
                continue
            if _valid_lan_ipv4(address) is None:
                continue
            try:
                network = ipaddress.IPv4Network(f"{address}/{mask}", strict=False)
                broadcast = str(network.broadcast_address)
            except ValueError:
                broadcast = _LIMITED_BROADCAST
            result.append((address, broadcast))
    finally:
        probe.close()
    # A DHCP/alias address may appear twice; preserve order while de-duplicating.
    return list(dict.fromkeys(result))


def struct_ifreq(name: str) -> bytes:
    """Build an ifreq buffer containing the interface name."""
    raw = name.encode("utf-8", "ignore")[:15]
    return raw + b"\0" * (40 - len(raw))


def _fallback_interfaces() -> list[tuple[str, str]]:
    """Portable IPv4 discovery when Linux ioctls are not available."""
    addresses: set[str] = set()
    for target in (("8.8.8.8", 80), ("10.255.255.255", 1)):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(target)
            address = _valid_lan_ipv4(sock.getsockname()[0])
            if address:
                addresses.add(address)
        except OSError:
            pass
        finally:
            sock.close()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            address = _valid_lan_ipv4(info[4][0])
            if address:
                addresses.add(address)
    except OSError:
        pass
    return [(address, _LIMITED_BROADCAST) for address in sorted(addresses)]


def ipv4_interfaces() -> list[tuple[str, str]]:
    """Return LAN IPv4 addresses and their best-known broadcast targets."""
    return _linux_interfaces() or _fallback_interfaces()


def build_beacon(
    address: str,
    viewer_port: int,
    *,
    name: str = "VHS-Sat",
    version: str = "1.1.0",
) -> bytes:
    """Build the protocol-v1 JSON announcement consumed by the TV/phone client."""
    host = _valid_lan_ipv4(address)
    if host is None:
        raise ValueError(f"not a LAN IPv4 address: {address!r}")
    if not 1 <= int(viewer_port) <= 65535:
        raise ValueError(f"invalid viewer port: {viewer_port!r}")
    payload = {
        "service": DISCOVERY_SERVICE,
        "protocol": DISCOVERY_PROTOCOL,
        "name": str(name or "VHS-Sat"),
        "version": str(version or ""),
        "url": f"http://{host}:{int(viewer_port)}",
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class DiscoveryBeacon:
    """Periodically broadcast VHS-Sat-Lite's viewer URL on the local LAN.

    Parameters ``targets`` / ``advertise_host`` exist mainly for deterministic
    tests; production uses all active IPv4 interface broadcasts discovered
    automatically. The beacon is deliberately fail-open: network errors are
    reported once via ``on_error`` and never stop the media server.
    """

    def __init__(
        self,
        viewer_port: int,
        *,
        name: str = "VHS-Sat",
        version: str = "1.1.0",
        udp_port: int = DISCOVERY_PORT,
        interval_sec: float = 2.0,
        advertise_host: str | None = None,
        targets: Iterable[str] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        if not 1 <= int(udp_port) <= 65535:
            raise ValueError(f"invalid discovery UDP port: {udp_port!r}")
        if float(interval_sec) <= 0:
            raise ValueError("interval_sec must be positive")
        if advertise_host is not None:
            advertise_host = _valid_lan_ipv4(advertise_host)
            if advertise_host is None:
                raise ValueError("advertise_host must be a LAN IPv4 address")
        self.viewer_port = int(viewer_port)
        self.name = name
        self.version = version
        self.udp_port = int(udp_port)
        self.interval_sec = float(interval_sec)
        self.advertise_host = advertise_host
        self.targets = list(targets) if targets is not None else None
        self._on_error = on_error
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._reported: set[str] = set()

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="lan-discovery-beacon", daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout)

    def _warning(self, message: str) -> None:
        if message in self._reported:
            return
        self._reported.add(message)
        if self._on_error:
            try:
                self._on_error(message)
            except Exception:  # noqa: BLE001
                pass

    def _destinations(self) -> list[tuple[str, list[str]]]:
        """Return ``(advertised_ip, target_broadcast_addresses)`` pairs."""
        if self.targets is not None:
            host = self.advertise_host or next(
                (ip for ip, _ in ipv4_interfaces()), "127.0.0.1",
            )
            return [(host, list(self.targets))]
        interfaces = ipv4_interfaces()
        if not interfaces:
            return []
        if self.advertise_host:
            targets = {_LIMITED_BROADCAST}
            targets.update(bcast for _, bcast in interfaces if bcast)
            return [(self.advertise_host, sorted(targets))]
        result = []
        for address, broadcast in interfaces:
            targets = {_LIMITED_BROADCAST}
            if broadcast and broadcast != address:
                targets.add(broadcast)
            result.append((address, sorted(targets)))
        return result

    def _run(self) -> None:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        except OSError as exc:
            self._warning(f"socket setup failed: {exc}")
            return
        try:
            while not self._stop.is_set():
                started = time.monotonic()
                destinations = self._destinations()
                if not destinations:
                    self._warning("no active IPv4 LAN interface found for discovery")
                for address, targets in destinations:
                    try:
                        payload = build_beacon(
                            address, self.viewer_port,
                            name=self.name, version=self.version,
                        )
                    except ValueError as exc:
                        self._warning(str(exc))
                        continue
                    for target in targets:
                        try:
                            sock.sendto(payload, (target, self.udp_port))
                        except OSError as exc:
                            self._warning(
                                f"cannot broadcast discovery to {target}:{self.udp_port}: {exc}"
                            )
                elapsed = time.monotonic() - started
                if self._stop.wait(max(0.05, self.interval_sec - elapsed)):
                    break
        finally:
            sock.close()
