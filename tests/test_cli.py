from __future__ import annotations

import logging
import subprocess
import sys
from typing import ClassVar

import pytest

from conftest import FAKE_TOKEN
from declaude import __version__, cli
from declaude.auth import REDACTED, AuthError, RedactingFilter, ResolvedToken
from declaude.cleanup import Terminated
from declaude.github_api import (
    GitHubAuthError,
    GitHubError,
    NotFoundError,
    Repo,
    RepoListing,
    TokenInfo,
)
from declaude.preflight import PreflightError

LOGIN = "octo"


def make_repo(name: str, *, private: bool = False) -> Repo:
    return Repo(
        name=name,
        owner=LOGIN,
        clone_url=f"https://github.com/{LOGIN}/{name}.git",
        private=private,
        fork=False,
        archived=False,
        default_branch="main",
        size_kb=1,
    )


class FakeClient:
    """Stands in for GitHubClient; records what the CLI asked for."""

    instances: ClassVar[list[FakeClient]] = []
    token_info = TokenInfo(login=LOGIN, scopes=None)
    listing = RepoListing(repos=[make_repo("app")], skipped=[("old", "archived")])
    check_error: Exception | None = None
    list_error: Exception | None = None

    def __init__(self, token: str) -> None:
        self.token = token
        self.closed = False
        self.calls: list[tuple] = []
        FakeClient.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self.closed = True

    def check_token(self):
        if self.check_error:
            raise self.check_error
        return self.token_info

    def list_owned_repos(self, login, *, public_only=False):
        self.calls.append(("list", login, public_only))
        if self.list_error:
            raise self.list_error
        return self.listing

    def get_repo(self, login, name, *, public_only=False):
        self.calls.append(("get", login, name, public_only))
        if self.list_error:
            raise self.list_error
        return make_repo(name)


@pytest.fixture
def fake_env(monkeypatch):
    """No real git, gh or network: preflight passes, a fixed token, a fake client."""
    FakeClient.instances = []
    monkeypatch.setattr(FakeClient, "check_error", None)
    monkeypatch.setattr(FakeClient, "list_error", None)
    monkeypatch.setattr(FakeClient, "token_info", TokenInfo(login=LOGIN, scopes=None))
    monkeypatch.setattr(cli, "run_preflight", lambda: "/usr/bin/git")
    monkeypatch.setattr(cli, "resolve_token", lambda flag=None: ResolvedToken(FAKE_TOKEN, "test"))
    monkeypatch.setattr(cli, "GitHubClient", FakeClient)
    return FakeClient


# --- flags -----------------------------------------------------------------------------


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--version"])
    assert excinfo.value.code == 0
    assert capsys.readouterr().out.strip() == f"declaude {__version__}"


def test_all_documented_flags_parse():
    args = cli.build_parser().parse_args(
        ["--dry-run", "--repo", "app", "--public-only", "--token", "t", "-y", "--pattern", "x"]
    )
    assert (args.dry_run, args.repo, args.public_only, args.token, args.yes, args.pattern) == (
        True,
        "app",
        True,
        "t",
        True,
        "x",
    )


def test_unknown_flag_is_a_usage_error():
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--frobnicate"])
    assert excinfo.value.code == cli.EXIT_USAGE


def test_dry_run_wins_over_yes(fake_env, monkeypatch):
    seen = {}

    def fake_run(args):
        seen["yes"] = args.yes
        return cli.EXIT_OK

    monkeypatch.setattr(cli, "run", fake_run)
    assert cli.main(["--dry-run", "--yes"]) == cli.EXIT_OK
    assert seen["yes"] is False


# --- exit code 2: usage, preflight and auth problems, before anything is cloned --------


def test_preflight_failure_exits_with_usage_code(monkeypatch, capsys):
    def fail():
        raise PreflightError("Git was not found on your PATH.")

    monkeypatch.setattr(cli, "run_preflight", fail)
    assert cli.main([]) == cli.EXIT_USAGE
    assert "Git was not found" in capsys.readouterr().err


@pytest.mark.parametrize("pattern", [".*", "(unclosed"])
def test_bad_pattern_is_a_usage_error(fake_env, pattern, capsys):
    assert cli.main(["--pattern", pattern]) == cli.EXIT_USAGE
    assert "error:" in capsys.readouterr().err
    assert fake_env.instances == []  # Rejected before the token is even looked up.


@pytest.mark.parametrize("name", ["-rf", "..", "a/b", "x y"])
def test_bad_repo_name_is_a_usage_error(fake_env, name, capsys):
    assert cli.main([f"--repo={name}"]) == cli.EXIT_USAGE
    assert "Invalid repository name" in capsys.readouterr().err


def test_missing_token_is_a_usage_error(fake_env, monkeypatch, capsys):
    def no_token(flag=None):
        raise AuthError("No GitHub token found.")

    monkeypatch.setattr(cli, "resolve_token", no_token)
    assert cli.main([]) == cli.EXIT_USAGE
    assert "No GitHub token found" in capsys.readouterr().err


def test_rejected_token_is_a_usage_error_and_client_closed(fake_env, monkeypatch, capsys):
    monkeypatch.setattr(FakeClient, "check_error", GitHubAuthError("GitHub rejected the token"))
    assert cli.main([]) == cli.EXIT_USAGE
    assert "rejected the token" in capsys.readouterr().err
    assert fake_env.instances[0].closed


def test_network_error_checking_token_exits_1(fake_env, monkeypatch, capsys):
    monkeypatch.setattr(FakeClient, "check_error", GitHubError("Could not reach GitHub"))
    assert cli.main([]) == cli.EXIT_FAILURE


def test_missing_repo_exits_1(fake_env, monkeypatch, capsys):
    monkeypatch.setattr(FakeClient, "list_error", NotFoundError("Repository octo/x not found"))
    assert cli.main(["--repo", "x"]) == cli.EXIT_FAILURE
    assert "not found" in capsys.readouterr().err


# --- listing ---------------------------------------------------------------------------


def test_lists_all_repos(fake_env):
    cli.main(["--dry-run"])
    assert fake_env.instances[0].calls == [("list", LOGIN, False)]
    assert fake_env.instances[0].closed


def test_single_repo(fake_env):
    cli.main(["--dry-run", "--repo", "app", "--public-only"])
    assert fake_env.instances[0].calls == [("get", LOGIN, "app", True)]


def test_public_repo_scope_implies_public_only(fake_env, monkeypatch, capsys):
    monkeypatch.setattr(
        FakeClient, "token_info", TokenInfo(login=LOGIN, scopes=frozenset({"public_repo"}))
    )
    cli.main(["--dry-run"])
    assert fake_env.instances[0].calls == [("list", LOGIN, True)]
    assert "private repositories are skipped" in capsys.readouterr().err


# --- interrupts, unexpected errors, redaction ------------------------------------------


@pytest.mark.parametrize(
    ("exc", "code"),
    [(KeyboardInterrupt(), cli.EXIT_INTERRUPTED), (Terminated(15), cli.EXIT_TERMINATED)],
)
def test_interrupts(monkeypatch, exc, code):
    def boom(args):
        raise exc

    monkeypatch.setattr(cli, "run", boom)
    assert cli.main([]) == code


def test_unexpected_error_is_redacted_without_traceback(fake_env, monkeypatch, capsys):
    from declaude.auth import REDACTOR

    REDACTOR.add_token(FAKE_TOKEN)

    def boom(args):
        raise ValueError(f"bad thing with {FAKE_TOKEN}")

    monkeypatch.setattr(cli, "run", boom)
    assert cli.main([]) == cli.EXIT_FAILURE
    err = capsys.readouterr().err
    assert FAKE_TOKEN not in err
    assert REDACTED in err
    assert "Traceback" not in err


def test_log_records_are_redacted(capsys):
    from declaude.auth import REDACTOR

    REDACTOR.add_token(FAKE_TOKEN)
    cli.install_log_redaction()
    cli.install_log_redaction()  # Idempotent: one handler only.
    logger = logging.getLogger("declaude")
    ours = [h for h in logger.handlers if any(isinstance(f, RedactingFilter) for f in h.filters)]
    assert len(ours) == 1
    logger.warning("token is %s", FAKE_TOKEN)
    err = capsys.readouterr().err
    assert FAKE_TOKEN not in err
    assert REDACTED in err


@pytest.mark.integration
def test_module_entry_point_runs():
    result = subprocess.run(
        [sys.executable, "-m", "declaude", "--version"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert __version__ in result.stdout
