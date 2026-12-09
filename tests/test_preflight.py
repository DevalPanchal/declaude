from __future__ import annotations

import subprocess

import pytest

from declaude import preflight
from declaude.preflight import MIN_GIT_VERSION, PreflightError


def _fake_run(stdout: str = "", returncode: int = 0, stderr: str = ""):
    def run(args, **kwargs):
        assert "shell" not in kwargs or kwargs["shell"] is False
        return subprocess.CompletedProcess(args, returncode, stdout=stdout, stderr=stderr)

    return run


# --- parse_git_version -------------------------------------------------------------


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("git version 2.54.0 (Apple Git-157)\n", (2, 54, 0)),
        ("git version 2.45.1.windows.1\n", (2, 45, 1)),
        ("git version 2.36.0\n", (2, 36, 0)),
        ("git version 2.40\n", (2, 40, 0)),
    ],
)
def test_parse_git_version(output, expected):
    assert preflight.parse_git_version(output) == expected


@pytest.mark.parametrize("output", ["", "hello", "git version x.y.z"])
def test_parse_git_version_rejects_garbage(output):
    with pytest.raises(PreflightError, match="Could not determine"):
        preflight.parse_git_version(output)


# --- find_git / check_git ----------------------------------------------------------


def test_find_git_missing(monkeypatch):
    monkeypatch.setattr(preflight.shutil, "which", lambda name: None)
    with pytest.raises(PreflightError, match="not found on your PATH"):
        preflight.find_git()


def test_check_git_ok(monkeypatch):
    monkeypatch.setattr(preflight.subprocess, "run", _fake_run("git version 2.45.1\n"))
    assert preflight.check_git("/usr/bin/git") == ("/usr/bin/git", (2, 45, 1))


def test_check_git_accepts_exact_minimum(monkeypatch):
    version = ".".join(map(str, MIN_GIT_VERSION))
    monkeypatch.setattr(preflight.subprocess, "run", _fake_run(f"git version {version}\n"))
    assert preflight.check_git("/usr/bin/git")[1] == MIN_GIT_VERSION


def test_check_git_too_old(monkeypatch):
    monkeypatch.setattr(preflight.subprocess, "run", _fake_run("git version 2.30.1\n"))
    with pytest.raises(PreflightError, match=r"2\.30\.1 is too old"):
        preflight.check_git("/usr/bin/git")


def test_check_git_nonzero_exit(monkeypatch):
    monkeypatch.setattr(preflight.subprocess, "run", _fake_run(returncode=1, stderr="boom"))
    with pytest.raises(PreflightError, match="boom"):
        preflight.check_git("/usr/bin/git")


@pytest.mark.parametrize(
    "exc", [FileNotFoundError("no git"), subprocess.TimeoutExpired(["git"], 15)]
)
def test_check_git_cannot_run(monkeypatch, exc):
    def run(*args, **kwargs):
        raise exc

    monkeypatch.setattr(preflight.subprocess, "run", run)
    with pytest.raises(PreflightError, match="Could not run Git"):
        preflight.check_git("/usr/bin/git")


# --- git-filter-repo -----------------------------------------------------------------


def test_check_filter_repo_missing(monkeypatch):
    monkeypatch.setattr(preflight.importlib.util, "find_spec", lambda name: None)
    with pytest.raises(PreflightError, match="git-filter-repo is not installed"):
        preflight.check_filter_repo()


def test_filter_repo_command_uses_current_interpreter():
    import sys

    assert preflight.filter_repo_command() == [sys.executable, "-I", "-m", "git_filter_repo"]


@pytest.mark.integration
def test_filter_repo_command_can_import_declaude_in_isolated_mode(tmp_path):
    """The message callback imports declaude; that must still work under ``-I``."""
    import sys

    result = subprocess.run(
        [sys.executable, "-I", "-c", "import declaude.trailers, git_filter_repo"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        cwd=tmp_path,
    )
    assert result.returncode == 0, result.stderr


# --- integration: real git and real git-filter-repo --------------------------------


@pytest.mark.integration
def test_real_git_passes_preflight():
    git, version = preflight.check_git()
    assert version >= MIN_GIT_VERSION
    assert git


@pytest.mark.integration
def test_real_filter_repo_runs(tmp_path):
    preflight.check_filter_repo()
    result = subprocess.run(
        [*preflight.filter_repo_command(), "--version"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        cwd=tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip()


@pytest.mark.integration
def test_real_filter_repo_runs_inside_bare_repo(tmp_path):
    """git-filter-repo can be driven against a real bare repository from this interpreter."""
    git = preflight.find_git()
    bare = tmp_path / "remote.git"
    subprocess.run([git, "init", "--bare", "--", str(bare)], check=True, capture_output=True)
    result = subprocess.run(
        [*preflight.filter_repo_command(), "--version"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        cwd=bare,
    )
    assert result.returncode == 0, result.stderr
