"""
Setup screens.

Every change is saved straight away, so closing setup early loses nothing.
Long lists are avoided by browsing the SD card one folder at a time.
"""

import copy
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import ucapi

import scart
from config import DEVICES, Config, Scene
from device import Device, Listing, parent, profile_name
from retrobridge import BridgeError, RetroBridge, normalise_host

_LOG = logging.getLogger(__name__)

BROWSE_TIMEOUT_S = 15.0
FIELDS = {"rt4k_pro": "pro_host", "rt4k_ce": "ce_host"}


def _text(field_id: str, label: str, value: str) -> dict[str, Any]:
    return {"id": field_id, "label": {"en": label}, "field": {"text": {"value": value}}}


def _note(label: str, value: str) -> dict[str, Any]:
    return {
        "id": "note", "label": {"en": label}, "field": {"label": {"value": {"en": value}}},
    }


def _choice(field_id: str, label: str, items: dict[str, str], value: str = "") -> dict[str, Any]:
    return {
        "id": field_id,
        "label": {"en": label},
        "field": {
            "dropdown": {
                "value": value if value in items else next(iter(items)),
                "items": [{"id": k, "label": {"en": v}} for k, v in items.items()],
            }
        },
    }


def _form(title: str, *settings: dict[str, Any] | None) -> ucapi.RequestUserInput:
    return ucapi.RequestUserInput({"en": title}, [s for s in settings if s])


def _error(message: str | None) -> dict[str, Any] | None:
    return _note("Please check", message) if message else None


class SetupFlow:
    """Walks through the setup screens."""

    def __init__(
        self,
        get_config: Callable[[], Config],
        devices: Mapping[str, Device],
        apply: Callable[[Config], Awaitable[None]],
    ):
        self._get_config = get_config
        self._devices = devices
        self._apply = apply
        self._next: Callable[[dict[str, str]], Awaitable[ucapi.SetupAction]] | None = None
        self._device = ""
        self._purpose = ""  # "scene" or "folder"
        self._profile = ""

    async def handle(self, msg: ucapi.SetupDriver) -> ucapi.SetupAction:
        if isinstance(msg, ucapi.DriverSetupRequest):
            if self._config.hosts:
                return self._menu(default="add")
            return self._connections(self._config)
        if isinstance(msg, ucapi.UserDataResponse) and self._next:
            try:
                return await self._next(msg.input_values)
            except OSError as e:
                _LOG.error("Failed to save settings: %s", e)
                return ucapi.SetupError()
        self._next = None
        return ucapi.SetupError()

    @property
    def _config(self) -> Config:
        return self._get_config()

    async def _save(self, new: Config) -> None:
        new.save()
        await self._apply(new)

    # -- menu ---------------------------------------------------------------

    def _menu(
        self, message: str | None = None, error: str | None = None, default: str = "finish"
    ) -> ucapi.SetupAction:
        self._next = self._on_menu
        scenes = self._config.active_scenes()
        items = {
            "finish": "Finish",
            "add": "Add a console",
            **({"remove": "Remove a console"} if scenes else {}),
            "folder": "Choose the favourites folder",
            "connections": "Change addresses",
        }
        summary = "None yet"
        if scenes:
            summary = "\n".join(
                f"- {s.name}: {profile_name(s.profile)}"
                + (f", SCART input {s.port}" if s.port else "")
                for s in scenes
            )
        return _form(
            "RetroTINK setup",
            _error(error),
            _note("Done", message) if message else None,
            _note("Consoles", summary),
            _choice("action", "What would you like to do?", items, default),
        )

    async def _on_menu(self, values: dict[str, str]) -> ucapi.SetupAction:
        match values.get("action"):
            case "add":
                return await self._start_browsing("scene")
            case "folder":
                return await self._start_browsing("folder")
            case "remove":
                self._next = self._on_remove
                items = {s.id: s.name for s in self._config.active_scenes()}
                return _form(
                    "Remove a console",
                    _choice("scene", "Console", {"": "Cancel", **items}),
                )
            case "connections":
                return self._connections(self._config)
        self._next = None
        return ucapi.SetupComplete()

    async def _on_remove(self, values: dict[str, str]) -> ucapi.SetupAction:
        new = copy.deepcopy(self._config)
        gone = [s.name for s in new.scenes if s.id == values.get("scene")]
        if not gone:
            return self._menu()
        new.scenes = [s for s in new.scenes if s.id != values["scene"]]
        await self._save(new)
        return self._menu(f"Removed {gone[0]}.")

    # -- addresses ----------------------------------------------------------

    def _connections(self, values: Config, error: str | None = None) -> ucapi.SetupAction:
        self._next = self._on_connections
        return _form(
            "Addresses",
            _error(error),
            *(
                _text(
                    FIELDS[device_id],
                    f"{name}: Retro-Bridge IP address (blank if none)",
                    values.hosts.get(device_id, ""),
                )
                for device_id, name in DEVICES.items()
            ),
            _text(
                "scart_host",
                "Games Care RGB Switch: IP address (blank if none)",
                values.scart_host,
            ),
            _choice(
                "scart_ports",
                "Games Care RGB Switch: number of inputs",
                {str(n): str(n) for n in (8, 16, 24, 32)},
                str(values.scart_ports),
            ),
        )

    async def _on_connections(self, values: dict[str, str]) -> ucapi.SetupAction:
        new = copy.deepcopy(self._config)
        new.hosts = {
            device_id: host
            for device_id, field in FIELDS.items()
            if (host := normalise_host(values.get(field) or ""))
        }
        new.scart_host = normalise_host(values.get("scart_host") or "")
        ports = values.get("scart_ports") or ""
        new.scart_ports = int(ports) if ports in ("8", "16", "24", "32") else 8
        if error := await self._check(new):
            return self._connections(new, error)
        await self._save(new)
        return self._menu("Addresses saved.")

    async def _check(self, new: Config) -> str | None:
        if not new.hosts:
            return "Enter at least one Retro-Bridge address."
        seen: dict[str, str] = {}
        for device_id, host in new.hosts.items():
            name = DEVICES[device_id]
            bridge = RetroBridge(host)
            try:
                info = await bridge.info()
            except BridgeError as e:
                _LOG.error("Setup: %s", e)
                return f"{name}: {e}"
            finally:
                await bridge.close()
            # Both bridges are called retro-bridge.local until one is renamed.
            bridge_id = info.get("device_id") or host
            if bridge_id in seen:
                return f"{seen[bridge_id]} and {name} point to the same Retro-Bridge."
            seen[bridge_id] = name
        if new.scart_host:
            try:
                await scart.check(new.scart_host)
            except scart.ScartError as e:
                return str(e)
        return None

    # -- browsing the SD card -----------------------------------------------

    async def _start_browsing(self, purpose: str) -> ucapi.SetupAction:
        self._purpose = purpose
        if len(self._devices) == 1:
            return await self._on_device({"device": next(iter(self._devices))})
        self._next = self._on_device
        return _form(
            "Which RetroTINK?",
            _choice("device", "RetroTINK", {d: DEVICES[d] for d in self._devices}),
        )

    async def _on_device(self, values: dict[str, str]) -> ucapi.SetupAction:
        self._device = values.get("device") or ""
        if self._device not in self._devices:
            return self._menu(error="That RetroTINK isn't set up.")
        folder = self._config.folders.get(self._device, "")
        return await self._browse(folder if self._purpose == "scene" else "")

    async def _browse(self, folder: str) -> ucapi.SetupAction:
        device = self._devices[self._device]
        try:
            listing = await device.browse(folder, BROWSE_TIMEOUT_S)
        except BridgeError as e:
            _LOG.error("Setup: %s", e)
            if folder:  # The favourites folder may have been renamed.
                return await self._browse("")
            return self._menu(
                error=f"Can't read the SD card. Is the {DEVICES[self._device]} on? ({e})"
            )
        self._next = self._on_browse
        return _form(
            "Choose a profile" if self._purpose == "scene" else "Choose the favourites folder",
            _note("Folder", f"/profile/{listing.folder}".rstrip("/")),
            _choice("entry", "Open or choose", self._entries(listing)),
        )

    def _entries(self, listing: Listing) -> dict[str, str]:
        items = {}
        if self._purpose == "folder":
            items["use:" + listing.folder] = f"Use this folder ({len(listing.profiles)} profiles)"
        if self._purpose == "scene":
            items |= {"profile:" + p: profile_name(p) for p in listing.profiles}
        items |= {"open:" + f: f"[{f.rsplit('/', 1)[-1]}]" for f in listing.folders}
        if listing.folder:
            items["open:" + parent(listing.folder)] = "[Back]"
        items["cancel:"] = "Cancel"
        return items

    async def _on_browse(self, values: dict[str, str]) -> ucapi.SetupAction:
        kind, _, path = (values.get("entry") or "").partition(":")
        if kind == "open":
            return await self._browse(path)
        if kind == "profile":
            self._profile = path
            return self._scene_details(profile_name(path), "0")
        if kind == "use":
            new = copy.deepcopy(self._config)
            new.folders[self._device] = path
            await self._save(new)
            return self._menu(f"The profile list now starts in /profile/{path}".rstrip("/") + ".")
        return self._menu()

    # -- console details ----------------------------------------------------

    def _scene_details(self, name: str, port: str, error: str | None = None) -> ucapi.SetupAction:
        self._next = self._on_scene_details
        ports = {"0": "Don't switch"}
        ports |= {str(n): f"Input {n}" for n in range(1, self._config.scart_ports + 1)}
        return _form(
            "Console",
            _error(error),
            _note("Profile", profile_name(self._profile)),
            _text("name", "Name on the Remote", name),
            _choice("port", "SCART input", ports, port) if self._config.scart_host else None,
        )

    async def _on_scene_details(self, values: dict[str, str]) -> ucapi.SetupAction:
        name = (values.get("name") or "").strip()
        port = values.get("port") or "0"
        if not name:
            return self._scene_details(name, port, "Enter a name.")
        new = copy.deepcopy(self._config)
        if any(s.name.lower() == name.lower() for s in new.scenes):
            return self._scene_details(name, port, f"There is already a console called {name}.")
        new.scenes.append(
            Scene(
                id=uuid.uuid4().hex[:8],
                name=name,
                device=self._device,
                profile=self._profile,
                port=int(port) if port.isdecimal() else 0,
            )
        )
        await self._save(new)
        return self._menu(f"Added {name}.", default="add")
