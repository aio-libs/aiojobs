"""Jobs scheduler for managing background task (asyncio).

The library gives controlled way for scheduling background tasks for
asyncio applications.

"""

import warnings
from importlib.metadata import version

from ._job import Job
from ._scheduler import ExceptionHandler, ExceptionHandlerDict, Scheduler

__version__ = version("aiojobs")


async def create_scheduler(
    *,
    close_timeout: float | None = 0.1,
    limit: int | None = 100,
    pending_limit: int = 10000,
    exception_handler: ExceptionHandler | None = None,
) -> Scheduler:
    warnings.warn("Scheduler can now be instantiated directly.", DeprecationWarning)

    if exception_handler is not None and not callable(exception_handler):
        raise TypeError(
            f"A callable object or None is expected, got {exception_handler!r}"
        )
    return Scheduler(
        close_timeout=close_timeout,
        limit=limit,
        pending_limit=pending_limit,
        exception_handler=exception_handler,
    )


__all__ = (
    "ExceptionHandler",
    "ExceptionHandlerDict",
    "Job",
    "Scheduler",
    "create_scheduler",
)
