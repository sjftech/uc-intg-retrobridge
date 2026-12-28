"""
RetroTINK-4K integration driver for Unfolded Circle Remotes, via Retro-Bridge.

Entities for each RT4K (Pro and CE): a remote, a profile list and three sensors.
Shared: a button for each console, and a list of all consoles. Commands go
straight to the Retro-Bridge over Wi-Fi. Home Assistant is not involved.
"""

import asyncio
import functools
import logging
import os
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import ucapi
from ucapi import button, remote, select, sensor, ui

import config
import scart
from config import DEVICES, Config, Scene
from device import CommandRefused, Device, QueueFull, parent, profile_name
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
SIMPLE_COMMANDS = ["POWER_ON", "POWER_OFF", *COMMAND_MAP]

BUTTONS = {
    ui.Buttons.DPAD_UP: "UP",
    ui.Buttons.DPAD_DOWN: "DOWN",
    ui.Buttons.DPAD_LEFT: "LEFT",
    ui.Buttons.DPAD_RIGHT: "RIGHT",
    ui.Buttons.DPAD_MIDDLE: "OK",
    ui.Buttons.BACK: "BACK",
    ui.Buttons.HOME: "MENU",
}

SENSORS = {"status": "Status", "profile": "Profile", "input": "Input"}
SCENES_ID = "consoles"
BACK = "[Back]"

loop = asyncio.new_event_loop()
api = ucapi.IntegrationAPI(loop)

_config = Config()
_devices: dict[str, Device] = {}
_sent: dict[str, dict[str, Any]] = {}  # What the Remote was last told, per entity.


# ---------------------------------------------------------------------------
# Entities
# ---------------------------------------------------------------------------

async def apply_config(new: Config) -> None:
    """Make the running devices and entities match the settings."""
    global _config
    old, _config = _config, new
    for device_id in DEVICES:
        host = new.hosts.get(device_id)
        if device_id in _devices and host != old.hosts.get(device_id):
            await _devices.pop(device_id).close()
        if host and device_id not in _devices:
            _devices[device_id] = Device(
                RetroBridge(host), functools.partial(_publish_device, device_id)
            )
            _devices[device_id].set_polling(True)
        if host:
            device, folder = _devices[device_id], new.folders.get(device_id, "")
            if device.start_folder != folder:
                device.start_folder = folder
                device.reset_folder()
                device.refresh()

    wanted: dict[str, ucapi.Entity] = {}
    for device_id in _devices:
        for entity in _device_entities(device_id, DEVICES[device_id]):
            wanted[entity.id] = entity
    for scene in new.active_scenes():
        wanted[_button_id(scene)] = ucapi.Button(
            _button_id(scene), {"en": scene.name}, cmd_handler=_on_scene_button
        )
    if new.active_scenes():
        wanted[SCENES_ID] = _create_select(SCENES_ID, "RetroTINK Consoles", _on_scene_select)

    present = {e["entity_id"] for e in api.available_entities.get_all()}
    for entity_id in present - wanted.keys():
        api.available_entities.remove(entity_id)
        api.configured_entities.remove(entity_id)
        _sent.pop(entity_id, None)
    for entity_id in wanted.keys() - present:
        api.available_entities.add(wanted[entity_id])
    for device_id, device in _devices.items():
        _publish_device(device_id, device)


def _device_entities(device_id: str, name: str) -> list[ucapi.Entity]:
    return [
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
        *(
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
        ),
    ]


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


def _button_id(scene: Scene) -> str:
    return f"console_{scene.id}"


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
    _publish_scenes()


def _publish_scenes() -> None:
    current = ""
    for scene in _config.active_scenes():
        device = _devices.get(scene.device)
        if device and device.awake and device.profile == scene.profile:
            current = current or scene.name
    _send(SCENES_ID, {
        select.Attributes.OPTIONS: [s.name for s in _config.active_scenes()],
        select.Attributes.CURRENT_OPTION: current,
    })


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


async def _on_remote(
    entity: ucapi.Remote, cmd_id: str, params: dict[str, Any] | None, **_: Any
) -> ucapi.StatusCodes:
    device = _devices.get(entity.id)
    if device is None:
        return ucapi.StatusCodes.NOT_FOUND
    params = params or {}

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

    if not names or any(n not in COMMAND_MAP for n in names):
        _LOG.warning("%s: unknown command %s", entity.id, names)
        return ucapi.StatusCodes.BAD_REQUEST

    repeat = _number(params, "repeat", 1, 100) or 1
    delay_ms = _number(params, "delay", 50, 10000)
    commands = [COMMAND_MAP[n] for n in names] * repeat
    return await _status_of(device.press(commands, delay_ms / 1000))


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
    if scene.port and _config.scart_host:
        switch = functools.partial(scart.select, _config.scart_host, scene.port)
    return await _status_of(device.run_scene(scene.profile, switch))


async def _on_scene_button(
    entity: ucapi.Button, cmd_id: str, params: dict[str, Any] | None, **_: Any
) -> ucapi.StatusCodes:
    if cmd_id != button.Commands.PUSH:
        return ucapi.StatusCodes.BAD_REQUEST
    return await _run_scene(
        next((s for s in _config.active_scenes() if _button_id(s) == entity.id), None)
    )


async def _on_scene_select(
    entity: ucapi.Select, cmd_id: str, params: dict[str, Any] | None, **_: Any
) -> ucapi.StatusCodes:
    scenes = {s.name: s for s in _config.active_scenes()}
    current = entity.attributes.get(select.Attributes.CURRENT_OPTION, "")
    return await _run_scene(scenes.get(_pick(list(scenes), current, cmd_id, params or {})))


# ---------------------------------------------------------------------------
# Remote events
# ---------------------------------------------------------------------------

def _set_polling(on: bool) -> None:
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


async def main() -> None:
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
