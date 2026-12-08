from __future__ import annotations

import subprocess
import sys

import pytest

from declaude import __version__, cli
from declaude.preflight import PreflightError


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--version"])
    assert excinfo.value.code == 0
    assert capsys.readouterr().out.strip() == f"declaude {__version__}"


def test_preflight_failure_exits_with_usage_code(monkeypatch, capsys):
    def fail():
        raise PreflightError("Git was not found on your PATH.")

    monkeypatch.setattr(cli, "run_preflight", fail)
    assert cli.main([]) == cli.EXIT_USAGE
    assert "Git was not found" in capsys.readouterr().err


@pytest.mark.integration
def test_module_entry_point_runs():
    result = subprocess.run(
        [sys.executable, "-m", "declaude", "--version"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert __version__ in result.stdout
