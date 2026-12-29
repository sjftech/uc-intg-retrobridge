"""Saved settings."""

import json
import logging
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

_LOG = logging.getLogger(__name__)

CONFIG_FILE = "retrobridge_config.json"

# Entity ID -> name.
DEVICES = {"rt4k_pro": "RetroTINK-4K Pro", "rt4k_ce": "RetroTINK-4K CE"}


@dataclass
class Scene:
    """One console: a profile tied to a SCART input, or on its own."""

    id: str
    name: str  # Only used if the SCART switch has no title for the input.
    device: str
    profile: str  # Relative to /profile on the SD card.
    port: int = 0  # 0: not on the SCART switch.


@dataclass
class Config:
    hosts: dict[str, str] = field(default_factory=dict)
    folders: dict[str, str] = field(default_factory=dict)  # Favourites, per device.
    scart_host: str = ""
    scart_ports: int = 8
    port_titles: list[str] = field(default_factory=list)  # As last read from the switch.
    port_names: dict[str, str] = field(default_factory=dict)  # For a switch without titles.
    extras: bool = False  # Also offer the switch and the sensors as entities.
    hold_speed: str = "staged"  # See HOLD_SPEEDS in device.py.
    follow_switch: bool = True  # Load the profile when the switch changes by itself.
    denon_host: str = ""
    mute_s: int = 2
    scenes: list[Scene] = field(default_factory=list)

    def save(self) -> None:
        path = _path()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        tmp.replace(path)

    def active_scenes(self) -> list[Scene]:
        return [scene for scene in self.scenes if scene.device in self.hosts]

    def scene_for(self, port: int) -> Scene | None:
        """The console tied to a SCART input."""
        return next((s for s in self.active_scenes() if port and s.port == port), None)

    def source_names(self) -> list[str]:
        """Names of the SCART inputs, by preference the switch's own titles."""
        titles = dict(enumerate(self.port_titles, 1))
        names: list[str] = []
        for port in range(1, self.scart_ports + 1):
            scene = self.scene_for(port)
            name = (
                titles.get(port)
                or self.port_names.get(str(port))
                or (scene.name if scene else "")
                or f"Input {port}"
            )
            # The Remote selects by name, so each has to be different.
            names.append(f"{name} ({port})" if name in names else name)
        return names

    def scene_names(self) -> dict[str, Scene]:
        """Consoles by the name shown on the Remote."""
        sources = self.source_names()
        names: dict[str, Scene] = {}
        for scene in self.active_scenes():
            known = self.scart_host and 0 < scene.port <= len(sources)
            base = name = sources[scene.port - 1] if known else scene.name
            count = 2
            while name in names:
                name, count = f"{base} ({count})", count + 1
            names[name] = scene
        return names

    def choices(self) -> dict[str, tuple[int, Scene | None]]:
        """Everything in the Consoles list: name -> (SCART input, console)."""
        choices: dict[str, tuple[int, Scene | None]] = {}
        if self.scart_host:
            inputs = {
                name: (port, self.scene_for(port))
                for port, name in enumerate(self.source_names(), 1)
            }
            # Leave out inputs that nobody has named or tied to a profile.
            choices = {
                name: (port, scene)
                for name, (port, scene) in inputs.items()
                if scene or name != f"Input {port}"
            } or inputs
        for name, scene in self.scene_names().items():
            choices.setdefault(name, (scene.port, scene))
        return choices


def _path() -> Path:
    return Path(os.environ.get("UC_CONFIG_HOME") or Path.home()) / CONFIG_FILE


def load() -> Config:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
        if "hosts" not in data:  # Version 0.1.0 stored only the addresses.
            data = {"hosts": data}
        # Up to 0.3.0 they were always there, and may be in use.
        data.setdefault("extras", True)
        # "fast" was the default in 0.4.1. It's called "steady" now.
        if data.get("hold_speed") == "fast":
            data["hold_speed"] = "staged"
        known = {f.name for f in fields(Config)}
        config = Config(**{k: v for k, v in data.items() if k in known})
        config.hosts = {k: v for k, v in config.hosts.items() if k in DEVICES and v}
        config.scenes = [Scene(**scene) for scene in config.scenes]
        return config
    except FileNotFoundError:
        return Config()
    except (OSError, ValueError, TypeError, AttributeError) as e:
        _LOG.error("Failed to load config: %s", e)
        return Config()
