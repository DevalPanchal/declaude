"""Command-line entry point.

Phase 1 placeholder: only ``--version`` and the startup checks exist. Scanning, the
interactive selection and rewriting arrive in Phase 4.
"""

from __future__ import annotations

import argparse
import sys

from declaude import __version__
from declaude.preflight import PreflightError, run_preflight

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="declaude",
        description="Remove Claude co-author trailers from your GitHub commit history.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: list[str] | None = None) -> int:
    build_parser().parse_args(argv)
    try:
        run_preflight()
    except PreflightError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    print("declaude: scanning is not implemented yet.", file=sys.stderr)
    return EXIT_FAILURE
