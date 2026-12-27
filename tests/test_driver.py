"""End to end: a fake Remote on the driver's WebSocket, fake bridges behind it."""

import asyncio
import json
import os
import socket
import sys
from pathlib import Path

import pytest
import websockets

from fake_bridge import FakeBridge

ROOT = Path(__file__).parent.parent
DRIVER = os.environ.get("DRIVER_CMD", f"{sys.executable} {ROOT / 'driver.py'}").split()


class Remote:
    def __init__(self, ws):
        self.ws, self.id, self.events = ws, 0, []

    async def recv_until(self, match):
        async with asyncio.timeout(15):
            while True:
                msg = json.loads(await self.ws.recv())
                if msg.get("kind") == "event":
                    self.events.append(msg)
                if match(msg):
                    return msg

    async def req(self, msg, data=None):
        self.id += 1
        i = self.id
        await self.ws.send(json.dumps(
            {"kind": "req", "id": i, "msg": msg, "msg_data": data or {}}))
        return await self.recv_until(lambda m: m.get("req_id") == i)

    async def cmd(self, cmd_id, entity="rt4k_pro", **params):
        r = await self.req("entity_command", {
            "entity_type": "remote", "entity_id": entity, "cmd_id": cmd_id, "params": params})
        return r["code"]

    async def state(self, entity, state):
        def match(m):
            d = m.get("msg_data") or {}
            return (m.get("msg") == "entity_change" and d.get("entity_id") == entity
                    and d["attributes"].get("state") == state)
        if not any(match(e) for e in self.events):
            await self.recv_until(match)
        self.events.clear()

    async def setup_event(self, state):
        return await self.recv_until(
            lambda m: m.get("msg") == "driver_setup_change" and m["msg_data"]["state"] == state)

    async def submit(self, pro, ce):
        await self.req("set_driver_user_data",
                       {"input_values": {"pro_host": pro, "ce_host": ce}})


async def start_driver(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {**os.environ, "UC_CONFIG_HOME": str(tmp_path), "UC_DISABLE_MDNS_PUBLISH": "true",
           "UC_INTEGRATION_INTERFACE": "127.0.0.1", "UC_INTEGRATION_HTTP_PORT": str(port)}
    proc = await asyncio.create_subprocess_exec(*DRIVER, env=env, cwd=tmp_path)
    for _ in range(100):
        try:
            return proc, Remote(await websockets.connect(f"ws://127.0.0.1:{port}"))
        except OSError:
            await asyncio.sleep(0.1)
    raise RuntimeError("driver did not start")


@pytest.mark.asyncio
async def test_full_session(tmp_path):
    pro, ce = await FakeBridge("aaaa").start(), await FakeBridge("bbbb").start()
    ce.awake = False
    proc, r = await start_driver(tmp_path)
    try:
        # Setup: a wrong address and a duplicate both return to the form.
        await r.req("setup_driver", {"setup_data": {}, "reconfigure": False})
        await r.setup_event("WAIT_USER_ACTION")
        await r.submit("127.0.0.1:1", "")
        form = await r.setup_event("WAIT_USER_ACTION")
        assert "Cannot reach" in json.dumps(form)
        await r.submit(pro.host, pro.host)
        form = await r.setup_event("WAIT_USER_ACTION")
        assert "same Retro-Bridge" in json.dumps(form)
        await r.submit(f"http://{pro.host}/", ce.host)
        await r.recv_until(lambda m: m.get("msg") == "driver_setup_change"
                           and m["msg_data"]["event_type"] == "STOP")

        entities = (await r.req("get_available_entities"))["msg_data"]["available_entities"]
        assert {e["entity_id"] for e in entities} == {"rt4k_pro", "rt4k_ce"}
        options = entities[0]["options"]
        assert len(set(options["simple_commands"])) == 53  # Same as uc-intg-rt4k
        assert all(len(c) <= 20 for c in options["simple_commands"])
        mapped = {b["short_press"]["cmd_id"] for b in options["button_mapping"]}
        assert mapped <= set(options["simple_commands"])

        # Real power state is read on subscribe.
        await r.req("subscribe_events", {"entity_ids": ["rt4k_pro", "rt4k_ce"]})
        await r.state("rt4k_pro", "ON")
        await r.state("rt4k_ce", "OFF")

        assert await r.cmd("send_cmd", command="MENU") == 200
        assert await r.cmd("send_cmd", command="DOWN", repeat=3, delay=0) == 200
        assert await r.cmd("send_cmd_sequence", sequence=["LEFT", "OK"], repeat=2, delay=1) == 200
        assert pro.received == ["remote menu"] + ["remote down"] * 3 + \
            ["remote left", "remote ok"] * 2
        assert ce.received == []
        assert await r.cmd("send_cmd", command="NOPE") == 400
        assert await r.cmd("send_cmd") == 400

        # An activity: power on, then a profile while the unit is still booting.
        ce.wake_time = 4
        assert await r.cmd("on", "rt4k_ce") == 200
        assert await r.cmd("send_cmd", "rt4k_ce", command="PROF3") == 200
        await r.state("rt4k_ce", "ON")
        await asyncio.sleep(0.3)
        assert ce.received == ["remote prof3"]

        assert await r.cmd("off") == 200
        await r.state("rt4k_pro", "OFF")
        assert await r.cmd("send_cmd", command="POWER_ON") == 200
        await r.state("rt4k_pro", "ON")
        await r.ws.close()
        proc.terminate()
        await proc.wait()

        # The configuration survives a restart; reconfiguring shows it and can drop one.
        proc, r = await start_driver(tmp_path)
        await r.req("subscribe_events", {"entity_ids": ["rt4k_pro"]})
        assert await r.cmd("send_cmd", command="BACK") == 200
        await r.req("setup_driver", {"setup_data": {}, "reconfigure": True})
        form = await r.setup_event("WAIT_USER_ACTION")
        assert pro.host in json.dumps(form) and ce.host in json.dumps(form)
        await r.submit(pro.host, "")
        await r.recv_until(lambda m: m.get("msg") == "driver_setup_change"
                           and m["msg_data"]["event_type"] == "STOP")
        entities = (await r.req("get_available_entities"))["msg_data"]["available_entities"]
        assert [e["entity_id"] for e in entities] == ["rt4k_pro"]
        assert await r.cmd("send_cmd", command="OK") == 200
    finally:
        if proc.returncode is None:
            proc.terminate()
            await proc.wait()
        await pro.stop()
        await ce.stop()
