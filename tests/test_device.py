import asyncio
import contextlib
import time

import pytest
import pytest_asyncio

import device as device_module
from device import CommandRefused, Device, QueueFull
import scart
from fake_bridge import FakeBridge, FakeScart
from retrobridge import BridgeBusy, BridgeError, NoReply, RetroBridge, normalise_host

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def rig():
    bridge = await FakeBridge().start()
    states = []
    dev = Device(RetroBridge(bridge.host), lambda d: states.append(d.awake))
    yield bridge, dev, states
    await dev.close()
    await bridge.stop()


async def test_normalise_host():
    assert normalise_host(" http://192.168.1.5/ ") == "192.168.1.5"
    assert normalise_host("retro-bridge.local") == "retro-bridge.local"
    assert normalise_host("") == ""


async def test_press_reuses_one_client(rig):
    bridge, dev, _ = rig
    await dev.press(["remote menu"])
    await dev.press(["remote down", "remote ok"], 0)
    assert bridge.received == ["remote menu", "remote down", "remote ok"]
    assert bridge.created == 1


async def test_press_after_idle_connection_closed(rig):
    bridge, dev, _ = rig
    await dev.press(["remote menu"])
    await asyncio.sleep(2.3)
    await dev.press(["remote ok"])
    assert bridge.received == ["remote menu", "remote ok"]


async def test_bridge_restart_gets_new_client(rig):
    bridge, dev, _ = rig
    await dev.press(["remote menu"])
    bridge.restart()
    await dev.press(["remote ok"])
    assert bridge.received == ["remote menu", "remote ok"]
    assert bridge.created == 2


async def test_busy_is_retried_then_reported(rig):
    bridge, dev, _ = rig
    bridge.busy = 3
    await dev.press(["remote menu"])
    assert bridge.received == ["remote menu"]
    bridge.busy = 10**6
    with pytest.raises(BridgeBusy):
        await dev.press(["remote ok"])
    assert bridge.received == ["remote menu"]


async def test_press_while_asleep_times_out_and_reports_off(rig):
    bridge, dev, states = rig
    bridge.awake = False
    with pytest.raises(NoReply):
        # Three one-second timeouts: allow it to finish before the cut-off.
        device_module.RESPONSE_WAIT_S, old = 5, device_module.RESPONSE_WAIT_S
        try:
            await dev.press(["remote menu"])
        finally:
            device_module.RESPONSE_WAIT_S = old
    assert states[-1] is False


async def test_silent_command_is_never_sent_twice(rig):
    bridge, dev, _ = rig
    bridge.silent = {"remote gain"}
    await dev.press(["remote gain"])
    assert bridge.received == ["remote gain"]


async def test_refused_command(rig):
    bridge, dev, _ = rig
    bridge.unknown = {"remote aux8"}
    with pytest.raises(CommandRefused):
        await dev.press(["remote aux8"])


async def test_off_when_awake(rig):
    bridge, dev, states = rig
    await dev.power_off()
    assert bridge.received == ["remote pwr"]
    assert (bridge.awake, states[-1]) == (False, False)


async def test_off_when_already_asleep_sends_nothing(rig):
    bridge, dev, states = rig
    bridge.awake = False
    await dev.power_off()
    assert bridge.received == []
    assert states[-1] is False


async def test_toggle_both_ways(rig):
    bridge, dev, states = rig
    await dev.toggle()
    assert bridge.awake is False
    await dev.toggle()
    assert (bridge.awake, states[-1]) == (True, True)


async def test_slow_wake_does_not_block_and_keeps_order(rig):
    bridge, dev, states = rig
    bridge.awake, bridge.wake_time = False, 5
    start = time.monotonic()
    await dev.power_on()
    assert time.monotonic() - start < 3.3
    await dev.press(["remote prof1"])
    await dev.press(["remote res4k"])
    assert time.monotonic() - start < 3.5
    assert bridge.received == []
    await asyncio.sleep(2.5)
    assert bridge.received == ["remote prof1", "remote res4k"]
    assert states[-1] is True


async def test_failed_wake_drops_waiting_commands(rig):
    bridge, dev, _ = rig
    bridge.awake, bridge.wake_ok, bridge.wake_time = False, False, 0.5
    on = asyncio.create_task(dev.power_on())
    await asyncio.sleep(0.2)
    await dev.press(["remote prof1"])
    with pytest.raises(BridgeError):
        await on
    bridge.awake = True
    await asyncio.sleep(0.2)
    assert bridge.received == []


async def test_queue_is_limited(rig):
    bridge, dev, _ = rig
    bridge.awake, bridge.wake_time = False, 1
    on = asyncio.create_task(dev.power_on())
    await asyncio.sleep(0.2)
    with pytest.raises(QueueFull):
        for _ in range(20):
            await dev.press(["remote down"])
    await on


async def test_link_down_and_bridge_gone(rig):
    bridge, dev, _ = rig
    bridge.link = False
    for call in (dev.power_on, dev.power_off, lambda: dev.press(["remote ok"])):
        with pytest.raises(BridgeError):
            await call()
    bridge.link = True
    await dev.press(["remote ok"])
    await bridge.stop()
    with pytest.raises(BridgeError):
        await dev.press(["remote ok"])


async def test_close_frees_client_slot(rig):
    bridge, dev, _ = rig
    await dev.press(["remote menu"])
    await dev.close()
    assert bridge.clients == {}


async def eventually(check, timeout=4):
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(0.05)


async def test_wake_waits_for_another_app(rig):
    bridge, dev, _ = rig
    bridge.awake, bridge.wake_busy = False, 3
    await dev.power_on()
    assert bridge.awake


async def test_refresh_reads_profile_input_and_first_folder(rig):
    bridge, dev, _ = rig
    dev.start_folder = "Sega"
    dev.refresh()
    await eventually(lambda: dev.listing)
    assert (dev.profile, dev.input, dev.status) == ("Sega/Saturn RGB.rt4", "HDMI", "Ready")
    assert dev.listing.profiles == ["Sega/Mega Drive.rt4", "Sega/Saturn RGB.rt4"]
    assert dev.listing.folders == ["Sega/Extra"]
    assert bridge.listed == ["Sega"]


async def test_missing_favourites_folder_falls_back_to_root(rig):
    _, dev, _ = rig
    dev.start_folder = "Gone"
    dev.refresh()
    await eventually(lambda: dev.listing and dev.listing.profiles)
    assert dev.listing.folder == ""


async def test_folder_with_spaces_and_hundreds_of_files(rig):
    bridge, dev, _ = rig
    listing = await dev.browse("Kuro Houou CRT", 10)
    assert len(listing.profiles) == 400
    assert listing.profiles[399] == "Kuro Houou CRT/Mask 399 - 4K HDR.rt4"
    assert bridge.leases == {}


async def test_load_profile(rig):
    bridge, dev, _ = rig
    await dev.load_profile("Kuro Houou CRT/Mask 007 - 4K HDR.rt4")
    assert bridge.profile == dev.profile == "Kuro Houou CRT/Mask 007 - 4K HDR.rt4"
    with pytest.raises(CommandRefused):
        await dev.load_profile("Nope.rt4")
    assert dev.profile == bridge.profile


async def test_profile_change_after_button_is_noticed(rig):
    bridge, dev, _ = rig
    await dev.press(["remote prof1"])
    bridge.profile = "Default.rt4"
    await eventually(lambda: dev.profile == "Default.rt4")


async def test_scene_wakes_switches_and_loads(rig):
    bridge, dev, _ = rig
    fake = await FakeScart().start()
    nothing = lambda *_: None  # noqa: E731
    switch = scart.Switch(fake.host, contextlib.nullcontext, nothing, nothing, nothing)
    try:
        bridge.awake, fake.failures = False, 2
        await dev.run_scene("Default.rt4", lambda: switch.select(4))
        assert (bridge.awake, bridge.profile, fake.port_selected) == (True, "Default.rt4", 4)
        assert fake.requests == 3
        # A dead switch is reported, but the profile still loads.
        fake.failures = 99
        with pytest.raises(BridgeError):
            await dev.run_scene("Sega/Mega Drive.rt4", lambda: switch.select(5))
        assert bridge.profile == "Sega/Mega Drive.rt4"
    finally:
        await switch.close()
        await fake.stop()


async def test_muted_while_a_profile_loads(rig):
    _, dev, _ = rig
    log = []

    @contextlib.asynccontextmanager
    async def quiet():
        log.append("mute")
        yield
        log.append("done")

    dev._quiet = quiet
    await dev.press(["remote menu"])
    assert log == []
    await dev.press(["remote prof3"])
    await dev.load_profile("Default.rt4")
    assert log == ["mute", "done"] * 2


async def test_status_tells_problems_apart(rig):
    bridge, dev, _ = rig
    dev.refresh()
    await eventually(lambda: dev.status == "Ready")
    bridge.link = False
    dev.refresh()
    await eventually(lambda: dev.status == "RetroTINK not connected")
    bridge.link, bridge.awake = True, False
    dev.refresh()
    await eventually(lambda: dev.status == "Asleep", 6)
    # Switched on with its own remote.
    bridge.awake = True
    dev.refresh()
    await eventually(lambda: dev.status == "Ready")
    await bridge.stop()
    dev.refresh()
    await eventually(lambda: dev.status == "Retro-Bridge offline")


async def test_polling_can_be_paused(rig, monkeypatch):
    bridge, dev, _ = rig
    monkeypatch.setattr(device_module, "POLL_S", 0.1)
    dev.set_polling(True)
    await eventually(lambda: dev.status == "Ready")
    bridge.profile = "Default.rt4"
    await eventually(lambda: dev.profile == "Default.rt4")
    dev.set_polling(False)
    await asyncio.sleep(0.3)
    bridge.profile = "Sega/Mega Drive.rt4"
    await asyncio.sleep(0.5)
    assert dev.profile == "Default.rt4"


async def hold(dev, seconds, tick=0.15):
    for _ in range(max(1, round(seconds / tick))):
        dev.hold("remote right")
        await asyncio.sleep(tick)


async def test_hold_jumps_by_ten(rig):
    bridge, dev, _ = rig
    bridge.latency, bridge.network = 0.01, 0.02
    await dev.press(["remote right"])
    await hold(dev, 0.1)
    await asyncio.sleep(1)
    assert len(bridge.received) == 1 + 10
    # Longer: more jumps, and always whole ones.
    bridge.received.clear()
    await hold(dev, 2.4)
    moved = len(bridge.received)
    await asyncio.sleep(1)
    assert len(bridge.received) - moved <= 10
    assert len(bridge.received) % 10 == 0 and 50 <= len(bridge.received) <= 100


async def test_slow_setting_stops_on_release(rig):
    bridge, dev, _ = rig
    bridge.latency = 0.2
    await hold(dev, 3)
    moved = len(bridge.received)
    assert moved >= 11
    await asyncio.sleep(2)
    assert len(bridge.received) - moved <= 2


async def test_normal_setting_still_moves_in_whole_jumps(rig):
    bridge, dev, _ = rig
    bridge.latency = 0.04
    for seconds in (0.1, 0.7, 1.3):
        bridge.received.clear()
        await hold(dev, seconds)
        await asyncio.sleep(1)
        assert len(bridge.received) % 10 == 0 and bridge.received


async def test_another_button_cuts_a_jump_short(rig):
    bridge, dev, _ = rig
    bridge.latency = 0.05
    await hold(dev, 0.1)
    await dev.press(["remote ok"])
    assert bridge.received[-1] == "remote ok" and len(bridge.received) < 10


async def test_release_finishes_the_jump(rig):
    bridge, dev, _ = rig
    bridge.latency = 0.03
    await hold(dev, 0.1)
    dev.release()
    dev.release()
    await asyncio.sleep(1)
    assert len(bridge.received) == 10


async def test_hold_stops_if_it_goes_to_sleep(rig):
    bridge, dev, states = rig
    bridge.latency = 0.01
    await hold(dev, 0.6)
    bridge.awake = False
    await hold(dev, 0.3)
    await eventually(lambda: states[-1] is False, 8)
    bridge.awake = True
    await dev.press(["remote ok"])
    assert bridge.received[-1] == "remote ok"
