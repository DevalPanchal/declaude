from __future__ import annotations

import base64
import logging
import os
import subprocess

import pytest

from conftest import FAKE_TOKEN
from declaude import auth
from declaude.auth import (
    REDACTED,
    REDACTOR,
    AuthError,
    RedactingFilter,
    ResolvedToken,
    git_env,
    redact,
    redact_exception,
    resolve_token,
)


def _no_gh():
    raise AssertionError("gh lookup should not run")


# --- resolve_token -------------------------------------------------------------------


def test_flag_wins_over_env_and_gh():
    resolved = resolve_token("flag-token", env={"GITHUB_TOKEN": "env-token"}, gh_lookup=_no_gh)
    assert resolved == ResolvedToken("flag-token", auth.SOURCE_FLAG)


@pytest.mark.parametrize("cli_token", [None, "", "   "])
def test_env_used_when_flag_missing_or_empty(cli_token):
    resolved = resolve_token(cli_token, env={"GITHUB_TOKEN": "env-token\n"}, gh_lookup=_no_gh)
    assert resolved == ResolvedToken("env-token", auth.SOURCE_ENV)


@pytest.mark.parametrize("env", [{}, {"GITHUB_TOKEN": ""}, {"GITHUB_TOKEN": "  \n"}])
def test_gh_used_last(env):
    resolved = resolve_token(None, env=env, gh_lookup=lambda: "gh-token")
    assert resolved == ResolvedToken("gh-token", auth.SOURCE_GH)


def test_no_token_anywhere_gives_setup_help():
    with pytest.raises(AuthError, match="gh auth login"):
        resolve_token(None, env={}, gh_lookup=lambda: None)


@pytest.mark.parametrize("bad", ["abc def", "abc\r\nX-Evil: 1", "tok\x00en", "tökén"])
def test_malformed_token_rejected_without_echoing_it(bad):
    with pytest.raises(AuthError) as excinfo:
        resolve_token(bad, env={}, gh_lookup=_no_gh)
    assert bad.strip() not in str(excinfo.value)
    assert "--token" in str(excinfo.value)


def test_resolved_token_is_registered_for_redaction():
    resolve_token(FAKE_TOKEN, env={}, gh_lookup=_no_gh)
    assert redact(f"oops {FAKE_TOKEN} leaked") == f"oops {REDACTED} leaked"


def test_resolved_token_repr_hides_value():
    resolved = ResolvedToken(FAKE_TOKEN, auth.SOURCE_ENV)
    assert FAKE_TOKEN not in repr(resolved)
    assert FAKE_TOKEN not in str(resolved)


# --- token_from_gh -------------------------------------------------------------------


def test_gh_not_installed(monkeypatch):
    monkeypatch.setattr(auth.shutil, "which", lambda name: None)
    assert auth.token_from_gh() is None


def test_gh_success_uses_list_args_and_hostname(monkeypatch):
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, stdout=f"{FAKE_TOKEN}\n", stderr="")

    monkeypatch.setattr(auth.shutil, "which", lambda name: "/usr/bin/gh")
    monkeypatch.setattr(auth.subprocess, "run", run)
    assert auth.token_from_gh() == FAKE_TOKEN
    (args, kwargs) = calls[0]
    assert args == ["/usr/bin/gh", "auth", "token", "--hostname", "github.com"]
    assert kwargs.get("shell", False) is False
    assert kwargs["timeout"] == auth.GH_TIMEOUT_SECONDS


def test_gh_logged_out(monkeypatch):
    monkeypatch.setattr(auth.shutil, "which", lambda name: "/usr/bin/gh")
    monkeypatch.setattr(
        auth.subprocess,
        "run",
        lambda args, **kw: subprocess.CompletedProcess(args, 1, stdout="", stderr="not logged in"),
    )
    assert auth.token_from_gh() is None


@pytest.mark.parametrize("exc", [subprocess.TimeoutExpired(["gh"], 10), PermissionError("no")])
def test_gh_failure_to_run(monkeypatch, exc):
    def run(*args, **kwargs):
        raise exc

    monkeypatch.setattr(auth.shutil, "which", lambda name: "/usr/bin/gh")
    monkeypatch.setattr(auth.subprocess, "run", run)
    assert auth.token_from_gh() is None


# --- redaction -----------------------------------------------------------------------


def test_redacts_all_encoded_forms():
    token = "abc/def+ghi_0123456789"
    REDACTOR.add_token(token)
    basic = f"x-access-token:{token}"
    b64 = base64.b64encode(basic.encode()).decode()
    text = f"raw={token} basic={basic} header=Basic {b64} url=abc%2Fdef%2Bghi_0123456789"
    redacted = redact(text)
    assert token not in redacted
    assert b64 not in redacted
    assert "abc%2Fdef" not in redacted
    assert redacted.count(REDACTED) == 4


def test_redacts_bytes():
    REDACTOR.add_token(FAKE_TOKEN)
    assert redact(f"fatal: {FAKE_TOKEN}".encode()) == f"fatal: {REDACTED}"


def test_empty_token_is_ignored():
    REDACTOR.add_token("")
    assert redact("nothing to hide") == "nothing to hide"


def test_multiple_tokens():
    REDACTOR.add_token("first-token-aaaa")
    REDACTOR.add_token("second-token-bbbb")
    assert redact("first-token-aaaa second-token-bbbb") == f"{REDACTED} {REDACTED}"


def test_redact_exception():
    REDACTOR.add_token(FAKE_TOKEN)
    message = redact_exception(RuntimeError(f"bad credentials {FAKE_TOKEN}"))
    assert message == f"RuntimeError: bad credentials {REDACTED}"
    assert redact_exception(KeyboardInterrupt()) == "KeyboardInterrupt"


def test_logging_filter_redacts_message_args_and_traceback():
    REDACTOR.add_token(FAKE_TOKEN)
    records: list[str] = []

    class ListHandler(logging.Handler):
        def emit(self, record):
            records.append(self.format(record))

    logger = logging.getLogger("declaude.test.redaction")
    logger.propagate = False
    handler = ListHandler()
    handler.addFilter(RedactingFilter())
    logger.addHandler(handler)
    try:
        logger.warning("token=%s", FAKE_TOKEN)
        try:
            raise ValueError(f"failed with {FAKE_TOKEN}")
        except ValueError:
            logger.exception("push failed")
    finally:
        logger.removeHandler(handler)

    output = "\n".join(records)
    assert FAKE_TOKEN not in output
    assert f"token={REDACTED}" in output
    assert f"ValueError: failed with {REDACTED}" in output


# --- git_env (unit) ----------------------------------------------------------------


def _config(env: dict[str, str]) -> dict[str, str]:
    count = int(env["GIT_CONFIG_COUNT"])
    return {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(count)}


def test_git_env_strips_inherited_git_variables():
    base = {
        "PATH": "/usr/bin",
        "GIT_DIR": "/somewhere/else",
        "git_work_tree": "/also/else",
        "GIT_SSL_NO_VERIFY": "1",
        "GIT_CONFIG_PARAMETERS": "'http.sslverify'='false'",
        "GIT_ASKPASS": "/usr/bin/askpass",
        "SSH_ASKPASS": "/usr/bin/ssh-askpass",
        "GIT_TRACE_CURL": "1",
    }
    env = git_env(FAKE_TOKEN, base_env=base)
    assert env["PATH"] == "/usr/bin"
    for key in base:
        if key != "PATH":
            assert key not in env


def test_git_env_isolates_global_config_and_prompts():
    env = git_env(None, base_env={})
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    config = _config(env)
    assert config["credential.helper"] == ""
    assert config["protocol.allow"] == "never"
    assert config["protocol.https.allow"] == "always"
    assert config["http.followRedirects"] == "false"
    assert "protocol.file.allow" not in config


def test_git_env_without_token_has_no_auth_header():
    assert not any("extraheader" in key for key in _config(git_env(None, base_env={})))


def test_git_env_token_only_appears_base64_encoded_in_header():
    env = git_env(FAKE_TOKEN, base_env={})
    header = _config(env)["http.https://github.com/.extraheader"]
    expected = base64.b64encode(f"x-access-token:{FAKE_TOKEN}".encode()).decode()
    assert header == f"Authorization: Basic {expected}"
    assert not any(FAKE_TOKEN in value for value in env.values())


def test_git_env_allow_local_paths():
    assert _config(git_env(None, base_env={}, allow_local_paths=True))["protocol.file.allow"] == (
        "always"
    )
