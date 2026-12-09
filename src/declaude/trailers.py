"""Find and strip co-author trailer lines from commit messages.

``strip_trailers`` is the single source of truth: the scan uses it to count affected
commits, and git-filter-repo's message callback uses it to rewrite them, so the counts
always match what actually gets rewritten.

Messages are handled as raw bytes. Each line is decoded with ``surrogateescape`` only to
test it against the pattern; lines that are kept are copied byte-for-byte, so messages
that aren't valid UTF-8 survive untouched.
"""

from __future__ import annotations

import functools
import os
import re

# Name of the environment variable git-filter-repo's callback reads the pattern from.
PATTERN_ENV = "DECLAUDE_PATTERN"

MAX_PATTERN_LENGTH = 1000

# Matched case-insensitively against one line at a time (without its line ending):
#   Co-Authored-By: Claude Opus 4.5 <noreply@anthropic.com>
#   🤖 Generated with [Claude Code](https://claude.com/claude-code)
DEFAULT_PATTERN = (
    r"^\s*co-authored-by:.*<[^<>@\s]+@anthropic\.com>\s*$"
    r"|^\s*(?:\U0001F916️?\s*)?generated with \[claude code\]\([^()\s]*\)\s*$"
)

# Lines a pattern must not match with an empty (zero-length) match. A pattern that does
# would treat every line as a trailer.
_EMPTY_MATCH_PROBES = ("", " ", "a", "Fix the bug", "Body text.", "\t", "-")


class PatternError(ValueError):
    """The ``--pattern`` regex is invalid or unsafe to use."""


def compile_pattern(pattern: str | None = None) -> re.Pattern[str]:
    """Compile and validate a line pattern (case-insensitive). ``None`` means the default.

    Rejects patterns that don't compile, are absurdly long, or can match an empty string.
    """
    if pattern is None:
        pattern = DEFAULT_PATTERN
    if not isinstance(pattern, str) or not pattern:
        raise PatternError("The pattern must be a non-empty regular expression.")
    if len(pattern) > MAX_PATTERN_LENGTH:
        raise PatternError(f"The pattern is longer than {MAX_PATTERN_LENGTH} characters.")
    try:
        compiled = re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        raise PatternError(f"Invalid regular expression: {exc}") from None
    for probe in _EMPTY_MATCH_PROBES:
        if any(m.end() == m.start() for m in compiled.finditer(probe)):
            raise PatternError(
                "The pattern can match an empty string, so it would match every line. "
                "Make it match the trailer text itself."
            )
    return compiled


def _line_matches(pattern: re.Pattern[str], line: bytes) -> bool:
    text = line.decode("utf-8", errors="surrogateescape")
    # Only a non-empty match counts, as a second line of defence against patterns that
    # slipped past compile_pattern's probes.
    return any(m.end() > m.start() for m in pattern.finditer(text))


def _split_ending(line: bytes) -> tuple[bytes, bytes]:
    """Split a line into its content and its ending (``\\r\\n``, ``\\n`` or nothing)."""
    if line.endswith(b"\r\n"):
        return line[:-2], b"\r\n"
    if line.endswith(b"\n"):
        return line[:-1], b"\n"
    return line, b""


def _is_blank(content: bytes) -> bool:
    return not content.strip()


def strip_trailers(msg: bytes, pattern: re.Pattern[str] | None = None) -> bytes:
    """Remove matching trailer lines from a raw commit (or tag) message.

    - The first line (the subject) is never removed.
    - Blank lines left behind by a removal are collapsed, and trailing blank lines are
      dropped, so the message ends with a single newline.
    - CRLF line endings are preserved.
    - If nothing matches, ``msg`` is returned unchanged (the same bytes), so commits
      without a trailer keep their IDs.
    """
    if pattern is None:
        pattern = _default_pattern()
    lines = msg.split(b"\n")
    # Reattach the "\n" that split() removed; the last piece has none.
    pieces = [line + b"\n" for line in lines[:-1]]
    if lines[-1]:
        pieces.append(lines[-1])

    if not any(_line_matches(pattern, _split_ending(p)[0]) for p in pieces[1:]):
        return msg

    kept: list[bytes] = pieces[:1]
    removed_since_text = False
    for piece in pieces[1:]:
        content, _ending = _split_ending(piece)
        if _line_matches(pattern, content):
            removed_since_text = True
            continue
        if _is_blank(content):
            previous_blank = _is_blank(_split_ending(kept[-1])[0])
            if removed_since_text and previous_blank:
                continue  # A blank line made redundant by a removal.
        else:
            removed_since_text = False
        kept.append(piece)

    # Drop trailing blank lines (never the subject).
    while len(kept) > 1 and _is_blank(_split_ending(kept[-1])[0]):
        kept.pop()

    newline = b"\r\n" if b"\r\n" in msg else b"\n"
    content, ending = _split_ending(kept[-1])
    kept[-1] = content + (ending or newline)
    return b"".join(kept)


def has_trailers(msg: bytes, pattern: re.Pattern[str] | None = None) -> bool:
    """True if ``strip_trailers`` would change ``msg``."""
    return strip_trailers(msg, pattern) != msg


@functools.lru_cache(maxsize=1)
def _default_pattern() -> re.Pattern[str]:
    return compile_pattern(None)


@functools.lru_cache(maxsize=8)
def _cached_pattern(pattern: str) -> re.Pattern[str]:
    return compile_pattern(pattern)


def strip_trailers_from_env(msg: bytes) -> bytes:
    """Entry point for git-filter-repo's message callback.

    The pattern comes from the ``DECLAUDE_PATTERN`` environment variable (validated again
    here), never from code text, so a malicious pattern can't inject Python.
    """
    raw = os.environ.get(PATTERN_ENV)
    pattern = _cached_pattern(raw) if raw else _default_pattern()
    return strip_trailers(msg, pattern)
