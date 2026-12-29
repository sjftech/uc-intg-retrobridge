"""End to end: a fake Remote on the driver's WebSocket, fake bridges behind it."""

import asyncio
import json
import os
import socket
import sys
from pathlib import Path

import pytest
import websockets

from fake_bridge import FakeBridge, FakeDenon, FakeScart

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
    switch, avr = await FakeScart().start(), await FakeDenon().start()
    switch.is_muted = lambda: avr.muted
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
        page = await r.answer(pro_host=pro.host, scart_host=switch.host, denon_host="127.0.0.1:1")
        assert "Is it switched on?" in page["raw"]
        page = await r.answer(pro_host=f"http://{pro.host}/ ", ce_host=ce.host,
                              scart_host=switch.host, scart_ports="16",
                              denon_host=avr.host, mute_s="1")
        assert avr.changes == []
        assert page["title"] == "RetroTINK setup"
        assert switch.requests == 0  # Checking it must not make it click.

        # --- Favourites folder ---
        page = await r.answer(action="folder")
        assert choices(page["device"]) == ["rt4k_pro", "rt4k_ce"]
        page = await r.answer(device="rt4k_pro")
        page = await r.answer(entry="open:Sega")
        page = await r.answer(entry="use:Sega")
        assert "starts in /profile/Sega" in page["raw"]

        # --- Tie a profile to an input, named by the switch ---
        page = await r.answer(action="add")
        assert len(choices(page["port"])) == 17
        assert "4: Mega Drive" in page["raw"]
        page = await r.answer(port="4")
        page = await r.answer(device="rt4k_pro")
        assert choices(page["entry"]) == [
            "profile:Sega/Mega Drive.rt4", "profile:Sega/Saturn RGB.rt4",
            "open:Sega/Extra", "open:", "cancel:"]
        page = await r.answer(entry="profile:Sega/Mega Drive.rt4")
        assert "Mega Drive now loads Mega Drive" in page["raw"]

        # One on the CE, not on the switch: refused while it's asleep.
        await r.answer(action="add")
        await r.answer(port="0")
        page = await r.answer(device="rt4k_ce")
        assert "Is the RetroTINK-4K CE on?" in page["raw"]
        ce.awake = True
        await r.answer(action="add")
        await r.answer(port="0")
        await r.answer(device="rt4k_ce")
        page = await r.answer(entry="profile:Default.rt4")
        assert page["name"]["text"]["value"] == "Default"
        page = await r.answer(name="mega drive")
        assert "already a console" in page["raw"]
        page = await r.answer(name="PS2 ")
        assert "names" not in choices(page["action"])  # The switch has them.
        assert await r.answer(action="finish") is None

        entities = await r.entities()
        few = {"rt4k_pro", "rt4k_pro_profiles", "rt4k_ce", "rt4k_ce_profiles", "consoles"}
        assert set(entities) == few

        # The rest can be added, and hidden again.
        page = await r.start_setup(True)
        await r.answer(action="extras")
        assert len(await r.entities()) == 5 + 2 * 3 + 1
        await r.answer(action="extras")
        assert set(await r.entities()) == few
        await r.answer(action="extras")
        assert await r.answer(action="finish") is None
        entities = await r.entities()

        async def console(option=None, cmd="select_option", **p):
            if option:
                p["option"] = option
            return await r.cmd(cmd, "consoles", "select", **p)
        options = entities["rt4k_pro"]["options"]
        assert len(set(options["simple_commands"])) == 57  # 53 as in uc-intg-rt4k, plus 4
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
        assert states["consoles"]["options"] == ["Saturn", "Mega Drive", "PS2", "Off"]

        # --- One tap: profile and SCART input together ---
        r.events.clear()
        switch.failures = 1
        assert await console("Mega Drive") == 200
        assert (pro.profile, switch.port_selected) == ("Sega/Mega Drive.rt4", 4)
        assert switch.history == [(4, True)]  # Muted at the moment it switched.
        await r.attr("consoles", current_option="Mega Drive")
        states = {e["entity_id"]: e["attributes"]
                  for e in (await r.req("get_entity_states"))["msg_data"]}
        assert (states["scart_switch"]["state"], states["scart_switch"]["source"]) == \
            ("ON", "Mega Drive")
        assert states["scart_switch"]["media_title"] == "Mega Drive"
        assert states["scart_switch"]["source_list"][:5] == \
            ["Input 1", "Saturn", "Input 3", "Mega Drive", "Input 5"]
        await asyncio.sleep(1.3)
        assert avr.changes == [True, False]

        # A console turned on by hand: the switch changes, the profile follows.
        r.events.clear()
        pro.profile = "Default.rt4"
        assert await r.cmd("send_cmd", command="STAT") == 200
        await r.attr("rt4k_pro_profile", value="Default")
        switch.port_selected = 0
        await r.attr("scart_switch", state="OFF")
        switch.port_selected = 4
        await r.attr("scart_switch", source="Mega Drive")
        await r.attr("rt4k_pro_profile", value="Mega Drive")
        assert pro.profile == "Sega/Mega Drive.rt4"

        # Renamed on the switch: the list follows.
        switch.titles[3] = "MD"
        await r.attr("consoles", options=["Saturn", "MD", "PS2", "Off"], current_option="MD")
        switch.titles[3] = "Mega Drive"
        await r.attr("consoles", options=["Saturn", "Mega Drive", "PS2", "Off"])
        switch.history.clear()
        count = switch.requests
        assert await console("PS2") == 200
        assert (ce.profile, switch.requests) == ("Default.rt4", count)
        await r.attr("consoles", current_option="PS2")
        assert await console("Nope") == 400
        # An input without a profile only switches; next and previous skip Off.
        pro.received.clear()
        assert await console("Saturn") == 200
        assert (switch.port_selected, pro.received) == (2, [])
        assert await console(cmd="select_previous", cycle=False) == 200
        assert await console(cmd="select_last") == 200
        assert await console("Off") == 200
        assert switch.port_selected == 0
        await r.attr("consoles", current_option="Off")
        switch.history.clear()

        # --- The switch by itself ---
        async def scart(cmd, **p):
            return await r.cmd(cmd, "scart_switch", "media_player", **p)
        assert await scart("select_source", source="Saturn") == 200
        await r.attr("scart_switch", state="ON", source="Saturn")
        assert await scart("select_source", source="Nope") == 400
        assert await scart("off") == 200
        await r.attr("scart_switch", state="OFF", source="")
        assert await scart("on") == 200
        assert await scart("toggle") == 200
        assert [p for p, _ in switch.history] == [2, 0, 2, 0]
        assert all(muted for _, muted in switch.history)
        # Choosing an input does everything its button does.
        assert await r.cmd("select_option", "rt4k_pro_profiles", "select", option="Saturn RGB") == 200
        assert await scart("select_source", source="Mega Drive") == 200
        assert (pro.profile, switch.port_selected) == ("Sega/Mega Drive.rt4", 4)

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

        # --- Profile buttons ---
        for command, profile in (
            ("PROFILE_NEXT", "Saturn RGB"), ("PROFILE_NEXT", "Mega Drive"),
            ("PROFILE_PREVIOUS", "Saturn RGB"), ("PROFILE_COMPARE", "Mega Drive"),
            ("PROFILE_COMPARE", "Saturn RGB"), ("PROFILE_RELOAD", "Saturn RGB"),
        ):
            pro.received.clear()
            assert await r.cmd("send_cmd", command=command) == 200
            assert pro.received == [f"prof load Sega/{profile}.rt4"]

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
        assert await console("Mega Drive") == 200
        await r.attr("rt4k_pro", state="ON")
        await asyncio.sleep(0.5)
        assert pro.received[-1] == "prof load Sega/Mega Drive.rt4"
        # Stopping in the middle of a mute must not leave the receiver silent.
        assert await scart("select_source", source="Saturn") == 200
        assert avr.muted
        await r.ws.close()
        proc.terminate()
        await proc.wait()
        assert not avr.muted
        assert pro.clients == {}

        # --- Settings survive a restart ---
        proc, r = await start_driver(tmp_path)
        assert set(await r.entities()) == set(entities)
        await r.req("subscribe_events", {"entity_ids": ["rt4k_pro"]})
        page = await r.start_setup(True)
        assert "Mega Drive: Mega Drive, SCART input 4" in page["raw"]
        page = await r.answer(action="remove")
        page = await r.answer(scene=next(s["id"] for s in json.loads((tmp_path / "retrobridge_config.json").read_text())["scenes"] if s["name"] == "PS2"))
        assert "Removed PS2" in page["raw"]
        page = await r.answer(action="connections")
        assert pro.host in page["raw"] and ce.host in page["raw"]
        page = await r.answer(pro_host=pro.host, ce_host="", scart_host=switch.host)
        assert await r.answer(action="finish") is None
        assert set(await r.entities()) == {
            "rt4k_pro", "rt4k_pro_profiles", "rt4k_pro_status", "rt4k_pro_profile",
            "rt4k_pro_input", "consoles", "scart_switch"}
        assert await r.cmd("send_cmd", command="OK") == 200
    finally:
        if proc.returncode is None:
            proc.terminate()
            await proc.wait()
        for fake in (pro, ce, switch, avr):
            await fake.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("tick", [0.05, 0.1, 0.15])
async def test_held_buttons(tmp_path, tick):
    """What the Remote sends while a button is held, without waiting for answers."""
    pro = await FakeBridge().start()
    pro.latency = 0.03
    (tmp_path / "retrobridge_config.json").write_text(json.dumps({"rt4k_pro": pro.host}))
    proc, r = await start_driver(tmp_path)

    async def send(**params):
        r.id += 1
        await r.ws.send(json.dumps({"kind": "req", "id": r.id, "msg": "entity_command",
            "msg_data": {"entity_type": "remote", "entity_id": "rt4k_pro",
                         "cmd_id": "send_cmd", "params": params}}))

    async def hold(command, seconds):
        await send(command=command)
        await asyncio.sleep(0.6)
        for _ in range(round(seconds / tick)):
            await send(command=command, repeat=4)
            await asyncio.sleep(tick)

    try:
        await r.req("subscribe_events", {"entity_ids": ["rt4k_pro"]})
        await asyncio.sleep(1)
        await hold("RIGHT", 2)
        await asyncio.sleep(1.2)
        assert set(pro.received) == {"remote right"}
        assert len(pro.received) % 10 == 1 and 31 <= len(pro.received) <= 81

        # Another button takes over straight away.
        await hold("LEFT", 0.5)
        await send(command="OK")
        await asyncio.sleep(0.5)
        assert pro.received[-1] == "remote ok"

        # Up and down move once, pressed or held.
        for command in ("UP", "DOWN"):
            pro.received.clear()
            await hold(command, 1)
            await asyncio.sleep(0.5)
            assert pro.received == [f"remote {command.lower()}"]

        # Not a direction: once, however long it's held.
        pro.received.clear()
        await hold("MENU", 0.5)
        await hold("PROFILE_NEXT", 0.5)
        await asyncio.sleep(0.5)
        assert pro.received[0] == "remote menu" and len(pro.received) == 2

        # A deliberate repeat is still a repeat.
        await asyncio.sleep(1.5)
        pro.received.clear()
        await send(command="DOWN", repeat=4)
        await asyncio.sleep(0.8)
        assert pro.received == ["remote down"] * 4
    finally:
        proc.terminate()
        await proc.wait()
        await pro.stop()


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
