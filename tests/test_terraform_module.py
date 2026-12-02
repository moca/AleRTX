"""The Terraform module and the Lambda code agree on what they share."""

import re
from pathlib import Path

import pytest

from alertx.config import Config
from alertx.engine import LEASE_SLACK, REQUEST_BUDGET_SECONDS, REQUEST_LEASE
from alertx.store import OUTSTANDING_INDEX
from alertx.timing import CALL_SECONDS, CREATE_CALL_SECONDS, RETURN_SECONDS

from harness import document, notify_request

MODULE = Path(__file__).parent.parent / "terraform"


def _local_seconds(name: str) -> int:
    match = re.search(rf"^\s*{name}\s*=\s*(\d+)\s*$", (MODULE / "main.tf").read_text(), re.M)
    assert match, f"{name} not found in terraform/main.tf"
    return int(match.group(1))


def test_the_lambda_timeout_is_derived_from_the_engines_lease() -> None:
    assert _local_seconds("request_lease_seconds") == REQUEST_LEASE.total_seconds()
    assert _local_seconds("lease_slack_seconds") == LEASE_SLACK.total_seconds()


@pytest.mark.parametrize(
    ("frequency_minutes", "timeout", "startup"),
    [(1, 45, 8), (2, 105, 68), (3, 115, 78), (60, 115, 78)],
)
def test_the_lambda_timeout_covers_the_request_work_and_ends_before_the_lease(
    frequency_minutes: int, timeout: int, startup: int
) -> None:
    # main.tf's lambda_timeout_seconds, and the engine's lease and Request budget (ADR 0002).
    lease = min(
        _local_seconds("request_lease_seconds"),
        frequency_minutes * 60 - _local_seconds("lease_slack_seconds"),
    )
    assert lease - _local_seconds("timeout_margin_seconds") == timeout
    budget = min(REQUEST_BUDGET_SECONDS, lease - CREATE_CALL_SECONDS - LEASE_SLACK.total_seconds())
    work = budget + CREATE_CALL_SECONDS + CALL_SECONDS + RETURN_SECONDS

    assert timeout < lease, "the Lease can run out before the Lambda times out"
    # The startup allowance ADR 0002 promises at this frequency.
    assert timeout - work >= startup, "the Request work leaves too little time for startup"


def test_the_state_table_has_the_index_the_store_queries() -> None:
    table = re.search(
        r'resource "aws_dynamodb_table" "state" \{(.*?)\n\}', (MODULE / "main.tf").read_text(), re.S
    )
    assert table, "the state table not found in terraform/main.tf"
    index = re.search(r"global_secondary_index \{(.*?)\n  \}", table.group(1), re.S)
    assert index, "the state table has no global_secondary_index"

    assert re.search(rf'^\s*name\s*=\s*"{OUTSTANDING_INDEX}"', index.group(1), re.M)
    assert re.search(rf'attribute_name\s*=\s*"{OUTSTANDING_INDEX}"', index.group(1))
    assert f'${{aws_dynamodb_table.state.arn}}/index/{OUTSTANDING_INDEX}"' in (MODULE / "iam.tf").read_text()


def test_the_state_table_keeps_tombstones_for_good() -> None:
    table = re.search(
        r'resource "aws_dynamodb_table" "state" \{(.*?)\n\}', (MODULE / "main.tf").read_text(), re.S
    )
    assert table, "the state table not found in terraform/main.tf"

    assert not re.search(r"\bttl \{", table.group(1)), "a TTL would delete retired tombstones"


def test_the_lambda_is_updated_after_the_table_and_the_policy_it_uses() -> None:
    # Rollout order (docs/adr/0003-pending-work-index.md): the index and the Query grant
    # are in place before the code that uses them.
    function = re.search(
        r'resource "aws_lambda_function" "cycle" \{(.*?)\n\}', (MODULE / "main.tf").read_text(), re.S
    )
    assert function, "the Lambda not found in terraform/main.tf"
    depends_on = re.search(r"depends_on\s*=\s*\[([^\]]*)\]", function.group(1))
    assert depends_on, "the Lambda has no depends_on"

    assert {"aws_dynamodb_table.state", "aws_iam_role_policy.cycle"} <= {
        d.strip() for d in depends_on.group(1).split(",")
    }


def _variables() -> set[str]:
    return set(re.findall(r'^variable "(\w+)"', (MODULE / "variables.tf").read_text(), re.M))


def test_terraform_declares_no_requests() -> None:
    # Requests live in the config table's document; tfvars hold the stack settings only.
    assert not {"requests", "candidates"} & _variables()
    assert not re.search(r"\bvar\.(requests|candidates)\b", "\n".join(p.read_text() for p in MODULE.glob("*.tf")))


def test_the_schedule_input_is_what_the_handler_reads() -> None:
    main = (MODULE / "main.tf").read_text()
    block = re.search(r"^  payload = \{\n(.*?)\n  \}", main, re.S | re.M)
    assert block, "the payload local not found in terraform/main.tf"
    keys = re.findall(r"^\s*(\w+)\s*=", block.group(1), re.M)
    assert sorted(keys) == sorted([
        "name", "home_region", "probe_frequency_minutes", "notify_cooldown_minutes",
        "unused_hold_grace_minutes", "unused_hold_repeat_hours", "extra_tags", "state_table", "config_table",
    ])
    handler = (MODULE.parent / "src/alertx/handler.py").read_text()
    assert 'event["state_table"]' in handler and 'event["config_table"]' in handler


def test_the_stack_settings_the_schedule_sends_are_accepted() -> None:
    # The schedule input, as the module's payload local renders it.
    payload = {
        "name": "alertx",
        "home_region": "us-east-2",
        "probe_frequency_minutes": 5,
        "notify_cooldown_minutes": 30,
        "unused_hold_grace_minutes": 60,
        "unused_hold_repeat_hours": 6,
        "extra_tags": {"Team": "ml"},
        "state_table": "alertx-state",
        "config_table": "alertx-config",
    }

    config = Config.from_payload(payload, document([notify_request("watch", "g4dn.xlarge", 1, None)])[0])

    assert config.create_tags(config.requests[0]) == {"Team": "ml", "ManagedBy": "AleRTX", "alertx:stack": "alertx"}


def test_default_root_forwards_advanced_settings() -> None:
    root = (MODULE.parent / 'deploy/default/main.tf').read_text()
    for key in ['log_retention_days', 'iam_role_path', 'permissions_boundary_arn']:
        assert re.search(rf'^\s*{key}\s*= var\.{key}$', root, re.M)
