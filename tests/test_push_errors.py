"""Unit tests: push arguments and readable, redacted failure reasons (issues #4, #5)."""

from __future__ import annotations

import pytest

from conftest import FAKE_TOKEN
from declaude.auth import REDACTED, REDACTOR
from declaude.rewriter import MESSAGE_CALLBACK, build_push_args, describe_git_failure


def test_push_is_atomic_and_leases_every_ref():
    old = {"refs/heads/main": "a" * 40, "refs/heads/dev": "b" * 40, "refs/tags/v1": "c" * 40}
    new = {"refs/heads/main": "d" * 40, "refs/heads/dev": "b" * 40, "refs/tags/v1": "e" * 40}
    args = build_push_args(old, new)
    assert args[:3] == ["push", "--atomic", "--porcelain"]
    assert "--force" not in args
    for ref, sha in old.items():
        assert f"--force-with-lease={ref}:{sha}" in args
    separator = args.index("--")
    assert args[separator + 1] == "origin"
    assert sorted(args[separator + 2 :]) == sorted(f"{r}:{r}" for r in new)
    # No forcing '+' refspecs: those would bypass the lease.
    assert not any(a.startswith("+") for a in args)


def test_callback_is_fixed_text():
    assert "DECLAUDE_PATTERN" not in MESSAGE_CALLBACK  # read inside declaude, not here
    assert MESSAGE_CALLBACK == (
        "from declaude.trailers import strip_trailers_from_env\n"
        "return strip_trailers_from_env(message)\n"
    )


GH006 = """\
remote: error: GH006: Protected branch update failed for refs/heads/main.
remote: error: Cannot force-push to this branch
To https://github.com/octo/app.git
!\trefs/heads/dev:refs/heads/dev\t[remote rejected] (atomic push failed)
!\trefs/heads/main:refs/heads/main\t[remote rejected] (protected branch hook declined)
Done
error: failed to push some refs to 'https://github.com/octo/app.git'
"""

GH013 = """\
remote: error: GH013: Repository rule violations found for refs/heads/release/1.2.
remote: - Cannot force-push to this branch
!\trefs/heads/release/1.2:refs/heads/release/1.2\t[remote rejected] (push declined)
"""

STALE = """\
To /tmp/remote.git
!\trefs/heads/feature:refs/heads/feature\t[rejected] (atomic push failed)
!\trefs/heads/main:refs/heads/main\t[rejected] (stale info)
Done
error: failed to push some refs to '/tmp/remote.git'
"""

DENY_NFF = """\
remote: error: denying non-fast-forward refs/heads/main (you should fetch first)
To /tmp/remote.git
!\trefs/heads/main:refs/heads/main\t[remote rejected] (non-fast-forward)
"""


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        (GH006, "protected branch main"),
        (GH013, "branch release/1.2 is blocked by a repository ruleset"),
        (STALE, "someone pushed to branch main after it was cloned"),
        (DENY_NFF, "refuses force-pushes to branch main"),
        (
            "remote: Permission to octo/app.git denied to octo.\n"
            "fatal: unable to access 'https://github.com/octo/app.git/': "
            "The requested URL returned error: 403",
            "permission denied",
        ),
        (
            "fatal: could not read Username for 'https://github.com': terminal prompts disabled",
            "authentication failed",
        ),
        (
            "fatal: unable to access 'https://github.com/octo/app.git/': "
            "Could not resolve host: github.com",
            "network error: unable to access",
        ),
        ("git push timed out after 3600 seconds", "network error"),
        ("remote: Repository not found.\nfatal: repository not found", "repository not found"),
        ("fatal: something odd happened", "something odd happened"),
        ("", "git failed without an error message"),
    ],
)
def test_describe_git_failure(output, expected):
    assert expected in describe_git_failure(output)


def test_tag_rejection_names_the_tag():
    output = "!\trefs/tags/v1.0:refs/tags/v1.0\t[remote rejected] (hook declined)\n"
    assert describe_git_failure(output) == (
        "tag v1.0 was rejected: remote rejected (hook declined); nothing was changed"
    )


def test_human_readable_status_lines_are_understood():
    output = " ! [rejected]        main -> main (stale info)\n"
    assert "someone pushed to main" in describe_git_failure(output)


def test_failure_reason_is_redacted():
    REDACTOR.add_token(FAKE_TOKEN)
    output = f"fatal: unable to access 'https://x-access-token:{FAKE_TOKEN}@github.com/': odd"
    reason = describe_git_failure(output)
    assert FAKE_TOKEN not in reason
    assert REDACTED in reason
