"""Safe rendering of untrusted text and the scan report (issue #9)."""

from __future__ import annotations

import io

import pytest

from conftest import FAKE_TOKEN
from declaude.auth import REDACTED, REDACTOR
from declaude.display import clean_text, make_console, render_report, render_skipped
from declaude.github_api import Repo
from declaude.rewriter import ScanResult


def capture():
    buf = io.StringIO()
    return make_console(file=buf, width=200, color_system=None), buf


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("plain subject", "plain subject"),
        ("\x1b[31mred\x1b[0m", "red"),
        ("\x1b]8;;https://evil.example\x07click\x1b]8;;\x07", "click"),
        ("\x1b]0;title\x1b\\text", "text"),
        ("clear\x1b[2J\x1b[H", "clear"),
        ("bell\x07 null\x00 del\x7f", "bell null del"),
        ("rtl ‮override‬", "rtl override"),
        ("zero​width", "zerowidth"),
        ("tab\tand\nnewline\r\n", "tab and newline"),
        ("  lots   of   space  ", "lots of space"),
        ("café 🤖 日本", "café 🤖 日本"),
        ("\x9b31mc1 csi", "c1 csi"),
    ],
)
def test_clean_text(raw, expected):
    assert clean_text(raw) == expected


def test_clean_text_truncates():
    out = clean_text("x" * 200, max_length=10)
    assert len(out) == 10
    assert out.endswith("…")


def test_clean_text_redacts():
    REDACTOR.add_token(FAKE_TOKEN)
    assert clean_text(f"token {FAKE_TOKEN}") == f"token {REDACTED}"


def repo(name, private=False):
    return Repo(
        name, "octo", f"https://github.com/octo/{name}.git", private, False, False, "main", 1
    )


def test_report_table_and_markup_is_literal():
    console, buf = capture()
    results = [
        ScanResult("zeta", matching=1, total=4, samples=["[link=https://evil]x[/link]"]),
        ScanResult("alpha", matching=2, total=9, samples=["Add parser", "Fix bug"]),
        ScanResult("clean", matching=0, total=5),
    ]
    render_report(console, results, {"zeta": repo("zeta", True), "alpha": repo("alpha")})
    out = buf.getvalue()
    assert out.index("alpha") < out.index("zeta")  # Sorted by name.
    assert "clean" not in out  # Unaffected repos aren't listed.
    assert "[link=https://evil]x[/link]" in out
    assert "2 of 9" in out and "1 of 4" in out
    assert "private" in out and "public" in out
    assert "3 matching commit(s) in 2 repository(ies)" in out


def test_report_nothing_found():
    console, buf = capture()
    render_report(console, [ScanResult("a", total=3), ScanResult("b", empty=True)], {})
    assert "No matching commits found" in buf.getvalue()


def test_report_lists_scan_failures():
    console, buf = capture()
    render_report(console, [ScanResult("a", error="network error: \x1b[31mboom")], {})
    out = buf.getvalue()
    assert "Could not scan 1 repository" in out
    assert "a: network error: boom" in out


def test_skipped_grouped_by_reason():
    console, buf = capture()
    skipped = [(f"fork{i}", "fork") for i in range(12)] + [
        ("old", "archived"),
        ("secret", "private"),
        ("we\x1bird", "invalid: Unexpected clone URL"),
    ]
    render_skipped(console, skipped)
    out = buf.getvalue()
    assert "Skipped 15 repositories" in out
    assert "forks (12): fork0" in out
    assert "and 2 more" in out
    assert "archived (1): old" in out
    assert "private (--public-only) (1): secret" in out
    assert "weird: invalid: Unexpected clone URL" in out


def test_skipped_empty_prints_nothing():
    console, buf = capture()
    render_skipped(console, [])
    assert buf.getvalue() == ""


def test_claude_settings_snippet_is_valid_json():
    import json

    from declaude.display import CLAUDE_SETTINGS_SNIPPET

    assert json.loads(CLAUDE_SETTINGS_SNIPPET) == {"attribution": {"commit": "", "pr": ""}}


def test_next_steps_lists_only_given_repos():
    from declaude.display import render_next_steps

    console, buf = capture()
    render_next_steps(console, [repo("app")])
    out = buf.getvalue()
    assert "git clone https://github.com/octo/app.git" in out
    assert "git fetch --all --prune" in out


def test_next_steps_empty_prints_nothing():
    from declaude.display import render_next_steps

    console, buf = capture()
    render_next_steps(console, [])
    assert buf.getvalue() == ""


def test_plain_lines_are_not_hard_wrapped():
    """Warnings and commands stay on one line even when the console is narrow."""
    from declaude.display import REWRITE_WARNINGS, render_plan

    buf = io.StringIO()
    console = make_console(file=buf, width=40, color_system=None)
    render_plan(console, [ScanResult("app", matching=1, total=2)], {"app": repo("app")})
    out = buf.getvalue()
    for warning in REWRITE_WARNINGS:
        assert f"  - {warning}\n" in out
