"""Command-line entry point.

Flow: validate flags -> startup checks -> token -> list repositories -> scan -> report ->
pick -> confirm -> rewrite one repository at a time -> summary.

Exit codes:
  0    everything succeeded, or there was nothing to do
  1    at least one repository failed
  2    bad usage, missing git, or an authentication problem
  130  interrupted with Ctrl+C (143 for SIGTERM)
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field

import questionary
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn

from declaude import __version__
from declaude.auth import AuthError, RedactingFilter, redact, redact_exception, resolve_token
from declaude.cleanup import Terminated, sigterm_raises
from declaude.display import (
    STATUS_SKIPPED,
    STATUS_UNKNOWN,
    SummaryRow,
    make_console,
    render_failure_detail,
    render_next_steps,
    render_plan,
    render_report,
    render_skipped,
    render_summary,
)
from declaude.github_api import (
    GitHubAuthError,
    GitHubClient,
    GitHubError,
    Repo,
    TokenInfo,
    validate_repo_name,
)
from declaude.preflight import PreflightError, run_preflight
from declaude.rewriter import (
    STATUS_FAILED,
    STATUS_PUSHED,
    Git,
    RewriteResult,
    ScanResult,
    rewrite_repo,
    scan_repo,
)
from declaude.trailers import PatternError, compile_pattern

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2
EXIT_INTERRUPTED = 130
EXIT_TERMINATED = 143

MIN_SCAN_WORKERS = 4
MAX_SCAN_WORKERS = 8

log = logging.getLogger("declaude")

NO_TTY_HELP = (
    "declaude needs a terminal to ask which repositories to rewrite. "
    "Use --dry-run to only report, or --yes to rewrite every affected repository "
    "without prompting."
)


class UsageError(Exception):
    """Bad flags or an environment declaude can't run in (exit code 2)."""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="declaude",
        description="Remove Claude co-author trailers from your GitHub commit history.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="scan and report affected repositories and commits; change nothing",
    )
    parser.add_argument("--repo", metavar="NAME", help="only process this repository (one you own)")
    parser.add_argument("--public-only", action="store_true", help="only scan public repositories")
    parser.add_argument(
        "--token",
        metavar="PAT",
        help="GitHub token (discouraged: prefer `gh auth login` or GITHUB_TOKEN)",
    )
    parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="skip the repository picker and the confirmation prompt",
    )
    parser.add_argument(
        "--pattern",
        metavar="REGEX",
        help="remove lines matching this regex (case-insensitive) instead of Claude trailers",
    )
    return parser


class _StderrHandler(logging.StreamHandler):
    """Writes to whatever ``sys.stderr`` is at the time of each record."""

    @property  # type: ignore[override]
    def stream(self):
        return sys.stderr

    @stream.setter
    def stream(self, _value) -> None:
        pass


def install_log_redaction() -> None:
    """Send declaude's log records to stderr through the redacting filter.

    Rich tracebacks (which can show local variables, including the token) are never
    installed.
    """
    if any(isinstance(f, RedactingFilter) for h in log.handlers for f in h.filters):
        return
    handler = _StderrHandler()
    handler.addFilter(RedactingFilter())
    handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.WARNING)
    log.propagate = False


def error(message: object) -> None:
    print(f"error: {redact(message)}", file=sys.stderr)


@dataclass
class Session:
    """Everything resolved before any repository is cloned."""

    args: argparse.Namespace
    client: GitHubClient
    token: str = field(repr=False)
    token_info: TokenInfo
    public_only: bool
    git_path: str
    pattern: re.Pattern[str]
    notes: list[str] = field(default_factory=list)


def prepare(args: argparse.Namespace) -> Session:
    """Validate flags, run startup checks and check the token. Nothing is cloned yet.

    Raises ``UsageError`` (and the auth/preflight errors) for exit code 2.
    """
    pattern = compile_pattern(args.pattern)
    if not args.dry_run and not args.yes and not is_interactive():
        raise UsageError(NO_TTY_HELP)
    if args.repo is not None:
        try:
            validate_repo_name(args.repo)
        except GitHubError as exc:
            raise UsageError(str(exc)) from None
    git_path = run_preflight()

    token = resolve_token(args.token)
    client = GitHubClient(token.value)
    try:
        info = client.check_token()
    except BaseException:
        client.close()
        raise

    notes: list[str] = []
    public_only = args.public_only
    if info.public_repos_only and not public_only:
        public_only = True
        notes.append(
            "This token only has the 'public_repo' scope, so private repositories are skipped."
        )
    return Session(args, client, token.value, info, public_only, git_path, pattern, notes)


def list_repos(session: Session) -> tuple[list[Repo], list[tuple[str, str]]]:
    """The repositories to scan, plus ``(name, reason)`` for each one skipped."""
    login = session.token_info.login
    if session.args.repo:
        repo = session.client.get_repo(login, session.args.repo, public_only=session.public_only)
        return [repo], []
    listing = session.client.list_owned_repos(login, public_only=session.public_only)
    return listing.repos, listing.skipped


def is_interactive() -> bool:
    """Prompts need a real terminal on both ends."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def prompt_select(choices: list[tuple[str, str]]) -> list[str]:
    """Checkbox list of ``(label, value)``; nothing is selected by default.

    Ctrl+C raises ``KeyboardInterrupt`` (``unsafe_ask``) instead of returning None.
    """
    selected = questionary.checkbox(
        "Select the repositories to rewrite (space to toggle, enter to confirm):",
        choices=[
            questionary.Choice(title=label, value=value, checked=False) for label, value in choices
        ],
    ).unsafe_ask()
    return list(selected or [])


def prompt_confirm(message: str) -> bool:
    """Yes/no question that defaults to No."""
    return bool(questionary.confirm(message, default=False).unsafe_ask())


def choose_repos(args: argparse.Namespace, affected: list[ScanResult]) -> list[ScanResult]:
    """``--yes``: every affected repository. Otherwise ask, with nothing preselected."""
    if args.yes:
        return affected
    choices = [(f"{r.name}  ({r.matching} commit(s))", r.name) for r in affected]
    picked = set(prompt_select(choices))
    return [r for r in affected if r.name in picked]


def make_git(session: Session) -> Git:
    return Git.for_token(session.git_path, session.token)


def scan_workers(repo_count: int, cpu_count: int | None = None) -> int:
    """4-8 threads (scanning is network- and git-bound), never more than there are repos."""
    cpus = cpu_count if cpu_count is not None else (os.cpu_count() or MIN_SCAN_WORKERS)
    return max(1, min(repo_count, MAX_SCAN_WORKERS, max(MIN_SCAN_WORKERS, cpus)))


def scan_in_parallel(
    repos: list[Repo],
    scan_one: Callable[[Repo], ScanResult],
    *,
    workers: int,
    on_done: Callable[[ScanResult], None] = lambda result: None,
) -> list[ScanResult]:
    """Run ``scan_one`` on a thread pool and return results in the order of ``repos``.

    Workers never print; only this (main) thread reports progress through ``on_done``,
    so output doesn't interleave. A worker that raises becomes a result with an error.
    On Ctrl+C, queued scans are cancelled; running ones finish and delete their clones.
    """
    results: dict[str, ScanResult] = {}
    executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="declaude-scan")
    try:
        futures = {executor.submit(scan_one, repo): repo for repo in repos}
        for future in as_completed(futures):
            repo = futures[future]
            try:
                result = future.result()
            except Exception as exc:
                result = ScanResult(name=repo.name, error=redact_exception(exc))
            results[repo.name] = result
            on_done(result)
    except BaseException:
        executor.shutdown(wait=False, cancel_futures=True)
        raise
    executor.shutdown(wait=True)
    return [results[repo.name] for repo in repos]


def scan_repos(session: Session, repos: list[Repo]) -> list[ScanResult]:
    """Scan every repository concurrently, with a progress bar on stderr."""
    git = make_git(session)

    def scan_one(repo: Repo) -> ScanResult:
        return scan_repo(git, repo.clone_url, repo.name, session.pattern)

    progress = Progress(
        TextColumn("Scanning"),
        BarColumn(),
        MofNCompleteColumn(),
        console=make_console(stderr=True),
        transient=True,
    )
    with progress:
        task = progress.add_task("scan", total=len(repos))
        return scan_in_parallel(
            repos,
            scan_one,
            workers=scan_workers(len(repos)),
            on_done=lambda result: progress.advance(task),
        )


def _describe_result(result: RewriteResult) -> str:
    if result.status == STATUS_PUSHED:
        return (
            f"{result.commits_rewritten} commit(s) rewritten, "
            f"{result.refs_updated} branch(es)/tag(s) updated"
        )
    return result.reason


def interrupted_message(repo: Repo) -> str:
    return (
        f"Interrupted while rewriting {repo.full_name}. Its state is unknown: the push is "
        "atomic, so either every branch and tag was updated or none were. Run "
        f"`declaude --dry-run --repo {repo.name}` to see where it ended up."
    )


def rewrite_selected(
    session: Session, selected: list[Repo], console
) -> tuple[list[SummaryRow], BaseException | None]:
    """Rewrite and push one repository at a time; a failure doesn't stop the others.

    Each repository's temporary clone is deleted before the next one starts. On Ctrl+C
    or SIGTERM, the repository in progress is reported as unknown and the rest as
    skipped; the interrupt is returned so the caller can print the summary first.
    """
    git = make_git(session)
    rows: list[SummaryRow] = []
    for index, repo in enumerate(selected, start=1):
        console.print(f"[{index}/{len(selected)}] Rewriting {repo.full_name}...", markup=False)
        try:
            result = rewrite_repo(git, repo.clone_url, repo.name, session.args.pattern)
        except (KeyboardInterrupt, Terminated) as exc:
            rows.append(SummaryRow(repo.full_name, STATUS_UNKNOWN, "interrupted during rewrite"))
            rows += [
                SummaryRow(r.full_name, STATUS_SKIPPED, "not started (interrupted)")
                for r in selected[index:]
            ]
            console.print(interrupted_message(repo), markup=False, soft_wrap=True)
            return rows, exc
        detail = _describe_result(result)
        console.print(f"    {result.status}: {detail}", markup=False, highlight=False)
        if result.status == STATUS_FAILED:
            log.debug("%s failed: %s", repo.full_name, result.detail)
            render_failure_detail(console, result.detail)
        rows.append(SummaryRow(repo.full_name, result.status, detail))
    return rows, None


def run(args: argparse.Namespace) -> int:
    try:
        session = prepare(args)
    except (UsageError, PatternError, PreflightError, AuthError, GitHubAuthError) as exc:
        error(exc)
        return EXIT_USAGE
    except GitHubError as exc:
        error(exc)
        return EXIT_FAILURE

    with session.client:
        for note in session.notes:
            print(f"note: {note}", file=sys.stderr)
        try:
            repos, skipped = list_repos(session)
        except GitHubAuthError as exc:
            error(exc)
            return EXIT_USAGE
        except GitHubError as exc:
            error(exc)
            return EXIT_FAILURE
        console = make_console()
        print(
            f"Scanning {len(repos)} repositories owned by {session.token_info.login}.",
            file=sys.stderr,
        )
        results = scan_repos(session, repos)
        render_report(console, results, {repo.name: repo for repo in repos})
        render_skipped(console, skipped)

        scan_failed = any(result.error for result in results)
        affected = [result for result in results if result.affected]
        if args.dry_run or not affected:
            if args.dry_run and affected:
                console.print("Dry run: nothing was changed.")
            return EXIT_FAILURE if scan_failed else EXIT_OK

        selected = choose_repos(args, affected)
        if not selected:
            console.print("No repositories selected; nothing was changed.")
            return EXIT_FAILURE if scan_failed else EXIT_OK

        render_plan(console, selected, {repo.name: repo for repo in repos})
        if not args.yes and not prompt_confirm(
            f"Rewrite and force-push {len(selected)} repository(ies)?"
        ):
            console.print("Aborted; nothing was changed.")
            return EXIT_FAILURE if scan_failed else EXIT_OK

        by_name = {repo.name: repo for repo in repos}
        rows, interrupt = rewrite_selected(session, [by_name[r.name] for r in selected], console)
        picked = {r.name for r in selected}
        rows += [
            SummaryRow(by_name[r.name].full_name, STATUS_SKIPPED, "not selected")
            for r in affected
            if r.name not in picked
        ]
        rows += [
            SummaryRow(by_name[r.name].full_name, STATUS_FAILED, f"scan failed: {r.error}")
            for r in results
            if r.error
        ]
        render_summary(console, rows)
        if interrupt is not None:
            raise interrupt
        full_names = {row.name for row in rows if row.status == STATUS_PUSHED}
        render_next_steps(console, [repo for repo in repos if repo.full_name in full_names])
        return EXIT_FAILURE if any(row.status == STATUS_FAILED for row in rows) else EXIT_OK


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.dry_run:
        args.yes = False  # --dry-run always wins: nothing is rewritten.
    install_log_redaction()
    try:
        with sigterm_raises():
            return run(args)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return EXIT_INTERRUPTED
    except Terminated:
        print("\nTerminated.", file=sys.stderr)
        return EXIT_TERMINATED
    except Exception as exc:  # Never print a traceback: it could carry the token.
        error(f"unexpected error: {redact_exception(exc)}")
        return EXIT_FAILURE
