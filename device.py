"""A RetroTINK-4K behind a Retro-Bridge: command queue and power state."""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from retrobridge import BridgeError, NoReply, RetroBridge

_LOG = logging.getLogger(__name__)

# The Remote handles one integration command at a time, so a slow job must not
# hold it up. After this long the job carries on in the background.
RESPONSE_WAIT_S = 3.0
MAX_QUEUE = 16


class CommandRefused(BridgeError):
    """The RetroTINK answered, but does not know the command."""


class QueueFull(BridgeError):
    """Too many commands are already waiting."""


Job = Callable[[], Awaitable[None]]


class Device:
    """Runs jobs for one RetroTINK strictly in order."""

    def __init__(self, bridge: RetroBridge, on_power: Callable[[bool], None]):
        self.bridge = bridge
        self._on_power = on_power
        self._queue: asyncio.Queue[tuple[Job, asyncio.Future]] = asyncio.Queue(MAX_QUEUE)
        self._waking = False
        self._refresh_pending = False
        self._worker = asyncio.get_running_loop().create_task(self._run())

    async def close(self) -> None:
        self._worker.cancel()
        await asyncio.gather(self._worker, return_exceptions=True)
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
        async def job():
            for i, command in enumerate(commands):
                if i:
                    await asyncio.sleep(delay_s)
                await self._do_send(command)

        await self._submit(job, wait=not self._waking)

    def refresh(self) -> None:
        """Ask the RetroTINK whether it is awake and publish the answer."""
        if self._refresh_pending or self._queue.full():
            return
        self._refresh_pending = True

        async def job():
            self._refresh_pending = False
            await self._is_awake()

        self._enqueue(job)

    # -- jobs ---------------------------------------------------------------

    async def _do_wake(self) -> None:
        self._waking = True
        try:
            await self.bridge.wake()
        except BridgeError as e:
            # Whatever was queued up for after the wake can't work now.
            self._fail_queued(e)
            raise
        finally:
            self._waking = False
        self._on_power(True)

    async def _do_sleep(self, known_awake: bool = False) -> None:
        # Only an awake unit may get "remote pwr": check instead of assuming.
        if not known_awake and not await self._is_awake():
            return
        try:
            await self.bridge.send("remote pwr")
        except NoReply:
            if await self._is_awake():
                raise
        self._on_power(False)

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
        self._on_power(awake)
        return awake

    # -- queue --------------------------------------------------------------

    def _enqueue(self, job: Job) -> asyncio.Future:
        future = asyncio.get_running_loop().create_future()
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
            try:
                await job()
            except asyncio.CancelledError:
                future.cancel()
                raise
            except BridgeError as e:
                _LOG.error("%s: %s", self.bridge.host, e)
                future.set_exception(e)
            except Exception as e:  # pylint: disable=broad-exception-caught
                _LOG.exception("%s: unexpected error", self.bridge.host)
                future.set_exception(BridgeError(str(e)))
            else:
                future.set_result(None)
