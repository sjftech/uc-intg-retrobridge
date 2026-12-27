"""
RetroTINK-4K integration driver for Unfolded Circle Remotes, via Retro-Bridge.

Exposes a remote entity for each RT4K (Pro and CE). Commands go straight to the
Retro-Bridge over Wi-Fi. Home Assistant is not involved.
"""

import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

import ucapi
from ucapi import ui
from ucapi.remote import Attributes as RemoteAttr
from ucapi.remote import Commands as RemoteCommands
from ucapi.remote import Features as RemoteFeatures
from ucapi.remote import States as RemoteStates

from device import CommandRefused, Device, QueueFull
from retrobridge import BridgeBusy, BridgeError, NoReply, RetroBridge, normalise_host

_LOG = logging.getLogger("driver")

CONFIG_FILE = "retrobridge_config.json"

# Entity ID -> (name, setup field). A device is only offered if it has a host.
DEVICES: dict[str, tuple[str, str]] = {
    "rt4k_pro": ("RetroTINK-4K Pro", "pro_host"),
    "rt4k_ce": ("RetroTINK-4K CE", "ce_host"),
}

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

loop = asyncio.new_event_loop()
api = ucapi.IntegrationAPI(loop)

_hosts: dict[str, str] = {}
_devices: dict[str, Device] = {}


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def _config_path() -> Path:
    return Path(os.environ.get("UC_CONFIG_HOME") or Path.home()) / CONFIG_FILE


def _load_config() -> dict[str, str]:
    try:
        data = json.loads(_config_path().read_text(encoding="utf-8"))
        return {eid: data[eid] for eid in DEVICES if data.get(eid)}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError) as e:
        _LOG.error("Failed to load config: %s", e)
        return {}


def _save_config(hosts: dict[str, str]) -> None:
    path = _config_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(hosts, indent=2), encoding="utf-8")
    tmp.replace(path)


# ---------------------------------------------------------------------------
# Entities
# ---------------------------------------------------------------------------

async def _apply_hosts(hosts: dict[str, str]) -> None:
    """Make the running devices and entities match the configured hosts."""
    for entity_id, (name, _) in DEVICES.items():
        host = hosts.get(entity_id)
        if host != _hosts.get(entity_id) and entity_id in _devices:
            await _devices.pop(entity_id).close()
        if not host:
            api.available_entities.remove(entity_id)
            continue
        if entity_id not in _devices:
            _devices[entity_id] = Device(
                RetroBridge(host), lambda on, eid=entity_id: _set_power(eid, on)
            )
        if not api.available_entities.contains(entity_id):
            api.available_entities.add(_create_entity(entity_id, name))
            _LOG.info("%s: using Retro-Bridge at %s", name, host)
    _hosts.clear()
    _hosts.update(hosts)


def _create_entity(entity_id: str, name: str) -> ucapi.Remote:
    return ucapi.Remote(
        entity_id,
        {"en": name},
        features=[RemoteFeatures.ON_OFF, RemoteFeatures.TOGGLE, RemoteFeatures.SEND_CMD],
        attributes={RemoteAttr.STATE: RemoteStates.UNKNOWN},
        simple_commands=SIMPLE_COMMANDS,
        button_mapping=[ui.create_btn_mapping(b, c) for b, c in BUTTONS.items()],
        cmd_handler=_cmd_handler,
    )


def _set_power(entity_id: str, on: bool) -> None:
    attributes = {RemoteAttr.STATE: RemoteStates.ON if on else RemoteStates.OFF}
    # ucapi shares one object between both lists, so don't compare with the old
    # value here. Only the configured list notifies the Remote.
    if api.configured_entities.contains(entity_id):
        api.configured_entities.update_attributes(entity_id, attributes)
    if api.available_entities.contains(entity_id):
        api.available_entities.update_attributes(entity_id, attributes)


def _number(params: dict[str, Any], key: str, default: int, upper: int) -> int:
    try:
        return max(0, min(int(params.get(key, default)), upper))
    except (TypeError, ValueError):
        return default


async def _cmd_handler(
    entity: ucapi.Remote,
    cmd_id: str,
    params: dict[str, Any] | None,
    **_: Any,
) -> ucapi.StatusCodes:
    """Handle all commands from the Remote."""
    device = _devices.get(entity.id)
    if device is None:
        return ucapi.StatusCodes.NOT_FOUND
    params = params or {}

    # Unwrap send_cmd / send_cmd_sequence into a list of command names.
    if cmd_id == RemoteCommands.SEND_CMD:
        names = [params.get("command")]
    elif cmd_id == RemoteCommands.SEND_CMD_SEQUENCE:
        names = params.get("sequence") or []
        if isinstance(names, str):
            names = [n.strip() for n in names.split(",")]
    else:
        names = [cmd_id]

    try:
        if len(names) == 1:
            match names[0]:
                case RemoteCommands.ON | "POWER_ON":
                    await device.power_on()
                    return ucapi.StatusCodes.OK
                case RemoteCommands.OFF | "POWER_OFF":
                    await device.power_off()
                    return ucapi.StatusCodes.OK
                case RemoteCommands.TOGGLE:
                    await device.toggle()
                    return ucapi.StatusCodes.OK

        if not names or any(n not in COMMAND_MAP for n in names):
            _LOG.warning("%s: unknown command %s", entity.id, names)
            return ucapi.StatusCodes.BAD_REQUEST

        repeat = _number(params, "repeat", 1, 100) or 1
        delay_ms = _number(params, "delay", 50, 10000)
        await device.press([COMMAND_MAP[n] for n in names] * repeat, delay_ms / 1000)
        return ucapi.StatusCodes.OK
    except NoReply:
        return ucapi.StatusCodes.TIMEOUT
    except CommandRefused:
        return ucapi.StatusCodes.BAD_REQUEST
    except (BridgeBusy, QueueFull):
        return ucapi.StatusCodes.SERVICE_UNAVAILABLE
    except BridgeError:
        return ucapi.StatusCodes.SERVER_ERROR


# ---------------------------------------------------------------------------
# Remote events
# ---------------------------------------------------------------------------

def _refresh_all() -> None:
    for device in _devices.values():
        device.refresh()


@api.listens_to(ucapi.Events.CONNECT)
async def on_connect() -> None:
    await api.set_device_state(ucapi.DeviceStates.CONNECTED)
    _refresh_all()


@api.listens_to(ucapi.Events.EXIT_STANDBY)
async def on_exit_standby() -> None:
    _refresh_all()


@api.listens_to(ucapi.Events.SUBSCRIBE_ENTITIES)
async def on_subscribe_entities(entity_ids: list[str]) -> None:
    for entity_id in entity_ids:
        if entity_id in _devices:
            _devices[entity_id].refresh()


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

def _setup_form(values: dict[str, str], error: str | None = None) -> ucapi.RequestUserInput:
    """Address form. Keeps what was entered, so a typo is easy to correct."""
    settings: list[dict[str, Any]] = []
    if error:
        settings.append(
            {
                "id": "error",
                "label": {"en": "Please check"},
                "field": {"label": {"value": {"en": error}}},
            }
        )
    for entity_id, (name, field) in DEVICES.items():
        settings.append(
            {
                "id": field,
                "label": {"en": f"{name}: Retro-Bridge IP address (blank if none)"},
                "field": {"text": {"value": values.get(entity_id, "")}},
            }
        )
    return ucapi.RequestUserInput({"en": "Retro-Bridge addresses"}, settings)


async def driver_setup_handler(msg: ucapi.SetupDriver) -> ucapi.SetupAction:
    if isinstance(msg, ucapi.DriverSetupRequest):
        return _setup_form(_hosts)
    if isinstance(msg, ucapi.UserDataResponse):
        return await _handle_addresses(msg.input_values)
    return ucapi.SetupError()


async def _handle_addresses(values: dict[str, str]) -> ucapi.SetupAction:
    hosts = {
        entity_id: host
        for entity_id, (_, field) in DEVICES.items()
        if (host := normalise_host(values.get(field) or ""))
    }
    if not hosts:
        return _setup_form(hosts, "Enter at least one Retro-Bridge address.")

    seen: dict[str, str] = {}
    for entity_id, host in hosts.items():
        name = DEVICES[entity_id][0]
        bridge = RetroBridge(host)
        try:
            info = await bridge.info()
        except BridgeError as e:
            _LOG.error("Setup: %s", e)
            return _setup_form(hosts, f"{name}: {e}")
        finally:
            await bridge.close()
        # Both bridges are called retro-bridge.local until one is renamed.
        device_id = info.get("device_id") or host
        if device_id in seen:
            return _setup_form(
                hosts, f"{seen[device_id]} and {name} point to the same Retro-Bridge."
            )
        seen[device_id] = name

    try:
        _save_config(hosts)
    except OSError as e:
        _LOG.error("Setup: failed to save config: %s", e)
        return ucapi.SetupError()
    await _apply_hosts(hosts)
    return ucapi.SetupComplete()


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
    await _apply_hosts(_load_config())
    await api.init(_driver_json(), driver_setup_handler)


if __name__ == "__main__":
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("ucapi").setLevel(logging.INFO)
    loop.run_until_complete(main())
    loop.run_forever()
