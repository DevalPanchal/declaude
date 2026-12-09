"""Integration tests: scan, rewrite and push against real local bare repositories.

Nothing is mocked: real git and real git-filter-repo run against temporary repositories.
(Issues #2, #3, #4, #5, #6, #7.)
"""

from __future__ import annotations

import base64
import subprocess
import tempfile
from pathlib import Path

import pytest

from conftest import FAKE_TOKEN
from declaude.auth import REDACTOR, git_env
from declaude.cleanup import TEMP_PREFIX
from declaude.preflight import find_git
from declaude.rewriter import (
    STATUS_FAILED,
    STATUS_PUSHED,
    STATUS_UNCHANGED,
    Git,
    count_matches,
    rewrite_repo,
    scan_repo,
)
from declaude.trailers import PatternError, compile_pattern

pytestmark = pytest.mark.integration

CO_AUTHOR = "Co-Authored-By: Claude <noreply@anthropic.com>"
GENERATED = "🤖 Generated with [Claude Code](https://claude.com/claude-code)"
HUMAN = "Co-Authored-By: Claude Shannon <claude@example.com>"

IDENTITY = {
    "GIT_AUTHOR_NAME": "Ada Author",
    "GIT_AUTHOR_EMAIL": "ada@example.com",
    "GIT_COMMITTER_NAME": "Cy Committer",
    "GIT_COMMITTER_EMAIL": "cy@example.com",
}

PATTERN = compile_pattern()


@pytest.fixture(scope="module")
def git_path() -> str:
    return find_git()


@pytest.fixture(autouse=True)
def isolated_tempdir(tmp_path, monkeypatch) -> Path:
    """declaude's temp clones go here, so leftovers can be detected."""
    root = tmp_path / "declaude-tmp"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


def leftovers(root: Path) -> list[Path]:
    return [p for p in root.iterdir() if p.name.startswith(TEMP_PREFIX)]


class Repo:
    """A working repository plus the bare 'remote' it pushes to."""

    def __init__(self, git_path: str, root: Path) -> None:
        self.git_path = git_path
        self.work = root / "work"
        self.remote = root / "remote.git"
        self.env = {**git_env(None, allow_local_paths=True), **IDENTITY}
        self._tick = 0
        self.run("init", "-q", "--bare", "--", str(self.remote), cwd=root)
        self.run("init", "-q", "-b", "main", "--", str(self.work), cwd=root)
        self.run("remote", "add", "origin", str(self.remote))

    def run(self, *args: str, cwd: Path | None = None, input: bytes | None = None) -> str:
        result = subprocess.run(
            [self.git_path, *args],
            cwd=cwd or self.work,
            env=self.env,
            input=input,
            capture_output=True,
            timeout=60,
            check=False,
        )
        assert result.returncode == 0, result.stderr.decode(errors="replace")
        return result.stdout.decode(errors="replace")

    def remote_run(self, *args: str) -> str:
        return self.run(*args, cwd=self.remote)

    def commit(self, message: str | bytes, filename: str = "file.txt") -> str:
        self._tick += 1
        path = self.work / filename
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"change {self._tick}\n")
        self.run("add", "--", filename)
        date = f"{1_700_000_000 + self._tick * 3600} +0200"
        self.env["GIT_AUTHOR_DATE"] = date
        self.env["GIT_COMMITTER_DATE"] = date
        raw = message if isinstance(message, bytes) else message.encode()
        self.run("commit", "-q", "--cleanup=verbatim", "-F", "-", input=raw)
        return self.run("rev-parse", "HEAD").strip()

    def push_all(self) -> None:
        self.run("push", "-q", "origin", "--all")
        self.run("push", "-q", "origin", "--tags")

    def remote_refs(self) -> dict[str, str]:
        out = self.remote_run("for-each-ref", "--format=%(objectname) %(refname)")
        return {ref: sha for sha, ref in (line.split(" ", 1) for line in out.splitlines())}

    def history(self, ref: str) -> list[tuple[str, ...]]:
        """Everything about each commit except its message and ID, oldest first."""
        fmt = "%T%x00%an%x00%ae%x00%ad%x00%cn%x00%ce%x00%cd%x00%P"
        out = self.remote_run("log", "--reverse", "--date=raw", f"--format={fmt}", ref)
        rows = [tuple(line.split("\x00")) for line in out.splitlines()]
        # Parent IDs change with a rewrite; keep only how many there are.
        return [(*row[:-1], str(len(row[-1].split()))) for row in rows]

    def message(self, rev: str) -> bytes:
        result = subprocess.run(
            [self.git_path, "cat-file", "commit", rev],
            cwd=self.remote,
            env=self.env,
            capture_output=True,
            check=True,
        )
        return result.stdout.partition(b"\n\n")[2]

    def all_messages(self) -> str:
        return self.remote_run("log", "--branches", "--tags", "--format=%B%x00")


@pytest.fixture
def repo(git_path, tmp_path) -> Repo:
    return Repo(git_path, tmp_path)


@pytest.fixture
def git(git_path) -> Git:
    return Git.for_token(git_path, None, allow_local_paths=True)


def build_multi_branch(repo: Repo) -> None:
    """main + feature + an annotated tag, with trailers on both branches."""
    repo.commit("Initial commit\n")
    repo.commit(f"Add parser\n\nParses things.\n\n{GENERATED}\n\n{CO_AUTHOR}\n")
    repo.run("tag", "-a", "v1.0", "-m", f"Release 1.0\n\n{CO_AUTHOR}\n")
    repo.run("checkout", "-q", "-b", "feature")
    repo.commit(f"Feature work\n\n{CO_AUTHOR}\n")
    repo.commit("Plain feature commit\n")
    repo.run("checkout", "-q", "main")
    repo.commit(f"Fix bug\n\n{HUMAN}\n")
    repo.commit(f"Polish\n\nBody\n\n{CO_AUTHOR}\n")
    repo.push_all()


# --- scanning --------------------------------------------------------------------------


def test_scan_counts_each_commit_once_across_branches_and_tags(repo, git, isolated_tempdir):
    build_multi_branch(repo)
    # A second branch pointing at the same commits must not double-count them.
    repo.run("push", "-q", "origin", "main:refs/heads/main-copy")
    result = scan_repo(git, str(repo.remote), "app", PATTERN)
    assert result.error is None
    assert result.total == 6
    assert result.matching == 3
    assert result.affected
    assert set(result.samples) <= {"Add parser", "Feature work", "Polish"}
    assert len(result.samples) == 3
    assert leftovers(isolated_tempdir) == []


def test_scan_sees_commits_only_reachable_from_a_tag(repo, git):
    repo.commit("Initial\n")
    repo.run("checkout", "-q", "--orphan", "side")
    repo.commit(f"Tagged only\n\n{CO_AUTHOR}\n")
    repo.run("tag", "-a", "only-tag", "-m", "tag")
    repo.run("checkout", "-q", "main")
    repo.run("branch", "-D", "side")
    repo.push_all()
    result = scan_repo(git, str(repo.remote), "app", PATTERN)
    assert (result.total, result.matching) == (2, 1)


def test_scan_empty_repo_is_nothing_to_do(repo, git, isolated_tempdir):
    result = scan_repo(git, str(repo.remote), "empty", PATTERN)
    assert result.error is None
    assert result.empty
    assert not result.affected
    assert leftovers(isolated_tempdir) == []


def test_scan_failure_is_reported_not_raised(git, tmp_path, isolated_tempdir):
    result = scan_repo(git, str(tmp_path / "missing.git"), "missing", PATTERN)
    assert result.error
    assert not result.affected
    assert leftovers(isolated_tempdir) == []


# --- rewriting -------------------------------------------------------------------------


def test_rewrite_strips_trailers_on_all_branches_and_tags(repo, git, isolated_tempdir):
    build_multi_branch(repo)
    before = repo.remote_refs()
    histories = {ref: repo.history(ref) for ref in before}

    result = rewrite_repo(git, str(repo.remote), "app")
    assert result.status == STATUS_PUSHED, result
    assert result.commits_rewritten >= 3
    assert result.refs_updated == 3  # main, feature, v1.0

    after = repo.remote_refs()
    assert set(after) == set(before) == {"refs/heads/main", "refs/heads/feature", "refs/tags/v1.0"}
    messages = repo.all_messages()
    assert "anthropic.com" not in messages
    assert "Generated with [Claude Code]" not in messages
    assert HUMAN in messages  # A human named Claude is left alone.
    assert repo.message("refs/heads/main~0") == b"Polish\n\nBody\n"

    # Same commits, same order, same trees, authors, committers and dates.
    for ref, history in histories.items():
        assert repo.history(ref) == history, ref

    # The annotated tag was rewritten and points at the rewritten commit.
    tagged = repo.remote_run("rev-parse", "v1.0^{commit}").strip()
    assert repo.message(tagged) == b"Add parser\n\nParses things.\n"
    tag_object = repo.remote_run("cat-file", "tag", "v1.0")
    assert "anthropic.com" not in tag_object
    assert "Release 1.0" in tag_object

    # The first commit had no trailer, so it kept its ID.
    first = repo.remote_run("rev-list", "--max-parents=0", "main").strip()
    assert first == repo.run("rev-list", "--max-parents=0", "main").strip()

    assert leftovers(isolated_tempdir) == []


def test_second_run_finds_nothing(repo, git):
    build_multi_branch(repo)
    assert rewrite_repo(git, str(repo.remote), "app").status == STATUS_PUSHED
    scan = scan_repo(git, str(repo.remote), "app", PATTERN)
    assert (scan.matching, scan.error) == (0, None)
    before = repo.remote_refs()
    again = rewrite_repo(git, str(repo.remote), "app")
    assert again.status == STATUS_UNCHANGED
    assert repo.remote_refs() == before


def test_human_co_author_named_claude_is_untouched(repo, git):
    repo.commit("Start\n")
    repo.commit(f"Pairing\n\n{HUMAN}\n")
    repo.push_all()
    before = repo.remote_refs()
    assert scan_repo(git, str(repo.remote), "app", PATTERN).matching == 0
    assert rewrite_repo(git, str(repo.remote), "app").status == STATUS_UNCHANGED
    assert repo.remote_refs() == before


def test_crlf_messages(repo, git):
    repo.commit(b"Start\r\n")
    repo.commit(f"Windows commit\r\n\r\nBody line\r\n\r\n{CO_AUTHOR}\r\n".encode())
    repo.push_all()
    assert scan_repo(git, str(repo.remote), "app", PATTERN).matching == 1
    assert rewrite_repo(git, str(repo.remote), "app").status == STATUS_PUSHED
    assert repo.message("main") == b"Windows commit\r\n\r\nBody line\r\n"


def test_non_utf8_message(repo, git):
    repo.commit("Start\n")
    repo.commit(b"Caf\xe9\n\nLatin-1 \xff\n\n" + CO_AUTHOR.encode() + b"\n")
    repo.push_all()
    assert scan_repo(git, str(repo.remote), "app", PATTERN).matching == 1
    assert rewrite_repo(git, str(repo.remote), "app").status == STATUS_PUSHED
    assert b"anthropic" not in repo.message("main")


def test_empty_repo_rewrite_is_unchanged(repo, git, isolated_tempdir):
    result = rewrite_repo(git, str(repo.remote), "empty")
    assert result.status == STATUS_UNCHANGED
    assert result.ok
    assert leftovers(isolated_tempdir) == []


def test_custom_pattern(repo, git):
    repo.commit("Start\n")
    repo.commit(f"Mixed\n\nCo-authored-by: Copilot <copilot@github.com>\n{CO_AUTHOR}\n")
    repo.push_all()
    pattern = r"^co-authored-by:.*copilot"
    assert scan_repo(git, str(repo.remote), "app", compile_pattern(pattern)).matching == 1
    assert rewrite_repo(git, str(repo.remote), "app", pattern).status == STATUS_PUSHED
    assert repo.message("main") == f"Mixed\n\n{CO_AUTHOR}\n".encode()


# --- push safety -----------------------------------------------------------------------


def test_protected_branch_changes_nothing(repo, git, isolated_tempdir):
    """With receive.denyNonFastForwards the push is rejected and, being atomic, no ref moves."""
    build_multi_branch(repo)
    repo.remote_run("config", "receive.denyNonFastForwards", "true")
    before = repo.remote_refs()

    result = rewrite_repo(git, str(repo.remote), "app")
    assert result.status == STATUS_FAILED
    assert not result.ok
    assert "refuses force-pushes" in result.reason
    assert result.detail
    assert repo.remote_refs() == before
    assert leftovers(isolated_tempdir) == []


def test_lease_protects_a_concurrent_push(repo, git, tmp_path, isolated_tempdir):
    """Someone pushes between our clone and our push: the lease rejects it, theirs survives."""
    build_multi_branch(repo)

    def someone_else_pushes():
        repo.run("checkout", "-q", "feature")
        repo.commit("Teammate's work\n", filename="teammate.txt")
        repo.run("push", "-q", "origin", "feature")

    result = rewrite_repo(git, str(repo.remote), "app", before_push=someone_else_pushes)
    assert result.status == STATUS_FAILED
    assert "someone pushed to branch feature" in result.reason

    teammate_sha = repo.run("rev-parse", "HEAD").strip()
    refs = repo.remote_refs()
    assert refs["refs/heads/feature"] == teammate_sha
    # Atomic: main wasn't rewritten either.
    assert "anthropic.com" in repo.all_messages()
    assert leftovers(isolated_tempdir) == []


# --- injection -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "template",
    [
        # Valid regexes that would execute code if they were formatted into the callback.
        r"co-authored-by: '\); import os; os.system\('touch {marker}'\) #",
        r'co-authored-by: """\); __import__\("os"\).system\("touch {marker}"\) #',
        r"co-authored-by: \n__import__\('os'\).system\('touch {marker}'\)",
    ],
)
def test_malicious_pattern_does_not_execute(repo, git, tmp_path, template):
    marker = tmp_path / "pwned"
    pattern = template.format(marker=marker.as_posix())
    compile_pattern(pattern)  # These are valid regexes...
    repo.commit("Start\n")
    repo.commit(f"Work\n\n{CO_AUTHOR}\n")
    repo.push_all()
    result = rewrite_repo(git, str(repo.remote), "app", pattern)
    # ...that match nothing here, and above all run nothing.
    assert result.status == STATUS_UNCHANGED, result
    assert not marker.exists()


def test_invalid_pattern_is_rejected_before_anything_runs(git, tmp_path, isolated_tempdir):
    marker = tmp_path / "pwned"
    with pytest.raises(PatternError):
        rewrite_repo(git, "unused", "app", f"'); import os; os.system('touch {marker}') #")
    assert not marker.exists()
    assert leftovers(isolated_tempdir) == []


# --- token handling --------------------------------------------------------------------


def _all_bytes_under(path: Path) -> bytes:
    return b"".join(p.read_bytes() for p in path.rglob("*") if p.is_file())


def test_token_never_on_disk_or_in_output(repo, git_path, isolated_tempdir):
    build_multi_branch(repo)
    REDACTOR.add_token(FAKE_TOKEN)
    git = Git.for_token(git_path, FAKE_TOKEN, allow_local_paths=True)
    encoded = base64.b64encode(f"x-access-token:{FAKE_TOKEN}".encode())
    inspected: list[Path] = []

    def inspect_clone():
        (clone,) = [p / "rewrite.git" for p in leftovers(isolated_tempdir)]
        on_disk = _all_bytes_under(clone)
        assert FAKE_TOKEN.encode() not in on_disk
        assert encoded not in on_disk
        config = (clone / "config").read_text()
        assert f"url = {repo.remote}" in config  # origin re-added with the plain URL
        inspected.append(clone)

    result = rewrite_repo(git, str(repo.remote), "app", before_push=inspect_clone)
    assert inspected, "the clone was not inspected"
    assert result.status == STATUS_PUSHED, result
    assert FAKE_TOKEN not in repr(result)
    assert leftovers(isolated_tempdir) == []


def test_git_errors_are_redacted(git_path, isolated_tempdir):
    REDACTOR.add_token(FAKE_TOKEN)
    git = Git.for_token(git_path, FAKE_TOKEN, allow_local_paths=True)
    result = rewrite_repo(git, f"/nonexistent/{FAKE_TOKEN}/repo.git", "app")
    assert result.status == STATUS_FAILED
    assert FAKE_TOKEN not in result.reason
    assert FAKE_TOKEN not in result.detail


# --- cleanup ---------------------------------------------------------------------------


def test_failed_clone_leaves_nothing_behind(git, tmp_path, isolated_tempdir):
    result = rewrite_repo(git, str(tmp_path / "missing.git"), "missing")
    assert result.status == STATUS_FAILED
    assert result.reason
    assert leftovers(isolated_tempdir) == []


def test_unexpected_error_mid_rewrite_leaves_nothing_behind(repo, git, isolated_tempdir):
    build_multi_branch(repo)
    before = repo.remote_refs()

    def explode():
        raise OSError("disk full")

    result = rewrite_repo(git, str(repo.remote), "app", before_push=explode)
    assert result.status == STATUS_FAILED
    assert "disk full" in result.reason
    assert repo.remote_refs() == before
    assert leftovers(isolated_tempdir) == []


def test_interrupt_mid_rewrite_cleans_up_and_propagates(repo, git, isolated_tempdir):
    build_multi_branch(repo)

    def interrupt():
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        rewrite_repo(git, str(repo.remote), "app", before_push=interrupt)
    assert leftovers(isolated_tempdir) == []


def test_count_matches_on_rewritten_clone_is_zero(repo, git, tmp_path):
    build_multi_branch(repo)
    assert rewrite_repo(git, str(repo.remote), "app").status == STATUS_PUSHED
    assert count_matches(git, repo.remote, PATTERN).matching == 0
