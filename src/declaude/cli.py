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
import sys
from dataclasses import dataclass, field

from declaude import __version__
from declaude.auth import AuthError, RedactingFilter, redact, redact_exception, resolve_token
from declaude.cleanup import Terminated, sigterm_raises
from declaude.github_api import (
    GitHubAuthError,
    GitHubClient,
    GitHubError,
    Repo,
    TokenInfo,
    validate_repo_name,
)
from declaude.preflight import PreflightError, run_preflight
from declaude.trailers import PatternError, compile_pattern

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2
EXIT_INTERRUPTED = 130
EXIT_TERMINATED = 143

log = logging.getLogger("declaude")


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
    notes: list[str] = field(default_factory=list)


def prepare(args: argparse.Namespace) -> Session:
    """Validate flags, run startup checks and check the token. Nothing is cloned yet.

    Raises ``UsageError`` (and the auth/preflight errors) for exit code 2.
    """
    compile_pattern(args.pattern)
    if args.repo is not None:
        try:
            validate_repo_name(args.repo)
        except GitHubError as exc:
            raise UsageError(str(exc)) from None
    run_preflight()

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
    return Session(args, client, token.value, info, public_only, notes)


def list_repos(session: Session) -> tuple[list[Repo], list[tuple[str, str]]]:
    """The repositories to scan, plus ``(name, reason)`` for each one skipped."""
    login = session.token_info.login
    if session.args.repo:
        repo = session.client.get_repo(login, session.args.repo, public_only=session.public_only)
        return [repo], []
    listing = session.client.list_owned_repos(login, public_only=session.public_only)
    return listing.repos, listing.skipped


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
        print(
            f"Found {len(repos)} repositories to scan for {session.token_info.login} "
            f"({len(skipped)} skipped).",
            file=sys.stderr,
        )
        print("declaude: scanning is not implemented yet.", file=sys.stderr)
        return EXIT_FAILURE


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
