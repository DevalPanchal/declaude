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
from declaude.rewriter import RewriteResult, ScanResult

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
    monkeypatch.setattr(FakeClient, "listing", RepoListing(repos=[make_repo("app")]))
    SCANS.clear()
    monkeypatch.setattr(cli, "scan_repo", fake_scan)
    monkeypatch.setattr(cli, "is_interactive", lambda: True)
    REWRITES.clear()
    REWRITE_CALLS.clear()
    monkeypatch.setattr(cli, "rewrite_repo", fake_rewrite)
    monkeypatch.setattr(cli, "prompt_select", unexpected_prompt)
    monkeypatch.setattr(cli, "prompt_confirm", unexpected_prompt)
    return FakeClient


# Rewrite outcome per repository name for fake_rewrite: a RewriteResult or an exception.
REWRITES: dict[str, object] = {}
REWRITE_CALLS: list[str] = []


def fake_rewrite(git, url, name, pattern=None, **kwargs) -> RewriteResult:
    REWRITE_CALLS.append(name)
    outcome = REWRITES.get(name)
    if isinstance(outcome, BaseException):
        raise outcome
    return outcome or RewriteResult(name, "pushed", commits_rewritten=2, refs_updated=1)


def unexpected_prompt(*args, **kwargs):
    raise AssertionError("an interactive prompt was shown")


# Scan result per repository name for fake_scan; unknown names have no matches.
SCANS: dict[str, ScanResult] = {}


def fake_scan(git, url, name, pattern, **kwargs) -> ScanResult:
    return SCANS.get(name, ScanResult(name=name, total=3))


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
    assert cli.main(["--dry-run"]) == cli.EXIT_USAGE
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


# --- scan and dry-run report (#9) ------------------------------------------------------


def affected(name: str, n: int = 2, samples=("Add parser", "Fix bug")) -> ScanResult:
    return ScanResult(name=name, matching=n, total=10, samples=list(samples))


def test_dry_run_reports_affected_repos(fake_env, monkeypatch, capsys):
    monkeypatch.setattr(
        FakeClient,
        "listing",
        RepoListing(
            repos=[make_repo("app"), make_repo("secret", private=True), make_repo("clean")],
            skipped=[("forked", "fork"), ("old", "archived"), ("bad", "invalid: odd URL")],
        ),
    )
    SCANS["app"] = affected("app")
    SCANS["secret"] = affected("secret", 1, ["Tweak"])
    assert cli.main(["--dry-run"]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "app" in out and "secret" in out
    assert "public" in out and "private" in out
    assert "2 of 10" in out and "1 of 10" in out
    assert "Add parser" in out and "Tweak" in out
    assert "3 matching commit(s) in 2 repository(ies)" in out
    assert "forks (1): forked" in out
    assert "archived (1): old" in out
    assert "bad: invalid: odd URL" in out
    assert "nothing was changed" in out


def test_nothing_found_is_exit_0(fake_env, capsys):
    assert cli.main(["--dry-run"]) == cli.EXIT_OK
    assert "No matching commits found" in capsys.readouterr().out


def test_nothing_found_without_dry_run_is_exit_0(fake_env, capsys):
    assert cli.main(["--yes"]) == cli.EXIT_OK


def test_scan_failure_is_reported_and_exit_1(fake_env, monkeypatch, capsys):
    monkeypatch.setattr(
        FakeClient, "listing", RepoListing(repos=[make_repo("app"), make_repo("broken")])
    )
    SCANS["app"] = affected("app")
    SCANS["broken"] = ScanResult(name="broken", error="network error: timed out")
    assert cli.main(["--dry-run"]) == cli.EXIT_FAILURE
    out = capsys.readouterr().out
    assert "Add parser" in out  # The other repository was still reported.
    assert "broken: network error: timed out" in out


def test_commit_subjects_cannot_inject_markup_or_escapes(fake_env, capsys):
    SCANS["app"] = affected(
        "app",
        1,
        ["[bold red]fake[/] \x1b]8;;http://evil\x07link\x1b]8;;\x07 \x1b[2Jclear‮"],
    )
    cli.main(["--dry-run"])
    out = capsys.readouterr().out
    assert "[bold red]fake[/]" in out  # Shown literally, not interpreted.
    assert "\x1b" not in out
    assert "‮" not in out
    assert "evil" not in out


@pytest.mark.integration
def test_dry_run_end_to_end_with_real_git(fake_env, monkeypatch, tmp_path, capsys):
    """Real scan (real git, local bare repo) through the CLI; only the API is faked."""
    from declaude.auth import git_env
    from declaude.preflight import find_git
    from declaude.rewriter import Git, scan_repo

    git_path = find_git()
    env = {
        **git_env(None, allow_local_paths=True),
        "GIT_AUTHOR_NAME": "A",
        "GIT_AUTHOR_EMAIL": "a@example.com",
        "GIT_COMMITTER_NAME": "A",
        "GIT_COMMITTER_EMAIL": "a@example.com",
    }
    work, bare = tmp_path / "work", tmp_path / "app.git"

    def g(*args, cwd=work):
        subprocess.run([git_path, *args], cwd=cwd, env=env, check=True, capture_output=True)

    g("init", "-q", "-b", "main", "--", str(work), cwd=tmp_path)
    g("commit", "-q", "--allow-empty", "-m", "Start")
    g(
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "Add thing\n\nCo-Authored-By: Claude <noreply@anthropic.com>",
    )
    g("clone", "-q", "--bare", "--", str(work), str(bare), cwd=tmp_path)

    local = Repo(**{**make_repo("app").__dict__, "clone_url": str(bare)})
    monkeypatch.setattr(FakeClient, "listing", RepoListing(repos=[local]))
    monkeypatch.setattr(cli, "scan_repo", scan_repo)
    monkeypatch.setattr(cli, "run_preflight", lambda: git_path)
    monkeypatch.setattr(
        cli, "make_git", lambda session: Git.for_token(git_path, None, allow_local_paths=True)
    )
    assert cli.main(["--dry-run"]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "Add thing" in out
    assert "1 of 2" in out


# --- picking and confirming (#10) ------------------------------------------------------


@pytest.fixture
def two_affected(fake_env, monkeypatch):
    monkeypatch.setattr(
        FakeClient, "listing", RepoListing(repos=[make_repo("app"), make_repo("site")])
    )
    SCANS["app"] = affected("app", 2)
    SCANS["site"] = affected("site", 5)
    return fake_env


def test_no_tty_without_yes_is_refused_before_anything_runs(fake_env, monkeypatch, capsys):
    monkeypatch.setattr(cli, "is_interactive", lambda: False)
    assert cli.main([]) == cli.EXIT_USAGE
    err = capsys.readouterr().err
    assert "--yes" in err and "--dry-run" in err
    assert fake_env.instances == []  # Not even the token was checked.


@pytest.mark.parametrize("flags", [["--dry-run"], ["--yes"]])
def test_no_tty_is_fine_with_dry_run_or_yes(fake_env, monkeypatch, flags):
    monkeypatch.setattr(cli, "is_interactive", lambda: False)
    assert cli.main(flags) == cli.EXIT_OK  # Nothing affected in the default fake.


def test_picker_offers_affected_repos_and_confirm_defaults_to_no(two_affected, monkeypatch, capsys):
    offered = {}

    def select(choices):
        offered["choices"] = choices
        return ["site"]

    def confirm(message):
        offered["confirm"] = message
        return False

    monkeypatch.setattr(cli, "prompt_select", select)
    monkeypatch.setattr(cli, "prompt_confirm", confirm)
    assert cli.main([]) == cli.EXIT_OK
    assert [value for _, value in offered["choices"]] == ["app", "site"]
    assert "5 commit(s)" in offered["choices"][1][0]
    assert "1 repository" in offered["confirm"]
    out = capsys.readouterr().out
    assert "About to rewrite and force-push 1 repository" in out
    assert "octo/site" in out and "octo/app" not in out
    assert "open pull requests" in out
    assert "Signed commits and tags lose their signatures" in out
    assert "Aborted; nothing was changed" in out


def test_selecting_nothing_changes_nothing(two_affected, monkeypatch, capsys):
    monkeypatch.setattr(cli, "prompt_select", lambda choices: [])
    assert cli.main([]) == cli.EXIT_OK
    assert "No repositories selected" in capsys.readouterr().out


def test_ctrl_c_at_the_prompt_exits_130(two_affected, monkeypatch):
    def interrupted(choices):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "prompt_select", interrupted)
    assert cli.main([]) == cli.EXIT_INTERRUPTED


def test_yes_skips_prompts_but_still_lists_the_repos(two_affected, capsys):
    cli.main(["--yes"])  # unexpected_prompt fails the test if a prompt appears
    out = capsys.readouterr().out
    assert "About to rewrite and force-push 2 repository(ies)" in out
    assert "octo/app" in out and "octo/site" in out


def test_prompt_select_has_nothing_checked(monkeypatch):
    import questionary

    seen = {}

    class Question:
        def unsafe_ask(self):
            return ["b"]

    def checkbox(message, choices):
        seen["choices"] = choices
        return Question()

    monkeypatch.setattr(questionary, "checkbox", checkbox)
    assert cli.prompt_select([("A", "a"), ("B", "b")]) == ["b"]
    assert [c.checked for c in seen["choices"]] == [False, False]


def test_prompt_confirm_defaults_to_no(monkeypatch):
    import questionary

    seen = {}

    class Question:
        def unsafe_ask(self):
            return seen["default"]

    def confirm(message, default):
        seen["default"] = default
        return Question()

    monkeypatch.setattr(questionary, "confirm", confirm)
    assert cli.prompt_confirm("Sure?") is False


# --- rewriting, keep going, summary (#11) ----------------------------------------------


@pytest.fixture
def three_affected(fake_env, monkeypatch):
    names = ["app", "site", "tool"]
    monkeypatch.setattr(FakeClient, "listing", RepoListing(repos=[make_repo(n) for n in names]))
    for n in names:
        SCANS[n] = affected(n)
    return fake_env


def test_all_pushed_exits_0(three_affected, capsys):
    assert cli.main(["--yes"]) == cli.EXIT_OK
    assert REWRITE_CALLS == ["app", "site", "tool"]  # One at a time, in order.
    out = capsys.readouterr().out
    assert "[1/3] Rewriting octo/app" in out
    assert "Summary" in out
    assert "3 pushed." in out


def test_a_failure_does_not_stop_the_others(three_affected, capsys):
    REWRITES["site"] = RewriteResult(
        "site",
        "failed",
        "protected branch main: GitHub refused the force-push (GH006)",
        detail="remote: error: GH006: Protected branch update failed for refs/heads/main.",
    )
    assert cli.main(["--yes"]) == cli.EXIT_FAILURE
    assert REWRITE_CALLS == ["app", "site", "tool"]
    out = capsys.readouterr().out
    assert "failed: protected branch main" in out
    assert "remote: error: GH006" in out  # git's output, dimmed, under the failure
    assert "2 pushed, 1 failed." in out


def test_unexpected_exception_in_one_repo_does_not_stop_the_others(three_affected, capsys):
    REWRITES["app"] = RewriteResult("app", "failed", "OSError: disk full")
    assert cli.main(["--yes"]) == cli.EXIT_FAILURE
    assert REWRITE_CALLS == ["app", "site", "tool"]


def test_unselected_repos_are_listed_as_skipped(three_affected, monkeypatch, capsys):
    monkeypatch.setattr(cli, "prompt_select", lambda choices: ["site"])
    monkeypatch.setattr(cli, "prompt_confirm", lambda message: True)
    assert cli.main([]) == cli.EXIT_OK
    assert REWRITE_CALLS == ["site"]
    out = capsys.readouterr().out
    assert "not selected" in out
    assert "1 pushed, 2 skipped." in out


def test_unchanged_repo_is_not_a_failure(three_affected, capsys):
    REWRITES["app"] = RewriteResult("app", "unchanged", "no commits matched")
    assert cli.main(["--yes"]) == cli.EXIT_OK
    assert "2 pushed, 1 unchanged." in capsys.readouterr().out


def test_scan_failure_appears_in_summary_and_exits_1(fake_env, monkeypatch, capsys):
    monkeypatch.setattr(
        FakeClient, "listing", RepoListing(repos=[make_repo("app"), make_repo("broken")])
    )
    SCANS["app"] = affected("app")
    SCANS["broken"] = ScanResult("broken", error="network error: timed out")
    assert cli.main(["--yes"]) == cli.EXIT_FAILURE
    out = capsys.readouterr().out
    assert "scan failed: network error: timed out" in out
    assert "1 pushed, 1 failed." in out


@pytest.mark.parametrize(
    ("exc", "code"),
    [(KeyboardInterrupt(), cli.EXIT_INTERRUPTED), (Terminated(15), cli.EXIT_TERMINATED)],
)
def test_interrupt_during_a_push_reports_unknown_state(three_affected, capsys, exc, code):
    REWRITES["site"] = exc
    assert cli.main(["--yes"]) == code
    assert REWRITE_CALLS == ["app", "site"]  # Stopped; "tool" never started.
    out = capsys.readouterr().out
    assert "Interrupted while rewriting octo/site" in out
    assert "either every branch and tag was updated or none were" in out
    assert "declaude --dry-run --repo site" in out
    assert "Summary" in out
    assert "1 pushed, 1 unknown, 1 skipped." in out


def test_failure_detail_is_redacted(three_affected, capsys):
    from declaude.auth import REDACTOR

    REDACTOR.add_token(FAKE_TOKEN)
    REWRITES["app"] = RewriteResult("app", "failed", "odd", detail=f"fatal: {FAKE_TOKEN}")
    cli.main(["--yes"])
    captured = capsys.readouterr()
    assert FAKE_TOKEN not in captured.out + captured.err


@pytest.mark.integration
def test_rewrite_end_to_end_keeps_going_past_a_protected_repo(
    fake_env, monkeypatch, tmp_path, capsys
):
    """Real scan + real git-filter-repo + real pushes to local bare repos via the CLI."""
    from declaude.auth import git_env
    from declaude.preflight import find_git
    from declaude.rewriter import Git, scan_repo

    git_path = find_git()
    env = {
        **git_env(None, allow_local_paths=True),
        "GIT_AUTHOR_NAME": "A",
        "GIT_AUTHOR_EMAIL": "a@example.com",
        "GIT_COMMITTER_NAME": "A",
        "GIT_COMMITTER_EMAIL": "a@example.com",
    }

    def g(*args, cwd):
        out = subprocess.run(
            [git_path, *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
        )
        return out.stdout

    repos = []
    for name in ["guarded", "open"]:
        work, bare = tmp_path / f"{name}-work", tmp_path / f"{name}.git"
        g("init", "-q", "-b", "main", "--", str(work), cwd=tmp_path)
        g("commit", "-q", "--allow-empty", "-m", "Start", cwd=work)
        msg = "Work\n\nCo-Authored-By: Claude <noreply@anthropic.com>"
        g("commit", "-q", "--allow-empty", "-m", msg, cwd=work)
        g("clone", "-q", "--bare", "--", str(work), str(bare), cwd=tmp_path)
        repos.append(Repo(**{**make_repo(name).__dict__, "clone_url": str(bare)}))
    g("config", "receive.denyNonFastForwards", "true", cwd=tmp_path / "guarded.git")
    guarded_before = g("rev-parse", "main", cwd=tmp_path / "guarded.git")

    monkeypatch.setattr(FakeClient, "listing", RepoListing(repos=repos))
    monkeypatch.setattr(cli, "scan_repo", scan_repo)
    monkeypatch.setattr(cli, "rewrite_repo", __import__("declaude.rewriter").rewriter.rewrite_repo)
    monkeypatch.setattr(cli, "run_preflight", lambda: git_path)
    monkeypatch.setattr(
        cli, "make_git", lambda session: Git.for_token(git_path, None, allow_local_paths=True)
    )

    assert cli.main(["--yes"]) == cli.EXIT_FAILURE
    out = capsys.readouterr().out
    assert "refuses force-pushes" in out
    assert "1 pushed, 1 failed." in out
    assert g("rev-parse", "main", cwd=tmp_path / "guarded.git") == guarded_before
    assert "anthropic" not in g("log", "--format=%B", "main", cwd=tmp_path / "open.git")


# --- post-run instructions (#13) -------------------------------------------------------


def test_next_steps_after_a_successful_push(three_affected, capsys):
    REWRITES["site"] = RewriteResult("site", "failed", "permission denied")
    cli.main(["--yes"])
    out = capsys.readouterr().out
    assert "Next steps" in out
    assert "git clone https://github.com/octo/app.git" in out
    assert "git clone https://github.com/octo/tool.git" in out
    assert "octo/site.git" not in out  # Failed, so its history didn't change.
    assert "git reset --hard origin/<branch>" in out
    assert '"attribution"' in out and '"commit": ""' in out
    assert "~/.claude/settings.json" in out


def test_no_next_steps_when_nothing_was_pushed(three_affected, capsys):
    for name in ["app", "site", "tool"]:
        REWRITES[name] = RewriteResult(name, "failed", "network error")
    cli.main(["--yes"])
    assert "Next steps" not in capsys.readouterr().out


def test_no_next_steps_on_dry_run(three_affected, capsys):
    cli.main(["--dry-run"])
    assert "Next steps" not in capsys.readouterr().out


def test_no_next_steps_when_interrupted(three_affected, capsys):
    REWRITES["site"] = KeyboardInterrupt()
    cli.main(["--yes"])
    assert "Next steps" not in capsys.readouterr().out
