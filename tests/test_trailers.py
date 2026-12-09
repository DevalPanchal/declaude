"""Unit tests for trailer matching and stripping (issue #1)."""

from __future__ import annotations

import pytest

from declaude import trailers
from declaude.trailers import (
    DEFAULT_PATTERN,
    PATTERN_ENV,
    PatternError,
    compile_pattern,
    has_trailers,
    strip_trailers,
    strip_trailers_from_env,
)

CO_AUTHOR = b"Co-Authored-By: Claude <noreply@anthropic.com>"
GENERATED = "🤖 Generated with [Claude Code](https://claude.com/claude-code)".encode()


# --- default pattern -----------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "Co-Authored-By: Claude <noreply@anthropic.com>",
        "Co-authored-by: Claude Opus 4.5 <noreply@anthropic.com>",
        "co-authored-by: Claude Sonnet 4 <noreply@anthropic.com>  ",
        "CO-AUTHORED-BY: claude <NoReply@Anthropic.COM>",
        "  Co-Authored-By: Claude <claude@anthropic.com>",
        "🤖 Generated with [Claude Code](https://claude.com/claude-code)",
        "🤖 Generated with [Claude Code](https://claude.ai/code)",
        "Generated with [Claude Code](https://claude.ai/code)",
    ],
)
def test_default_pattern_matches_claude_lines(line):
    assert compile_pattern().search(line)


@pytest.mark.parametrize(
    "line",
    [
        "Co-Authored-By: Claude Shannon <claude@example.com>",  # a human named Claude
        "Co-Authored-By: Jane <jane@anthropic.com.evil.example>",
        "Co-Authored-By: Jane <jane@notanthropic.com>",
        "Signed-off-by: Claude <noreply@anthropic.com>",
        "Mention noreply@anthropic.com in the docs",
        "Generated with [Claude Code] by hand",
        "Reviewed-by: someone",
    ],
)
def test_default_pattern_leaves_other_lines(line):
    assert not compile_pattern().search(line)


# --- pattern validation ----------------------------------------------------------------


@pytest.mark.parametrize("pattern", ["", ".*", "x*", "(claude)?", r"\b", "^", "$", "^$", "(?m)^"])
def test_patterns_that_match_empty_strings_are_rejected(pattern):
    with pytest.raises(PatternError):
        compile_pattern(pattern)


def test_invalid_regex_is_rejected():
    with pytest.raises(PatternError, match="Invalid regular expression"):
        compile_pattern("co-authored-by: (claude")


def test_overlong_pattern_is_rejected():
    with pytest.raises(PatternError, match="longer than"):
        compile_pattern("a" * 2000)


def test_custom_pattern_is_case_insensitive():
    assert compile_pattern(r"^co-authored-by: copilot").search("Co-Authored-By: Copilot <x@y>")


def test_default_pattern_compiles():
    assert compile_pattern(None).pattern == DEFAULT_PATTERN


# --- stripping -------------------------------------------------------------------------


def test_typical_claude_message():
    msg = b"Add parser\n\nHandles nested lists.\n\n" + GENERATED + b"\n\n" + CO_AUTHOR + b"\n"
    assert strip_trailers(msg) == b"Add parser\n\nHandles nested lists.\n"


def test_subject_and_trailer_only():
    assert strip_trailers(b"Fix typo\n\n" + CO_AUTHOR + b"\n") == b"Fix typo\n"


def test_other_trailers_are_kept():
    msg = b"Fix\n\nBody\n\nSigned-off-by: Kent <k@example.com>\n" + CO_AUTHOR + b"\n"
    assert strip_trailers(msg) == b"Fix\n\nBody\n\nSigned-off-by: Kent <k@example.com>\n"


def test_trailer_between_other_trailers():
    msg = b"Fix\n\nA: 1\n" + CO_AUTHOR + b"\nB: 2\n"
    assert strip_trailers(msg) == b"Fix\n\nA: 1\nB: 2\n"


def test_human_named_claude_is_untouched():
    msg = b"Pair work\n\nCo-Authored-By: Claude Shannon <claude@example.com>\n"
    assert strip_trailers(msg) is msg


def test_no_match_returns_identical_bytes():
    msg = b"Subject\n\n\n\nBody with   double blanks\n\n\n"
    assert strip_trailers(msg) is msg
    assert not has_trailers(msg)


def test_subject_is_never_removed():
    msg = CO_AUTHOR + b"\n\n" + CO_AUTHOR + b"\n"
    assert strip_trailers(msg) == CO_AUTHOR + b"\n"


def test_subject_only_message_matching_pattern_is_unchanged():
    assert strip_trailers(CO_AUTHOR) == CO_AUTHOR


def test_empty_message():
    assert strip_trailers(b"") == b""


def test_crlf_message():
    msg = b"Fix\r\n\r\nBody\r\n\r\n" + CO_AUTHOR + b"\r\n"
    assert strip_trailers(msg) == b"Fix\r\n\r\nBody\r\n"


def test_crlf_message_without_final_newline():
    msg = b"Fix\r\n\r\nBody\r\n\r\n" + CO_AUTHOR
    assert strip_trailers(msg) == b"Fix\r\n\r\nBody\r\n"


def test_message_without_final_newline_ends_with_one():
    assert strip_trailers(b"Fix\n\nBody\n\n" + CO_AUTHOR) == b"Fix\n\nBody\n"


def test_trailing_blank_lines_collapse_to_single_newline():
    msg = b"Fix\n\nBody\n\n" + CO_AUTHOR + b"\n\n\n   \n"
    assert strip_trailers(msg) == b"Fix\n\nBody\n"


def test_blank_lines_left_in_the_middle_collapse():
    msg = b"Fix\n\nPart one\n\n" + GENERATED + b"\n\nPart two\n"
    assert strip_trailers(msg) == b"Fix\n\nPart one\n\nPart two\n"


def test_non_utf8_message_is_safe():
    msg = b"Caf\xe9 fix\n\nLatin-1 body \xff\xfe\n\n" + CO_AUTHOR + b"\n"
    assert strip_trailers(msg) == b"Caf\xe9 fix\n\nLatin-1 body \xff\xfe\n"


def test_non_utf8_without_match_is_identical():
    msg = b"\xff\xfe\x00 binary-ish\n\n\x80\x81\n"
    assert strip_trailers(msg) is msg


def test_idempotent():
    msg = b"Fix\n\nBody\n\n" + GENERATED + b"\n\n" + CO_AUTHOR + b"\n"
    once = strip_trailers(msg)
    assert strip_trailers(once) is once


def test_custom_pattern():
    pattern = compile_pattern(r"^co-authored-by:.*copilot")
    msg = b"Fix\n\nCo-authored-by: Copilot <copilot@github.com>\n" + CO_AUTHOR + b"\n"
    assert strip_trailers(msg, pattern) == b"Fix\n\n" + CO_AUTHOR + b"\n"


def test_zero_length_matches_never_strip_lines():
    """Even a pattern that slipped past validation can't strip lines with empty matches."""
    import re

    sneaky = re.compile(r"(?=Body)")  # Zero-width lookahead: matches, but with length 0.
    msg = b"Fix\n\nBody\n"
    assert strip_trailers(msg, sneaky) is msg


# --- the git-filter-repo entry point ---------------------------------------------------


def test_strip_from_env_uses_default_when_unset(monkeypatch):
    monkeypatch.delenv(PATTERN_ENV, raising=False)
    assert strip_trailers_from_env(b"Fix\n\n" + CO_AUTHOR + b"\n") == b"Fix\n"


def test_strip_from_env_reads_pattern(monkeypatch):
    monkeypatch.setenv(PATTERN_ENV, r"^Reviewed-by: bot$")
    msg = b"Fix\n\nReviewed-by: bot\n" + CO_AUTHOR + b"\n"
    assert strip_trailers_from_env(msg) == b"Fix\n\n" + CO_AUTHOR + b"\n"


def test_strip_from_env_validates_pattern(monkeypatch):
    trailers._cached_pattern.cache_clear()
    monkeypatch.setenv(PATTERN_ENV, ".*")
    with pytest.raises(PatternError):
        strip_trailers_from_env(b"Fix\n")
