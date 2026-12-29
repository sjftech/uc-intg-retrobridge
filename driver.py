"""
RetroTINK-4K integration driver for Unfolded Circle Remotes, via Retro-Bridge.

Entities for each RT4K (Pro and CE): a remote and a profile list. Shared: a list of
consoles, which selects the SCART input and loads the profile tied to it.
Optional: the Games Care RGB Switch by itself, and sensors. Everything is controlled directly over the network, without Home Assistant.
"""

import asyncio
import copy
import functools
import logging
import os
import signal
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import ucapi
from ucapi import media_player, remote, select, sensor, ui

import config
import scart
from config import DEVICES, Config, Scene
from denon import Denon
from device import (
    RESPONSE_WAIT_S,
    CommandRefused,
    Device,
    QueueFull,
    parent,
    profile_name,
)
from retrobridge import BridgeBusy, BridgeError, NoReply, RetroBridge
from setup_flow import SetupFlow

_LOG = logging.getLogger("driver")

# Same command names as uc-intg-rt4k, so buttons and activities map one to one.
_KEYS = (
    "menu up down left right ok back diag stat input output scaler sfx adc col "
    "aud prof prof1 prof2 prof3 prof4 prof5 prof6 prof7 prof8 prof9 prof10 "
    "prof11 prof12 gain phase pause safe genlock buffer res4k res1080p res1440p "
    "res480p res1 res2 res3 res4 aux1 aux2 aux3 aux4 aux5 aux6 aux7 aux8"
).split()
COMMAND_MAP: dict[str, str] = {key.upper(): f"remote {key}" for key in _KEYS}
PROFILE_COMMANDS = ["PROFILE_NEXT", "PROFILE_PREVIOUS", "PROFILE_COMPARE", "PROFILE_RELOAD"]
SIMPLE_COMMANDS = ["POWER_ON", "POWER_OFF", *PROFILE_COMMANDS, *COMMAND_MAP]

BUTTONS = {
    ui.Buttons.DPAD_UP: "UP",
    ui.Buttons.DPAD_DOWN: "DOWN",
    ui.Buttons.DPAD_LEFT: "LEFT",
    ui.Buttons.DPAD_RIGHT: "RIGHT",
    ui.Buttons.DPAD_MIDDLE: "OK",
    ui.Buttons.BACK: "BACK",
    ui.Buttons.HOME: "MENU",
    ui.Buttons.CHANNEL_UP: "PROFILE_NEXT",
    ui.Buttons.CHANNEL_DOWN: "PROFILE_PREVIOUS",
}

SENSORS = {"status": "Status", "profile": "Profile", "input": "Input"}
SCENES_ID = "consoles"
SCART_ID = "scart_switch"
BACK = "[Back]"
OFF = "Off"
# Held buttons that repeat. The others act once, however long they're held.
HOLDABLE = {"UP", "DOWN", "LEFT", "RIGHT"}
# A key repeat follows its button press, or the previous key repeat, within this time.
HOLD_WINDOW_S = 1.5

loop = asyncio.new_event_loop()
api = ucapi.IntegrationAPI(loop)

_config = Config()
_devices: dict[str, Device] = {}
_denon = Denon()
_switch: scart.Switch | None = None
_polling = True
_chosen = ""  # The last choice made in the Consoles list.
_background: set[asyncio.Task] = set()
_last_press: dict[str, tuple[Any, float]] = {}  # Per remote: command and time.
_sent: dict[str, dict[str, Any]] = {}  # What the Remote was last told, per entity.


# ---------------------------------------------------------------------------
# Entities
# ---------------------------------------------------------------------------

async def apply_config(new: Config) -> None:
    """Make the running devices and entities match the settings."""
    global _config, _denon, _switch
    old, _config = _config, new
    if (new.denon_host, new.mute_s) != (_denon.host, _denon.hold_s):
        await _denon.close()
        _denon = Denon(new.denon_host, new.mute_s)
    if _switch and _switch.host != new.scart_host:
        await _switch.close()
        _switch = None
    if new.scart_host and not _switch:
        _switch = scart.Switch(
            new.scart_host, lambda: _denon.quiet(),
            _publish_switch, _on_external_input, _on_titles,
        )
        _switch.set_polling(_polling)
    for device_id in DEVICES:
        host = new.hosts.get(device_id)
        if device_id in _devices and host != old.hosts.get(device_id):
            await _devices.pop(device_id).close()
        if host and device_id not in _devices:
            _devices[device_id] = Device(
                RetroBridge(host),
                functools.partial(_publish_device, device_id),
                lambda: _denon.quiet(),  # Whichever is current by then.
            )
            _devices[device_id].set_polling(_polling)
        if host:
            device, folder = _devices[device_id], new.folders.get(device_id, "")
            device.hold_speed = new.hold_speed
            if device.start_folder != folder:
                device.start_folder = folder
                device.reset_folder()
                device.refresh()

    wanted: dict[str, ucapi.Entity] = {}
    for device_id in _devices:
        for entity in _device_entities(device_id, DEVICES[device_id]):
            wanted[entity.id] = entity
    if new.choices():
        wanted[SCENES_ID] = _create_select(SCENES_ID, "RetroTINK Consoles", _on_scene_select)
    if _switch and new.extras:
        wanted[SCART_ID] = _create_switch()

    present = {e["entity_id"] for e in api.available_entities.get_all()}
    for entity_id in present - wanted.keys():
        api.available_entities.remove(entity_id)
        api.configured_entities.remove(entity_id)
        _sent.pop(entity_id, None)
    for entity_id in wanted.keys() - present:
        api.available_entities.add(wanted[entity_id])
    for device_id, device in _devices.items():
        _publish_device(device_id, device)
    _publish_switch()


def _device_entities(device_id: str, name: str) -> list[ucapi.Entity]:
    entities: list[ucapi.Entity] = [
        ucapi.Remote(
            device_id,
            {"en": name},
            features=[
                remote.Features.ON_OFF, remote.Features.TOGGLE, remote.Features.SEND_CMD,
            ],
            attributes={remote.Attributes.STATE: remote.States.UNKNOWN},
            simple_commands=SIMPLE_COMMANDS,
            button_mapping=[ui.create_btn_mapping(b, c) for b, c in BUTTONS.items()],
            cmd_handler=_on_remote,
        ),
        _create_select(f"{device_id}_profiles", f"{name} Profiles", _on_profile_select),
    ]
    if _config.extras:
        entities += [
            ucapi.Sensor(
                f"{device_id}_{key}",
                {"en": f"{name} {label}"},
                [],
                {
                    sensor.Attributes.STATE: sensor.States.ON,
                    sensor.Attributes.VALUE: "",
                },
                device_class=sensor.DeviceClasses.CUSTOM,
            )
            for key, label in SENSORS.items()
        ]
    return entities


def _create_select(entity_id: str, name: str, handler) -> ucapi.Select:
    return ucapi.Select(
        entity_id,
        {"en": name},
        {
            select.Attributes.STATE: select.States.ON,
            select.Attributes.CURRENT_OPTION: "",
            select.Attributes.OPTIONS: [],
        },
        cmd_handler=handler,
    )


def _create_switch() -> ucapi.MediaPlayer:
    return ucapi.MediaPlayer(
        SCART_ID,
        {"en": "Games Care RGB Switch"},
        [
            media_player.Features.ON_OFF,
            media_player.Features.TOGGLE,
            media_player.Features.SELECT_SOURCE,
            media_player.Features.MEDIA_TITLE,
            media_player.Features.MEDIA_ARTIST,
        ],
        {
            media_player.Attributes.STATE: media_player.States.UNKNOWN,
            media_player.Attributes.SOURCE: "",
            media_player.Attributes.SOURCE_LIST: [],
        },
        cmd_handler=_on_switch,
    )


def _send(entity_id: str, attributes: dict[str, Any]) -> None:
    """Update an entity, telling the Remote only about changes."""
    if _sent.get(entity_id) == attributes:
        return
    # ucapi shares one object between both lists, and only the configured list
    # notifies the Remote, so that one has to be updated first.
    for entities in (api.configured_entities, api.available_entities):
        if entities.contains(entity_id):
            entities.update_attributes(entity_id, attributes)
            _sent[entity_id] = attributes


def _publish_device(device_id: str, device: Device) -> None:
    if device.awake is not None:
        state = remote.States.ON if device.awake else remote.States.OFF
        _send(device_id, {remote.Attributes.STATE: state})
    values = {
        "status": device.status,
        "profile": profile_name(device.profile) if device.awake else "",
        "input": device.input if device.awake else "",
    }
    for key, value in values.items():
        _send(f"{device_id}_{key}", {sensor.Attributes.VALUE: value or "-"})

    if device.listing:
        shown = device.profile if device.profile in device.listing.profiles else ""
        _send(f"{device_id}_profiles", {
            select.Attributes.OPTIONS: list(_profile_options(device)),
            select.Attributes.CURRENT_OPTION: profile_name(shown),
        })
    _publish_switch()


def _publish_switch() -> None:
    _publish_scenes()
    if not _switch:
        return
    names, port = _config.source_names(), _switch.port
    state = media_player.States.ON if port else media_player.States.OFF
    # Show the profile like a "now playing" title.
    scene = _config.scene_for(port or 0)
    device = _devices.get(scene.device) if scene else None
    playing = device is not None and bool(device.awake)
    _send(SCART_ID, {
        media_player.Attributes.STATE: media_player.States.UNKNOWN if port is None else state,
        media_player.Attributes.SOURCE: names[port - 1] if port and port <= len(names) else "",
        media_player.Attributes.SOURCE_LIST: names,
        media_player.Attributes.MEDIA_TITLE: profile_name(device.profile) if playing else "",
        media_player.Attributes.MEDIA_ARTIST: DEVICES[scene.device] if playing else "",
    })


def _on_external_input(port: int) -> None:
    """The switch changed by itself, e.g. because a console was turned on."""
    global _chosen
    _chosen = ""
    _publish_scenes()
    scene = _config.scene_for(port) if _config.follow_switch else None
    device = _devices.get(scene.device) if scene else None
    if device and device.awake and device.profile != scene.profile:
        _LOG.info("SCART input %d became active: loading '%s'", port, scene.profile)
        task = asyncio.create_task(_status_of(device.load_profile(scene.profile)))
        _background.add(task)
        task.add_done_callback(_background.discard)


def _on_titles(titles: tuple[str, ...]) -> None:
    """Keep our names in step with the switch."""
    if list(titles) == _config.port_titles:
        return
    new = copy.deepcopy(_config)
    new.port_titles, new.scart_ports = list(titles), len(titles)
    try:
        new.save()
    except OSError as e:
        _LOG.error("Failed to save the input names: %s", e)
    task = asyncio.create_task(apply_config(new))
    _background.add(task)
    task.add_done_callback(_background.discard)


def _publish_scenes() -> None:
    choices = _config.choices()
    _send(SCENES_ID, {
        select.Attributes.OPTIONS: [*choices, OFF] if _switch else list(choices),
        select.Attributes.CURRENT_OPTION: _current_choice(choices),
    })


def _current_choice(choices: dict[str, tuple[int, Scene | None]]) -> str:
    port = _switch.port if _switch else None

    def loaded(scene: Scene | None) -> bool:
        device = _devices.get(scene.device) if scene else None
        return bool(device and device.awake and device.profile == scene.profile)

    # Two RetroTINKs can each have a console loaded, so the last choice counts,
    # for as long as it's still true.
    if _chosen == OFF and port == scart.AUTO:
        return OFF
    chosen_port, chosen_scene = choices.get(_chosen, (0, None))
    if loaded(chosen_scene) and (not chosen_port or port in (chosen_port, None)):
        return _chosen
    # Otherwise, best first: input and profile, a console off the switch, just the input.
    for matches in (
        lambda p, s: p and p == port and loaded(s),
        lambda p, s: not p and loaded(s),
        lambda p, s: p and p == port,
        lambda p, s: port is None and loaded(s),
    ):
        for name, (choice_port, scene) in choices.items():
            if matches(choice_port, scene):
                return name
    return OFF if port == scart.AUTO else ""


def _profile_options(device: Device) -> dict[str, tuple[str, str]]:
    """Text shown -> ("folder" or "profile", path) for the open folder only."""
    listing = device.listing
    options: dict[str, tuple[str, str]] = {}
    if listing.folder:
        options[BACK] = ("folder", parent(listing.folder))
    for path in listing.folders:
        options[f"[{path.rsplit('/', 1)[-1]}]"] = ("folder", path)
    for path in listing.profiles:
        options.setdefault(profile_name(path), ("profile", path))
    return options


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

async def _status_of(action: Awaitable[None]) -> ucapi.StatusCodes:
    """Run a command and turn its outcome into a status code."""
    try:
        await action
        return ucapi.StatusCodes.OK
    except NoReply:
        return ucapi.StatusCodes.TIMEOUT
    except CommandRefused:
        return ucapi.StatusCodes.BAD_REQUEST
    except (BridgeBusy, QueueFull):
        return ucapi.StatusCodes.SERVICE_UNAVAILABLE
    except BridgeError:
        return ucapi.StatusCodes.SERVER_ERROR


def _number(params: dict[str, Any], key: str, default: int, upper: int) -> int:
    try:
        return max(0, min(int(params.get(key, default)), upper))
    except (TypeError, ValueError):
        return default


def _is_key_repeat(entity_id: str, name: Any, params: dict[str, Any]) -> bool:
    """
    Tell a held button from a command that should run several times.

    For a held button the Remote sends the command once, and after 600 ms again
    and again with "repeat: 4". It doesn't say so when the button is released.
    """
    if _number(params, "repeat", 1, 100) < 3 or "delay" in params:
        return False
    if params.get("press") is True:
        return True
    last, when = _last_press.get(entity_id, (None, 0.0))
    return name == last and loop.time() - when < HOLD_WINDOW_S


async def _on_remote(
    entity: ucapi.Remote, cmd_id: str, params: dict[str, Any] | None, **_: Any
) -> ucapi.StatusCodes:
    device = _devices.get(entity.id)
    if device is None:
        return ucapi.StatusCodes.NOT_FOUND
    params = params or {}
    if cmd_id == "stop_send":
        device.release()
        return ucapi.StatusCodes.OK

    name = params.get("command") if cmd_id == remote.Commands.SEND_CMD else cmd_id
    if _is_key_repeat(entity.id, name, params):
        _last_press[entity.id] = (name, loop.time())
        if name in HOLDABLE:
            try:
                device.hold(COMMAND_MAP[name])
            except QueueFull:
                return ucapi.StatusCodes.SERVICE_UNAVAILABLE
        return ucapi.StatusCodes.OK
    try:
        return await _run_remote_command(entity, device, cmd_id, params)
    finally:
        # Timed from the end, as key repeats wait while a command runs.
        _last_press[entity.id] = (name, loop.time())


async def _run_remote_command(
    entity: ucapi.Remote, device: Device, cmd_id: str, params: dict[str, Any]
) -> ucapi.StatusCodes:

    # Unwrap send_cmd / send_cmd_sequence into a list of command names.
    if cmd_id == remote.Commands.SEND_CMD:
        names = [params.get("command")]
    elif cmd_id == remote.Commands.SEND_CMD_SEQUENCE:
        names = params.get("sequence") or []
        if isinstance(names, str):
            names = [n.strip() for n in names.split(",")]
    else:
        names = [cmd_id]

    if len(names) == 1:
        match names[0]:
            case remote.Commands.ON | "POWER_ON":
                return await _status_of(device.power_on())
            case remote.Commands.OFF | "POWER_OFF":
                return await _status_of(device.power_off())
            case remote.Commands.TOGGLE:
                return await _status_of(device.toggle())
            case name if name in PROFILE_COMMANDS:
                path = _profile_for(device, name)
                if not path:
                    return ucapi.StatusCodes.NOT_FOUND
                return await _status_of(device.load_profile(path))

    if not names or any(n not in COMMAND_MAP for n in names):
        _LOG.warning("%s: unknown command %s", entity.id, names)
        return ucapi.StatusCodes.BAD_REQUEST

    repeat = _number(params, "repeat", 1, 100) or 1
    delay_ms = _number(params, "delay", 50, 10000)
    commands = [COMMAND_MAP[n] for n in names] * repeat
    return await _status_of(device.press(commands, delay_ms / 1000))


def _profile_for(device: Device, name: str) -> str:
    """The profile a PROFILE_... command should load. Empty if there is none."""
    if name == "PROFILE_RELOAD":
        return device.profile
    if name == "PROFILE_COMPARE":
        return device.other_profile
    profiles = device.listing.profiles if device.listing else []
    if not profiles:
        return ""
    step = 1 if name == "PROFILE_NEXT" else -1
    if device.profile not in profiles:
        return profiles[0 if step > 0 else -1]
    return profiles[(profiles.index(device.profile) + step) % len(profiles)]


def _pick(options: list[str], current: str, cmd_id: str, params: dict[str, Any]) -> str | None:
    """Work out which option a select command means."""
    if cmd_id == select.Commands.SELECT_OPTION:
        return params.get("option")
    if not options:
        return None
    if cmd_id == select.Commands.SELECT_FIRST:
        return options[0]
    if cmd_id == select.Commands.SELECT_LAST:
        return options[-1]
    step = {select.Commands.SELECT_NEXT: 1, select.Commands.SELECT_PREVIOUS: -1}.get(cmd_id)
    if step is None:
        return None
    if current not in options:
        return options[0 if step > 0 else -1]
    index = options.index(current) + step
    if params.get("cycle", True) in (False, "false") and not 0 <= index < len(options):
        return current
    return options[index % len(options)]


async def _on_profile_select(
    entity: ucapi.Select, cmd_id: str, params: dict[str, Any] | None, **_: Any
) -> ucapi.StatusCodes:
    device = _devices.get(entity.id.removesuffix("_profiles"))
    if device is None:
        return ucapi.StatusCodes.NOT_FOUND
    if device.listing is None:
        return ucapi.StatusCodes.SERVICE_UNAVAILABLE
    options = _profile_options(device)
    # Next and previous step through profiles, not folders.
    names = [text for text, (kind, _) in options.items() if kind == "profile"]
    choice = _pick(names, profile_name(device.profile), cmd_id, params or {})
    if choice not in options:
        return ucapi.StatusCodes.BAD_REQUEST
    kind, path = options[choice]
    if kind == "folder":
        return await _status_of(device.open_folder(path))
    return await _status_of(device.load_profile(path))


async def _run_scene(scene: Scene | None) -> ucapi.StatusCodes:
    device = _devices.get(scene.device) if scene else None
    if device is None:
        return ucapi.StatusCodes.NOT_FOUND
    switch: Callable | None = None
    if scene.port and _switch:
        switch = functools.partial(_switch.select, scene.port)
    return await _status_of(device.run_scene(scene.profile, switch))


async def _on_switch(
    entity: ucapi.MediaPlayer, cmd_id: str, params: dict[str, Any] | None, **_: Any
) -> ucapi.StatusCodes:
    if _switch is None:
        return ucapi.StatusCodes.NOT_FOUND
    match cmd_id:
        case media_player.Commands.ON:
            port = _switch.port or _switch.last_used
        case media_player.Commands.OFF:
            port = scart.AUTO
        case media_player.Commands.TOGGLE:
            port = scart.AUTO if _switch.port else _switch.last_used
        case media_player.Commands.SELECT_SOURCE:
            names, source = _config.source_names(), (params or {}).get("source")
            if source not in names:
                return ucapi.StatusCodes.BAD_REQUEST
            port = names.index(source) + 1
            # Choosing an input also loads the profile that's tied to it.
            if scene := _config.scene_for(port):
                return await _run_scene(scene)
        case _:
            return ucapi.StatusCodes.BAD_REQUEST
    return await _select_input(port)


async def _select_input(port: int) -> ucapi.StatusCodes:
    """Change only the switch."""
    # Retries can take a while: carry on in the background rather than block.
    task = asyncio.create_task(_switch.select(port))
    _background.add(task)
    task.add_done_callback(_switch_done)
    done, _pending = await asyncio.wait({task}, timeout=RESPONSE_WAIT_S)
    if done and task.exception():
        return ucapi.StatusCodes.SERVER_ERROR
    return ucapi.StatusCodes.OK


def _switch_done(task: asyncio.Task) -> None:
    _background.discard(task)
    if not task.cancelled() and task.exception():
        _LOG.error("%s", task.exception())


async def _on_scene_select(
    entity: ucapi.Select, cmd_id: str, params: dict[str, Any] | None, **_: Any
) -> ucapi.StatusCodes:
    global _chosen
    choices = _config.choices()
    # Next and previous step through the consoles, not Off.
    choice = _pick(list(choices), _current_choice(choices), cmd_id, params or {})
    if choice in choices or choice == OFF:
        _chosen = choice
    if choice == OFF and choice not in choices and _switch:
        return await _select_input(scart.AUTO)
    port, scene = choices.get(choice, (0, None))
    if scene:
        return await _run_scene(scene)
    if port and _switch:
        return await _select_input(port)
    return ucapi.StatusCodes.BAD_REQUEST


# ---------------------------------------------------------------------------
# Remote events
# ---------------------------------------------------------------------------

def _set_polling(on: bool) -> None:
    global _polling
    _polling = on
    if _switch:
        _switch.set_polling(on)
    for device in _devices.values():
        if on:
            device.reset_folder()
        device.set_polling(on)


@api.listens_to(ucapi.Events.CONNECT)
async def on_connect() -> None:
    await api.set_device_state(ucapi.DeviceStates.CONNECTED)
    _set_polling(True)


@api.listens_to(ucapi.Events.EXIT_STANDBY)
async def on_exit_standby() -> None:
    _set_polling(True)


@api.listens_to(ucapi.Events.ENTER_STANDBY)
async def on_enter_standby() -> None:
    _set_polling(False)


@api.listens_to(ucapi.Events.DISCONNECT)
async def on_disconnect() -> None:
    _set_polling(False)


@api.listens_to(ucapi.Events.SUBSCRIBE_ENTITIES)
async def on_subscribe_entities(entity_ids: list[str]) -> None:
    for entity_id in entity_ids:
        _sent.pop(entity_id, None)
    for device_id, device in _devices.items():
        _publish_device(device_id, device)
        device.refresh()
    _publish_switch()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _driver_json() -> str:
    """driver.json is next to the source, or one level above bin/ on the Remote."""
    base = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve()
    for path in (Path("driver.json"), base.parent / "driver.json", base.parents[1] / "driver.json"):
        if path.is_file():
            return str(path.resolve())
    return "driver.json"


async def _shut_down() -> None:
    """Leave nothing behind: unmute the receiver and free the bridge's client slots."""
    closing = [device.close() for device in _devices.values()]
    if _switch:
        closing.append(_switch.close())
    closing.append(_denon.close())
    await asyncio.wait_for(asyncio.gather(*closing, return_exceptions=True), 4)


def _on_signal() -> None:
    task = loop.create_task(_shut_down())
    task.add_done_callback(lambda _: loop.stop())
    _background.add(task)


async def main() -> None:
    for number in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(number, _on_signal)
    await apply_config(config.load())
    flow = SetupFlow(lambda: _config, _devices, apply_config)
    await api.init(_driver_json(), flow.handle)


if __name__ == "__main__":
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("ucapi").setLevel(logging.INFO)
    loop.run_until_complete(main())
    loop.run_forever()
