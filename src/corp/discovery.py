"""Finding a server on the LAN: UDP broadcast, and mDNS where the network allows it."""
from __future__ import annotations

import asyncio
import json
import logging
import socket
import time

from .constants import DISCOVERY_MAGIC, DISCOVERY_PORT, MDNS_TYPE

log = logging.getLogger("corp.discovery")


class _Responder(asyncio.DatagramProtocol):
    def __init__(self, info: dict):
        self.reply = json.dumps({"corp": 1, **info}).encode()

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        if data.strip() == DISCOVERY_MAGIC:
            self.transport.sendto(self.reply, addr)


class Advertiser:
    """Answers discovery queries while the server runs. Failures are logged, never fatal."""

    def __init__(self, info: dict, port: int = DISCOVERY_PORT, mdns: bool = True):
        self.info, self.port, self.mdns = info, port, mdns
        self._transport = self._zeroconf = None

    async def start(self):
        try:
            self._transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                lambda: _Responder(self.info), local_addr=("0.0.0.0", self.port))
        except OSError as e:
            log.warning("UDP discovery is unavailable on port %s: %s", self.port, e)
        if self.mdns:
            try:
                await self._start_mdns()
            except Exception as e:
                log.warning("mDNS is unavailable: %r", e)

    async def _start_mdns(self):
        from zeroconf import ServiceInfo
        from zeroconf.asyncio import AsyncZeroconf

        from .server.security import local_addresses
        addresses = [a for a in local_addresses() if a != "127.0.0.1"] or ["127.0.0.1"]
        name = f"{self.info['name']} ({socket.gethostname()})"[:60].replace(".", "-")
        service = ServiceInfo(
            MDNS_TYPE, f"{name}.{MDNS_TYPE}", port=self.info["port"],
            addresses=[socket.inet_aton(a) for a in addresses],
            properties={"name": self.info["name"], "tls": str(int(self.info["tls"])),
                        "fingerprint": self.info.get("fingerprint") or "", "id": self.info.get("id") or ""})
        self._zeroconf = AsyncZeroconf()
        await self._zeroconf.async_register_service(service, allow_name_change=True)

    async def stop(self):
        if self._transport:
            self._transport.close()
        if self._zeroconf:
            await self._zeroconf.async_unregister_all_services()
            await self._zeroconf.async_close()


def _broadcast_targets() -> set[str]:
    targets = {"255.255.255.255", "127.0.0.1"}
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            # /24 is the usual office subnet; 255.255.255.255 covers the rest.
            targets.add(info[4][0].rsplit(".", 1)[0] + ".255")
    except OSError:
        pass
    return targets


def _discover_udp(timeout: float, port: int) -> list[dict]:
    found = {}
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.bind(("", 0))
        for target in _broadcast_targets():
            try:
                s.sendto(DISCOVERY_MAGIC, (target, port))
            except OSError:
                continue
        deadline = time.monotonic() + timeout
        while (left := deadline - time.monotonic()) > 0:
            s.settimeout(left)
            try:
                data, addr = s.recvfrom(4096)
                info = json.loads(data)
                if info.get("corp") == 1:
                    _add(found, addr[0], int(info["port"]), bool(info["tls"]), str(info.get("name", "")),
                         str(info.get("fingerprint") or ""), str(info.get("id") or ""))
            except (TimeoutError, ConnectionResetError):
                continue
            except (ValueError, KeyError, AttributeError):
                continue
    return list(found.values())


def _discover_mdns(timeout: float) -> list[dict]:
    from zeroconf import ServiceBrowser, Zeroconf
    found: dict = {}
    names: list[str] = []
    zc = Zeroconf()
    try:
        ServiceBrowser(zc, MDNS_TYPE, handlers=[
            lambda zeroconf, service_type, name, state_change: names.append(name)])
        time.sleep(timeout)
        for name in dict.fromkeys(names):
            info = zc.get_service_info(MDNS_TYPE, name, timeout=500)
            if not info:
                continue
            p = {k.decode(): (v or b"").decode() for k, v in info.properties.items()}
            for address in info.parsed_addresses():
                if ":" not in address:
                    _add(found, address, info.port, p.get("tls") == "1", p.get("name", ""), p.get("fingerprint", ""),
                         p.get("id", ""))
    finally:
        zc.close()
    return list(found.values())


def _add(found: dict, host: str, port: int, tls: bool, name: str, fingerprint: str,
         instance: str) -> None:
    url = f"{'https' if tls else 'http'}://{host}:{port}"
    found[url] = {"name": name, "url": url, "host": host, "port": port, "tls": tls, "fingerprint": fingerprint,
                  "id": instance}


def discover(timeout: float = 2.0, port: int = DISCOVERY_PORT, mdns: bool = True) -> list[dict]:
    """Servers answering on this network, one entry per server.

    Replies are unauthenticated hints: always verify the certificate before logging in.
    """
    results = _discover_udp(timeout, port)
    if not results and mdns:
        try:
            results = _discover_mdns(timeout)
        except Exception as e:
            log.warning("mDNS lookup failed: %r", e)
    unique: dict = {}
    for r in results:  # a server reachable at several addresses is listed once
        key = r["id"] or r["url"]
        if key not in unique or unique[key]["host"].startswith("127."):
            unique[key] = r
    return list(unique.values())
