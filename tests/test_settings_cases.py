import json
import re
from pathlib import Path
from typing import Any

import click
import pytest

from alertx.cli import settings

TF_TESTS = Path(__file__).resolve().parents[1] / "terraform/tests"
CASES = json.loads((TF_TESTS / "settings_cases.json").read_text())


@pytest.mark.parametrize("case", CASES)
def test_settings_contract(case: str) -> None:
    row = CASES[case]
    key, value = row["key"], row["value"]

    def validate() -> Any:
        if key in ("home_region", "name"):
            return settings.validate_location(key, value)
        return settings.collect(
            {}, {"alert_email": "ops@example.org", key: value}, True
        )

    if row["valid"]:
        validate()
    else:
        with pytest.raises(click.BadParameter):
            validate()


def test_terraform_runs_match_settings_cases() -> None:
    hcl = (TF_TESTS / "settings.tftest.hcl").read_text()
    # Split at top-level run declarations so nested variables blocks stay intact.
    parts = re.split(r'^run\s+"([^"]+)"\s*\{', hcl, flags=re.MULTILINE)
    runs = list(zip(parts[1::2], parts[2::2], strict=True))
    assert sorted(name for name, _ in runs) == sorted(CASES)
    for name, body in runs:
        key = CASES[name]["key"]
        inputs = re.findall(r"(\w+)\s*=\s*var\.cases\.(\w+)\.value", body)
        assert inputs == [(key, name)], name
        failures = re.findall(r"\bexpect_failures\s*=\s*\[([^\]]*)\]", body)
        expected = [] if CASES[name]["valid"] else [f"var.{key}"]
        assert [item.strip() for item in failures] == expected, name
