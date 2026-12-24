import asyncio
from collections.abc import Awaitable, Callable, Collection, Coroutine, Iterator
from contextlib import suppress
from traceback import StackSummary
from types import TracebackType
from typing import Any, NotRequired, Self, TypeAlias, TypedDict, TypeVar

from ._job import Job

_T = TypeVar("_T")
_FutureLike: TypeAlias = asyncio.Future[_T] | Awaitable[_T]


class ExceptionHandlerDict(TypedDict):
    message: str
    job: Job[Any]
    exception: BaseException
    source_traceback: NotRequired[StackSummary]


ExceptionHandler: TypeAlias = Callable[["Scheduler", ExceptionHandlerDict], None]


class Scheduler(Collection[Job[object]]):
    __slots__ = (
        "_jobs",
        "_shields",
        "_close_timeout",
        "_wait_timeout",
        "_limit",
        "_exception_handler",
        "_failed_tasks",
        "_failed_task",
        "_pending",
        "_closed",
    )

    def __init__(
        self,
        *,
        close_timeout: float | None = 0.1,
        wait_timeout: float | None = 60,
        limit: int | None = 100,
        pending_limit: int = 10000,
        exception_handler: ExceptionHandler | None = None,
    ):
        if exception_handler is not None and not callable(exception_handler):
            raise TypeError(
                f"A callable object or None is expected, got {exception_handler!r}"
            )

        self._jobs: set[Job[object]] = set()
        self._shields: set[asyncio.Task[object]] = set()
        self._close_timeout = close_timeout
        self._wait_timeout = wait_timeout
        self._limit = limit
        self._exception_handler = exception_handler
        self._failed_tasks: asyncio.Queue[asyncio.Task[object] | None] = asyncio.Queue()
        self._failed_task: asyncio.Task[None] | None = None
        self._pending: asyncio.Queue[Job[object]] = asyncio.Queue(maxsize=pending_limit)
        self._closed = False

    def __iter__(self) -> Iterator[Job[Any]]:
        return iter(self._jobs)

    def __len__(self) -> int:
        return len(self._jobs)

    def __contains__(self, obj: object) -> bool:
        return obj in self._jobs

    def __repr__(self) -> str:
        info = []
        if self._closed:
            info.append("closed")
        state = " ".join(info)
        if state:
            state += " "
        return f"<Scheduler {state}jobs={len(self)}>"

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.wait_and_close()

    @property
    def limit(self) -> int | None:
        return self._limit

    @property
    def pending_limit(self) -> int:
        return self._pending.maxsize

    @property
    def close_timeout(self) -> float | None:
        return self._close_timeout

    @property
    def active_count(self) -> int:
        return len(self._jobs) - self._pending.qsize()

    @property
    def pending_count(self) -> int:
        return self._pending.qsize()

    @property
    def closed(self) -> bool:
        return self._closed

    async def spawn(
        self, coro: Coroutine[object, object, _T], name: str | None = None
    ) -> Job[_T]:
        if self._closed:
            raise RuntimeError("Scheduling a new job after closing")
        if self._failed_task is None:
            self._failed_task = asyncio.create_task(self._wait_failed())
        else:
            if self._failed_task.get_loop() is not asyncio.get_running_loop():
                raise RuntimeError(f"{self!r} is bound to a different event loop")
        job = Job(coro, self, name=name)
        should_start = self._limit is None or self.active_count < self._limit
        if should_start:
            job._start()
        else:
            try:
                # wait for free slot in queue
                await self._pending.put(job)
            except asyncio.CancelledError:
                await job.close()
                raise
        self._jobs.add(job)
        return job

    def shield(self, arg: _FutureLike[_T]) -> asyncio.Future[_T]:
        inner = asyncio.ensure_future(arg)
        if inner.done():
            return inner

        # This function is a copy of asyncio.shield(), except for the addition of
        # the below 2 lines.
        self._shields.add(inner)
        inner.add_done_callback(self._shields.discard)

        loop = inner.get_loop()
        outer = loop.create_future()

        def _inner_done_callback(inner: asyncio.Task[object]) -> None:
            if outer.cancelled():
                if not inner.cancelled():
                    inner.exception()
                return

            if inner.cancelled():
                outer.cancel()
            else:
                exc = inner.exception()
                if exc is not None:
                    outer.set_exception(exc)
                else:
                    outer.set_result(inner.result())

        def _outer_done_callback(outer: asyncio.Future[object]) -> None:
            if not inner.done():
                inner.remove_done_callback(_inner_done_callback)

        inner.add_done_callback(_inner_done_callback)
        outer.add_done_callback(_outer_done_callback)
        return outer

    async def wait_and_close(self, timeout: float | None = None) -> None:
        if timeout is None:
            timeout = self._wait_timeout
        try:
            async with asyncio.timeout(timeout):
                while self._jobs or self._shields:
                    gather = asyncio.gather(
                        *(job._wait() for job in self._jobs),
                        *self._shields,
                        return_exceptions=True,
                    )
                    await asyncio.shield(gather)
                    # Since Python 3.12 gather() over already finished futures
                    # completes synchronously (also for jobs with an eager task
                    # factory), so the await above may not yield and the queued
                    # done callbacks that remove finished jobs and shields
                    # never run. Yield explicitly to avoid a livelock.
                    await asyncio.sleep(0)
        except TimeoutError:
            pass
        except BaseException as error:
            try:
                await self.close()
            except BaseException as close_error:
                raise error from close_error
            raise
        await self.close()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True  # prevent adding new jobs

        cancelled: asyncio.CancelledError | None = None

        async def wait_for_cleanup(
            future: asyncio.Future[Any], *, interruptible: bool = False
        ) -> None:
            nonlocal cancelled
            while not future.done():
                try:
                    await asyncio.wait({future})
                except asyncio.CancelledError as exc:
                    if cancelled is None:
                        cancelled = exc
                    if interruptible:
                        future.cancel()

        jobs = self._jobs
        if jobs or self._shields:
            # cleanup pending queue
            # all job will be started on closing
            while not self._pending.empty():
                self._pending.get_nowait()

            for f in self._shields:
                f.cancel()

            closing = asyncio.gather(
                *(job._close(self._close_timeout) for job in jobs),
                *(asyncio.wait_for(f, self._close_timeout) for f in self._shields),
                return_exceptions=True,
            )
            # Without a timeout the caller must still be able to interrupt a stuck job.
            await wait_for_cleanup(closing, interruptible=self._close_timeout is None)
            # A cancelled gather stores CancelledError even with return_exceptions.
            with suppress(asyncio.CancelledError):
                closing.result()
            self._jobs.clear()
        if self._failed_task is not None:
            self._failed_tasks.put_nowait(None)
            # A second cancellation must not interrupt the monitor or replace
            # the first cancellation received while closing the jobs.
            await wait_for_cleanup(self._failed_task)
            self._failed_task.result()
        if cancelled is not None:
            raise cancelled

    def call_exception_handler(self, context: ExceptionHandlerDict) -> None:
        if self._exception_handler is None:
            asyncio.get_running_loop().call_exception_handler(dict(context))
        else:
            self._exception_handler(self, context)

    @property
    def exception_handler(self) -> ExceptionHandler | None:
        return self._exception_handler

    def _done(self, job: Job[object]) -> None:
        self._jobs.discard(job)
        if not self.pending_count:
            return
        # No pending jobs when limit is None
        # Safe to subtract.
        ntodo = self._limit - self.active_count  # type: ignore[operator]
        i = 0
        while i < ntodo:
            if not self.pending_count:
                return
            new_job = self._pending.get_nowait()
            if new_job.closed:
                continue
            new_job._start()
            i += 1

    async def _wait_failed(self) -> None:
        # a coroutine for waiting failed tasks
        # without awaiting for failed tasks async raises a warning
        while True:
            task = await self._failed_tasks.get()
            if task is None:
                return  # closing
            # Await the failed task to suppress the "exception was never
            # retrieved" warning; call_exception_handler() has already been
            # called by Job._done_callback.
            with suppress(Exception):
                await task  # should raise exception
