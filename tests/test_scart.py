import asyncio
import time

import pytest
import pytest_asyncio

import scart
from config import Config, Scene
from denon import Denon
from fake_bridge import FakeDenon, FakeScart


@pytest_asyncio.fixture
async def rig():
    fake, avr = await FakeScart().start(), await FakeDenon().start()
    fake.is_muted = lambda: avr.muted
    denon, external, titles = Denon(avr.host, 0.4), [], []
    switch = scart.Switch(
        fake.host, denon.quiet, lambda: None, external.append, titles.append)
    switch.denon, switch.external, switch.titles = denon, external, titles
    yield fake, avr, switch
    await switch.close()
    await denon.close()
    await fake.stop()
    await avr.stop()


@pytest.mark.asyncio
async def test_muted_during_switch_and_unmuted_after(rig):
    fake, avr, switch = rig
    await switch.select(4)
    assert fake.history == [(4, True)]
    assert avr.muted  # Still holding.
    await asyncio.sleep(0.6)
    assert avr.changes == [True, False]
    await switch.select(scart.AUTO)  # Going back to Auto is noisy too.
    assert fake.history[-1] == (0, True)


@pytest.mark.asyncio
async def test_quick_second_switch_stays_muted(rig):
    fake, avr, switch = rig
    await switch.select(1)
    await asyncio.sleep(0.2)
    await switch.select(2)
    await asyncio.sleep(0.3)
    assert avr.changes == [True]
    await asyncio.sleep(0.4)
    assert avr.changes == [True, False]
    assert fake.history == [(1, True), (2, True)]


@pytest.mark.asyncio
@pytest.mark.parametrize("on,muted", [(True, True), (False, False)])
async def test_leaves_a_muted_or_sleeping_receiver_alone(rig, on, muted):
    fake, avr, switch = rig
    avr.on, avr.muted = on, muted
    await switch.select(3)
    await asyncio.sleep(0.6)
    assert (fake.port_selected, avr.changes, avr.muted) == (3, [], muted)


@pytest.mark.asyncio
async def test_unmute_is_retried(rig):
    _, avr, switch = rig
    avr.fail_unmute = 2
    await switch.select(3)
    await asyncio.sleep(1.8)
    assert not avr.muted


@pytest.mark.asyncio
async def test_unmutes_even_if_the_switch_fails(rig):
    fake, avr, switch = rig
    fake.failures = 99
    with pytest.raises(scart.ScartError):
        await switch.select(3)
    await asyncio.sleep(0.6)
    assert avr.changes == [True, False]
    assert switch.port is None


@pytest.mark.asyncio
async def test_switches_without_the_receiver(rig):
    fake, avr, switch = rig
    await avr.stop()
    start = time.monotonic()
    await switch.select(5)
    assert fake.port_selected == 5 and time.monotonic() - start < 1.5


@pytest.mark.asyncio
async def test_follows_changes_it_did_not_make(rig, monkeypatch):
    fake, _, switch = rig
    monkeypatch.setattr(scart, "POLL_S", 0.05)
    monkeypatch.setattr(scart, "AUTO_GRACE_S", 0.3)
    fake.port_selected = 2
    switch.set_polling(True)
    await asyncio.sleep(0.2)
    assert (switch.port, switch.external) == (2, [])  # That's just where it was.
    assert switch.titles[0][1] == "Saturn"
    fake.port_selected = 4  # A console is turned on.
    await asyncio.sleep(0.2)
    assert (switch.port, switch.external) == (4, [4])
    await switch.select(1)
    await asyncio.sleep(0.2)
    assert (switch.port, switch.external) == (1, [4])  # Our own doing.
    # "Off", with that console still running: the switch finds it again.
    await switch.select(scart.AUTO)
    fake.port_selected = 1
    await asyncio.sleep(0.6)
    assert (switch.port, switch.external) == (0, [4])
    fake.port_selected = 2
    await asyncio.sleep(0.2)
    assert (switch.port, switch.external) == (2, [4, 2])


@pytest.mark.asyncio
async def test_old_firmware_still_switches(rig):
    fake, _, switch = rig
    fake.reports = False
    assert await scart.read(fake.host) is None
    switch.set_polling(True)
    await asyncio.sleep(0.2)
    await switch.select(3)
    assert (fake.port_selected, switch.port) == (3, 3)


@pytest.mark.asyncio
async def test_close_unmutes_at_once(rig):
    _, avr, switch = rig
    await switch.select(5)
    assert avr.muted
    await switch.denon.close()
    assert not avr.muted


def test_source_names():
    config = Config(
        scart_host="s", hosts={"rt4k_pro": "x"}, port_names={"2": "Saturn", "3": "Saturn"},
        scenes=[Scene("a", "Mega Drive", "rt4k_pro", "x.rt4", 1),
                Scene("b", "Mega Drive 32X", "rt4k_pro", "y.rt4", 1)])
    assert config.source_names()[:4] == ["Mega Drive", "Saturn", "Saturn (3)", "Input 4"]
    assert list(config.scene_names()) == ["Mega Drive", "Mega Drive (2)"]
    config.port_titles = ["MD", "", "", "SNES"]
    assert config.source_names()[:4] == ["MD", "Saturn", "Saturn (3)", "SNES"]
    assert list(config.scene_names()) == ["MD", "MD (2)"]
    config.port_titles = []
    assert list(config.choices()) == ["Mega Drive", "Saturn", "Saturn (3)", "Mega Drive (2)"]
    assert len(Config(scart_host="s").choices()) == 8  # Nothing named yet: offer them all.
    assert Config().choices() == {}
