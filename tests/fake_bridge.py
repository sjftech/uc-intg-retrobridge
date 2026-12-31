"""A fake Retro-Bridge with a fake RT4K, following the 1.02 developer guide."""

import asyncio

from aiohttp import web


class FakeBridge:
    def __init__(self, device_id="aaaa", ip="127.0.0.1"):
        self.ip = ip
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
        self.latency = 0  # Of the serial link, one command at a time.
        self.network = 0
        self.serial = asyncio.Lock()
        self.queued = 0
        self.times = []
        self.wake_busy = 0  # How many wakes to refuse.
        self.profile = "Sega/Saturn RGB.rt4"
        self.input = "HDMI"
        self.card = {
            "": ["D Sega", "D Kuro Houou CRT", "F Default.rt4", "F readme.txt"],
            "Sega": ["F Saturn RGB.rt4", "F Mega Drive.rt4", "D Extra"],
            "Sega/Extra": [],
            # Hundreds of files: far over the 4 KB limit of a transaction.
            "Kuro Houou CRT": [f"F Mask {i:03} - 4K HDR.rt4" for i in range(400)],
        }
        self.listed = []
        self.leases = {}
        self.clients = {}
        self.created = 0
        self.port = None

    async def start(self, port=0):
        app = web.Application()
        r = app.router
        r.add_get("/api/v1/info", self.info)
        r.add_post("/api/v1/clients", self.create)
        r.add_delete("/api/v1/clients/{c}", self.delete)
        r.add_post("/api/v1/clients/{c}/transactions", self.transaction)
        r.add_post("/api/v1/clients/{c}/wake", self.wake)
        lease = "/api/v1/clients/{c}/leases"
        r.add_post(lease, self.lease_create)
        r.add_get(lease + "/{l}", self.lease_state)
        r.add_post(lease + "/{l}/write", self.lease_write)
        r.add_get(lease + "/{l}/read", self.lease_read)
        r.add_post(lease + "/{l}/release", self.lease_release)
        # The real bridge closes connections after 2 s idle.
        self.runner = web.AppRunner(app, keepalive_timeout=2)
        await self.runner.setup()
        site = web.TCPSite(self.runner, self.ip, port)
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
        assert "\n" not in command, "one command at a time"
        if not self.awake:
            await asyncio.sleep(int(request.query["timeout_ms"]) / 1000)
            return self._result(504, "timeout")
        if command == "ver":
            self.vers += 1
            return self._result(200, "complete", "[COM] RT4KPRO, FW Version: 1.99.34\r\n")
        if command == "prof get":
            text = f"prof loaded=1 dir=/profile file={self.profile}" if self.profile \
                else "prof loaded=0"
            return self._result(200, "complete", f"[COM] {text}\r\n")
        if command == "input":
            return self._result(200, "complete", f"[COM] input=0 {self.input} ic=2 model=0\r\n")
        if self.queued >= 4:
            return web.json_response({"error": "queue_full"}, status=429)
        self.queued += 1
        await asyncio.sleep(self.network)
        async with self.serial:
            await asyncio.sleep(self.latency)
            self.received.append(command)
            self.times.append(asyncio.get_running_loop().time())
        self.queued -= 1
        if command.startswith("prof load "):
            path = command.removeprefix("prof load ")
            folder, _, name = path.rpartition("/")
            if f"F {name}" not in self.card.get(folder, []):
                return self._result(200, "complete", "[COM] prof load fail\r\n")
            self.profile = path
            return self._result(200, "complete", "[COM] prof load ok\r\n")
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
        if self.wake_busy:
            self.wake_busy -= 1
            return web.json_response({"state": "busy"}, status=409)
        if not self.awake:
            await asyncio.sleep(self.wake_time)
            if not self.wake_ok:
                return web.json_response({"state": "timeout"}, status=504)
            self.awake = True
        return web.json_response({"state": "ready", "acknowledged": True})

    async def lease_create(self, request):
        used = self.clients.get(int(request.match_info["c"]))
        if used is None:
            return web.json_response({"error": "no_client"}, status=404)
        lid = int(request.query["lease_id"])
        assert lid not in used and not self.leases, "leases must be released"
        used.add(lid)
        self.leases[lid] = {"state": "queued", "out": b""}
        return web.json_response({"lease_id": lid, "state": "queued"})

    async def lease_state(self, request):
        lease = self.leases[int(request.match_info["l"])]
        lease["state"] = "active" if self.link else "disconnected"
        return web.json_response({"state": lease["state"]})

    async def lease_write(self, request):
        lease = self.leases[int(request.match_info["l"])]
        assert lease["state"] == "active"
        body = await request.read()
        command = body.decode().strip()
        assert command.startswith("ls ")
        folder = command.removeprefix("ls ").removeprefix("/profile").strip("/")
        self.listed.append(folder)
        if self.awake:
            if folder in self.card:
                lines = [f"ent t={e[0]} sz=23004 mt=1759138228 nm={e[2:]}"
                         for e in self.card[folder]]
                lines.append(f"ls end {len(lines)}")
            else:
                lines = ["ls err=3 NOPATH"]
            lease["out"] = "".join(f"[COM] {x}\r\n" for x in lines).encode()
        return web.json_response({"written": len(body)})

    async def lease_read(self, request):
        lease = self.leases[int(request.match_info["l"])]
        cursor = int(request.query["cursor"])
        data = lease["out"][cursor:cursor + 1000]  # Splits lines on purpose.
        if not data:
            await asyncio.sleep(int(request.query["wait_ms"]) / 1000)
        return web.Response(body=data, headers={
            "X-Retro-Bridge-Cursor": str(cursor + len(data)),
            "X-Retro-Bridge-Overflow": "false"})

    async def lease_release(self, request):
        self.leases.pop(int(request.match_info["l"]), None)
        return web.Response(status=204)

    @staticmethod
    def _result(status, result, text=""):
        return web.Response(
            status=status, body=text.encode(),
            headers={"X-Retro-Bridge-Result": result},
            content_type="application/octet-stream",
        )


class FakeScart:
    """A Games Care RGB Switch that can miss commands."""

    def __init__(self):
        self.port_selected = 0
        self.failures = 0
        self.requests = 0
        self.titles = ["", "Saturn", "", "Mega Drive"] + [""] * 12
        self.reports = True  # Old firmware only understands ?force.
        self.history = []  # (input, was the receiver muted at the time)
        self.is_muted = lambda: None

    async def start(self):
        app = web.Application()
        app.router.add_get("/", self.index)
        app.router.add_get("/ports", self.ports)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.host = f"127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        return self

    async def stop(self):
        await self.runner.cleanup()

    async def index(self, _):
        return web.Response(text="ok")

    async def ports(self, request):
        if "force" not in request.query:
            if not self.reports:
                return web.Response(status=404)
            return web.json_response({
                "ports": [{"title": t, "detected": 0} for t in self.titles],
                "active": self.port_selected, "forced": 0})
        self.requests += 1
        if self.failures:
            self.failures -= 1
            return web.Response(status=500)
        self.port_selected = int(request.query["force"])
        self.history.append((self.port_selected, self.is_muted()))
        return web.Response(text="ok")


class FakeDenon:
    """The two parts of a Denon receiver's web interface that we use."""

    def __init__(self):
        self.on, self.muted = True, False
        self.changes = []
        self.fail_unmute = 0

    async def start(self):
        app = web.Application()
        app.router.add_post("/goform/AppCommand.xml", self.status)
        app.router.add_get("/goform/formiPhoneAppMute.xml", self.mute)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.host = f"127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        return self

    async def stop(self):
        await self.runner.cleanup()

    async def status(self, request):
        body = await request.text()
        assert body.index("GetAllZonePowerStatus") < body.index("GetAllZoneMuteStatus")
        power, mute = "ON" if self.on else "STANDBY", "on" if self.muted else "off"
        return web.Response(content_type="text/xml", text=(
            '<?xml version="1.0" encoding="utf-8" ?>\n<rx>\n'
            f"<cmd>\n<zone1>{power}</zone1>\n<zone2>OFF</zone2>\n</cmd>\n"
            f"<cmd>\n<zone1>{mute}</zone1>\n<zone2>off</zone2>\n</cmd>\n</rx>"))

    async def mute(self, request):
        assert request.rel_url.raw_query_string in ("1+MuteOn", "1+MuteOff")
        on = request.rel_url.raw_query_string == "1+MuteOn"
        if not on and self.fail_unmute:
            self.fail_unmute -= 1
            return web.Response(status=500)
        self.muted = on
        self.changes.append(on)
        return web.Response(text="ok")
