import asyncio
import json
import time

import pytest
import pytest_asyncio

import addresses
from fake_bridge import FakeBridge
from retrobridge import RetroBridge, Unreachable

pytestmark = pytest.mark.asyncio


class Network:
    """Stands in for .local lookups."""

    def __init__(self):
        self.names, self.delay, self.lookups = {}, 0.0, 0

    async def lookup(self, name):
        self.lookups += 1
        await asyncio.sleep(self.delay)
        if name not in self.names:
            raise OSError("Name or service not known")
        return self.names[name]


@pytest_asyncio.fixture
async def net(tmp_path, monkeypatch):
    monkeypatch.setenv("UC_CONFIG_HOME", str(tmp_path))
    network = Network()
    network.saved = tmp_path / addresses.FILE
    monkeypatch.setattr(addresses, "lookup", network.lookup)
    return network


@pytest_asyncio.fixture
async def pair():
    """Two bridges on the same port, so only the address tells them apart."""
    pro = await FakeBridge("pro", "127.0.0.2").start()
    ce = await FakeBridge("ce", "127.0.0.3").start(pro.port)
    yield pro, ce
    await pro.stop()
    await ce.stop()


async def test_looks_up_once_and_remembers_after_restart(net, pair):
    pro, _ = pair
    net.names["pro.local"] = pro.ip
    bridge = RetroBridge(f"pro.local:{pro.port}")
    for _ in range(3):
        await bridge.send("remote up")
        await asyncio.sleep(0.1)
    assert net.lookups == 1
    await bridge.close()
    net.names.clear()  # Lookups stop working altogether.
    bridge = RetroBridge(f"pro.local:{pro.port}")
    start = time.monotonic()
    await bridge.send("remote ok")
    assert time.monotonic() - start < 0.5 and net.lookups == 1
    assert pro.received[-1] == "remote ok"
    await bridge.close()


async def test_first_lookup_may_fail_for_a_while(net, pair):
    pro, _ = pair
    bridge = RetroBridge(f"pro.local:{pro.port}")
    task = asyncio.create_task(bridge.send("remote up"))
    await asyncio.sleep(1)
    net.names["pro.local"] = pro.ip
    await task
    assert pro.received == ["remote up"]
    await bridge.close()


async def test_follows_a_new_address(net, pair):
    pro, _ = pair
    net.saved.write_text(json.dumps(
        {"pro.local": {"ip": "127.0.0.9", "device_id": "pro"}}))  # Nothing there.
    net.names["pro.local"], net.delay = pro.ip, 0.5
    bridge = RetroBridge(f"pro.local:{pro.port}")
    await bridge.send("remote up")
    assert pro.received == ["remote up"]
    assert json.loads(net.saved.read_text())["pro.local"]["ip"] == pro.ip
    await bridge.close()


async def test_swapped_addresses_never_reach_the_wrong_unit(net, pair):
    pro, ce = pair
    net.saved.write_text(json.dumps({"pro.local": {"ip": ce.ip, "device_id": "pro"}}))
    net.names["pro.local"] = pro.ip
    bridge = RetroBridge(f"pro.local:{pro.port}")
    await bridge.send("remote up")
    assert (pro.received, ce.received) == (["remote up"], [])
    await bridge.close()


async def test_replaced_pico_is_accepted(net, pair):
    pro, _ = pair
    net.saved.write_text(json.dumps({"pro.local": {"ip": pro.ip, "device_id": "old"}}))
    net.names["pro.local"] = pro.ip
    bridge = RetroBridge(f"pro.local:{pro.port}")
    await bridge.send("remote up")
    assert pro.received == ["remote up"]
    await bridge.close()


async def test_press_survives_wifi_coming_back(net):
    pro = await FakeBridge().start()
    port = pro.port
    bridge = RetroBridge(pro.host)
    await bridge.send("remote up")
    await pro.stop()
    task = asyncio.create_task(bridge.send("remote ok"))
    await asyncio.sleep(1)
    again = await FakeBridge().start(port)
    await task
    assert again.received == ["remote ok"]
    await bridge.close()
    await again.stop()


async def test_unknown_name_gives_up_in_time(net):
    bridge = RetroBridge("nowhere.local")
    net.delay = 30
    start = time.monotonic()
    with pytest.raises(Unreachable, match="can't find nowhere.local"):
        await bridge.send("remote up")
    assert time.monotonic() - start < 3
    start = time.monotonic()
    with pytest.raises(Unreachable):
        await bridge.send("prof get", background=True)  # Polling never waits.
    assert time.monotonic() - start < 0.3
    await bridge.close()
