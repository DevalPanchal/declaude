"""Parallel scanning (issue #12)."""

from __future__ import annotations

import subprocess
import threading
import time

import pytest

from declaude import cli
from declaude.github_api import Repo
from declaude.rewriter import ScanResult


def repo(name: str, url: str | None = None) -> Repo:
    return Repo(
        name, "octo", url or f"https://github.com/octo/{name}.git", False, False, False, "main", 1
    )


@pytest.mark.parametrize(
    ("repos", "cpus", "expected"),
    [
        (100, 2, 4),  # at least 4, even on a small machine
        (100, 6, 6),
        (100, 64, 8),  # at most 8
        (2, 64, 2),  # never more than there are repositories
        (0, 8, 1),
    ],
)
def test_scan_workers(repos, cpus, expected):
    assert cli.scan_workers(repos, cpus) == expected


def test_results_keep_input_order_and_run_concurrently():
    repos = [repo(f"r{i}") for i in range(8)]
    barrier = threading.Barrier(4, timeout=10)  # Fails unless 4 scans overlap.
    lock = threading.Lock()
    active = peak = 0

    def scan_one(r: Repo) -> ScanResult:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            if int(r.name[1:]) < 4:
                barrier.wait()
            time.sleep(0.01)
            return ScanResult(r.name, matching=int(r.name[1:]), total=10)
        finally:
            with lock:
                active -= 1

    results = cli.scan_in_parallel(repos, scan_one, workers=4)
    assert [r.name for r in results] == [r.name for r in repos]
    assert [r.matching for r in results] == list(range(8))
    assert peak == 4  # Concurrent, but never more than the worker limit.


def test_progress_callback_runs_on_the_main_thread_once_per_repo():
    repos = [repo(f"r{i}") for i in range(6)]
    seen: list[tuple[str, bool]] = []

    def on_done(result: ScanResult) -> None:
        seen.append((result.name, threading.current_thread() is threading.main_thread()))

    cli.scan_in_parallel(repos, lambda r: ScanResult(r.name), workers=4, on_done=on_done)
    assert sorted(name for name, _ in seen) == sorted(r.name for r in repos)
    assert all(on_main for _, on_main in seen)


def test_a_failing_scan_becomes_an_error_result():
    def scan_one(r: Repo) -> ScanResult:
        if r.name == "bad":
            raise RuntimeError("worker blew up")
        return ScanResult(r.name, matching=1, total=1)

    results = cli.scan_in_parallel([repo("ok"), repo("bad"), repo("ok2")], scan_one, workers=4)
    assert [r.error for r in results] == [None, "RuntimeError: worker blew up", None]
    assert results[0].affected and results[2].affected


def test_interrupt_cancels_queued_scans():
    started: list[str] = []
    gate = threading.Event()

    def scan_one(r: Repo) -> ScanResult:
        started.append(r.name)
        if r.name != "r0":
            gate.wait(5)  # Stay busy until after the interrupt.
        return ScanResult(r.name)

    def interrupt(result: ScanResult) -> None:
        raise KeyboardInterrupt

    repos = [repo(f"r{i}") for i in range(20)]
    try:
        with pytest.raises(KeyboardInterrupt):
            cli.scan_in_parallel(repos, scan_one, workers=2, on_done=interrupt)
    finally:
        gate.set()
    time.sleep(0.2)
    # r0, plus at most the scans already running when Ctrl+C arrived; the rest were
    # cancelled before they started.
    assert len(started) <= 3


@pytest.mark.integration
def test_real_parallel_scan_of_local_repos(tmp_path, monkeypatch):
    """Several real bare repos scanned concurrently with real git."""
    import tempfile

    from declaude.auth import git_env
    from declaude.cleanup import TEMP_PREFIX
    from declaude.preflight import find_git
    from declaude.rewriter import Git, scan_repo
    from declaude.trailers import compile_pattern

    temp_root = tmp_path / "tmp"
    temp_root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp_root))
    git_path = find_git()
    env = {
        **git_env(None, allow_local_paths=True),
        "GIT_AUTHOR_NAME": "A",
        "GIT_AUTHOR_EMAIL": "a@example.com",
        "GIT_COMMITTER_NAME": "A",
        "GIT_COMMITTER_EMAIL": "a@example.com",
    }

    def g(*args, cwd):
        subprocess.run([git_path, *args], cwd=cwd, env=env, check=True, capture_output=True)

    repos = []
    for i in range(6):
        work, bare = tmp_path / f"w{i}", tmp_path / f"r{i}.git"
        g("init", "-q", "-b", "main", "--", str(work), cwd=tmp_path)
        g("commit", "-q", "--allow-empty", "-m", "Start", cwd=work)
        for n in range(i):
            msg = f"Change {n}\n\nCo-Authored-By: Claude <noreply@anthropic.com>"
            g("commit", "-q", "--allow-empty", "-m", msg, cwd=work)
        g("clone", "-q", "--bare", "--", str(work), str(bare), cwd=tmp_path)
        repos.append(repo(f"r{i}", str(bare)))
    repos.append(repo("missing", str(tmp_path / "missing.git")))

    git = Git.for_token(git_path, None, allow_local_paths=True)
    pattern = compile_pattern()
    results = cli.scan_in_parallel(
        repos, lambda r: scan_repo(git, r.clone_url, r.name, pattern), workers=4
    )
    assert [r.matching for r in results[:6]] == list(range(6))
    assert [r.total for r in results[:6]] == [i + 1 for i in range(6)]
    assert results[6].error
    assert [p for p in temp_root.iterdir() if p.name.startswith(TEMP_PREFIX)] == []
