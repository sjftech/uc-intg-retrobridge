"""End to end: a fake Remote on the driver's WebSocket, fake bridges behind it."""

import asyncio
import json
import os
import socket
import sys
from pathlib import Path

import pytest
import websockets

from fake_bridge import FakeBridge, FakeScart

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

    async def cmd(self, cmd_id, entity="rt4k_pro", kind="remote", **params):
        r = await self.req("entity_command", {
            "entity_type": kind, "entity_id": entity, "cmd_id": cmd_id, "params": params})
        return r["code"]

    async def attr(self, entity, **expected):
        """Wait until the Remote has been told these attributes."""
        def match(m):
            d = m.get("msg_data") or {}
            return (m.get("msg") == "entity_change" and d.get("entity_id") == entity
                    and expected.items() <= d["attributes"].items())
        if not any(match(e) for e in self.events):
            await self.recv_until(match)
        self.events.clear()

    async def start_setup(self, reconfigure):
        await self.req("setup_driver", {"setup_data": {}, "reconfigure": reconfigure})
        return await self.screen()

    async def screen(self):
        """The next setup screen, as {field id: field}, or None when finished."""
        m = await self.recv_until(
            lambda m: m.get("msg") == "driver_setup_change" and (
                m["msg_data"]["state"] == "WAIT_USER_ACTION"
                or m["msg_data"]["event_type"] == "STOP"))
        if m["msg_data"]["event_type"] == "STOP":
            assert m["msg_data"]["state"] == "OK"
            return None
        page = m["msg_data"]["require_user_action"]["input"]
        return {"title": page["title"]["en"], "raw": json.dumps(page),
                **{s["id"]: s["field"] for s in page["settings"]}}

    async def answer(self, **values):
        await self.req("set_driver_user_data", {"input_values": values})
        return await self.screen()

    async def entities(self):
        r = await self.req("get_available_entities")
        return {e["entity_id"]: e for e in r["msg_data"]["available_entities"]}


def choices(field):
    return [i["id"] for i in field["dropdown"]["items"]]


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
    switch = await FakeScart().start()
    ce.awake = False
    proc, r = await start_driver(tmp_path)
    try:
        # --- First setup: mistakes return to the form ---
        page = await r.start_setup(False)
        assert page["title"] == "Addresses"
        page = await r.answer(pro_host="127.0.0.1:1")
        assert "Cannot reach" in page["raw"]
        page = await r.answer(pro_host=pro.host, ce_host=pro.host)
        assert "same Retro-Bridge" in page["raw"]
        page = await r.answer(pro_host=pro.host, scart_host="127.0.0.1:1")
        assert "SCART switch" in page["raw"]
        page = await r.answer(pro_host=f"http://{pro.host}/ ", ce_host=ce.host,
                              scart_host=switch.host, scart_ports="16")
        assert page["title"] == "RetroTINK setup"
        assert switch.requests == 0  # Checking it must not make it click.

        # --- Favourites folder ---
        page = await r.answer(action="folder")
        assert choices(page["device"]) == ["rt4k_pro", "rt4k_ce"]
        page = await r.answer(device="rt4k_pro")
        page = await r.answer(entry="open:Sega")
        page = await r.answer(entry="use:Sega")
        assert "starts in /profile/Sega" in page["raw"]

        # --- A console, found by browsing from the favourites folder ---
        await r.answer(action="add")
        page = await r.answer(device="rt4k_pro")
        assert choices(page["entry"]) == [
            "profile:Sega/Mega Drive.rt4", "profile:Sega/Saturn RGB.rt4",
            "open:Sega/Extra", "open:", "cancel:"]
        page = await r.answer(entry="profile:Sega/Mega Drive.rt4")
        assert page["name"]["text"]["value"] == "Mega Drive"
        assert len(choices(page["port"])) == 17
        page = await r.answer(name="Mega Drive ", port="4")
        assert "Added Mega Drive" in page["raw"]

        # One on the CE is refused while it's asleep, then works from the root.
        await r.answer(action="add")
        page = await r.answer(device="rt4k_ce")
        assert "Is the RetroTINK-4K CE on?" in page["raw"]
        ce.awake = True
        await r.answer(action="add")
        await r.answer(device="rt4k_ce")
        page = await r.answer(entry="profile:Default.rt4")
        page = await r.answer(name="mega drive", port="0")
        assert "already a console" in page["raw"]
        page = await r.answer(name="PS2", port="0")
        assert await r.answer(action="finish") is None

        entities = await r.entities()
        buttons = {e["name"]["en"]: i for i, e in entities.items() if e["entity_type"] == "button"}
        assert set(buttons) == {"Mega Drive", "PS2"}
        assert len(entities) == 2 * 5 + 2 + 1
        options = entities["rt4k_pro"]["options"]
        assert len(set(options["simple_commands"])) == 53  # Same as uc-intg-rt4k
        assert all(len(c) <= 20 for c in options["simple_commands"])

        # --- What the Remote shows ---
        await r.req("subscribe_events", {"entity_ids": list(entities)})
        await r.attr("rt4k_pro", state="ON")
        states = {}
        async with asyncio.timeout(10):
            while states.get("rt4k_pro_input", {}).get("value") != "HDMI" \
                    or not states["rt4k_pro_profiles"]["options"]:
                await asyncio.sleep(0.2)
                reply = await r.req("get_entity_states")
                states = {e["entity_id"]: e["attributes"] for e in reply["msg_data"]}
        assert states["rt4k_pro_profile"]["value"] == "Saturn RGB"
        assert states["rt4k_pro_status"]["value"] == "Ready"
        assert states["rt4k_pro_profiles"]["options"] == [
            "[Back]", "[Extra]", "Mega Drive", "Saturn RGB"]
        assert states["rt4k_pro_profiles"]["current_option"] == "Saturn RGB"
        assert states["consoles"]["options"] == ["Mega Drive", "PS2"]

        # --- One tap: profile and SCART input together ---
        r.events.clear()
        switch.failures = 1
        assert await r.cmd("push", buttons["Mega Drive"], "button") == 200
        assert (pro.profile, switch.port_selected) == ("Sega/Mega Drive.rt4", 4)
        await r.attr("consoles", current_option="Mega Drive")
        count = switch.requests
        assert await r.cmd("select_option", "consoles", "select", option="PS2") == 200
        assert (ce.profile, switch.requests) == ("Default.rt4", count)
        assert await r.cmd("select_option", "consoles", "select", option="Nope") == 404

        # --- Profile list ---
        async def pick(cmd="select_option", **p):
            return await r.cmd(cmd, "rt4k_pro_profiles", "select", **p)
        assert await pick(option="[Back]") == 200
        await r.attr("rt4k_pro_profiles",
                     options=["[Kuro Houou CRT]", "[Sega]", "Default"], current_option="")
        assert await pick(option="Default") == 200
        assert pro.profile == "Default.rt4"
        assert await pick(option="[Sega]") == 200
        assert await pick("select_first") == 200
        assert pro.profile == "Sega/Mega Drive.rt4"
        assert await pick("select_next") == 200
        assert pro.profile == "Sega/Saturn RGB.rt4"
        assert await pick("select_next", cycle=False) == 200
        assert pro.profile == "Sega/Saturn RGB.rt4"
        assert await pick("select_next") == 200
        assert pro.profile == "Sega/Mega Drive.rt4"
        assert await pick(option="Nope") == 400

        # --- Remote commands still work as before ---
        pro.received.clear()
        assert await r.cmd("send_cmd", command="MENU") == 200
        assert await r.cmd("send_cmd", command="DOWN", repeat=3, delay=0) == 200
        assert await r.cmd("send_cmd_sequence", sequence=["LEFT", "OK"], delay=1) == 200
        assert pro.received == ["remote menu"] + ["remote down"] * 3 + ["remote left", "remote ok"]
        assert await r.cmd("send_cmd", command="NOPE") == 400
        assert await r.cmd("send_cmd") == 400
        assert await r.cmd("off") == 200
        await r.attr("rt4k_pro", state="OFF")

        # An activity: power on, then a console while the unit is still booting.
        pro.wake_time = 4
        assert await r.cmd("on") == 200
        assert await r.cmd("push", buttons["Mega Drive"], "button") == 200
        await r.attr("rt4k_pro", state="ON")
        await asyncio.sleep(0.5)
        assert pro.received[-1] == "prof load Sega/Mega Drive.rt4"
        await r.ws.close()
        proc.terminate()
        await proc.wait()

        # --- Settings survive a restart ---
        proc, r = await start_driver(tmp_path)
        assert set(await r.entities()) == set(entities)
        await r.req("subscribe_events", {"entity_ids": ["rt4k_pro"]})
        page = await r.start_setup(True)
        assert "Mega Drive: Mega Drive, SCART input 4" in page["raw"]
        page = await r.answer(action="remove")
        page = await r.answer(scene=buttons["PS2"].removeprefix("console_"))
        assert "Removed PS2" in page["raw"]
        page = await r.answer(action="connections")
        assert pro.host in page["raw"] and ce.host in page["raw"]
        page = await r.answer(pro_host=pro.host, ce_host="", scart_host=switch.host)
        assert await r.answer(action="finish") is None
        assert set(await r.entities()) == {
            "rt4k_pro", "rt4k_pro_profiles", "rt4k_pro_status", "rt4k_pro_profile",
            "rt4k_pro_input", "consoles", buttons["Mega Drive"]}
        assert await r.cmd("send_cmd", command="OK") == 200
    finally:
        if proc.returncode is None:
            proc.terminate()
            await proc.wait()
        for fake in (pro, ce, switch):
            await fake.stop()


@pytest.mark.asyncio
async def test_settings_from_first_version_are_kept(tmp_path):
    pro = await FakeBridge().start()
    (tmp_path / "retrobridge_config.json").write_text(json.dumps({"rt4k_pro": pro.host}))
    proc, r = await start_driver(tmp_path)
    try:
        await r.req("subscribe_events", {"entity_ids": ["rt4k_pro"]})
        assert await r.cmd("send_cmd", command="MENU") == 200
        assert pro.received == ["remote menu"]
        assert (await r.start_setup(True))["title"] == "RetroTINK setup"
    finally:
        proc.terminate()
        await proc.wait()
        await pro.stop()
