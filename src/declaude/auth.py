"""Token resolution, token redaction, and the isolated environment Git runs in.

The token only ever lives in memory and in the environment of child processes. It is
never written to disk, placed in a URL, put on a command line, or stored in .git/config.
"""

from __future__ import annotations

import base64
import logging
import os
import re
import shutil
import subprocess
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import quote

REDACTED = "[REDACTED]"

GH_TIMEOUT_SECONDS = 10

# The only URL prefix git will attach the Authorization header to.
GITHUB_GIT_URL_PREFIX = "https://github.com/"

# Real GitHub tokens are short runs of [A-Za-z0-9_]. Anything with whitespace or control
# characters is rejected so it can't inject extra HTTP header lines.
_TOKEN_RE = re.compile(r"[\x21-\x7e]{1,1024}")

SOURCE_FLAG = "--token"
SOURCE_ENV = "GITHUB_TOKEN"
SOURCE_GH = "gh auth token"

SETUP_HELP = (
    "No GitHub token found. Use one of:\n"
    "  1. Log in with the GitHub CLI:  gh auth login\n"
    "  2. Set GITHUB_TOKEN to a fine-grained personal access token with\n"
    "     'Contents: Read and write' and a short expiry (see README).\n"
    "  3. Pass --token <PAT> (not recommended: it ends up in your shell history)."
)


class AuthError(RuntimeError):
    """No usable token could be found."""


# --- redaction ---------------------------------------------------------------------


def _token_variants(token: str) -> set[str]:
    basic = f"x-access-token:{token}"
    return {
        token,
        basic,
        base64.b64encode(basic.encode()).decode(),
        quote(token, safe=""),
    }


class Redactor:
    """Replaces every registered secret (and its encoded forms) with ``[REDACTED]``."""

    def __init__(self) -> None:
        self._secrets: tuple[str, ...] = ()
        self._lock = threading.Lock()

    def add_token(self, token: str) -> None:
        if not token:
            return
        with self._lock:
            merged = set(self._secrets) | _token_variants(token)
            # Longest first, so a secret containing another is replaced whole.
            self._secrets = tuple(sorted(merged, key=len, reverse=True))

    def clear(self) -> None:
        with self._lock:
            self._secrets = ()

    def redact(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, REDACTED)
        return text

    def redact_bytes(self, data: bytes) -> bytes:
        for secret in self._secrets:
            data = data.replace(secret.encode(), REDACTED.encode())
        return data


REDACTOR = Redactor()


def redact(text: object) -> str:
    """Redact every known secret from ``text`` (converted to ``str`` first)."""
    if isinstance(text, bytes):
        return REDACTOR.redact_bytes(text).decode("utf-8", errors="replace")
    return REDACTOR.redact(str(text))


def redact_exception(exc: BaseException) -> str:
    """A printable, redacted one-line description of an exception."""
    message = str(exc)
    return redact(f"{type(exc).__name__}: {message}" if message else type(exc).__name__)


class RedactingFilter(logging.Filter):
    """Logging filter that redacts the message, arguments and any traceback text."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(record.getMessage())
        record.args = None
        if record.exc_info:
            record.exc_text = redact(logging.Formatter().formatException(record.exc_info))
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return True


# --- resolution --------------------------------------------------------------------


@dataclass(frozen=True)
class ResolvedToken:
    value: str = field(repr=False)
    source: str


def _clean(raw: str | None) -> str | None:
    if raw is None:
        return None
    raw = raw.strip()
    return raw or None


def check_token_format(token: str, source: str) -> None:
    """Reject tokens that contain whitespace, control or non-ASCII characters."""
    if not _TOKEN_RE.fullmatch(token):
        # Never echo the token itself.
        raise AuthError(
            f"The token from {source} contains characters a GitHub token can't contain "
            "(spaces, control characters or non-ASCII). Check that it was copied correctly."
        )


def token_from_gh(timeout: float = GH_TIMEOUT_SECONDS) -> str | None:
    """Ask the GitHub CLI for its token. Returns None if gh is missing or logged out."""
    gh = shutil.which("gh")
    if gh is None:
        return None
    try:
        result = subprocess.run(
            [gh, "auth", "token", "--hostname", "github.com"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return _clean(result.stdout)


def resolve_token(
    cli_token: str | None = None,
    env: Mapping[str, str] | None = None,
    gh_lookup=token_from_gh,
) -> ResolvedToken:
    """Find a token: ``--token``, then ``GITHUB_TOKEN``, then ``gh auth token``.

    Empty values fall through to the next source. The resolved token is registered with
    the global redactor before it is returned.
    """
    env = os.environ if env is None else env
    candidates = (
        (SOURCE_FLAG, lambda: _clean(cli_token)),
        (SOURCE_ENV, lambda: _clean(env.get("GITHUB_TOKEN"))),
        (SOURCE_GH, gh_lookup),
    )
    for source, lookup in candidates:
        token = lookup()
        if token:
            REDACTOR.add_token(token)
            check_token_format(token, source)
            return ResolvedToken(value=token, source=source)
    raise AuthError(SETUP_HELP)


# --- environment for git subprocesses ----------------------------------------------

# Environment variables removed from what git inherits, besides every GIT_* variable
# (which could point git at another repository, disable TLS checks, enable tracing,
# or inject config).
_STRIPPED_ENV = frozenset({"SSH_ASKPASS"})


def basic_auth_header(token: str) -> str:
    encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return f"Authorization: Basic {encoded}"


def git_config_entries(
    token: str | None = None, *, allow_local_paths: bool = False
) -> list[tuple[str, str]]:
    """The config git gets through GIT_CONFIG_* variables (never through a file)."""
    entries = [
        # No credential helper may read or store anything (macOS keychain, GCM, store).
        ("credential.helper", ""),
        # Only https may be used as a transport (no ext::, ssh, git://, or file paths).
        ("protocol.allow", "never"),
        ("protocol.https.allow", "always"),
        ("http.sslVerify", "true"),
        # Never let a redirect carry the request (and its header) somewhere else.
        ("http.followRedirects", "false"),
    ]
    if allow_local_paths:
        entries.append(("protocol.file.allow", "always"))
    if token:
        entries.append((f"http.{GITHUB_GIT_URL_PREFIX}.extraheader", basic_auth_header(token)))
    return entries


def git_env(
    token: str | None = None,
    *,
    base_env: Mapping[str, str] | None = None,
    allow_local_paths: bool = False,
) -> dict[str, str]:
    """Build the environment every git subprocess must run with.

    - Ignores the user's global and system git config (credential helpers, URL rewrites
      such as ``url.*.insteadOf``, hooks paths), so the token can't be stored or rerouted.
    - Passes the token as an ``http.https://github.com/.extraheader`` entry through
      ``GIT_CONFIG_COUNT``/``KEY``/``VALUE``, so it is never on a command line or on disk.
    - Disables interactive prompts so git fails fast instead of hanging.

    ``allow_local_paths`` permits local-path remotes; only tests should need it.
    """
    base = os.environ if base_env is None else base_env
    env = {
        key: value
        for key, value in base.items()
        if not key.upper().startswith("GIT_") and key.upper() not in _STRIPPED_ENV
    }
    env.update(
        {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GCM_INTERACTIVE": "never",
        }
    )
    entries = git_config_entries(token, allow_local_paths=allow_local_paths)
    env["GIT_CONFIG_COUNT"] = str(len(entries))
    for index, (key, value) in enumerate(entries):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env
