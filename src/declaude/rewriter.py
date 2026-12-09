"""Clone, scan, rewrite with git-filter-repo, and push back atomically.

Every git command runs through :class:`Git`, which uses the isolated environment from
:func:`declaude.auth.git_env` (token only in environment variables, user config ignored),
forces ``LC_ALL=C`` so output can be parsed, and redacts everything it captures.

Nothing here raises for an ordinary per-repository failure (network, rejected push, ...):
``scan_repo`` and ``rewrite_repo`` return a result object describing what happened, so
the caller can move on to the next repository. ``KeyboardInterrupt`` and
:class:`declaude.cleanup.Terminated` still propagate, after the temporary clone is deleted.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from declaude.auth import git_env, redact, redact_exception
from declaude.cleanup import private_tempdir
from declaude.preflight import filter_repo_command
from declaude.trailers import DEFAULT_PATTERN, PATTERN_ENV, compile_pattern, strip_trailers

GIT_TIMEOUT_SECONDS = 60 * 60
SAMPLE_LIMIT = 3
DETAIL_LINES = 15

# The *fixed* body of git-filter-repo's --message-callback. Nothing user-supplied is ever
# formatted into it: the pattern travels in the DECLAUDE_PATTERN environment variable.
MESSAGE_CALLBACK = (
    "from declaude.trailers import strip_trailers_from_env\n"
    "return strip_trailers_from_env(message)\n"
)

STATUS_PUSHED = "pushed"
STATUS_UNCHANGED = "unchanged"
STATUS_FAILED = "failed"


# --- running git -----------------------------------------------------------------------


@dataclass(frozen=True)
class GitResult:
    returncode: int
    stdout: bytes
    stderr: str  # already redacted

    @property
    def text(self) -> str:
        """stdout decoded and redacted."""
        return redact(self.stdout)

    @property
    def output(self) -> str:
        """stdout and stderr together, redacted (for error parsing and reporting)."""
        return "\n".join(part for part in (self.text, self.stderr) if part)


class GitError(RuntimeError):
    """A git (or git-filter-repo) command failed. The message is already redacted."""

    def __init__(self, message: str, result: GitResult | None = None) -> None:
        super().__init__(message)
        self.result = result

    @property
    def output(self) -> str:
        return self.result.output if self.result else str(self)


class Git:
    """Runs git with a fixed, isolated environment."""

    def __init__(
        self, path: str, env: Mapping[str, str], *, timeout: float = GIT_TIMEOUT_SECONDS
    ) -> None:
        self.path = path
        # LC_ALL=C: messages are in English whatever the user's locale, so we can parse them.
        self.env = {**env, "LC_ALL": "C"}
        self.timeout = timeout

    @classmethod
    def for_token(cls, path: str, token: str | None, *, allow_local_paths: bool = False) -> Git:
        return cls(path, git_env(token, allow_local_paths=allow_local_paths))

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        input: bytes | None = None,
        check: bool = True,
    ) -> GitResult:
        return self.run_command([self.path, *args], cwd=cwd, input=input, check=check)

    def run_command(
        self,
        command: Sequence[str],
        *,
        cwd: Path | None = None,
        input: bytes | None = None,
        check: bool = True,
        extra_env: Mapping[str, str] | None = None,
    ) -> GitResult:
        env = {**self.env, **(extra_env or {})}
        name = Path(command[0]).name if command[0] != self.path else "git"
        label = f"{name} {command[1]}" if len(command) > 1 else name
        try:
            proc = subprocess.run(
                list(command),
                cwd=cwd,
                env=env,
                input=input,
                stdin=None if input is not None else subprocess.DEVNULL,
                capture_output=True,
                timeout=self.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise GitError(f"{label} timed out after {int(self.timeout)} seconds") from None
        except OSError as exc:
            raise GitError(f"Could not run {label}: {redact_exception(exc)}") from None
        result = GitResult(proc.returncode, proc.stdout, redact(proc.stderr).strip())
        if check and proc.returncode != 0:
            raise GitError(f"{label} failed (exit {proc.returncode})", result)
        return result


# --- reading history -------------------------------------------------------------------


def list_refs(git: Git, repo_dir: Path) -> dict[str, str]:
    """``{refname: object id}`` for every branch and tag."""
    result = git.run(
        ["for-each-ref", "--format=%(objectname) %(refname)", "refs/heads/", "refs/tags/"],
        cwd=repo_dir,
    )
    refs: dict[str, str] = {}
    for line in result.stdout.decode("utf-8", errors="surrogateescape").splitlines():
        sha, _, ref = line.partition(" ")
        if sha and ref:
            refs[ref] = sha
    return refs


def iter_commit_messages(git: Git, repo_dir: Path) -> Iterator[tuple[str, bytes]]:
    """Yield ``(sha, raw message)`` once for every commit reachable from a branch or tag."""
    shas = git.run(["rev-list", "--branches", "--tags"], cwd=repo_dir).stdout.split()
    if not shas:
        return
    batch = git.run(["cat-file", "--batch"], cwd=repo_dir, input=b"\n".join(shas) + b"\n")
    data = batch.stdout
    pos = 0
    while pos < len(data):
        header_end = data.index(b"\n", pos)
        sha, kind, size = data[pos:header_end].split(b" ")
        start = header_end + 1
        end = start + int(size)
        body = data[start:end]
        pos = end + 1  # Skip the newline after each object.
        if kind != b"commit":
            continue
        _headers, sep, message = body.partition(b"\n\n")
        yield sha.decode(), message if sep else b""


@dataclass
class MatchCount:
    matching: int = 0
    total: int = 0
    samples: list[str] = field(default_factory=list)


def _subject(message: bytes) -> str:
    return message.split(b"\n", 1)[0].rstrip(b"\r").decode("utf-8", errors="replace")


def count_matches(
    git: Git, repo_dir: Path, pattern: re.Pattern[str], *, sample_limit: int = SAMPLE_LIMIT
) -> MatchCount:
    """Count commits whose message ``strip_trailers`` would change (each commit once)."""
    count = MatchCount()
    for _sha, message in iter_commit_messages(git, repo_dir):
        count.total += 1
        if strip_trailers(message, pattern) != message:
            count.matching += 1
            if len(count.samples) < sample_limit:
                count.samples.append(_subject(message))
    return count


# --- scanning --------------------------------------------------------------------------


@dataclass
class ScanResult:
    name: str
    matching: int = 0
    total: int = 0
    samples: list[str] = field(default_factory=list)
    empty: bool = False
    error: str | None = None

    @property
    def affected(self) -> bool:
        return self.error is None and self.matching > 0


def scan_repo(
    git: Git,
    url: str,
    name: str,
    pattern: re.Pattern[str],
    *,
    sample_limit: int = SAMPLE_LIMIT,
) -> ScanResult:
    """Clone branches and tags (commits only, no file contents) and count affected commits.

    The clone is bare and treeless (``--filter=tree:0``): only commit messages are needed.
    Unlike ``--mirror`` it doesn't fetch ``refs/pull/*``, which would inflate the counts
    with commits that can't be pushed anyway.
    """
    try:
        with private_tempdir() as tmp:
            dest = tmp / "scan.git"
            git.run(["clone", "--bare", "--quiet", "--filter=tree:0", "--", url, str(dest)])
            if not list_refs(git, dest):
                return ScanResult(name=name, empty=True)
            count = count_matches(git, dest, pattern, sample_limit=sample_limit)
            return ScanResult(
                name=name, matching=count.matching, total=count.total, samples=count.samples
            )
    except GitError as exc:
        return ScanResult(name=name, error=describe_git_failure(exc.output))
    except Exception as exc:  # A bug or OS error in one repo mustn't stop the others.
        return ScanResult(name=name, error=redact_exception(exc))


# --- rewriting -------------------------------------------------------------------------


def clone_for_rewrite(git: Git, url: str, dest: Path) -> None:
    """Full bare clone of every branch and tag (separate from the treeless scan clone)."""
    git.run(["clone", "--bare", "--quiet", "--", url, str(dest)])


def filter_history(git: Git, repo_dir: Path, pattern: str | None) -> None:
    """Run git-filter-repo with the fixed message callback.

    Only messages change: no commit is ever pruned, and authors, committers, dates and
    trees are untouched. Annotated tags are rewritten to point at the new commits.
    """
    pattern_text = pattern or DEFAULT_PATTERN
    compile_pattern(pattern_text)  # Validate before anything runs.
    git.run_command(
        [
            *filter_repo_command(),
            "--force",
            "--quiet",
            "--message-callback",
            MESSAGE_CALLBACK,
            "--prune-empty",
            "never",
            "--prune-degenerate",
            "never",
            "--replace-refs",
            "delete-no-add",
        ],
        cwd=repo_dir,
        extra_env={PATTERN_ENV: pattern_text},
    )


def rewritten_commit_count(repo_dir: Path) -> int:
    """How many commits got a new ID, from git-filter-repo's commit-map."""
    commit_map = repo_dir / "filter-repo" / "commit-map"
    try:
        lines = commit_map.read_text(encoding="ascii").splitlines()[1:]  # Skip the header.
    except OSError:
        return 0
    return sum(1 for line in lines if len(set(line.split())) == 2)


def build_push_args(old_refs: Mapping[str, str], new_refs: Mapping[str, str]) -> list[str]:
    """One atomic push of every branch and tag, each protected by a lease.

    The lease is the ref's value before the rewrite, so if anyone pushed since we cloned,
    that ref (and, because the push is atomic, every ref) is rejected.
    """
    args = ["push", "--atomic", "--porcelain"]
    args += [f"--force-with-lease={ref}:{sha}" for ref, sha in sorted(old_refs.items())]
    args += ["--", "origin"]
    args += [f"{ref}:{ref}" for ref in sorted(new_refs)]
    return args


def set_origin(git: Git, repo_dir: Path, url: str) -> None:
    """git-filter-repo removes ``origin``; add it back with the plain URL (no token)."""
    git.run(["remote", "remove", "origin"], cwd=repo_dir, check=False)
    git.run(["remote", "add", "--", "origin", url], cwd=repo_dir)


@dataclass
class RewriteResult:
    name: str
    status: str
    reason: str = ""
    detail: str = ""  # Redacted tail of git's output, for failures.
    commits_rewritten: int = 0
    refs_updated: int = 0

    @property
    def ok(self) -> bool:
        return self.status != STATUS_FAILED


def rewrite_repo(
    git: Git,
    url: str,
    name: str,
    pattern: str | None = None,
    *,
    before_push: Callable[[], None] | None = None,
) -> RewriteResult:
    """Clone, rewrite and push one repository. Never raises for an ordinary failure.

    The temporary clone is deleted before this returns, whatever happens.
    ``before_push`` is a test hook, called just before the push.
    """
    compiled = compile_pattern(pattern)
    try:
        with private_tempdir() as tmp:
            repo_dir = tmp / "rewrite.git"
            clone_for_rewrite(git, url, repo_dir)
            old_refs = list_refs(git, repo_dir)
            if not old_refs:
                return RewriteResult(name, STATUS_UNCHANGED, "empty repository")

            filter_history(git, repo_dir, pattern)
            new_refs = list_refs(git, repo_dir)

            remaining = count_matches(git, repo_dir, compiled).matching
            if remaining:
                return RewriteResult(
                    name,
                    STATUS_FAILED,
                    f"{remaining} commit(s) still matched after the rewrite; nothing pushed",
                )
            changed = sorted(ref for ref, sha in new_refs.items() if old_refs.get(ref) != sha)
            if not changed:
                return RewriteResult(name, STATUS_UNCHANGED, "no commits matched")
            commits = rewritten_commit_count(repo_dir)

            set_origin(git, repo_dir, url)
            if before_push is not None:
                before_push()
            push = git.run(build_push_args(old_refs, new_refs), cwd=repo_dir, check=False)
            if push.returncode != 0:
                return RewriteResult(
                    name,
                    STATUS_FAILED,
                    describe_git_failure(push.output),
                    detail=_tail(push.output),
                )
            return RewriteResult(
                name, STATUS_PUSHED, commits_rewritten=commits, refs_updated=len(changed)
            )
    except GitError as exc:
        return RewriteResult(
            name, STATUS_FAILED, describe_git_failure(exc.output), detail=_tail(exc.output)
        )
    except Exception as exc:  # A bug or OS error in one repo mustn't stop the others.
        return RewriteResult(name, STATUS_FAILED, redact_exception(exc))


# --- explaining failures ---------------------------------------------------------------

_REF_RE = r"(refs/(?:heads|tags)/[^\s.]+(?:\.[^\s.]+)*)"
_GH006_RE = re.compile(r"GH006: Protected branch update failed for " + _REF_RE)
_GH013_RE = re.compile(r"GH013: Repository rule violations found for " + _REF_RE)
# Porcelain status line: "!\t<src>:<dst>\t[rejected] (stale info)".
_PORCELAIN_REJECT_RE = re.compile(r"^!\t[^\t]*:(\S+)\t\[([^\]]+)\]\s*(?:\((.*)\))?", re.M)
# Human-readable status line: " ! [remote rejected] main -> main (reason)".
_HUMAN_REJECT_RE = re.compile(r"!\s+\[([^\]]+)\]\s+\S+\s+->\s+(\S+)\s*(?:\((.*)\))?")

_NETWORK_HINTS = (
    "could not resolve host",
    "failed to connect",
    "connection timed out",
    "operation timed out",
    "timed out after",
    "connection reset",
    "connection refused",
    "rpc failed",
    "early eof",
    "the remote end hung up",
    "ssl",
    "network is unreachable",
)
_AUTH_HINTS = (
    "authentication failed",
    "returned error: 401",
    "could not read username",
    "terminal prompts disabled",
    "invalid username or password",
)
_PERMISSION_HINTS = (
    "returned error: 403",
    "permission to ",
    "write access to repository not granted",
)


def _short_ref(ref: str) -> str:
    if ref.startswith("refs/heads/"):
        return f"branch {ref[len('refs/heads/') :]}"
    if ref.startswith("refs/tags/"):
        return f"tag {ref[len('refs/tags/') :]}"
    return ref


def _rejections(output: str) -> list[tuple[str, str, str]]:
    """``(ref, status, reason)`` for every rejected ref, most informative first."""
    found = [(r, s, why or "") for r, s, why in _PORCELAIN_REJECT_RE.findall(output)]
    if not found:
        found = [(r, s, why or "") for s, r, why in _HUMAN_REJECT_RE.findall(output)]
    # With --atomic, the other refs only say "atomic push failed"; the cause is elsewhere.
    found.sort(key=lambda item: "atomic" in item[2])
    return found


def describe_git_failure(output: str) -> str:
    """Turn (redacted) git output into a short, readable reason."""
    output = redact(output)
    lowered = output.lower()

    if match := _GH006_RE.search(output):
        return f"protected {_short_ref(match.group(1))}: GitHub refused the force-push (GH006)"
    if match := _GH013_RE.search(output):
        return f"{_short_ref(match.group(1))} is blocked by a repository ruleset (GH013)"

    rejections = _rejections(output)
    for ref, _status, why in rejections:
        if "stale info" in why:
            return (
                f"someone pushed to {_short_ref(ref)} after it was cloned, so the lease "
                "rejected the push; nothing was changed. Run declaude again."
            )
    for ref, _status, why in rejections:
        if "non-fast-forward" in why or "denying non-fast-forward" in lowered:
            return f"the remote refuses force-pushes to {_short_ref(ref)}; nothing was changed"

    if any(hint in lowered for hint in _PERMISSION_HINTS):
        return (
            "permission denied: the token can't push to this repository "
            "(it needs 'Contents: Read and write')"
        )
    if any(hint in lowered for hint in _AUTH_HINTS):
        return "authentication failed: the token was rejected or has expired"
    if any(hint in lowered for hint in _NETWORK_HINTS):
        return f"network error: {_first_meaningful_line(output)}"
    if "repository not found" in lowered:
        return "repository not found, or the token can't access it"

    for ref, status, why in rejections:
        detail = f" ({why})" if why else ""
        return f"{_short_ref(ref)} was rejected: {status}{detail}; nothing was changed"
    return _first_meaningful_line(output) or "git failed without an error message"


def _first_meaningful_line(output: str) -> str:
    for line in output.splitlines():
        line = line.strip()
        if line.lower().startswith(("fatal:", "error:")):
            return line.split(":", 1)[1].strip()
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _tail(output: str, limit: int = DETAIL_LINES) -> str:
    return "\n".join(redact(output).strip().splitlines()[-limit:])
