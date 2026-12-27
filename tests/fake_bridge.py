"""A fake Retro-Bridge with a fake RT4K, following the 1.02 developer guide."""

import asyncio

from aiohttp import web


class FakeBridge:
    def __init__(self, device_id="aaaa"):
        self.device_id = device_id
        self.awake = True
        self.link = True
        self.wake_time = 0.05
        self.wake_ok = True
        self.busy = 0  # How many transactions to refuse with serial_reserved.
        self.silent = set()  # Commands the RT4K runs without a reply.
        self.unknown = set()
        self.received = []  # Serial lines that reached an awake RT4K, except ver.
        self.vers = 0
        self.clients = {}
        self.created = 0
        self.port = None

    async def start(self):
        app = web.Application()
        r = app.router
        r.add_get("/api/v1/info", self.info)
        r.add_post("/api/v1/clients", self.create)
        r.add_delete("/api/v1/clients/{c}", self.delete)
        r.add_post("/api/v1/clients/{c}/transactions", self.transaction)
        r.add_post("/api/v1/clients/{c}/wake", self.wake)
        # The real bridge closes connections after 2 s idle.
        self.runner = web.AppRunner(app, keepalive_timeout=2)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        return self

    @property
    def host(self):
        return f"127.0.0.1:{self.port}"

    async def stop(self):
        await self.runner.cleanup()

    def restart(self):
        self.clients.clear()

    async def info(self, _):
        return web.json_response(
            {"name": "Retro-Bridge", "firmware": "1.02", "api_version": 1,
             "device_id": self.device_id}
        )

    async def create(self, request):
        assert request.headers.get("Content-Length") == "0"
        if len(self.clients) >= 8:
            return web.json_response({"error": "client_limit"}, status=429)
        self.created += 1
        cid = 1000 + self.created
        self.clients[cid] = set()
        return web.json_response({"client_id": cid, "expires_ms": 300000})

    async def delete(self, request):
        self.clients.pop(int(request.match_info["c"]), None)
        return web.Response(status=204)

    async def transaction(self, request):
        assert "chunked" not in request.headers.get("Transfer-Encoding", "")
        used = self.clients.get(int(request.match_info["c"]))
        if used is None:
            return web.json_response({"error": "no_client"}, status=404)
        rid = int(request.query["request_id"])
        if rid in used or rid == 0:
            return web.json_response({"error": "duplicate_request"}, status=409)
        used.add(rid)
        if self.busy:
            self.busy -= 1
            return web.json_response(
                {"error": "serial_reserved", "retry_after_ms": 50}, status=409
            )
        if not self.link:
            return self._result(503, "disconnected")
        body = await request.read()
        assert body.endswith(b"\r\n")
        command = body.decode().strip()
        if not self.awake:
            await asyncio.sleep(int(request.query["timeout_ms"]) / 1000)
            return self._result(504, "timeout")
        if command == "ver":
            self.vers += 1
            return self._result(200, "complete", "[COM] RT4KPRO, FW Version: 1.99.34\r\n")
        self.received.append(command)
        if command == "remote pwr":
            self.awake = False
        if command in self.silent:
            await asyncio.sleep(int(request.query["timeout_ms"]) / 1000)
            return self._result(504, "timeout")
        if command in self.unknown:
            return self._result(200, "complete", f"[COM] Bad Command: {command}\r\n")
        return self._result(
            200, "complete", f"[COM] Serial Remote: {command.split()[-1]}\r\n"
        )

    async def wake(self, request):
        if int(request.match_info["c"]) not in self.clients:
            return web.json_response({"error": "no_client"}, status=404)
        if not self.link:
            return web.json_response({"state": "unavailable"}, status=503)
        if not self.awake:
            await asyncio.sleep(self.wake_time)
            if not self.wake_ok:
                return web.json_response({"state": "timeout"}, status=504)
            self.awake = True
        return web.json_response({"state": "ready", "acknowledged": True})

    @staticmethod
    def _result(status, result, text=""):
        return web.Response(
            status=status, body=text.encode(),
            headers={"X-Retro-Bridge-Result": result},
            content_type="application/octet-stream",
        )
