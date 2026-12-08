from __future__ import annotations

import pytest

from declaude.auth import REDACTOR

# Deliberately not shaped like a real GitHub token, so secret scanners stay quiet.
FAKE_TOKEN = "fake-token-for-tests-0123456789"


@pytest.fixture(autouse=True)
def _clear_redactor():
    REDACTOR.clear()
    yield
    REDACTOR.clear()
