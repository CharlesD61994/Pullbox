"""Coordinate live publication with native work on the single ASGI event loop.

Normal operations can overlap, including nested and detached jobs. Publication
only starts between operations, never upgrades a shared admission, and closes
admission before its first await. The server holds the process lease separately.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterator

    from starlette.types import ASGIApp, Receive, Scope, Send


class LibraryAdmission:
    def __init__(self) -> None:
        self._active = 0
        self._release: asyncio.Event | None = None

    @asynccontextmanager
    async def operation(self) -> AsyncIterator[None]:
        while self._release is not None:
            await self._release.wait()
        self._active += 1
        try:
            yield
        finally:
            self._active -= 1

    async def mutate[T](self, fn: Callable[..., T], /, *args, **kwargs) -> T:
        """A cancelled executor await does not stop the underlying OS operation."""
        async with self.operation():
            return await finish_before_release(asyncio.to_thread(fn, *args, **kwargs))

    @contextmanager
    def try_publish(self) -> Iterator[bool]:
        # No await between the decision and closing admission. Defer the TPB
        # rather than waiting while a job might be starting nested operations.
        if self._active or self._release is not None:
            yield False
            return
        released = self._release = asyncio.Event()
        try:
            yield True
        finally:
            self._release = None
            released.set()


library = LibraryAdmission()


async def finish_before_release[T](operation: Awaitable[T]) -> T:
    """Do not release admission while a cancelled await still has a live writer."""
    work = asyncio.ensure_future(operation)
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        while not work.done():
            try:
                await asyncio.shield(work)
            except asyncio.CancelledError:
                continue
        if not work.cancelled():
            work.exception()
        raise


class LibraryAdmissionMiddleware:
    """Hold admission through commits, file responses and Starlette background tasks."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        # Passive event streams can stay open indefinitely. The interactive
        # search stream, file downloads and all mutations still participate.
        if scope["type"] != "http" or (
            scope["method"] in {"GET", "HEAD"}
            and (
                path in {"/ping", "/health", "/api/v1/activity/stream"}
                or (
                    path.startswith(
                        ("/api/v1/import/", "/api/v1/system/logs/", "/api/v1/utilities/jobs/")
                    )
                    and path.endswith("/stream")
                )
                or path.startswith("/static/")
                or (path.startswith("/api/v1/tpb/") and not path.endswith(("/preview", "/cbz")))
            )
        ):
            await self.app(scope, receive, send)
            return
        async with library.operation():
            await self.app(scope, receive, send)
