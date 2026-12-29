"""A RetroTINK-4K behind a Retro-Bridge: command queue, state and profiles."""

import asyncio
import contextlib
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from retrobridge import (
    BridgeBusy,
    BridgeError,
    LinkDown,
    NoReply,
    RetroBridge,
    Unreachable,
)

_LOG = logging.getLogger(__name__)

# The Remote handles one integration command at a time, so a slow job must not
# hold it up. After this long the job carries on in the background.
RESPONSE_WAIT_S = 3.0
MAX_QUEUE = 16
# How long to keep trying to wake while another app is using the RetroTINK.
WAKE_RETRY_S = 10.0
POLL_S = 15.0
# After a button press, look for a changed profile once things have settled.
SETTLE_S = 2.0

# Seconds between steps while a direction is held: at first, and at full speed.
# "steady" is as fast as the RetroTINK answers, with a short pause after each step.
# "staged" starts like that, and then gets faster and faster.
HOLD_SPEEDS = {
    "slow": (0.24, 0.16), "medium": (0.18, 0.10), "steady": (0.0, 0.0), "staged": (0.0, 0.0),
}
# (seconds held, how many times the first speed)
HOLD_STAGES = ((3.5, 5), (2.0, 3), (1.0, 2))
# The faster stages have the next commands waiting at the bridge already, which
# saves the time on the network. The RetroTINK doesn't take several commands in
# one go, and the bridge queues 4 at most.
HOLD_OVERLAP = 3
HOLD_PAUSE_S = 0.0375
HOLD_RAMP_S = 1.5
# The Remote doesn't say when a button is released: its key repeat just stops.
HOLD_TICK_S = 0.25  # Assumed time between key repeats, until we've seen some.
HOLD_LATE = 1.1  # No more steps if the next key repeat is this late...
HOLD_END_S = 0.4  # ...and the hold is over after this long.

READY = "Ready"
ASLEEP = "Asleep"
WAKING = "Starting up"
BUSY = "In use by another app"
NO_LINK = "RetroTINK not connected"
OFFLINE = "Retro-Bridge offline"

PROFILE_ROOT = "/profile"


class CommandRefused(BridgeError):
    """The RetroTINK answered, but could not do it."""


class QueueFull(BridgeError):
    """Too many commands are already waiting."""


@dataclass
class Listing:
    """One folder of the SD card. Paths are relative to /profile."""

    folder: str
    folders: list[str]
    profiles: list[str]


@dataclass
class Hold:
    """A direction button that is being held down."""

    command: str
    started: float
    last_seen: float
    tick: float = HOLD_TICK_S  # Time between key repeats.


Job = Callable[[], Awaitable[Any]]


def profile_name(path: str) -> str:
    """'Sega/Saturn RGB.rt4' -> 'Saturn RGB'."""
    return re.sub(r"\.rt4$", "", path.rsplit("/", 1)[-1], flags=re.IGNORECASE)


def parent(path: str) -> str:
    """'Sega/Saturn.rt4' -> 'Sega', 'Sega' -> ''."""
    return path.rpartition("/")[0]


class Device:
    """Runs jobs for one RetroTINK strictly in order and tracks its state."""

    def __init__(
        self,
        bridge: RetroBridge,
        on_change: Callable[["Device"], None],
        quiet: Callable[[], contextlib.AbstractAsyncContextManager] = contextlib.nullcontext,
    ):
        self.bridge = bridge
        self.awake: bool | None = None
        self.status = ""
        self.profile = ""
        self.other_profile = ""  # The one before, to compare with.
        self.input = ""
        self.start_folder = ""
        self.hold_speed = "staged"
        self._hold: Hold | None = None
        self._step_s = 0.08  # How long one unhurried step takes.
        self.listing: Listing | None = None

        self._on_change = on_change
        self._quiet = quiet  # Mutes the receiver while a profile loads.
        self._queue: asyncio.Queue[tuple[Job, asyncio.Future]] = asyncio.Queue(MAX_QUEUE)
        self._waking = False
        self._refresh_pending = False
        self._polling = asyncio.Event()
        self._settle: asyncio.TimerHandle | None = None
        self._loop = asyncio.get_running_loop()
        self._tasks = [
            self._loop.create_task(self._run()),
            self._loop.create_task(self._poll()),
        ]

    async def close(self) -> None:
        if self._settle:
            self._settle.cancel()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._fail_queued(BridgeError("Integration was reconfigured"))
        await self.bridge.close()

    # -- called by the driver -----------------------------------------------

    async def power_on(self) -> None:
        future = self._enqueue(self._do_wake)
        self._waking = True  # Set now, so commands that follow don't wait.
        await self._wait(future)

    async def power_off(self) -> None:
        await self._submit(self._do_sleep)

    async def toggle(self) -> None:
        async def job():
            if await self._is_awake():
                await self._do_sleep(known_awake=True)
            else:
                await self._do_wake()

        await self._submit(job)

    async def press(self, commands: list[str], delay_s: float = 0.05) -> None:
        self._hold = None  # A new press ends a hold at once.
        loads_profile = any(re.fullmatch(r"remote prof\d+", c) for c in commands)

        async def job():
            async with self._quiet() if loads_profile else contextlib.nullcontext():
                for i, command in enumerate(commands):
                    if i:
                        await asyncio.sleep(delay_s)
                    await self._do_send(command)
            self._refresh_later()

        await self._submit(job, wait=not self._waking)

    def hold(self, command: str) -> None:
        """
        Note that a button is still held. Call this for each key repeat.

        The steps are paced here. Running something for every key repeat would
        pile up faster than the RetroTINK can take it, and go on after the release.
        """
        now, hold = self._loop.time(), self._hold
        if hold and hold.command == command:
            hold.tick = min(HOLD_TICK_S, now - hold.last_seen)
            hold.last_seen = now
            return
        if self._waking:
            return
        hold = Hold(command, now, now)
        self._enqueue(lambda: self._do_hold(hold))
        self._hold = hold

    def release(self) -> None:
        self._hold = None

    async def load_profile(self, path: str) -> None:
        await self._submit(lambda: self._do_load(path), wait=not self._waking)

    async def run_scene(self, path: str, switch: Job | None = None) -> None:
        """Wake the RetroTINK if needed, select its source, load a profile."""

        async def job():
            steps = [self._do_wake()] + ([switch()] if switch else [])
            results = await asyncio.gather(*steps, return_exceptions=True)
            if isinstance(results[0], BaseException):
                raise results[0]
            await self._do_load(path)
            # The profile is still worth loading if only the switch failed.
            if switch and isinstance(results[1], BaseException):
                raise BridgeError(str(results[1]))

        await self._submit(job, wait=not self._waking)

    async def browse(self, folder: str, timeout: float = RESPONSE_WAIT_S) -> Listing:
        """List a folder. Raises if it takes longer than `timeout`."""
        future = self._enqueue(lambda: self._do_list(folder))
        done, _ = await asyncio.wait({future}, timeout=timeout)
        if not done:
            future.cancel()
            raise NoReply("The RetroTINK took too long to list its profiles")
        return future.result()

    async def open_folder(self, folder: str) -> None:
        """Show another folder in the profile list."""
        self.listing = await self.browse(folder)
        self._on_change(self)

    def reset_folder(self) -> None:
        """Go back to the favourites folder, and read it again when possible."""
        self.listing = None

    def set_polling(self, on: bool) -> None:
        if on:
            self._polling.set()
            self.refresh()
        else:
            self._polling.clear()

    def refresh(self) -> None:
        """Read the state from the RetroTINK when nothing else is waiting."""
        if self._refresh_pending or self._waking or self._queue.full():
            return
        self._refresh_pending = True

        async def job():
            self._refresh_pending = False
            await self._do_refresh()

        self._enqueue(job)

    # -- jobs ---------------------------------------------------------------

    async def _do_wake(self) -> None:
        self._waking = True
        if not self.awake:
            self._update(status=WAKING)
        deadline = self._loop.time() + WAKE_RETRY_S
        try:
            while True:
                try:
                    await self.bridge.wake()
                    break
                except BridgeBusy:
                    if self._loop.time() > deadline:
                        raise
                    await asyncio.sleep(0.5)
        except BridgeError as e:
            # Whatever was queued up for after the wake can't work now.
            self._fail_queued(e)
            raise
        finally:
            self._waking = False
        self._update(awake=True, status=READY)
        self._refresh_later()

    async def _do_sleep(self, known_awake: bool = False) -> None:
        # Only an awake unit may get "remote pwr": check instead of assuming.
        if not known_awake and not await self._is_awake():
            return
        try:
            await self.bridge.send("remote pwr")
        except NoReply:
            if await self._is_awake():
                raise
        self._update(awake=False)

    async def _do_send(self, command: str) -> None:
        try:
            reply = await self.bridge.send(command)
        except NoReply:
            if not await self._is_awake():
                raise
            # Awake but silent: it was delivered. Never resend a button press.
            _LOG.warning("No acknowledgement for '%s'", command)
            return
        if "Bad Command" in reply:
            raise CommandRefused(f"RetroTINK replied: {reply}")
        self._update(awake=True)

    async def _do_hold(self, hold: Hold) -> None:
        steps: list[float] = []  # When each step was sent.
        pending: set[asyncio.Task] = set()
        try:
            while self._hold is hold:
                now = self._loop.time()
                silence = now - hold.last_seen
                if silence > HOLD_END_S:
                    break
                if silence > hold.tick * HOLD_LATE:
                    await asyncio.sleep(0.005)  # Released, or just a hiccup.
                    continue
                for task in [t for t in pending if t.done()]:
                    pending.remove(task)
                    task.result()  # Raises if the step failed.

                factor = self._hold_factor(now - hold.started)
                if factor == 1:
                    steps.append(now)
                    await self._do_send(hold.command)
                    await asyncio.sleep(self._pause_after(hold, now))
                    took = self._loop.time() - now
                    self._step_s += (min(took, 0.3) - self._step_s) * 0.2
                elif len(pending) >= HOLD_OVERLAP:
                    await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                else:
                    steps.append(now)
                    pending.add(self._loop.create_task(self._do_send(hold.command)))
                    await asyncio.sleep(self._step_s / factor)
        finally:
            if self._hold is hold:
                self._hold = None
            results = await asyncio.gather(*pending, return_exceptions=True)
            self._log_hold(steps)
        for result in results:
            if isinstance(result, BaseException):
                raise result

    def _hold_factor(self, held_s: float) -> int:
        if self.hold_speed != "staged":
            return 1
        return next((factor for since, factor in HOLD_STAGES if held_s >= since), 1)

    def _pause_after(self, hold: Hold, sent: float) -> float:
        first, full = HOLD_SPEEDS.get(self.hold_speed, HOLD_SPEEDS["steady"])
        ramp = min(1.0, (sent - hold.started) / HOLD_RAMP_S)
        interval = first + (full - first) * ramp
        return max(HOLD_PAUSE_S, sent + interval - self._loop.time())

    def _log_hold(self, steps: list[float]) -> None:
        """Log the speeds reached: they depend on the network and the RetroTINK."""
        if len(steps) < 5:
            return
        counts: dict[int, int] = {}
        for step in steps:
            second = int(step - steps[0])
            counts[second] = counts.get(second, 0) + 1
        speeds = ", ".join(str(counts.get(s, 0)) for s in range(max(counts) + 1))
        _LOG.info("%s: held for %.1f s, steps in each second: %s",
                  self.bridge.host, steps[-1] - steps[0], speeds)

    async def _do_load(self, path: str) -> None:
        # Can be slow if the output has to resync.
        async with self._quiet():
            reply = await self.bridge.send(f"prof load {path}", timeout_ms=10000)
        if "prof load ok" not in reply:
            raise CommandRefused(f"Could not load '{path}': {reply}")
        self._update(awake=True, profile=path)
        self._refresh_later()

    async def _do_list(self, folder: str) -> Listing:
        path = f"{PROFILE_ROOT}/{folder}".rstrip("/")
        ends = ("ls end", "ls err", "ls:", "Bad Command")
        lines = await self.bridge.read_lines(f"ls {path}", ends)
        if folder and not lines[-1].startswith("ls end"):
            # Some tools use paths relative to /profile here, as "prof load" does.
            lines = await self.bridge.read_lines(f"ls {folder}", ends)
        if not lines[-1].startswith("ls end"):
            raise CommandRefused(f"Could not list '{path}': {lines[-1]}")
        folders, profiles = [], []
        for line in lines:
            match = re.match(r"ent t=([FD]) .*?\bnm=(.+)$", line)
            if not match or match[2].startswith("."):
                continue
            entry = f"{folder}/{match[2]}".lstrip("/")
            if match[1] == "D":
                folders.append(entry)
            elif entry.lower().endswith(".rt4"):
                profiles.append(entry)
        return Listing(
            folder, sorted(folders, key=str.lower), sorted(profiles, key=str.lower)
        )

    async def _do_refresh(self) -> None:
        """Update everything we show. Failures only change the status."""
        try:
            if self.awake is False:
                # Most likely still asleep: one short question is enough.
                try:
                    await self.bridge.send(
                        "ver", completion="idle_gap", timeout_ms=500, background=True
                    )
                except NoReply:
                    self._update(awake=False)
                    return
            try:
                reply = await self.bridge.send(
                    "prof get", completion="idle_gap", background=True
                )
            except NoReply:
                if not await self._is_awake():
                    return
                reply = ""
            if match := re.search(r"prof loaded=1\b.*?\bfile=(.+)", reply):
                self._set_profile(match[1].strip())
            elif "prof loaded=0" in reply:
                self.profile = ""
            reply = await self.bridge.send("input", completion="idle_gap", background=True)
            if match := re.search(r"input=\d+ (.+?) ic=", reply):
                self.input = match[1]
            self._update(awake=True)
            if self.listing is None:
                await self._first_listing()
        except BridgeError as e:
            _LOG.debug("%s: refresh: %s", self.bridge.host, e)
            self._note(e)

    async def _first_listing(self) -> None:
        try:
            self.listing = await self._do_list(self.start_folder)
        except CommandRefused as e:
            _LOG.warning("%s: %s", self.bridge.host, e)
            # The folder is gone. An empty root stops us asking every time.
            self.listing = Listing("", [], [])
            if self.start_folder:
                self.listing = await self._do_list("")
        self._on_change(self)

    async def _is_awake(self) -> bool:
        """An awake RetroTINK answers 'ver'; a sleeping one says nothing."""
        awake = False
        for _ in range(2):
            try:
                await self.bridge.send("ver", completion="idle_gap")
                awake = True
                break
            except NoReply:
                continue
        self._update(awake=awake)
        return awake

    # -- state --------------------------------------------------------------

    def _update(self, *, awake: bool | None = None, status: str = "",
                profile: str | None = None) -> None:
        if awake is not None:
            self.awake = awake
            status = status or (READY if awake else ASLEEP)
        if status and status != self.status:
            _LOG.info("%s: %s", self.bridge.host, status)
            self.status = status
        if profile is not None:
            self._set_profile(profile)
        self._on_change(self)

    def _set_profile(self, path: str) -> None:
        if path != self.profile:
            if self.profile:
                self.other_profile = self.profile
            self.profile = path

    def _note(self, error: BridgeError) -> None:
        """Show why something failed."""
        for kind, status in (
            (Unreachable, OFFLINE),
            (LinkDown, NO_LINK),
            (BridgeBusy, BUSY),
        ):
            if isinstance(error, kind):
                self._update(status=status)
                return
        if self.status == WAKING:
            self._update(awake=False)

    def _refresh_later(self) -> None:
        if self._settle:
            self._settle.cancel()
        self._settle = self._loop.call_later(SETTLE_S, self.refresh)

    async def _poll(self) -> None:
        while True:
            await self._polling.wait()
            await asyncio.sleep(POLL_S)
            if self._polling.is_set() and self._queue.empty():
                self.refresh()

    # -- queue --------------------------------------------------------------

    def _enqueue(self, job: Job) -> asyncio.Future:
        future = self._loop.create_future()
        # Retrieve the result, so a background failure isn't reported twice.
        future.add_done_callback(lambda f: f.cancelled() or f.exception())
        try:
            self._queue.put_nowait((job, future))
        except asyncio.QueueFull:
            raise QueueFull("Too many commands are waiting") from None
        return future

    async def _submit(self, job: Job, *, wait: bool = True) -> None:
        future = self._enqueue(job)
        if wait:
            await self._wait(future)

    async def _wait(self, future: asyncio.Future) -> None:
        done, _ = await asyncio.wait({future}, timeout=RESPONSE_WAIT_S)
        if done:
            future.result()
        else:
            _LOG.info("%s: still working, continuing in the background", self.bridge.host)

    def _fail_queued(self, error: BridgeError) -> None:
        while not self._queue.empty():
            _, future = self._queue.get_nowait()
            if not future.done():
                future.set_exception(error)
        self._refresh_pending = False

    async def _run(self) -> None:
        while True:
            job, future = await self._queue.get()
            if future.cancelled():
                continue
            result, error = None, None
            try:
                result = await job()
            except asyncio.CancelledError:
                future.cancel()
                raise
            except BridgeError as e:
                _LOG.error("%s: %s", self.bridge.host, e)
                error = e
                self._note(e)
            except Exception as e:  # pylint: disable=broad-exception-caught
                _LOG.exception("%s: unexpected error", self.bridge.host)
                error = BridgeError(str(e))
            if future.done():  # The caller stopped waiting.
                continue
            if error:
                future.set_exception(error)
            else:
                future.set_result(result)
