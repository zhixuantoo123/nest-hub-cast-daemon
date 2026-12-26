"""mDNS-free parallel /24 subnet discovery for Google Cast / Nest Hub devices.

Designed for iSH Shell on iPadOS where mDNS/Zeroconf multicast is blocked.
"""

from __future__ import annotations

import concurrent.futures
import ipaddress
import json
import logging
import socket
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable

logger = logging.getLogger(__name__)

CAST_TCP_PORT = 8009
EUREKA_HTTP_PORT = 8008
EUREKA_HTTPS_PORT = 8443


@dataclass(frozen=True)
class DiscoveredCastDevice:
    """A Cast-capable device discovered via TCP port 8009 scanning."""

    ip: str
    friendly_name: str
    source: str  # "eureka_http", "eureka_https", or "pychromecast"


def _is_usable_lan_ipv4(ip: str) -> bool:
    """Return True if `ip` is a valid non-loopback, non-link-local IPv4 address."""
    try:
        addr = ipaddress.IPv4Address(ip)
    except ipaddress.AddressValueError:
        return False
    return not (addr.is_loopback or addr.is_unspecified or addr.is_link_local or addr.is_multicast)


def detect_local_subnet(fallback_prefix: str | None = None) -> str:
    """Auto-detect the active /24 IPv4 subnet prefix (e.g. '192.168.0').

    Uses a non-transmitting UDP connect() probe to determine which local
    interface the OS selects for outbound traffic. Falls back to
    `fallback_prefix` (from SUBNET_PREFIX in .env) if detection fails.
    """
    probe_targets = [
        ("8.8.8.8", 80),
        ("1.1.1.1", 80),
        ("192.168.1.1", 80),
        ("10.255.255.255", 80),
    ]

    for target_host, target_port in probe_targets:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(0.5)
                sock.connect((target_host, target_port))
                local_ip = sock.getsockname()[0]
            if _is_usable_lan_ipv4(local_ip):
                prefix = ".".join(local_ip.split(".")[:3])
                logger.debug("Auto-detected local IP %s -> subnet %s.0/24", local_ip, prefix)
                return prefix
        except OSError:
            continue

    if fallback_prefix:
        logger.warning(
            "Could not auto-detect local subnet; falling back to SUBNET_PREFIX=%s",
            fallback_prefix,
        )
        return fallback_prefix

    raise RuntimeError(
        "Unable to auto-detect local /24 subnet and SUBNET_PREFIX is not set in .env."
    )


def _check_tcp_port(ip: str, port: int, timeout: float) -> str | None:
    """Return `ip` if `port` accepts a TCP connection within `timeout`, else None."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            if sock.connect_ex((ip, port)) == 0:
                return ip
    except OSError:
        return None
    return None


def scan_cast_hosts(
    subnet_prefix: str,
    *,
    port: int = CAST_TCP_PORT,
    workers: int = 50,
    timeout: float = 0.4,
) -> list[str]:
    """Scan `<subnet_prefix>.1` through `<subnet_prefix>.254` for open Cast port 8009."""
    targets = [f"{subnet_prefix}.{host}" for host in range(1, 255)]
    open_hosts: list[str] = []

    logger.info(
        "Scanning %s.1-254 on TCP/%d (%d workers, %.2fs timeout)...",
        subnet_prefix,
        port,
        workers,
        timeout,
    )

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [executor.submit(_check_tcp_port, ip, port, timeout) for ip in targets]
        for future in concurrent.futures.as_completed(futures):
            ip = future.result()
            if ip is not None:
                open_hosts.append(ip)

    open_hosts.sort(key=lambda addr: int(addr.rsplit(".", 1)[1]))
    logger.info("Found %d host(s) with TCP/%d open: %s", len(open_hosts), port, open_hosts)
    return open_hosts


def _query_eureka_info(ip: str, *, use_https: bool = False, timeout: float = 2.0) -> str | None:
    """Fetch the Cast device's friendly name from /setup/eureka_info."""
    scheme = "https" if use_https else "http"
    port = EUREKA_HTTPS_PORT if use_https else EUREKA_HTTP_PORT
    url = f"{scheme}://{ip}:{port}/setup/eureka_info"
    request = urllib.request.Request(url, headers={"Accept": "application/json"})

    context = None
    if use_https:
        # Nest Hub serves a local self-signed certificate on port 8443.
        context = ssl._create_unverified_context()

    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
            if response.status != 200:
                return None
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError):
        return None

    name = payload.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


def _query_pychromecast_name(ip: str, *, timeout: float = 4.0) -> str | None:
    """Fallback: connect briefly via pychromecast.get_chromecast_from_host to read friendly_name."""
    try:
        import pychromecast  # Imported lazily so unit tests & scan helpers stay modular
    except ImportError:
        logger.debug("pychromecast not installed; skipping Cast protocol name fallback for %s", ip)
        return None

    cast = None
    try:
        cast = pychromecast.get_chromecast_from_host(
            (ip, CAST_TCP_PORT, None, None, None),
            tries=1,
            retry_wait=0.5,
            timeout=timeout,
        )
        cast.wait(timeout=timeout)
        cast_info = getattr(cast, "cast_info", None)
        friendly_name = getattr(cast_info, "friendly_name", None) or getattr(cast, "name", None)
        if isinstance(friendly_name, str) and friendly_name.strip():
            return friendly_name.strip()
    except Exception as exc:  # noqa: BLE001
        logger.debug("pychromecast name probe failed for %s: %s", ip, exc)
    finally:
        if cast is not None:
            try:
                cast.disconnect(timeout=2.0)
            except Exception:  # noqa: BLE001
                pass
    return None


def identify_cast_device(
    ip: str,
    *,
    http_timeout: float = 2.0,
    cast_timeout: float = 4.0,
    eureka_fetcher: Callable[[str, bool, float], str | None] | None = None,
    cast_name_fetcher: Callable[[str, float], str | None] | None = None,
) -> DiscoveredCastDevice | None:
    """Resolve a host's friendly name via HTTP eureka_info, HTTPS eureka_info, or pychromecast."""
    fetch_eureka = eureka_fetcher or (
        lambda host, use_https, tout: _query_eureka_info(host, use_https=use_https, timeout=tout)
    )
    fetch_cast = cast_name_fetcher or (
        lambda host, tout: _query_pychromecast_name(host, timeout=tout)
    )

    name = fetch_eureka(ip, False, http_timeout)
    if name:
        return DiscoveredCastDevice(ip=ip, friendly_name=name, source="eureka_http")

    name = fetch_eureka(ip, True, http_timeout)
    if name:
        return DiscoveredCastDevice(ip=ip, friendly_name=name, source="eureka_https")

    name = fetch_cast(ip, cast_timeout)
    if name:
        return DiscoveredCastDevice(ip=ip, friendly_name=name, source="pychromecast")

    return None


class NestHubDiscovery:
    """Discovers and caches the Nest Hub's IP address in memory."""

    def __init__(
        self,
        target_name: str,
        *,
        fallback_subnet_prefix: str | None = None,
        workers: int = 50,
        timeout: float = 0.4,
    ) -> None:
        self.target_name = target_name.strip()
        self.fallback_subnet_prefix = fallback_subnet_prefix
        self.workers = workers
        self.timeout = timeout
        self._cached_ip: str | None = None

    @property
    def cached_ip(self) -> str | None:
        return self._cached_ip

    def invalidate_cache(self) -> None:
        """Clear the cached IP so the next lookup performs a fresh subnet scan."""
        if self._cached_ip is not None:
            logger.info("Invalidating cached Nest Hub IP %s", self._cached_ip)
        self._cached_ip = None

    def _candidate_prefixes(self) -> list[str]:
        """Return ordered unique /24 prefixes to scan (auto-detected first, then .env fallback)."""
        prefixes: list[str] = []
        try:
            detected = detect_local_subnet(fallback_prefix=self.fallback_subnet_prefix)
            prefixes.append(detected)
        except RuntimeError:
            if not self.fallback_subnet_prefix:
                raise

        if self.fallback_subnet_prefix and self.fallback_subnet_prefix not in prefixes:
            prefixes.append(self.fallback_subnet_prefix)

        return prefixes

    def discover_all(self) -> list[DiscoveredCastDevice]:
        """Scan candidate /24 subnet(s) and return all identifiable Cast devices."""
        devices: list[DiscoveredCastDevice] = []
        seen_ips: set[str] = set()

        for prefix in self._candidate_prefixes():
            open_ips = scan_cast_hosts(
                prefix,
                workers=self.workers,
                timeout=self.timeout,
            )
            for ip in open_ips:
                if ip in seen_ips:
                    continue
                seen_ips.add(ip)
                device = identify_cast_device(ip)
                if device is not None:
                    logger.info(
                        "Identified Cast device at %s: '%s' (via %s)",
                        device.ip,
                        device.friendly_name,
                        device.source,
                    )
                    devices.append(device)
            if devices:
                # Stop after the first subnet that yields Cast devices unless looking for a match
                break

        return devices

    def find_target_ip(self, *, force_rescan: bool = False) -> str | None:
        """Return the cached Nest Hub IP, or scan the subnet if not cached."""
        if self._cached_ip and not force_rescan:
            return self._cached_ip

        target_norm = self.target_name.casefold()
        seen_ips: set[str] = set()

        for prefix in self._candidate_prefixes():
            open_ips = scan_cast_hosts(
                prefix,
                workers=self.workers,
                timeout=self.timeout,
            )
            for ip in open_ips:
                if ip in seen_ips:
                    continue
                seen_ips.add(ip)

                device = identify_cast_device(ip)
                if device is None:
                    logger.debug("Host %s has TCP/8009 open but did not report a Cast name", ip)
                    continue

                logger.info(
                    "Found Cast device at %s: '%s' (via %s)",
                    device.ip,
                    device.friendly_name,
                    device.source,
                )
                if device.friendly_name.casefold() == target_norm:
                    self._cached_ip = device.ip
                    logger.info(
                        "Matched NEST_HUB_NAME '%s' -> cached IP %s",
                        self.target_name,
                        self._cached_ip,
                    )
                    return self._cached_ip

        logger.warning("Nest Hub named '%s' was not found on the network.", self.target_name)
        return None
