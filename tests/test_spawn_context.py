import asyncio
import contextvars
import gc
import sys
import weakref
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from aiojobs import Scheduler

_MakeScheduler = Callable[..., Awaitable[Scheduler]]


class Payload:
    """Weak-referenceable holder for context variable values."""


async def test_immediate_job_keeps_spawn_context(scheduler: Scheduler) -> None:
    value = contextvars.ContextVar("value", default="unset")

    async def work() -> tuple[str, str]:
        before = value.get()
        await asyncio.sleep(0)
        return before, value.get()

    value.set("submitted")
    job = await scheduler.spawn(work())
    value.set("caller")
    assert await job.wait() == ("submitted", "submitted")
    assert value.get() == "caller"


async def test_queued_job_keeps_spawn_context(make_scheduler: _MakeScheduler) -> None:
    scheduler = await make_scheduler(limit=1)
    value = contextvars.ContextVar("value", default="unset")
    release = asyncio.Event()

    async def blocker() -> None:
        await release.wait()

    async def work() -> tuple[str, str]:
        before = value.get()
        await asyncio.sleep(0)
        return before, value.get()

    value.set("first")
    first = await scheduler.spawn(blocker())
    value.set("queued")
    second = await scheduler.spawn(work())
    value.set("releaser")
    release.set()
    await first.wait()
    # Without the fix the queued job inherits the context of the
    # finished job ("first"), because it is started from its done callback.
    assert await second.wait() == ("queued", "queued")
    assert value.get() == "releaser"


async def test_blocked_spawn_captures_context_before_queue_wait(
    make_scheduler: _MakeScheduler,
) -> None:
    scheduler = await make_scheduler(limit=1, pending_limit=1)
    value = contextvars.ContextVar("value", default="unset")
    release = asyncio.Event()

    async def blocker() -> None:
        await release.wait()

    async def work() -> str:
        return value.get()

    first = await scheduler.spawn(blocker())
    queued = await scheduler.spawn(work())
    value.set("before-wait")
    submitter = asyncio.create_task(scheduler.spawn(work()))
    await asyncio.sleep(0)
    assert not submitter.done()
    value.set("other")
    release.set()
    await first.wait()
    assert await queued.wait() == "unset"
    third = await submitter
    assert await third.wait() == "before-wait"


async def test_completed_job_releases_spawn_context(
    make_scheduler: _MakeScheduler,
) -> None:
    scheduler = await make_scheduler(limit=1)
    value: contextvars.ContextVar[Payload | None] = contextvars.ContextVar(
        "value", default=None
    )
    release = asyncio.Event()

    async def blocker() -> None:
        await release.wait()

    async def work() -> None:
        # The finished task still holds its own context; clear the value
        # there so only Job._context could keep the payload alive.
        value.set(None)

    first = await scheduler.spawn(blocker())
    payload = Payload()
    ref = weakref.ref(payload)
    value.set(payload)
    job = await scheduler.spawn(work())
    value.set(None)
    del payload
    release.set()
    await first.wait()
    await job.wait()
    gc.collect()
    assert ref() is None


async def test_custom_factory_without_context_kwarg(
    make_scheduler: _MakeScheduler,
) -> None:
    scheduler = await make_scheduler(limit=1)
    loop = asyncio.get_running_loop()
    original = loop.get_task_factory()
    value = contextvars.ContextVar("value", default="unset")
    release = asyncio.Event()

    def factory(
        loop: asyncio.AbstractEventLoop,
        coro: Coroutine[Any, Any, Any],
        *,
        name: str | None = None,
    ) -> asyncio.Task[Any]:
        return asyncio.Task(coro, loop=loop, name=name)

    async def blocker() -> None:
        await release.wait()

    async def work() -> str:
        return value.get()

    loop.set_task_factory(factory)  # type: ignore[arg-type,unused-ignore]
    try:
        first = await scheduler.spawn(blocker())
        value.set("queued")
        job = await scheduler.spawn(work(), name="legacy-job")
        value.set("releaser")
        release.set()
        await first.wait()
        assert await job.wait() == "queued"
        assert job.get_name() == "legacy-job"
    finally:
        loop.set_task_factory(original)


if sys.version_info >= (3, 12):  # eager_task_factory is new in 3.12

    async def test_eager_factory_keeps_spawn_context(
        make_scheduler: _MakeScheduler,
    ) -> None:
        scheduler = await make_scheduler(limit=1)
        loop = asyncio.get_running_loop()
        original = loop.get_task_factory()
        value = contextvars.ContextVar("value", default="unset")
        release = asyncio.Event()

        async def blocker() -> None:
            await release.wait()

        async def work() -> str:
            return value.get()

        loop.set_task_factory(asyncio.eager_task_factory)
        try:
            value.set("immediate")
            first = await scheduler.spawn(blocker())
            value.set("queued")
            job = await scheduler.spawn(work())
            value.set("releaser")
            release.set()
            await first.wait()
            assert await job.wait() == "queued"
        finally:
            loop.set_task_factory(original)
