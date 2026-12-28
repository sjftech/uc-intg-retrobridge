"""Games Care RGB Switch: selects a SCART input over HTTP."""

import asyncio
import logging

import aiohttp

_LOG = logging.getLogger(__name__)

ATTEMPTS = 3


class ScartError(Exception):
    """The switch did not accept the command."""


async def _get(host: str, path: str) -> int:
    timeout = aiohttp.ClientTimeout(total=3)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(f"http://{host}{path}") as resp:
            return resp.status


async def check(host: str) -> None:
    """See if anything answers, without changing the selected input."""
    try:
        await _get(host, "/")
    except (aiohttp.ClientError, TimeoutError, OSError, ValueError) as e:
        raise ScartError(f"Cannot reach the SCART switch at {host}") from e


async def select(host: str, port: int) -> None:
    """Select an input. Safe to repeat, so a missed command is tried again."""
    error: object = None
    for attempt in range(ATTEMPTS):
        if attempt:
            await asyncio.sleep(0.3)
        try:
            status = await _get(host, f"/ports?force={port}")
            if status == 200:
                return
            error = f"HTTP {status}"
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError) as e:
            error = e or type(e).__name__
        _LOG.warning("SCART input %d, attempt %d: %s", port, attempt + 1, error)
    raise ScartError(f"SCART switch did not select input {port}: {error}")
