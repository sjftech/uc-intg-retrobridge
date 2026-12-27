# uc-intg-retrobridge

Unfolded Circle Remote integration for the RetroTINK-4K Pro and CE, using
[Retro-Bridge](https://github.com/SolidPIPe/retro-bridge). The Remote talks
straight to each Retro-Bridge over Wi-Fi. Home Assistant isn't needed.

> **Status:** tested against a simulated Retro-Bridge built from its developer
> guide. Not yet tested on real hardware.

## Requirements

- Retro-Bridge firmware 1.02 or later
- One Retro-Bridge per RetroTINK-4K, already on your Wi-Fi
- A fixed IP address (DHCP reservation) for each one is recommended

## Building

GitHub Actions builds the package for the Remote. Run **Build and Release** from
the Actions tab, or push a tag to create a release:

```bash
git tag v0.1.0
git push origin v0.1.0
```

An artifact downloaded from the Actions tab is a `.zip`. Extract it and upload
the `.tar.gz` inside.

## Installation and setup

1. Upload the `.tar.gz` on the integrations page of the Remote's web configurator.
2. Start setup and enter the IP address for the Pro, the CE, or both. Leave one
   blank if you don't have it.
3. Add the RetroTINK entities.

Setup checks that each address is a Retro-Bridge, and that the two addresses
aren't the same one. To change an address, run setup again.

This can be installed alongside
[uc-intg-rt4k](https://github.com/sjftech/uc-intg-rt4k). It's a separate
integration with separate entities, but the command names are the same.

## Behaviour

- **Power on** uses the bridge's wake call, which waits for the RetroTINK to
  finish booting. Commands sent meanwhile (up to 16) are held and run in order
  once it's ready. If the wake fails, they're dropped.
- **Power off** first checks that the RetroTINK is awake, so it does nothing if
  it's already asleep.
- **Power state** is read from the RetroTINK when the Remote connects or wakes up.
  If you use the RetroTINK's own remote, the state updates the next time that happens.
- **Button presses** wait for the RetroTINK's acknowledgement and are never
  sent twice.
- **Busy bridge:** if another app is transferring a file, a command is retried
  for up to 2 seconds and then reported as failed.

## Commands

| Command | Serial |
|---|---|
| POWER_ON, `on` | Retro-Bridge wake |
| POWER_OFF, `off` | `remote pwr`, only if awake |
| `toggle` | Whichever of those applies |
| MENU, UP, DOWN, LEFT, RIGHT, OK, BACK | `remote menu` etc. |
| PROF, PROF1–PROF12 | `remote prof1` etc. |
| RES4K, RES1080P, RES1440P, RES480P, RES1–RES4 | `remote res4k` etc. |
| AUX1–AUX8 | `remote aux1` etc. |
| DIAG, STAT, INPUT, OUTPUT, SCALER, SFX, ADC, COL, AUD, GAIN, PHASE, PAUSE, SAFE, GENLOCK, BUFFER | as named |

`send_cmd` and `send_cmd_sequence` support `repeat` and `delay`. `hold` is ignored.

## Development

```bash
pip install -r requirements.txt pytest pytest-asyncio
pytest
```

| File | Purpose |
|---|---|
| `retrobridge.py` | Retro-Bridge HTTP client |
| `device.py` | Command queue and power state for one RetroTINK |
| `driver.py` | Remote entities and setup |
| `tests/fake_bridge.py` | Simulated Retro-Bridge and RetroTINK |

Set `LOG_LEVEL=DEBUG` for more logging.

## Security

Retro-Bridge has no password or encryption, so anyone on your network can
control it. Don't expose it to the internet.
