"""
Games Care RGB Switch, controlled over HTTP.

`GET /ports` reports the input titles and the active input, and `?force=N`
selects one. Old firmware may only do the second: then we remember the input we
selected, and names come from our own settings.
"""

import asyncio
import json
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass

import aiohttp

_LOG = logging.getLogger(__name__)

ATTEMPTS = 3
UNREACHABLE_RETRY_S = 8.0  # The Remote's Wi-Fi may still be coming back.
AUTO = 0  # No forced input. Also turns the LEDs off, so it serves as "off".
POLL_S = 5.0
# After we choose Auto, the switch finds a console that is still on by itself.
# That isn't a change anyone asked for, so ignore what happens for a while.
AUTO_GRACE_S = 15.0


class ScartError(Exception):
    """The switch did not accept the command."""


class Unreachable(ScartError):
    """The switch did not answer over the network."""


@dataclass(frozen=True)
class State:
    """What the switch reports about itself."""

    titles: tuple[str, ...]  # Empty text for an input without a title.
    active: int  # 0: none.


def _parse(text: str) -> State | None:
    try:
        data = json.loads(text)
        titles = tuple(str(port.get("title") or "").strip() for port in data["ports"])
        return State(titles, int(data["active"])) if titles else None
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


async def _get(host: str, path: str) -> str:
    timeout = aiohttp.ClientTimeout(total=3)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(f"http://{host}{path}") as resp:
                if resp.status != 200:
                    raise ScartError(f"HTTP {resp.status}")
                return await resp.text(errors="replace")
    except (aiohttp.ClientError, TimeoutError, OSError, ValueError) as e:
        raise Unreachable(f"Cannot reach the SCART switch at {host}") from e


async def read(host: str) -> State | None:
    """Read the state without changing anything. None if it isn't reported."""
    try:
        return _parse(await _get(host, "/ports"))
    except ScartError:
        await _get(host, "/")  # Raises if there is nothing there at all.
        return None


class Switch:
    """Selects inputs, and keeps track of what the switch does by itself."""

    def __init__(
        self,
        host: str,
        quiet: Callable[[], AbstractAsyncContextManager],
        on_change: Callable[[], None],
        on_external: Callable[[int], None],
        on_titles: Callable[[tuple[str, ...]], None],
    ):
        self.host = host
        self.port: int | None = None  # Not known yet.
        self.last_used = 1
        self._quiet = quiet
        self._on_change = on_change
        self._on_external = on_external
        self._on_titles = on_titles
        self._seen: int | None = None
        self._grace_until = 0.0
        self._lock = asyncio.Lock()
        self._polling = asyncio.Event()
        self._loop = asyncio.get_running_loop()
        self._task = self._loop.create_task(self._poll())

    async def close(self) -> None:
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)

    def set_polling(self, on: bool) -> None:
        if on:
            # Changes from while we weren't looking are old news.
            self._seen = None
            self._polling.set()
        else:
            self._polling.clear()

    async def select(self, port: int) -> None:
        """Select an input, or AUTO, with the receiver muted."""
        async with self._lock:
            async with self._quiet():
                await self._force(port)
            self.port = self._seen = port
            if port == AUTO:
                self._grace_until = self._loop.time() + AUTO_GRACE_S
            else:
                self.last_used = port
        self._on_change()

    async def _force(self, port: int) -> None:
        # Selecting the same input again is harmless, so a miss is retried.
        give_up = self._loop.time() + UNREACHABLE_RETRY_S
        attempt = 0
        while True:
            attempt += 1
            try:
                await _get(self.host, f"/ports?force={port}")
                return
            except ScartError as e:
                _LOG.warning("SCART input %d, attempt %d: %s", port, attempt, e)
                waiting = isinstance(e, Unreachable) and self._loop.time() < give_up
                if attempt >= ATTEMPTS and not waiting:
                    break
            await asyncio.sleep(0.3)
        raise ScartError(f"The SCART switch did not select input {port}")

    async def _poll(self) -> None:
        while True:
            await self._polling.wait()
            try:
                async with self._lock:
                    text = await _get(self.host, "/ports")
                    state = _parse(text)
                    if state is None:
                        _LOG.info("This SCART switch doesn't report its state")
                        return
                    external = self._note(state)
                self._on_titles(state.titles)
                if external:
                    self._on_external(external)
            except ScartError as e:
                _LOG.debug("SCART poll: %s", e)
            except Exception:  # pylint: disable=broad-exception-caught
                _LOG.exception("SCART poll")
            await asyncio.sleep(POLL_S)

    def _note(self, state: State) -> int:
        """Take in the reported state. Returns an input selected without us."""
        before, self._seen = self._seen, state.active
        if self._loop.time() < self._grace_until or state.active == before:
            return 0
        self.port = state.active
        if state.active:
            self.last_used = state.active
        self._on_change()
        return state.active if before is not None else 0
