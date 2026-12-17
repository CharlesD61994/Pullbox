"""Process-level exclusion for offline TPB conversion.

Online and offline writers require an exclusive server lease. Never remove an
active lock file. Stop external writers and older images before conversion.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@contextmanager
def runtime_lease(data_dir: Path, *, exclusive: bool = False) -> Iterator[None]:
    try:
        import fcntl
    except ImportError:
        if exclusive:
            raise RuntimeError("Exclusive TPB maintenance requires a POSIX host") from None
        yield
        return
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / ".tpb-runtime.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(
                "Pullbox or TPB maintenance is active. Stop the application before conversion."
            ) from None
        yield
    finally:
        os.close(fd)


_online_dir: Path | None = None


def online_available(settings) -> bool:
    return _online_dir is not None and _online_dir == settings.data_dir


@contextmanager
def serving(settings) -> Iterator[None]:
    """Only the standard single-worker server can enable online transfers."""
    global _online_dir
    local = os.name == "posix" and settings.db_url.startswith("sqlite+aiosqlite:////")
    with runtime_lease(settings.data_dir, exclusive=local):
        _online_dir = settings.data_dir if local else None
        try:
            yield
        finally:
            _online_dir = None
