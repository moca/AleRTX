"""Every smoke test runs with the placeholder sandbox inputs of ``smoke/local.env.example``, set in
the environment, so a maintainer's own ``smoke/local.env`` never reaches a test."""

import pytest

from smoke.inputs import placeholders

PLACEHOLDERS = placeholders()


@pytest.fixture(autouse=True)
def placeholder_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in PLACEHOLDERS.items():
        monkeypatch.setenv(key, value)
