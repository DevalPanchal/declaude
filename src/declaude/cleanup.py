"""Private temporary directories that are always removed, and SIGTERM handling.

Clones of private repositories are written to disk, so every temporary directory must go
away however the run ends: normal exit, exception, Ctrl+C, or SIGTERM.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import stat
import sys
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path

TEMP_PREFIX = "declaude-"


class Terminated(BaseException):
    """Raised in the main thread when the process receives SIGTERM.

    It derives from ``BaseException`` (like ``KeyboardInterrupt``) so that ordinary
    ``except Exception`` handlers don't swallow it, while ``finally`` blocks and context
    managers still run their cleanup.
    """


def _make_writable(path: str) -> None:
    with contextlib.suppress(OSError):
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD | (stat.S_IEXEC if os.path.isdir(path) else 0))


def _on_rm_error(func, path, _exc) -> None:
    """Retry a failed delete after making the file (and its directory) writable.

    Git marks object files read-only. On Windows a read-only file can't be deleted.
    """
    _make_writable(os.path.dirname(path))
    _make_writable(path)
    func(path)


def force_rmtree(path: str | os.PathLike[str]) -> None:
    """Delete a directory tree, including read-only files. Missing paths are ignored."""
    if not os.path.lexists(path):
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_on_rm_error)
    else:  # pragma: no cover - onerror is deprecated from 3.12 on
        shutil.rmtree(path, onerror=_on_rm_error)


@contextlib.contextmanager
def private_tempdir(prefix: str = TEMP_PREFIX) -> Iterator[Path]:
    """A ``tempfile.TemporaryDirectory`` (mode 0700 on POSIX) that is always deleted.

    Read-only git object files are made writable before deletion, so cleanup also works
    on Windows.
    """
    tmp = tempfile.TemporaryDirectory(prefix=prefix)
    try:
        yield Path(tmp.name)
    finally:
        try:
            force_rmtree(tmp.name)
        finally:
            # Detaches the finalizer; also a last attempt if force_rmtree failed.
            tmp.cleanup()


@contextlib.contextmanager
def sigterm_raises() -> Iterator[None]:
    """Turn SIGTERM into a ``Terminated`` exception for the duration of the block.

    That makes SIGTERM run the same ``finally`` cleanup as Ctrl+C. Only possible from the
    main thread; elsewhere this is a no-op.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def handler(signum, _frame):
        raise Terminated(signum)

    previous = signal.signal(signal.SIGTERM, handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)
