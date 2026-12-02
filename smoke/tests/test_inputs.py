"""The smoke's sandbox inputs: from the environment, else smoke/local.env; a missing one stops early.

Seam: ``smoke.inputs.load`` (with a given environment and file) and ``smoke/run.sh`` as a maintainer
runs it. Catches a missing input that would reach AWS, a file value the environment should beat,
and a placeholder set that the offline tests, the Terraform tests and the tfvars example don't
share. Misses whether a maintainer's values are right for their sandbox.
"""

import re
import subprocess
from pathlib import Path

import pytest

from smoke.inputs import REQUIRED, load, placeholders
from test_flow import sandbox  # noqa: F401  (the fixture)

ROOT = Path(__file__).resolve().parents[2]


def test_the_environment_wins_over_the_local_file(tmp_path: Path) -> None:
    local = tmp_path / "local.env"
    local.write_text("\n".join(f"{k}={v}" for k, v in placeholders().items()) + "\n")
    inputs = load({"SMOKE_IAM_PATH": "/team/"}, local)
    assert (inputs.account, inputs.iam_path) == ("111122223333", "/team/")
    assert inputs.admin_role_arn("s") == "arn:aws:iam::111122223333:role/team/smoke-admin-s"
    assert inputs.assumed_role_prefix() == "arn:aws:sts::111122223333:assumed-role/ExampleProjectRole/"


@pytest.mark.parametrize("empty", list(REQUIRED))
def test_an_empty_required_variable_wins_over_the_file_and_is_named(tmp_path: Path, empty: str) -> None:
    local = tmp_path / "local.env"
    local.write_text("\n".join(f"{k}={v}" for k, v in placeholders().items()) + "\n")
    with pytest.raises(SystemExit, match=f"Missing smoke input {empty}: set it in smoke/local.env"):
        load({empty: ""}, local)


def test_an_empty_session_prefix_clears_the_files(tmp_path: Path) -> None:
    local = tmp_path / "local.env"
    local.write_text("\n".join(f"{k}={v}" for k, v in placeholders().items()) + "\nSMOKE_SESSION_PREFIX=ci-\n")
    assert load({}, local).session_prefix == "ci-"
    assert load({"SMOKE_SESSION_PREFIX": ""}, local).session_prefix == ""


@pytest.mark.parametrize("missing", list(REQUIRED))
def test_a_missing_input_is_named_with_where_to_set_it(tmp_path: Path, missing: str) -> None:
    env = {k: v for k, v in placeholders().items() if k != missing}
    with pytest.raises(SystemExit, match=f"Missing smoke input {missing}: set it in smoke/local.env"):
        load(env, tmp_path / "absent.env")


def test_run_sh_stops_before_any_aws_call_without_inputs(sandbox: tuple[Path, dict[str, str]]) -> None:
    checkout, env = sandbox
    env = {k: v for k, v in env.items() if k not in REQUIRED}
    result = subprocess.run([checkout / "smoke/run.sh"], env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode
    assert "Missing smoke input SMOKE_ACCOUNT_ID, SMOKE_PROJECT_ROLE_ARN" in result.stderr
    # The fake aws and terraform record every call in FAKE_STATE: none was made.
    assert not Path(env["FAKE_STATE"]).exists()


@pytest.mark.parametrize("path", [
    "smoke/terraform/tests/wiring.tftest.hcl",
    "deploy/sandbox/tests/smoke.tftest.hcl",
    "deploy/sandbox/sandbox.auto.tfvars.example",
])
def test_the_terraform_inputs_use_the_same_placeholders(path: str) -> None:
    hcl = (ROOT / path).read_text()
    names = {"SMOKE_ACCOUNT_ID": "account", "SMOKE_PROJECT_ROLE_ARN": "project_role_arn",
             "SMOKE_PERMISSIONS_BOUNDARY_ARN": "permissions_boundary_arn", "SMOKE_IAM_PATH": "iam_path",
             "SMOKE_PROJECT_TAG": "project_tag"}
    for key, variable in names.items():
        assert re.search(rf'^\s*{variable}\s*=\s*"{re.escape(placeholders()[key])}"', hcl, re.M), variable


def test_the_maintainers_page_lists_every_input_with_its_placeholder() -> None:
    page = (ROOT / "docs/maintainers/smoke-test.md").read_text()
    for key, value in placeholders().items():
        assert re.search(rf"^\| `{key}` \|.*\| `{re.escape(value)}` \|$" if value else rf"^\| `{key}` \|", page, re.M), key
