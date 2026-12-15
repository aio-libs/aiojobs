import asyncio
import sys
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Any, NoReturn
from unittest import mock

import pytest

from aiojobs import ExceptionHandlerDict, Job, Scheduler

_MakeScheduler = Callable[..., Awaitable[Scheduler]]


def test_ctor(scheduler: Scheduler) -> None:
    assert len(scheduler) == 0


def test_ctor_without_loop() -> None:
    scheduler = Scheduler()
    assert len(scheduler) == 0


async def test_spawn(scheduler: Scheduler) -> None:
    async def coro() -> None:
        await asyncio.sleep(1)

    job = await scheduler.spawn(coro())
    assert not job.closed

    assert len(scheduler) == 1
    assert list(scheduler) == [job]
    assert job in scheduler


async def test_failed_start_releases_active_slot(
    make_scheduler: _MakeScheduler,
) -> None:
    scheduler = await make_scheduler(limit=1)
    # Initialize the scheduler's background task before rejecting job starts.
    first = await scheduler.spawn(asyncio.sleep(0))
    await first.wait()

    loop = asyncio.get_running_loop()
    previous = loop.get_task_factory()
    coro = asyncio.sleep(0)
    loop.set_task_factory(mock.Mock(side_effect=RuntimeError("start rejected")))
    try:
        with pytest.raises(RuntimeError, match="start rejected"):
            await scheduler.spawn(coro)
    finally:
        loop.set_task_factory(previous)
        coro.close()

    assert scheduler.active_count == 0
    job = await scheduler.spawn(asyncio.sleep(0, result=42))
    assert job.active
    assert await job.wait() == 42


async def test_spawn_non_bound_loop() -> None:
    loop = asyncio.get_running_loop()

    async def coro() -> None:
        await asyncio.sleep(1)

    scheduler = await asyncio.to_thread(Scheduler)
    assert scheduler._failed_task is None

    job = await scheduler.spawn(coro())
    assert not job.closed

    ft = scheduler._failed_task
    assert ft is not None
    scheduler_loop = ft.get_loop()  # type: ignore[unreachable]
    assert scheduler_loop is loop

    assert len(scheduler) == 1
    assert list(scheduler) == [job]
    assert job in scheduler

    await scheduler.close()


def test_spawn_with_different_loop() -> None:
    async def func() -> None:
        await asyncio.sleep(1)

    scheduler = Scheduler()

    async def spawn1() -> Job[None]:
        job = await scheduler.spawn(func())
        assert not job.closed

        assert len(scheduler) == 1
        assert list(scheduler) == [job]
        assert job in scheduler

        return job

    async def spawn2() -> None:
        coro = func()
        with pytest.raises(RuntimeError, match=" is bound to a different event loop"):
            await scheduler.spawn(coro)

        await coro  # suppress a warning about non-awaited coroutine

        assert len(scheduler) == 1
        assert list(scheduler) == [job]

    loop1 = asyncio.new_event_loop()
    job = loop1.run_until_complete(spawn1())

    loop2 = asyncio.new_event_loop()
    loop2.run_until_complete(spawn2())

    loop2.close()
    loop1.run_until_complete(scheduler.close())
    loop1.close()


async def test_run_retval(scheduler: Scheduler) -> None:
    async def coro() -> int:
        return 1

    job = await scheduler.spawn(coro())
    ret = await job.wait()
    assert ret == 1

    assert job.closed

    assert len(scheduler) == 0
    assert list(scheduler) == []
    assert job not in scheduler


async def test_exception_in_explicit_waiting(make_scheduler: _MakeScheduler) -> None:
    exc_handler = mock.Mock()
    scheduler = await make_scheduler(exception_handler=exc_handler)

    async def coro() -> NoReturn:
        await asyncio.sleep(0)
        raise RuntimeError()

    job = await scheduler.spawn(coro())

    with pytest.raises(RuntimeError):
        await job.wait()

    assert job.closed

    assert len(scheduler) == 0
    assert list(scheduler) == []
    assert job not in scheduler
    assert not exc_handler.called


async def test_exception_non_waited_job(make_scheduler: _MakeScheduler) -> None:
    exc_handler = mock.Mock()
    scheduler = await make_scheduler(exception_handler=exc_handler)
    exc = RuntimeError()

    async def coro() -> NoReturn:
        await asyncio.sleep(0)
        raise exc

    await scheduler.spawn(coro())
    assert len(scheduler) == 1

    await asyncio.sleep(0.05)

    assert len(scheduler) == 0

    expect = {"exception": exc, "job": mock.ANY, "message": "Job processing failed"}
    if asyncio.get_running_loop().get_debug():
        expect["source_traceback"] = mock.ANY
    exc_handler.assert_called_with(scheduler, expect)


async def test_exception_on_close(make_scheduler: _MakeScheduler) -> None:
    exc_handler = mock.Mock()
    scheduler = await make_scheduler(exception_handler=exc_handler)
    exc = RuntimeError()

    fut: asyncio.Future[None] = asyncio.Future()

    async def coro() -> NoReturn:
        fut.set_result(None)
        raise exc

    await scheduler.spawn(coro())
    assert len(scheduler) == 1

    await scheduler.close()

    assert len(scheduler) == 0

    expect = {"exception": exc, "job": mock.ANY, "message": "Job processing failed"}
    if asyncio.get_running_loop().get_debug():
        expect["source_traceback"] = mock.ANY
    exc_handler.assert_called_with(scheduler, expect)


async def test_close_timeout(make_scheduler: _MakeScheduler) -> None:
    s1 = await make_scheduler()
    assert s1.close_timeout == 0.1
    s2 = await make_scheduler(close_timeout=1)
    assert s2.close_timeout == 1


async def test_scheduler_repr(scheduler: Scheduler) -> None:
    async def coro() -> None:
        await asyncio.sleep(1)

    assert repr(scheduler) == "<Scheduler jobs=0>"

    await scheduler.spawn(coro())
    assert repr(scheduler) == "<Scheduler jobs=1>"

    await scheduler.close()
    assert repr(scheduler) == "<Scheduler closed jobs=0>"


async def test_close_jobs(scheduler: Scheduler) -> None:
    async def coro() -> None:
        await asyncio.sleep(1)

    assert not scheduler.closed

    job = await scheduler.spawn(coro())
    await scheduler.close()
    assert job.closed
    assert scheduler.closed
    assert len(scheduler) == 0  # type: ignore[unreachable]
    assert scheduler.active_count == 0
    assert scheduler.pending_count == 0


async def test_exception_handler_api(make_scheduler: _MakeScheduler) -> None:
    s1 = await make_scheduler()
    assert s1.exception_handler is None

    handler = mock.Mock()
    s2 = await make_scheduler(exception_handler=handler)
    assert s2.exception_handler is handler

    with pytest.raises(TypeError):
        await make_scheduler(exception_handler=1)

    s3 = await make_scheduler(exception_handler=None)
    assert s3.exception_handler is None


async def test_exception_handler_default(scheduler: Scheduler) -> None:
    handler = mock.Mock()
    event_loop = asyncio.get_running_loop()
    event_loop.set_exception_handler(handler)
    job = await scheduler.spawn(asyncio.sleep(0))
    d: ExceptionHandlerDict = {
        "message": "msg",
        "job": job,
        "exception": RuntimeError(),
    }
    scheduler.call_exception_handler(d)
    handler.assert_called_with(event_loop, d)


async def test_wait_with_timeout(scheduler: Scheduler) -> None:
    async def coro() -> None:
        await asyncio.sleep(1)

    job = await scheduler.spawn(coro())
    with pytest.raises(TimeoutError):
        await job.wait(timeout=0.01)
    assert job.closed
    assert len(scheduler) == 0


async def test_wait_timeout_closes_queued_job_without_running_it(
    make_scheduler: _MakeScheduler,
) -> None:
    scheduler = await make_scheduler(limit=1)
    release = asyncio.Event()
    queued_started = asyncio.Event()

    async def run_queued() -> None:
        queued_started.set()

    active_job = await scheduler.spawn(release.wait())
    queued_job = await scheduler.spawn(run_queued())
    assert queued_job.pending

    with pytest.raises(TimeoutError):
        await queued_job.wait(timeout=0)

    assert queued_job.closed
    assert queued_job not in scheduler
    assert scheduler.pending_count == 0
    assert active_job.active

    await scheduler.close()
    assert not queued_started.is_set()
    with pytest.raises(asyncio.CancelledError):
        await queued_job.wait()


async def test_timeout_on_closing(make_scheduler: _MakeScheduler) -> None:
    exc_handler = mock.Mock()
    scheduler = await make_scheduler(exception_handler=exc_handler, close_timeout=0.01)
    fut1: asyncio.Future[None] = asyncio.Future()
    fut2: asyncio.Future[None] = asyncio.Future()

    async def coro() -> None:
        try:
            await fut1
        except asyncio.CancelledError:
            await fut2

    job = await scheduler.spawn(coro())
    await asyncio.sleep(0.001)
    await scheduler.close()
    assert job.closed
    assert fut1.cancelled()
    expect = {"message": "Job closing timed out", "job": job, "exception": mock.ANY}
    if asyncio.get_running_loop().get_debug():
        expect["source_traceback"] = mock.ANY
    exc_handler.assert_called_with(scheduler, expect)


async def test_exception_on_closing(make_scheduler: _MakeScheduler) -> None:
    exc_handler = mock.Mock()
    scheduler = await make_scheduler(exception_handler=exc_handler)
    fut: asyncio.Future[None] = asyncio.Future()
    exc = RuntimeError()

    async def coro() -> NoReturn:
        fut.set_result(None)
        raise exc

    job = await scheduler.spawn(coro())
    await fut
    await scheduler.close()
    assert job.closed
    expect = {"message": "Job processing failed", "job": job, "exception": exc}
    if asyncio.get_running_loop().get_debug():
        expect["source_traceback"] = mock.ANY
    exc_handler.assert_called_with(scheduler, expect)


async def test_limit(make_scheduler: _MakeScheduler) -> None:
    s1 = await make_scheduler()
    assert s1.limit == 100
    s2 = await make_scheduler(limit=2)
    assert s2.limit == 2


async def test_pending_limit(make_scheduler: _MakeScheduler) -> None:
    s1 = await make_scheduler()
    assert s1.pending_limit == 10000
    s2 = await make_scheduler(pending_limit=2)
    assert s2.pending_limit == 2


async def test_pending_queue_infinite(make_scheduler: _MakeScheduler) -> None:
    scheduler = await make_scheduler(limit=1)

    async def coro(fut: asyncio.Future[None]) -> None:
        await fut

    fut1: asyncio.Future[None] = asyncio.Future()
    fut2: asyncio.Future[None] = asyncio.Future()
    fut3: asyncio.Future[None] = asyncio.Future()

    await scheduler.spawn(coro(fut1))
    assert scheduler.pending_count == 0

    await scheduler.spawn(coro(fut2))
    assert scheduler.pending_count == 1

    await scheduler.spawn(coro(fut3))
    assert scheduler.pending_count == 2


async def test_pending_queue_limit_wait(make_scheduler: _MakeScheduler) -> None:
    scheduler = await make_scheduler(limit=1, pending_limit=1)

    async def coro(fut: asyncio.Future[None]) -> None:
        await asyncio.sleep(0)
        await fut

    fut1: asyncio.Future[None] = asyncio.Future()
    fut2: asyncio.Future[None] = asyncio.Future()
    fut3: asyncio.Future[None] = asyncio.Future()

    await scheduler.spawn(coro(fut1))
    assert scheduler.active_count == 1
    assert scheduler.pending_count == 0

    await scheduler.spawn(coro(fut2))
    assert scheduler.active_count == 1
    assert scheduler.pending_count == 1

    with pytest.raises(TimeoutError):
        # try to wait for 1 sec to add task to pending queue
        async with asyncio.timeout(1):
            await scheduler.spawn(coro(fut3))

    assert scheduler.active_count == 1
    assert scheduler.pending_count == 1


@pytest.mark.parametrize("close_first_pending", [True, False])
async def test_close_pending_job_keeps_other_jobs_queued(
    make_scheduler: _MakeScheduler, close_first_pending: bool
) -> None:
    scheduler = await make_scheduler(limit=1, pending_limit=2)
    release = asyncio.Event()
    started: list[str] = []

    async def run(name: str) -> None:
        started.append(name)
        await release.wait()

    active_job = await scheduler.spawn(run("active"))
    first_pending = await scheduler.spawn(run("first"))
    second_pending = await scheduler.spawn(run("second"))
    if close_first_pending:
        closed_job, waiting_job = first_pending, second_pending
        waiting_name = "second"
    else:
        closed_job, waiting_job = second_pending, first_pending
        waiting_name = "first"

    await closed_job.close()

    assert active_job.active
    assert waiting_job.pending
    assert closed_job not in scheduler
    assert scheduler.active_count == 1
    assert scheduler.pending_count == 1

    async with asyncio.timeout(1):
        replacement = await scheduler.spawn(run("replacement"))
        assert replacement.pending
        release.set()
        await asyncio.gather(active_job.wait(), waiting_job.wait(), replacement.wait())

    assert started == ["active", waiting_name, "replacement"]
    assert scheduler.active_count == 0
    assert scheduler.pending_count == 0


async def test_close_pending_job_preserves_waiting_spawner_order(
    make_scheduler: _MakeScheduler,
) -> None:
    scheduler = await make_scheduler(limit=1, pending_limit=3)
    release = asyncio.Event()
    admitted: list[str] = []
    started: list[str] = []

    async def run(name: str) -> None:
        started.append(name)
        await release.wait()

    async def submit(name: str) -> Job[None]:
        job = await scheduler.spawn(run(name))
        admitted.append(name)
        return job

    active = await scheduler.spawn(run("active"))
    first = await scheduler.spawn(run("first"))
    cancelled = await scheduler.spawn(run("cancelled"))
    last = await scheduler.spawn(run("last"))
    names = ["a", "b", "c", "d"]
    submitters = [asyncio.create_task(submit(name)) for name in names]
    try:
        await asyncio.sleep(0)
        assert admitted == []
        await cancelled.close()
        assert admitted == ["a"]
        assert started == ["active"]

        release.set()
        async with asyncio.timeout(1):
            queued = await asyncio.gather(*submitters)
            await asyncio.gather(
                *(job.wait() for job in [active, first, last, *queued])
            )

        assert admitted == names
        assert started == ["active", "first", "last", *names]
    finally:
        for submitter in submitters:
            submitter.cancel()
        await asyncio.gather(*submitters, return_exceptions=True)


async def test_waiting_spawn_starts_after_scheduler_becomes_idle(
    make_scheduler: _MakeScheduler,
) -> None:
    scheduler = await make_scheduler(limit=1, pending_limit=1)
    release = asyncio.Event()

    async def result() -> int:
        return 42

    await scheduler.spawn(release.wait())
    cancelled = await scheduler.spawn(release.wait())
    submitter = asyncio.create_task(scheduler.spawn(result()))
    try:
        await asyncio.sleep(0)
        assert not submitter.done()

        release.set()
        await asyncio.sleep(0)
        await cancelled.close()

        async with asyncio.timeout(1):
            job = await submitter
            assert await job.wait() == 42
    finally:
        submitter.cancel()
        await asyncio.gather(submitter, return_exceptions=True)


async def test_close_scheduler_rejects_spawn_waiting_for_capacity(
    make_scheduler: _MakeScheduler,
) -> None:
    scheduler = await make_scheduler(limit=1, pending_limit=1)
    release = asyncio.Event()
    await scheduler.spawn(release.wait())
    await scheduler.spawn(release.wait())
    submitter = asyncio.create_task(scheduler.spawn(release.wait()))
    try:
        await asyncio.sleep(0)
        assert not submitter.done()
        await scheduler.close()
        async with asyncio.timeout(1):
            with pytest.raises(
                RuntimeError, match="Scheduling a new job after closing"
            ):
                await submitter
        assert scheduler.pending_count == 0
    finally:
        submitter.cancel()
        await asyncio.gather(submitter, return_exceptions=True)


async def test_active_count_matches_running_jobs(
    make_scheduler: _MakeScheduler,
) -> None:
    limit = 2
    scheduler = await make_scheduler(limit=limit, pending_limit=0)
    running = 0
    max_running = 0
    gates = [asyncio.Event() for _ in range(8)]

    async def run(gate: asyncio.Event) -> None:
        nonlocal running, max_running
        running += 1
        max_running = max(max_running, running)
        try:
            await gate.wait()
        finally:
            running -= 1

    def check() -> None:
        assert scheduler.active_count == sum(job.active for job in scheduler)
        assert scheduler.active_count <= limit
        assert scheduler.pending_count == sum(job.pending for job in scheduler)

    jobs = [await scheduler.spawn(run(gate)) for gate in gates]
    check()
    # Close pending jobs from the middle and the end of the queue.
    for job in (jobs[3], jobs[7], jobs[5]):
        await job.close()
        check()
    # Finish running jobs one by one; queued ones take their slots.
    for gate in gates:
        gate.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        check()

    async with asyncio.timeout(1):
        await scheduler.wait_and_close()
    assert max_running <= limit
    assert scheduler.active_count == 0
    assert scheduler.pending_count == 0


async def test_scheduler_concurrency_pending_limit(
    make_scheduler: _MakeScheduler,
) -> None:
    scheduler = await make_scheduler(limit=1, pending_limit=1)

    async def coro(fut: asyncio.Future[object]) -> None:
        await fut

    futures: list[asyncio.Future[object]] = [asyncio.Future() for _ in range(3)]
    jobs = []

    async def spawn() -> None:
        for fut in futures:
            jobs.append(await scheduler.spawn(coro(fut)))

    task = asyncio.create_task(spawn())
    await asyncio.sleep(0)

    assert len(scheduler) == 2
    assert scheduler.active_count == 1
    assert scheduler.pending_count == 1

    for fut in futures:
        fut.set_result(None)

    for job in jobs:
        await job.wait()

    await task

    assert len(scheduler) == 0
    assert scheduler.active_count == 0
    assert scheduler.pending_count == 0
    assert all(job.closed for job in jobs)


async def test_scheduler_concurrency_limit(make_scheduler: _MakeScheduler) -> None:
    scheduler = await make_scheduler(limit=1)

    async def coro(fut: asyncio.Future[None]) -> None:
        await fut

    assert scheduler.active_count == 0
    assert scheduler.pending_count == 0

    fut1: asyncio.Future[None] = asyncio.Future()
    job1 = await scheduler.spawn(coro(fut1))

    assert scheduler.active_count == 1
    assert scheduler.pending_count == 0
    assert job1.active

    fut2: asyncio.Future[None] = asyncio.Future()
    job2 = await scheduler.spawn(coro(fut2))

    assert scheduler.active_count == 1
    assert scheduler.pending_count == 1
    assert job2.pending

    fut1.set_result(None)
    await job1.wait()

    assert scheduler.active_count == 1
    assert scheduler.pending_count == 0
    assert job1.closed
    assert job2.active

    fut2.set_result(None)
    await job2.wait()

    assert scheduler.active_count == 0
    assert scheduler.pending_count == 0
    assert job1.closed
    assert job2.closed


async def test_resume_closed_task(make_scheduler: _MakeScheduler) -> None:
    scheduler = await make_scheduler(limit=1)

    async def coro(fut: asyncio.Future[None]) -> None:
        await fut

    assert scheduler.active_count == 0

    fut1: asyncio.Future[None] = asyncio.Future()
    job1 = await scheduler.spawn(coro(fut1))

    assert scheduler.active_count == 1

    fut2: asyncio.Future[None] = asyncio.Future()
    job2 = await scheduler.spawn(coro(fut2))

    assert scheduler.active_count == 1

    await job2.close()
    assert job2.closed
    assert not job2.pending

    fut1.set_result(None)
    await job1.wait()

    assert scheduler.active_count == 0
    assert len(scheduler) == 0


async def test_concurrency_disabled(make_scheduler: _MakeScheduler) -> None:
    fut1: asyncio.Future[None] = asyncio.Future()
    fut2: asyncio.Future[None] = asyncio.Future()

    scheduler = await make_scheduler(limit=None)

    async def coro() -> None:
        fut1.set_result(None)
        await fut2

    job = await scheduler.spawn(coro())
    await fut1
    assert scheduler.active_count == 1

    fut2.set_result(None)
    await job.wait()
    assert scheduler.active_count == 0


async def test_run_after_close(scheduler: Scheduler) -> None:
    async def f() -> None:
        pass

    await scheduler.close()

    coro = f()
    with pytest.raises(RuntimeError):
        await scheduler.spawn(coro)

    with pytest.warns(RuntimeWarning):
        del coro


async def test_shield(scheduler: Scheduler) -> None:
    async def coro() -> str:
        await asyncio.sleep(0)
        return "TEST"

    result = await scheduler.shield(coro())
    assert result == "TEST"
    assert len(scheduler._shields) == 0


async def test_shielded_task_continues(scheduler: Scheduler) -> None:
    completed = False

    async def inner() -> None:
        nonlocal completed
        await asyncio.sleep(0.1)
        completed = True

    async def outer() -> None:
        await scheduler.shield(inner())

    t = asyncio.create_task(outer())
    await asyncio.sleep(0)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t

    assert not completed
    assert len(scheduler._shields) == 1
    await asyncio.sleep(0.11)
    assert completed
    assert len(scheduler._shields) == 0  # type: ignore[unreachable]


async def test_wait_and_close(scheduler: Scheduler) -> None:
    inner_done = outer_done = False

    async def inner() -> None:
        nonlocal inner_done
        await asyncio.sleep(0.1)
        inner_done = True

    async def outer() -> None:
        nonlocal outer_done
        await scheduler.shield(inner())
        await asyncio.sleep(0.1)
        outer_done = True

    await scheduler.spawn(outer())
    await asyncio.sleep(0)
    assert not inner_done and not outer_done
    assert len(scheduler._shields) == 1
    assert len(scheduler._jobs) == 1

    await scheduler.wait_and_close()
    assert inner_done and outer_done  # type: ignore[unreachable]
    assert len(scheduler._shields) == 0  # type: ignore[unreachable]
    assert len(scheduler._jobs) == 0
    assert scheduler.closed


@contextmanager
def _fail_on_drain_spin() -> Iterator[list[int]]:
    """Count gather() calls made by wait_and_close() itself.

    A second call means the drain loop went around without the done callbacks
    of finished jobs/shields running; raise instead of livelocking the test.
    """
    orig_gather = asyncio.gather
    calls = [0]

    def gather(*aws: Any, return_exceptions: bool = False) -> Any:
        if sys._getframe(1).f_code.co_name == "wait_and_close":
            calls[0] += 1
            if calls[0] > 1:
                for aw in aws:
                    if asyncio.iscoroutine(aw):
                        aw.close()
                raise RuntimeError("wait_and_close() did not yield to callbacks")
        return orig_gather(*aws, return_exceptions=return_exceptions)

    with mock.patch("asyncio.gather", gather):
        yield calls


async def test_wait_and_close_finished_shield(scheduler: Scheduler) -> None:
    # Regression test for #623: a shielded future that has finished, but whose
    # _shields.discard callback has not run yet, livelocked wait_and_close().
    event = asyncio.Event()

    async def inner() -> str:
        event.set()  # wakes the test before inner's done callbacks run
        return "ok"

    outer = scheduler.shield(inner())
    await event.wait()
    assert len(scheduler._shields) == 1
    assert all(f.done() for f in scheduler._shields)

    with _fail_on_drain_spin() as calls:
        await scheduler.wait_and_close()

    assert calls == [1]
    assert await outer == "ok"
    assert not scheduler._shields
    assert scheduler.closed


if sys.version_info >= (3, 12):  # eager_task_factory is new in 3.12

    async def test_rejected_spawn_never_runs_eagerly(
        make_scheduler: _MakeScheduler,
    ) -> None:
        scheduler = await make_scheduler(limit=1, pending_limit=1)
        gate = asyncio.Event()
        await scheduler.spawn(gate.wait())
        await scheduler.spawn(gate.wait())
        ran = asyncio.Event()

        async def rejected() -> None:
            ran.set()

        loop = asyncio.get_running_loop()
        previous = loop.get_task_factory()
        loop.set_task_factory(asyncio.eager_task_factory)
        try:
            submitter = asyncio.create_task(scheduler.spawn(rejected()))
            assert not submitter.done()
            await scheduler.close()
            with pytest.raises(
                RuntimeError, match="Scheduling a new job after closing"
            ):
                await submitter
        finally:
            loop.set_task_factory(previous)
        assert not ran.is_set()
        assert scheduler.pending_count == 0

    async def test_wait_and_close_finished_job_eager_tasks(
        scheduler: Scheduler,
    ) -> None:
        # Same livelock as #623, but through _jobs: with an eager task factory the
        # task wrapping job._wait() of a finished job completes synchronously.
        loop = asyncio.get_running_loop()
        event = asyncio.Event()

        async def coro() -> None:
            await asyncio.sleep(0)
            event.set()  # wakes the test before the job's done callback runs

        loop.set_task_factory(asyncio.eager_task_factory)
        try:
            job = await scheduler.spawn(coro())
            await event.wait()
            assert job in scheduler
            assert job._task is not None and job._task.done()

            with _fail_on_drain_spin() as calls:
                await scheduler.wait_and_close()
        finally:
            loop.set_task_factory(None)

        assert calls == [1]
        assert not scheduler._jobs
        assert scheduler.closed


async def test_wait_and_close_timeout(scheduler: Scheduler) -> None:
    inner_done = outer_cancelled = False

    async def inner() -> None:
        nonlocal inner_done
        await asyncio.sleep(0.1)
        inner_done = True

    async def outer() -> None:
        nonlocal outer_cancelled
        await scheduler.shield(inner())
        try:
            await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            outer_cancelled = True

    await scheduler.spawn(outer())
    await asyncio.sleep(0)
    assert not inner_done and not outer_cancelled
    assert len(scheduler._shields) == 1
    assert len(scheduler._jobs) == 1

    await scheduler.wait_and_close(0.2)
    assert inner_done and outer_cancelled  # type: ignore[unreachable]
    assert len(scheduler._shields) == 0  # type: ignore[unreachable]
    assert len(scheduler._jobs) == 0
    assert scheduler.closed


async def test_wait_and_close_timeout_shield() -> None:
    inner_cancelled = outer_cancelled = False

    async def inner() -> None:
        nonlocal inner_cancelled
        try:
            await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            inner_cancelled = True
            raise

    async def outer() -> None:
        nonlocal outer_cancelled
        try:
            await scheduler.shield(inner())
        except asyncio.CancelledError:
            outer_cancelled = True

    async with Scheduler(wait_timeout=0.1) as scheduler:
        await scheduler.spawn(outer())
        await asyncio.sleep(0)
        assert not inner_cancelled and not outer_cancelled
        assert len(scheduler._shields) == 1
        assert len(scheduler._jobs) == 1

    assert inner_cancelled and outer_cancelled  # type: ignore[unreachable]
    assert len(scheduler._shields) == 0  # type: ignore[unreachable]
    assert len(scheduler._jobs) == 0
    assert scheduler.closed


async def test_wait_and_close_spawn(scheduler: Scheduler) -> None:
    another_spawned = another_done = False

    async def another() -> None:
        nonlocal another_done
        await scheduler.shield(asyncio.sleep(0.1))
        another_done = True

    async def coro() -> None:
        nonlocal another_spawned
        await asyncio.sleep(0.1)
        another_spawned = True
        await scheduler.spawn(another())

    await scheduler.spawn(coro())
    await asyncio.sleep(0)

    assert not another_spawned and not another_done
    await scheduler.wait_and_close()
    assert another_spawned and another_done  # type: ignore[unreachable]


async def test_wait_and_close_exception(make_scheduler: _MakeScheduler) -> None:
    exc_handler = mock.Mock()
    scheduler = await make_scheduler(exception_handler=exc_handler)
    exc = RuntimeError()

    async def coro() -> NoReturn:
        await asyncio.sleep(0)
        raise exc

    await scheduler.spawn(coro())
    assert len(scheduler) == 1

    await scheduler.wait_and_close()

    assert len(scheduler) == 0

    expect = {"exception": exc, "job": mock.ANY, "message": "Job processing failed"}
    if asyncio.get_running_loop().get_debug():
        expect["source_traceback"] = mock.ANY
    exc_handler.assert_called_with(scheduler, expect)
