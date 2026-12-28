# uc-intg-retrobridge

Unfolded Circle Remote integration for the RetroTINK-4K Pro and CE, using
[Retro-Bridge](https://github.com/SolidPIPe/retro-bridge). The Remote talks
straight to each Retro-Bridge over Wi-Fi. Home Assistant isn't needed.

> **Status:** basic control works on a real RetroTINK-4K. Consoles, the profile
> list and the sensors (new in 0.2.0) have so far only been tested against a
> simulated Retro-Bridge and RetroTINK.

## What you get

For each RetroTINK:

| Entity | Purpose |
|---|---|
| Remote | Power and every button of the RetroTINK's own remote |
| Profiles | A list of the profiles in one folder of the SD card |
| Status | Ready, Asleep, Starting up, In use by another app, RetroTINK not connected, or Retro-Bridge offline |
| Profile | The loaded profile |
| Input | The selected input |

Shared:

| Entity | Purpose |
|---|---|
| A button per console | One tap wakes the RetroTINK, selects the SCART input and loads the profile |
| RetroTINK Consoles | The same consoles as a list, showing the current one |

## Requirements

- Retro-Bridge firmware 1.02 or later
- One Retro-Bridge per RetroTINK-4K, already on your Wi-Fi
- RetroTINK-4K firmware 1.80 or later for profiles and consoles
- Optional: a Games Care RGB Switch, to change SCART input with the profile
- A fixed IP address (DHCP reservation) for each one is recommended

## Building

GitHub Actions builds the package for the Remote. Run **Build and Release** from
the Actions tab, or push a tag to create a release:

```bash
git tag v0.2.0
git push origin v0.2.0
```

An artifact downloaded from the Actions tab is a `.zip`. Extract it and upload
the `.tar.gz` inside.

## Installation and setup

1. Upload the `.tar.gz` on the integrations page of the Remote's web configurator.
2. Start setup and enter the IP address for the Pro, the CE, or both, and for the
   Games Care RGB Switch if you have one. Leave the others blank.
3. From the menu, add your consoles and choose a favourites folder, or finish.
4. Add the entities you want.

Run setup again at any time to add or remove consoles or change an address. Each
step is saved straight away. On a phone, type a space after anything you enter:
the setup page can otherwise lose the last part.

### Consoles

A console is a profile plus, optionally, a SCART input. Pick the profile by
browsing the SD card, so the RetroTINK has to be on. Then put its button on an
activity page or in an activity's start sequence.

### Profile list

The list shows one folder at a time, never the whole card. Choose `[Folder]` to
open one and `[Back]` to go up. It starts in the favourites folder, and returns
there when the Remote wakes up. For a short list, copy the profiles you use into
a folder of their own and choose that.

This can be installed alongside
[uc-intg-rt4k](https://github.com/sjftech/uc-intg-rt4k). It's a separate
integration with separate entities, but the command names are the same.

## Behaviour

- **Power on** uses the bridge's wake call, which waits for the RetroTINK to
  finish booting. Commands sent meanwhile (up to 16) are held and run in order
  once it's ready. If the wake fails, they're dropped. If another app
  is using the RetroTINK, it keeps trying for 10 seconds.
- **Power off** first checks that the RetroTINK is awake, so it does nothing if
  it's already asleep.
- **State** is read every 15 seconds while the Remote is awake, and 2 seconds
  after a button press, so it also follows the RetroTINK's own remote.
- **SCART input** is tried up to 3 times. If the switch doesn't respond, the
  profile still loads and the Remote shows an error. A separate
  [uc-intg-gamescarergb](https://github.com/sjftech/uc-intg-gamescarergb)
  integration won't notice the change.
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
| `device.py` | Command queue, state and profiles for one RetroTINK |
| `scart.py` | Games Care RGB Switch |
| `driver.py` | Entities and their commands |
| `setup_flow.py` | Setup screens |
| `config.py` | Saved settings |
| `tests/fake_bridge.py` | Simulated Retro-Bridge, RetroTINK and SCART switch |

Set `LOG_LEVEL=DEBUG` for more logging.

## Security

Retro-Bridge has no password or encryption, so anyone on your network can
control it. Don't expose it to the internet.
