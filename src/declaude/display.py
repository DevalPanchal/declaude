"""Terminal output: the scan report, safely rendered.

Commit subjects, repository names and git error text come from outside (repository
contents, the GitHub API, remote servers). Before display they have ANSI escapes and
control/bidi characters removed, and they are rendered as ``rich.text.Text`` so rich
markup in them (``[bold]``, ``[link=...]``) is shown literally, never interpreted.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from rich.console import Console
from rich.table import Table
from rich.text import Text

from declaude.auth import redact
from declaude.github_api import Repo
from declaude.rewriter import ScanResult

MAX_SUBJECT_LENGTH = 72
MAX_NAMES_PER_GROUP = 10

# CSI (ESC [ ... final), OSC (ESC ] ... BEL or ESC \), and other two-byte ESC sequences.
_ANSI_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"
    r"|\x1b[@-Z\\-_]"
    r"|\x9b[0-?]*[ -/]*[@-~]"
)


def clean_text(value: object, max_length: int | None = MAX_SUBJECT_LENGTH) -> str:
    """Make untrusted text safe to print: redacted, one line, no escapes or controls."""
    text = _ANSI_RE.sub("", redact(value))
    out = []
    for char in text:
        category = unicodedata.category(char)
        if char in "\t\n\r":
            out.append(" ")
        elif category in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"):
            continue  # Controls, bidi overrides, zero-width chars, unassigned, separators.
        else:
            out.append(char)
    text = " ".join("".join(out).split())
    if max_length is not None and len(text) > max_length:
        text = text[: max_length - 1].rstrip() + "…"
    return text


def safe(value: object, max_length: int | None = MAX_SUBJECT_LENGTH) -> Text:
    """Cleaned text as a rich ``Text`` (markup is never interpreted)."""
    return Text(clean_text(value, max_length))


def make_console(**kwargs) -> Console:
    # highlight=False: don't colour numbers/URLs found in untrusted strings.
    # soft_wrap=True: plain lines (warnings, commands) are never broken mid-sentence at a
    # guessed width (80 columns when piped); the terminal wraps them. Tables still fit.
    kwargs.setdefault("soft_wrap", True)
    return Console(highlight=False, **kwargs)


_SKIP_LABELS = {
    "fork": "forks",
    "archived": "archived",
    "private": "private (--public-only)",
}


def render_skipped(console: Console, skipped: Sequence[tuple[str, str]]) -> None:
    """List skipped repositories grouped by reason; invalid ones with their reason."""
    if not skipped:
        return
    groups: dict[str, list[str]] = {}
    invalid: list[tuple[str, str]] = []
    for name, reason in skipped:
        if reason in _SKIP_LABELS:
            groups.setdefault(reason, []).append(name)
        else:
            invalid.append((name, reason))

    console.print(Text(f"Skipped {len(skipped)} repositories:", style="bold"))
    for reason, names in groups.items():
        shown = ", ".join(clean_text(n, 100) for n in names[:MAX_NAMES_PER_GROUP])
        more = len(names) - MAX_NAMES_PER_GROUP
        line = f"  {_SKIP_LABELS[reason]} ({len(names)}): {shown}"
        if more > 0:
            line += f", and {more} more"
        console.print(Text(line))
    for name, reason in invalid:
        console.print(Text(f"  {clean_text(name, 100)}: {clean_text(reason, 200)}"))


def render_report(
    console: Console,
    results: Iterable[ScanResult],
    repos: Mapping[str, Repo],
) -> None:
    """Table of affected repositories, then any that couldn't be scanned."""
    results = sorted(results, key=lambda r: r.name.lower())
    affected = [r for r in results if r.affected]
    failed = [r for r in results if r.error]

    if affected:
        table = Table(title="Repositories with matching commits", title_justify="left")
        table.add_column("Repository", no_wrap=True)
        table.add_column("Visibility")
        table.add_column("Commits", justify="right")
        table.add_column("Sample commit subjects")
        for result in affected:
            repo = repos.get(result.name)
            visibility = "?" if repo is None else ("private" if repo.private else "public")
            samples = Text("\n").join(safe(s) for s in result.samples)
            table.add_row(
                safe(result.name, 100),
                visibility,
                f"{result.matching} of {result.total}",
                samples,
            )
        console.print(table)
        total = sum(r.matching for r in affected)
        console.print(
            Text(f"{total} matching commit(s) in {len(affected)} repository(ies).", style="bold")
        )
    else:
        console.print(Text("No matching commits found.", style="bold green"))

    if failed:
        console.print(Text(f"Could not scan {len(failed)} repository(ies):", style="bold red"))
        for result in failed:
            console.print(
                Text(f"  {clean_text(result.name, 100)}: {clean_text(result.error, 300)}")
            )


REWRITE_WARNINGS = (
    "Commit IDs change from the first affected commit onward, on every branch and tag.",
    "Collaborators' clones and open pull requests based on these branches will diverge.",
    "Signed commits and tags lose their signatures.",
    "Old commits can stay reachable on GitHub (pull request refs, caches) for a while.",
)


def render_plan(
    console: Console, selected: Sequence[ScanResult], repos: Mapping[str, Repo]
) -> None:
    """What is about to be rewritten and force-pushed, and what that means."""
    console.print(
        Text(
            f"About to rewrite and force-push {len(selected)} repository(ies):",
            style="bold yellow",
        )
    )
    for result in selected:
        repo = repos.get(result.name)
        label = repo.full_name if repo else result.name
        console.print(Text(f"  {clean_text(label, 140)}  ({result.matching} commit(s))"))
    console.print(Text("This rewrites published history:", style="bold"))
    for warning in REWRITE_WARNINGS:
        console.print(Text(f"  - {warning}"))


# Summary statuses beyond the rewriter's pushed / unchanged / failed.
STATUS_SKIPPED = "skipped"
STATUS_UNKNOWN = "unknown"

_STATUS_STYLES = {
    "pushed": "green",
    "unchanged": "dim",
    "failed": "bold red",
    STATUS_SKIPPED: "yellow",
    STATUS_UNKNOWN: "bold magenta",
}


@dataclass(frozen=True)
class SummaryRow:
    name: str
    status: str
    detail: str = ""


def render_summary(console: Console, rows: Sequence[SummaryRow]) -> None:
    """Final table: what was pushed, what failed (and why), what was skipped."""
    if not rows:
        return
    table = Table(title="Summary", title_justify="left")
    table.add_column("Repository", no_wrap=True)
    table.add_column("Result")
    table.add_column("Details")
    for row in rows:
        table.add_row(
            safe(row.name, 100),
            Text(row.status, style=_STATUS_STYLES.get(row.status, "")),
            safe(row.detail, 300),
        )
    console.print(table)
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.status] = counts.get(row.status, 0) + 1
    order = ["pushed", "failed", STATUS_UNKNOWN, STATUS_SKIPPED, "unchanged"]
    parts = [f"{counts[s]} {s}" for s in order if counts.get(s)]
    console.print(Text(", ".join(parts) + ".", style="bold"))


def render_failure_detail(console: Console, detail: str, max_lines: int = 15) -> None:
    """Git's (redacted, cleaned) output under a failed repository, dimmed."""
    for line in detail.splitlines()[-max_lines:]:
        cleaned = clean_text(line, 200)
        if cleaned:
            console.print(Text(f"    {cleaned}", style="dim"))


CLAUDE_SETTINGS_SNIPPET = """{
  "attribution": {
    "commit": "",
    "pr": ""
  }
}"""


def render_next_steps(console: Console, pushed: Sequence[Repo]) -> None:
    """After a successful rewrite: re-sync local clones, and stop new trailers."""
    if not pushed:
        return
    console.print()
    console.print(Text("Next steps", style="bold"))
    console.print(
        Text("1. Your local clones still have the old history. The simplest fix is a fresh clone:")
    )
    for repo in pushed:
        console.print(Text(f"     git clone {repo.clone_url}"))
    console.print(
        Text(
            "   Or, in an existing clone with no unpushed work (this discards local changes "
            "on the branch):"
        )
    )
    console.print(Text("     git fetch --all --prune"))
    console.print(Text("     git reset --hard origin/<branch>"))
    console.print(
        Text(
            "2. To stop Claude Code adding the trailer to new commits, put this in "
            "~/.claude/settings.json:"
        )
    )
    for line in CLAUDE_SETTINGS_SNIPPET.splitlines():
        console.print(Text(f"     {line}"))
    console.print(
        Text('   (Claude Code v2.1.281+ also accepts "attribution": false. See the README.)')
    )
