# RetroTINK for Unfolded Circle Remotes

Controls the RetroTINK-4K Pro and CE through
[Retro-Bridge](https://github.com/SolidPIPe/retro-bridge), and optionally a Games
Care RGB Switch and the mute of a Denon receiver. The Remote talks straight to
each device over the network. Home Assistant isn't needed.

## What you get

| Entity | Purpose |
|---|---|
| RetroTINK Consoles | One list for everything: choosing a console wakes the RetroTINK, selects the SCART input and loads the profile. `Off` puts the switch in Auto |
| Remote, per RetroTINK | Power, every button of its own remote, and the profile buttons below |
| Profiles, per RetroTINK | A list of the profiles in one folder of the SD card |

Most activities only need the first two.

"Offer separate switch and status entities" in setup adds the Games Care RGB Switch
as a media player, and sensors for each RetroTINK's status, profile and input.

## Requirements

- Retro-Bridge firmware 1.02 or later
- One Retro-Bridge per RetroTINK-4K, already on your Wi-Fi
- RetroTINK-4K firmware 1.80 or later for profiles and consoles
- Optional: a Games Care RGB Switch on your network
- Optional: a Denon or Marantz network receiver from 2016 or later (HTTP on port 8080)
- IP addresses or `.local` names both work for the Retro-Bridges. Use an IP address
  for the switch and the receiver

## Building

GitHub Actions builds the package for the Remote. Run **Build and Release** from
the Actions tab, or push a tag to create a release:

```bash
git tag v0.7.0
git push origin v0.7.0
```

An artifact downloaded from the Actions tab is a `.zip`. Extract it and upload
the `.tar.gz` inside.

## Installation and setup

1. Upload the `.tar.gz` on the integrations page of the Remote's web configurator.
2. Start setup and enter the IP addresses of the devices you have. Leave the
   others blank.
3. From the menu, tie profiles to inputs and choose a favourites folder, or finish.
4. Add the entities you want.

Run setup again at any time. Each step is saved straight away. On a phone, type a
space after anything you enter: the setup page can otherwise lose the last part.

### Tying a profile to an input

Choose an input, then browse the SD card for its profile. The RetroTINK has to be
on for that. From then on, selecting the input wakes the RetroTINK, switches over
and loads the profile.

Names come from the titles set in the switch's own web page, and follow if you
change them there. If the switch's firmware doesn't report titles, setup offers to
name the inputs instead.

With "When the switch changes by itself" on, turning on a console with the switch
in Auto loads its profile too. That needs the Remote to be awake, the RetroTINK to
be on, and switch firmware that reports the active input.

The Consoles list leaves out inputs that have neither a name nor a profile. An input
with only a name can still be chosen, and just switches. A console that isn't on the
SCART switch can be added too.

### Muting

The Denon is muted while the SCART input changes or a profile loads (from the
list, a console, or PROF1 to PROF12), then unmuted after the time you choose. It
is left alone if it's off or was already muted. When the switch changes by itself,
the mute can only cover the profile load, as the input has already changed.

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
  profile still loads and the Remote shows an error. This replaces
  [uc-intg-gamescarergb](https://github.com/sjftech/uc-intg-gamescarergb).
- **Switch on, off and toggle** only change the switch, not the profile. Off is
  its Auto mode.
- **Button presses** wait for the RetroTINK's acknowledgement and are never
  sent twice.
- **Holding left or right** changes values in jumps of 10, like the RetroTINK's own
  remote. A jump that has started is finished when you let go, unless
  it's a setting that the RetroTINK is slow to change. All other buttons,
  up and down included, act once however long you hold them.
- **Names** such as `rt4kpro.local` are looked up once. The address is remembered,
  and only looked up again if it stops working. A device ID check makes sure that
  commands never go to the wrong RetroTINK if addresses change.
- **Waking up:** a command is kept for up to 2.5 seconds while the Remote's Wi-Fi
  comes back, and power on or a console for up to 10.
- **Busy bridge:** if another app is transferring a file, a command is retried
  for up to 2 seconds and then reported as failed.

## Commands

| Command | Serial |
|---|---|
| POWER_ON, `on` | Retro-Bridge wake |
| POWER_OFF, `off` | `remote pwr`, only if awake |
| `toggle` | Whichever of those applies |
| PROFILE_NEXT, PROFILE_PREVIOUS | The next or previous profile in the open folder. On channel up and down by default |
| PROFILE_COMPARE | Swaps between the last two profiles |
| PROFILE_RELOAD | Loads the current profile again, undoing any changes |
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
| `addresses.py` | Finds devices by name and remembers them |
| `device.py` | Command queue, state and profiles for one RetroTINK |
| `scart.py` | Games Care RGB Switch |
| `denon.py` | Muting the receiver |
| `driver.py` | Entities and their commands |
| `setup_flow.py` | Setup screens |
| `config.py` | Saved settings |
| `tests/fake_bridge.py` | Simulated devices |

Set `LOG_LEVEL=DEBUG` for more logging.

## Security

None of these devices ask for a password, so anyone on your network can control
them. Don't expose them to the internet.
