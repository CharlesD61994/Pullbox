"""Process-level exclusion for offline TPB conversion.

The normal Docker supervisor and Python server hold shared leases. Offline
conversion holds the exclusive lease. Do not remove the lock file while a
process may hold it. External writers and older images must be stopped by the
operator as well.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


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
