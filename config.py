"""Saved settings."""

import json
import logging
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

_LOG = logging.getLogger(__name__)

CONFIG_FILE = "retrobridge_config.json"

# Entity ID -> name.
DEVICES = {"rt4k_pro": "RetroTINK-4K Pro", "rt4k_ce": "RetroTINK-4K CE"}


@dataclass
class Scene:
    """One console: a profile and, optionally, a SCART input."""

    id: str
    name: str
    device: str
    profile: str  # Relative to /profile on the SD card.
    port: int = 0  # 0: leave the SCART switch alone.


@dataclass
class Config:
    hosts: dict[str, str] = field(default_factory=dict)
    folders: dict[str, str] = field(default_factory=dict)  # Favourites, per device.
    scart_host: str = ""
    scart_ports: int = 8
    scenes: list[Scene] = field(default_factory=list)

    def save(self) -> None:
        path = _path()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        tmp.replace(path)

    def active_scenes(self) -> list[Scene]:
        return [scene for scene in self.scenes if scene.device in self.hosts]


def _path() -> Path:
    return Path(os.environ.get("UC_CONFIG_HOME") or Path.home()) / CONFIG_FILE


def load() -> Config:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
        if "hosts" not in data:  # Version 0.1.0 stored only the addresses.
            data = {"hosts": data}
        config = Config(**data)
        config.hosts = {k: v for k, v in config.hosts.items() if k in DEVICES and v}
        config.scenes = [Scene(**scene) for scene in config.scenes]
        return config
    except FileNotFoundError:
        return Config()
    except (OSError, ValueError, TypeError, AttributeError) as e:
        _LOG.error("Failed to load config: %s", e)
        return Config()
