"""
Finds devices by name, and remembers where they were.

Looking up a .local name depends on multicast, which is often slow or fails for a
while on Wi-Fi. So a name is only looked up if we don't know its address, or if the
address stopped working. Addresses are saved, to have them after a restart.
"""

import asyncio
import ipaddress
import json
import logging
import os
import socket
from pathlib import Path

_LOG = logging.getLogger(__name__)

FILE = "retrobridge_addresses.json"


def _path() -> Path:
    return Path(os.environ.get("UC_CONFIG_HOME") or Path.home()) / FILE


def _load() -> dict[str, dict[str, str]]:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
        return {k: v for k, v in data.items() if isinstance(v, dict)}
    except (OSError, ValueError, AttributeError):
        return {}


async def lookup(name: str) -> str:
    """The IPv4 address of a name. Can take many seconds. Raises OSError."""
    loop = asyncio.get_running_loop()
    found = await loop.getaddrinfo(name, None, family=socket.AF_INET, type=socket.SOCK_STREAM)
    return found[0][4][0]


class Address:
    """Where to reach one device, given as a name or an IP address."""

    def __init__(self, host: str):
        self.name, _, port = host.partition(":")
        self._port = f":{port}" if port else ""
        self._ip = ""
        self._confirmed = False  # Looked up by us, not just remembered.
        self._lookup: asyncio.Task | None = None
        try:
            self._ip = str(ipaddress.ip_address(self.name))
            self.fixed = True
        except ValueError:
            self.fixed = False
            self._ip = _load().get(self.name, {}).get("ip", "")

    async def get(self, wait_s: float) -> str:
        """'IP' or 'IP:port'. Empty if the name can't be found within `wait_s`."""
        if not self._ip:
            await asyncio.wait({self._start_lookup()}, timeout=max(wait_s, 0.01))
        return f"{self._ip}{self._port}" if self._ip else ""

    def failed(self) -> None:
        """
        No connection. Find out if the device moved.

        The address stays in use meanwhile: more often it's just the Wi-Fi.
        """
        if not self.fixed:
            self._start_lookup()

    def check(self, device_id: str) -> bool:
        """
        Is this the device we expect? Remembers it if so.

        A remembered address may belong to another device by now. Then it's
        forgotten, and False means: try again.
        """
        if self.fixed:
            return True
        known = _load()
        entry = {"ip": self._ip, "device_id": device_id}
        if known.get(self.name) == entry:
            return True
        expected = known.get(self.name, {}).get("device_id", device_id)
        if expected != device_id and not self._confirmed:
            _LOG.warning("%s: another device has its old address now", self.name)
            self._ip = ""
            return False
        _LOG.info("%s: is at %s", self.name, self._ip)
        known[self.name] = entry
        try:
            path = _path()
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(known, indent=2), encoding="utf-8")
            tmp.replace(path)
        except OSError as e:
            _LOG.warning("Failed to save the address of %s: %s", self.name, e)
        return True

    async def close(self) -> None:
        if self._lookup:
            self._lookup.cancel()
            await asyncio.gather(self._lookup, return_exceptions=True)

    def _start_lookup(self) -> asyncio.Task:
        if self._lookup is None or self._lookup.done():
            self._lookup = asyncio.get_running_loop().create_task(self._find())
        return self._lookup

    async def _find(self) -> None:
        try:
            ip = await lookup(self.name)
        except OSError as e:
            _LOG.debug("%s: %s", self.name, e)
            return
        if self._ip and ip != self._ip:
            _LOG.info("%s: moved from %s to %s", self.name, self._ip, ip)
        self._ip, self._confirmed = ip, True
