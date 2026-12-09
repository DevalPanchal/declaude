"""Startup checks: a recent enough ``git`` on PATH and an importable ``git-filter-repo``."""

from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
import sys

# git-filter-repo's current releases document git >= 2.36. That release also provides
# GIT_CONFIG_COUNT (2.31) and GIT_CONFIG_GLOBAL (2.32), which declaude relies on to pass
# credentials and isolate the user's global config without touching .git/config.
MIN_GIT_VERSION: tuple[int, int, int] = (2, 36, 0)

GIT_VERSION_TIMEOUT_SECONDS = 15

_GIT_INSTALL_HELP = (
    "Install Git 2.36 or newer and make sure it is on your PATH:\n"
    "  macOS:   brew install git   (or: xcode-select --install)\n"
    "  Linux:   use your package manager, e.g. sudo apt install git\n"
    "  Windows: https://git-scm.com/download/win"
)

_FILTER_REPO_INSTALL_HELP = (
    "git-filter-repo is installed together with declaude. Reinstall declaude, e.g.:\n"
    "  pipx reinstall declaude\n"
    "  uvx --refresh declaude"
)

_VERSION_RE = re.compile(r"git version (\d+)\.(\d+)(?:\.(\d+))?")


class PreflightError(RuntimeError):
    """The local environment can't run declaude; the message says how to fix it."""


def parse_git_version(output: str) -> tuple[int, int, int]:
    """Parse ``git --version`` output such as ``git version 2.45.1.windows.1``."""
    match = _VERSION_RE.search(output)
    if not match:
        raise PreflightError(f"Could not determine the Git version from: {output.strip()!r}")
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch or 0)


def find_git() -> str:
    """Return the absolute path of ``git`` on PATH."""
    git = shutil.which("git")
    if git is None:
        raise PreflightError(f"Git was not found on your PATH.\n{_GIT_INSTALL_HELP}")
    return git


def check_git(git: str | None = None) -> tuple[str, tuple[int, int, int]]:
    """Verify Git is present and new enough. Returns ``(git_path, version)``."""
    git = git or find_git()
    try:
        result = subprocess.run(
            [git, "--version"],
            capture_output=True,
            text=True,
            timeout=GIT_VERSION_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PreflightError(f"Could not run Git ({exc}).\n{_GIT_INSTALL_HELP}") from exc
    if result.returncode != 0:
        raise PreflightError(f"`git --version` failed: {result.stderr.strip()}")

    version = parse_git_version(result.stdout)
    if version < MIN_GIT_VERSION:
        found = ".".join(map(str, version))
        needed = ".".join(map(str, MIN_GIT_VERSION))
        raise PreflightError(
            f"Git {found} is too old; declaude needs {needed}+.\n{_GIT_INSTALL_HELP}"
        )
    return git, version


def check_filter_repo() -> None:
    """Verify the ``git_filter_repo`` module is importable by this interpreter."""
    if importlib.util.find_spec("git_filter_repo") is None:
        raise PreflightError(f"git-filter-repo is not installed.\n{_FILTER_REPO_INSTALL_HELP}")


def filter_repo_command() -> list[str]:
    """Command prefix that runs the pinned git-filter-repo with *this* interpreter.

    Running it as a module (rather than whatever ``git-filter-repo`` is first on PATH)
    guarantees the version we depend on, works on Windows without a ``python3`` shim, and
    lets the message callback import ``declaude`` from the same environment.

    ``-I`` (isolated mode) keeps the current directory, ``PYTHONPATH`` and the user
    site-packages off ``sys.path``, so the callback's ``import declaude`` can't pick up a
    look-alike module from the repository being rewritten or the environment.
    """
    return [sys.executable, "-I", "-m", "git_filter_repo"]


def run_preflight() -> str:
    """Run every startup check. Returns the absolute path of ``git``."""
    git, _version = check_git()
    check_filter_repo()
    return git
