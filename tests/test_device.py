import asyncio
import time

import pytest
import pytest_asyncio

import device as device_module
from device import CommandRefused, Device, QueueFull
from fake_bridge import FakeBridge
from retrobridge import BridgeBusy, BridgeError, NoReply, RetroBridge, normalise_host

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def rig():
    bridge = await FakeBridge().start()
    states = []
    dev = Device(RetroBridge(bridge.host), states.append)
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
