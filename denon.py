"""Mutes a Denon or Marantz receiver (2016 and later) while something noisy happens."""

import asyncio
import contextlib
import logging
import re

import aiohttp
from yarl import URL

_LOG = logging.getLogger(__name__)

PORT = 8080
TIMEOUT_S = 1.0  # Muting is a nicety: never hold up the switch for long.
SETTLE_S = 0.2  # Time for the mute to take effect.
UNMUTE_ATTEMPTS = 5
OFFLINE_S = 30.0  # After a failure, do without the receiver for this long.

STATUS_REQUEST = (
    '<?xml version="1.0" encoding="utf-8"?>\n'
    '<tx><cmd id="1">GetAllZonePowerStatus</cmd><cmd id="1">GetAllZoneMuteStatus</cmd></tx>'
)


class DenonError(Exception):
    """The receiver could not be reached or gave an unexpected answer."""


class Denon:
    """Use `async with denon.quiet():` around the noisy part."""

    def __init__(self, host: str = "", hold_s: float = 2.0):
        self.host = host
        self.hold_s = hold_s
        self._lock = asyncio.Lock()
        self._users = 0
        self._until = 0.0
        self._offline_until = 0.0
        self._ours = False  # We muted it, so we have to unmute it.
        self._tasks: set[asyncio.Task] = set()

    async def status(self) -> tuple[bool, bool]:
        """(switched on, muted) for the main zone."""
        text = await self._request("POST", "AppCommand.xml", STATUS_REQUEST)
        zones = re.findall(r"<zone1>\s*(\w+)\s*</zone1>", text, re.IGNORECASE)
        if len(zones) != 2:
            raise DenonError(f"Unexpected answer from the receiver at {self.host}")
        return zones[0].lower() == "on", zones[1].lower() == "on"

    @contextlib.asynccontextmanager
    async def quiet(self):
        if not self.host:
            yield
            return
        self._users += 1
        try:
            await self._mute()
            yield
        finally:
            self._users -= 1
            self._until = asyncio.get_running_loop().time() + self.hold_s
            task = asyncio.create_task(self._unmute_later())
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def close(self) -> None:
        """Don't leave the receiver muted when we stop."""
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        async with self._lock:
            await self._unmute()

    async def _mute(self) -> None:
        async with self._lock:
            now = asyncio.get_running_loop().time()
            if self._ours or now < self._offline_until:
                return
            try:
                on, muted = await self.status()
                if not on or muted:
                    return  # Silent already, and not ours to unmute.
                self._ours = True  # Even if the answer gets lost.
                await self._request("GET", "formiPhoneAppMute.xml?1+MuteOn")
                await asyncio.sleep(SETTLE_S)
            except DenonError as e:
                _LOG.warning("Not muted: %s", e)
                self._offline_until = asyncio.get_running_loop().time() + OFFLINE_S

    async def _unmute_later(self) -> None:
        await asyncio.sleep(self.hold_s)
        async with self._lock:
            # Something else may have started or finished since: then its own
            # turn comes later, and unmutes.
            if not self._users and asyncio.get_running_loop().time() >= self._until - 0.01:
                await self._unmute()

    async def _unmute(self) -> None:
        for attempt in range(UNMUTE_ATTEMPTS):
            if not self._ours:
                return
            if attempt:
                await asyncio.sleep(0.5)
            try:
                await self._request("GET", "formiPhoneAppMute.xml?1+MuteOff")
                self._ours = False
            except DenonError as e:
                _LOG.warning("Unmute, attempt %d: %s", attempt + 1, e)
        if self._ours:
            _LOG.error("Could not unmute the receiver at %s", self.host)
            self._ours = False

    async def _request(self, method: str, path: str, body: str | None = None) -> str:
        host = self.host if ":" in self.host else f"{self.host}:{PORT}"
        timeout = aiohttp.ClientTimeout(total=TIMEOUT_S)
        try:
            url = URL(f"http://{host}/goform/{path}", encoded=True)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.request(
                    method, url, data=body.encode() if body else None,
                    headers={"Content-Type": "text/xml"} if body else None,
                ) as resp:
                    if resp.status != 200:
                        raise DenonError(f"The receiver at {self.host} said HTTP {resp.status}")
                    return await resp.text()
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError) as e:
            raise DenonError(f"Cannot reach the receiver at {self.host}") from e
