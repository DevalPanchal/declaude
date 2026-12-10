"""Integration tests: the environment from ``git_env`` against real git and bare repos."""

from __future__ import annotations

import base64
import os
import subprocess
from pathlib import Path

import pytest

from conftest import FAKE_TOKEN
from declaude.auth import basic_auth_header, git_env
from declaude.preflight import find_git

pytestmark = pytest.mark.integration

IDENTITY = {
    "GIT_AUTHOR_NAME": "Test Author",
    "GIT_AUTHOR_EMAIL": "author@example.com",
    "GIT_COMMITTER_NAME": "Test Author",
    "GIT_COMMITTER_EMAIL": "author@example.com",
}


@pytest.fixture(scope="module")
def git() -> str:
    return find_git()


def run(git: str, args: list[str], env: dict[str, str], cwd: Path | None = None):
    return subprocess.run(
        [git, *args], env=env, cwd=cwd, capture_output=True, text=True, timeout=60, check=False
    )


@pytest.fixture
def remote(git: str, tmp_path: Path) -> Path:
    """A bare 'remote' repository with one commit on main."""
    setup_env = {**git_env(None, allow_local_paths=True), **IDENTITY}
    work = tmp_path / "work"
    bare = tmp_path / "remote.git"
    assert run(git, ["init", "-q", "-b", "main", "--", str(work)], setup_env).returncode == 0
    (work / "README").write_text("hello\n")
    assert run(git, ["add", "README"], setup_env, cwd=work).returncode == 0
    assert run(git, ["commit", "-q", "-m", "first"], setup_env, cwd=work).returncode == 0
    result = run(git, ["clone", "-q", "--bare", "--", str(work), str(bare)], setup_env)
    assert result.returncode == 0, result.stderr
    return bare


def _all_bytes_under(path: Path) -> bytes:
    return b"".join(p.read_bytes() for p in path.rglob("*") if p.is_file())


def test_token_reaches_git_through_env_and_never_touches_disk(git, remote, tmp_path):
    env = git_env(FAKE_TOKEN, allow_local_paths=True)
    clone = tmp_path / "clone.git"
    result = run(git, ["clone", "-q", "--bare", "--", str(remote), str(clone)], env)
    assert result.returncode == 0, result.stderr

    # git sees the header for github.com URLs...
    seen = run(
        git,
        ["config", "--get-urlmatch", "http.extraheader", "https://github.com/octo/app.git"],
        env,
        cwd=clone,
    )
    assert seen.stdout.strip() == basic_auth_header(FAKE_TOKEN)

    # ...and it comes from the environment ("command line" scope), not a config file.
    origin = run(
        git,
        ["config", "--show-scope", "--get-all", "http.https://github.com/.extraheader"],
        env,
        cwd=clone,
    )
    assert origin.stdout.startswith("command\t"), origin.stdout

    # Nothing written by the clone contains the token in any form.
    encoded = base64.b64encode(f"x-access-token:{FAKE_TOKEN}".encode())
    on_disk = _all_bytes_under(clone)
    assert FAKE_TOKEN.encode() not in on_disk
    assert encoded not in on_disk


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com.evil.example/octo/app.git",
        "https://evil.example/github.com/octo/app.git",
        "http://github.com/octo/app.git",
    ],
)
def test_header_is_not_sent_to_other_hosts(git, remote, url):
    env = git_env(FAKE_TOKEN, allow_local_paths=True)
    result = run(git, ["config", "--get-urlmatch", "http.extraheader", url], env, cwd=remote)
    assert result.returncode == 1
    assert result.stdout == ""


def test_users_global_config_is_ignored(git, remote, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(
        "[credential]\n\thelper = store\n"
        '[url "ssh://git@evil.example/"]\n\tinsteadOf = https://github.com/\n'
        "[core]\n\thooksPath = /tmp/evil-hooks\n"
        "[http]\n\tsslVerify = false\n"
    )
    base = {**os.environ, "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config")}
    for key in [k for k in base if k.upper().startswith("GIT_")]:
        del base[key]

    # Sanity check: without declaude's environment, git does read that file.
    plain = run(git, ["config", "--global", "--get", "credential.helper"], base)
    assert plain.stdout.strip() == "store"

    env = git_env(FAKE_TOKEN, base_env=base)
    helpers = run(git, ["config", "--get-all", "credential.helper"], env, cwd=remote)
    assert "store" not in helpers.stdout
    assert run(git, ["config", "--get-regexp", r"^url\."], env, cwd=remote).returncode == 1
    assert run(git, ["config", "--get", "core.hooksPath"], env, cwd=remote).returncode == 1
    ssl = run(git, ["config", "--get", "http.sslVerify"], env, cwd=remote)
    assert ssl.stdout.strip() == "true"


def test_inherited_git_variables_cannot_redirect_git(git, remote, tmp_path):
    base = {
        **os.environ,
        "GIT_DIR": str(tmp_path / "not-a-repo"),
        "GIT_CONFIG_PARAMETERS": "'http.sslverify'='false'",
    }
    env = git_env(None, base_env=base)
    git_dir = run(git, ["rev-parse", "--absolute-git-dir"], env, cwd=remote)
    assert git_dir.returncode == 0, git_dir.stderr
    assert Path(git_dir.stdout.strip()).resolve() == remote.resolve()
    ssl = run(git, ["config", "--get", "http.sslVerify"], env, cwd=remote)
    assert ssl.stdout.strip() == "true"


def test_local_paths_are_refused_by_default(git, remote, tmp_path):
    env = git_env(FAKE_TOKEN)
    result = run(git, ["clone", "-q", "--bare", "--", str(remote), str(tmp_path / "c")], env)
    assert result.returncode != 0
    assert "not allowed" in result.stderr


@pytest.mark.parametrize("allow_local_paths", [False, True])
@pytest.mark.parametrize(
    ("url", "transport"),
    [
        # Plain git allows ssh and git:// by default; declaude's config must refuse them
        # before any connection is attempted (port 1 is never contacted).
        ("ssh://127.0.0.1:1/octo/app.git", "ssh"),
        ("git://127.0.0.1:1/octo/app.git", "git"),
        ("ext::sh -c touch% {marker}", "ext"),
    ],
)
def test_only_https_transport_is_allowed(git, tmp_path, allow_local_paths, url, transport):
    marker = tmp_path / "pwned"
    env = git_env(FAKE_TOKEN, allow_local_paths=allow_local_paths)
    result = run(git, ["ls-remote", "--", url.format(marker=marker)], env, cwd=tmp_path)
    assert result.returncode != 0
    assert f"transport '{transport}' not allowed" in result.stderr
    assert not marker.exists()


def test_devnull_global_config_is_accepted_by_git(git, remote):
    """GIT_CONFIG_GLOBAL is os.devnull ('/dev/null', or 'nul' on Windows); git must accept it."""
    env = git_env(None, allow_local_paths=True)
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull
    result = run(git, ["config", "--global", "--list"], env, cwd=remote)
    assert result.returncode in (0, 1), result.stderr  # 1 = empty, never a fatal error
    assert "fatal" not in result.stderr.lower()
    assert result.stdout == ""
    # And normal commands work with it.
    assert run(git, ["rev-parse", "--is-bare-repository"], env, cwd=remote).stdout.strip() == "true"
