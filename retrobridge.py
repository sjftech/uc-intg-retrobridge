"""
Async client for the Retro-Bridge HTTP API (firmware 1.02 and later).

Protocol: https://github.com/SolidPIPe/retro-bridge/blob/main/developer-guide.md
"""

import asyncio
import json
import logging
from typing import Any

import aiohttp

_LOG = logging.getLogger(__name__)

API_VERSION = 1

# How long to keep retrying a command the bridge says it did NOT run.
BUSY_RETRY_S = 2.0
# Codes that guarantee the request never ran, so sending it again is safe.
RETRYABLE = {
    "serial_reserved",
    "binary_transfer_active",
    "queue_full",
    "http_connections_full",
}


class BridgeError(Exception):
    """The bridge could not be reached, or refused the request."""


class BridgeBusy(BridgeError):
    """Another app is using the RetroTINK. The command did not run."""


class NoReply(BridgeError):
    """The RetroTINK did not answer. The command may still have run."""


def normalise_host(value: str) -> str:
    """Turn 'http://192.168.1.5/' or '192.168.1.5' into '192.168.1.5'."""
    value = value.strip()
    if "://" in value:
        value = value.split("://", 1)[1]
    return value.split("/", 1)[0].strip()


class RetroBridge:
    """One Retro-Bridge, connected to one RetroTINK."""

    def __init__(self, host: str):
        self.host = normalise_host(host)
        self._session: aiohttp.ClientSession | None = None
        self._client_id: int | None = None
        self._next_id = 1

    async def close(self) -> None:
        """Release our client slot on the bridge and close the session."""
        if self._client_id is not None:
            try:
                await self._request("DELETE", f"/clients/{self._client_id}", timeout=2)
            except BridgeError:
                pass  # The bridge expires idle clients by itself.
            self._client_id = None
        if self._session and not self._session.closed:
            await self._session.close()

    async def info(self) -> dict[str, Any]:
        """Identify the bridge and check that we can talk to it."""
        status, _, body = await self._request("GET", "/info", timeout=5)
        data = _json(body)
        if status != 200 or data.get("name") is None:
            raise BridgeError(f"{self.host} is not a Retro-Bridge (HTTP {status})")
        if data.get("api_version") != API_VERSION:
            raise BridgeError(
                f"{self.host} uses API version {data.get('api_version')}, "
                f"this driver needs {API_VERSION}"
            )
        return data

    async def send(
        self,
        command: str,
        *,
        completion: str = "first_reply_line",
        timeout_ms: int = 1000,
    ) -> str:
        """
        Send one serial command and return the RetroTINK's reply.

        Never resends after a timeout or a dropped connection, because the
        command may already have run.
        """
        query = f"completion={completion}&timeout_ms={timeout_ms}"
        status, headers, body = await self._client_request(
            lambda: f"transactions?request_id={self._take_id()}&{query}",
            data=f"{command}\r\n".encode(),
            timeout=timeout_ms / 1000 + 1.5,
        )
        if status == 200:
            return body.decode("utf-8", errors="replace").strip()
        if status == 504:
            raise NoReply(f"No reply to '{command}'")
        reason = headers.get("X-Retro-Bridge-Result") or _json(body).get("error")
        raise BridgeError(f"'{command}' failed: HTTP {status} {reason}")

    async def wake(self, timeout_ms: int = 30000) -> None:
        """Wake the RetroTINK. Returns once it accepts commands."""
        status, _, body = await self._client_request(
            lambda: f"wake?timeout_ms={timeout_ms}",
            data=b"",
            timeout=timeout_ms / 1000 + 3,
        )
        data = _json(body)
        state = data.get("state")
        if status == 200 and state == "ready":
            return
        if state == "busy":
            raise BridgeBusy("Another app is using the RetroTINK")
        raise BridgeError(f"Wake failed: HTTP {status} {state or data.get('error')}")

    # -- internals ----------------------------------------------------------

    def _take_id(self) -> int:
        request_id = self._next_id
        self._next_id += 1
        return request_id

    async def _ensure_client(self) -> int:
        if self._client_id is None:
            await self.info()
            status, _, body = await self._request("POST", "/clients", data=b"", timeout=5)
            data = _json(body)
            if not 200 <= status < 300 or "client_id" not in data:
                raise BridgeError(f"No client slot: HTTP {status} {data.get('error')}")
            self._client_id = data["client_id"]
            self._next_id = 1
        return self._client_id

    async def _client_request(self, make_path, *, data: bytes, timeout: float):
        """POST on behalf of our client, retrying only requests that never ran."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + BUSY_RETRY_S
        renewed = False
        while True:
            client_id = await self._ensure_client()
            status, headers, body = await self._request(
                "POST", f"/clients/{client_id}/{make_path()}", data=data, timeout=timeout
            )
            if status < 400:
                return status, headers, body

            reply = _json(body)
            error = reply.get("error")
            if error == "no_client" and not renewed:
                # Expired after 5 idle minutes, or the bridge restarted.
                self._client_id = None
                renewed = True
                continue
            if error in RETRYABLE:
                fallback = 1000 if error == "http_connections_full" else 250
                pause = (reply.get("retry_after_ms") or fallback) / 1000
                if loop.time() + pause > deadline:
                    raise BridgeBusy(f"{self.host} is busy: {error}")
                await asyncio.sleep(pause)
                continue
            return status, headers, body

    async def _request(
        self, method: str, path: str, *, data: bytes | None = None, timeout: float
    ):
        if self._session is None or self._session.closed:
            # The bridge drops idle connections after 2 s; let go of them first
            # so that a button press never lands on a closing connection.
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=3, keepalive_timeout=1.5)
            )
        headers = {"Content-Type": "application/octet-stream"} if data else None
        try:
            async with self._session.request(
                method,
                f"http://{self.host}/api/v1{path}",
                data=data,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                return resp.status, resp.headers, await resp.read()
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError) as e:
            raise BridgeError(
                f"Cannot reach Retro-Bridge at {self.host}: {e or type(e).__name__}"
            ) from e


def _json(body: bytes) -> dict[str, Any]:
    try:
        data = json.loads(body)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}
