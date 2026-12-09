"""Temporary directories are private and always removed; SIGTERM runs cleanup (issue #6)."""

from __future__ import annotations

import os
import signal
import stat
import sys
import tempfile
import threading
from pathlib import Path

import pytest

from declaude.cleanup import TEMP_PREFIX, Terminated, force_rmtree, private_tempdir, sigterm_raises


@pytest.fixture
def isolated_tmp(tmp_path, monkeypatch) -> Path:
    """Point tempfile at a fresh directory so leftovers are easy to detect."""
    root = tmp_path / "tmp"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


def _leftovers(root: Path) -> list[str]:
    return [p.name for p in root.iterdir() if p.name.startswith(TEMP_PREFIX)]


def _make_readonly_tree(path: Path) -> None:
    objects = path / "objects" / "ab"
    objects.mkdir(parents=True)
    obj = objects / "cdef"
    obj.write_bytes(b"blob")
    obj.chmod(stat.S_IREAD)


def test_tempdir_is_removed_on_success(isolated_tmp):
    with private_tempdir() as path:
        assert path.is_dir()
        assert path.parent == isolated_tmp
        (path / "file").write_text("x")
    assert not path.exists()
    assert _leftovers(isolated_tmp) == []


def test_tempdir_is_removed_on_exception(isolated_tmp):
    with pytest.raises(RuntimeError), private_tempdir() as path:
        (path / "file").write_text("x")
        raise RuntimeError("boom")
    assert _leftovers(isolated_tmp) == []


def test_tempdir_is_removed_on_keyboard_interrupt(isolated_tmp):
    with pytest.raises(KeyboardInterrupt), private_tempdir():
        raise KeyboardInterrupt
    assert _leftovers(isolated_tmp) == []


def test_readonly_files_are_removed(isolated_tmp):
    """Git object files are read-only (and undeletable on Windows unless made writable)."""
    with private_tempdir() as path:
        _make_readonly_tree(path)
    assert _leftovers(isolated_tmp) == []


def test_tempdir_removed_even_if_already_deleted(isolated_tmp):
    with private_tempdir() as path:
        force_rmtree(path)
    assert _leftovers(isolated_tmp) == []


def test_force_rmtree_ignores_missing(tmp_path):
    force_rmtree(tmp_path / "does-not-exist")


def test_force_rmtree_retries_after_making_writable(tmp_path, monkeypatch):
    """Simulate Windows: deleting a read-only file fails until it is made writable."""
    import shutil

    target = tmp_path / "tree"
    _make_readonly_tree(target)
    real_unlink = os.unlink

    def windows_like_unlink(path, *args, **kwargs):
        if not os.access(path, os.W_OK):
            raise PermissionError(13, "Access is denied", str(path))
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", windows_like_unlink)
    monkeypatch.setattr(shutil.os, "unlink", windows_like_unlink)
    force_rmtree(target)
    assert not target.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_tempdir_is_owner_only(isolated_tmp):
    with private_tempdir() as path:
        assert stat.S_IMODE(path.stat().st_mode) == 0o700


@pytest.mark.skipif(not hasattr(signal, "pthread_kill"), reason="needs pthread_kill")
def test_sigterm_becomes_exception_and_cleans_up(isolated_tmp):
    previous = signal.getsignal(signal.SIGTERM)
    with pytest.raises(Terminated), sigterm_raises(), private_tempdir() as path:
        (path / "file").write_text("x")
        signal.pthread_kill(threading.main_thread().ident, signal.SIGTERM)
        # The handler runs at the next bytecode boundary.
        for _ in range(1000):
            pass
    assert _leftovers(isolated_tmp) == []
    assert signal.getsignal(signal.SIGTERM) == previous


def test_terminated_is_not_an_ordinary_exception():
    assert not issubclass(Terminated, Exception)


def test_sigterm_raises_is_noop_off_main_thread():
    errors: list[BaseException] = []

    def worker():
        try:
            with sigterm_raises():
                pass
        except BaseException as exc:  # pragma: no cover - would be a failure
            errors.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()
    assert errors == []
