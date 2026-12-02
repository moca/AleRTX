"""The admin's policy in docs/admin-permissions.md grants what the CLI calls, and no more on the tables.

Seam: the policy's JSON, parsed from the page, for the default stack `alertx` in us-east-1 and
account 123456789012. Catches a call of the CLI's that the policy refuses, a resource ARN shape
the policy misses (the module's, as AWS names them), and a direct write to the Requests or the
state that would bypass the settings Lambda. Misses IAM itself: conditions are checked only where
a test names them, and nothing runs against AWS. REQUIRED is maintained by hand: a new boto3 call
in src/alertx/cli needs a line here.
"""

import json
import re
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

import pytest

from smoke import policy as sandbox
from smoke.inputs import from_values, placeholders

ROOT = Path(__file__).parent.parent
DOC = ROOT / "docs" / "admin-permissions.md"

ACCOUNT, REGION = "123456789012", "us-east-1"
# The sandbox smoke's placeholder inputs (smoke/local.env.example), for smoke/policy.py.
SANDBOX = from_values(placeholders())
BUCKET = f"arn:aws:s3:::alertx-tfstate-{ACCOUNT}"
OBJECTS = f"{BUCKET}/alertx"
LAMBDA = f"arn:aws:lambda:{REGION}:{ACCOUNT}:function"
TABLE = f"arn:aws:dynamodb:{REGION}:{ACCOUNT}:table"
SCHEDULER = f"arn:aws:scheduler:{REGION}:{ACCOUNT}"
TOPIC = f"arn:aws:sns:{REGION}:{ACCOUNT}:alertx-alerts"
ROLE = f"arn:aws:iam::{ACCOUNT}:role"
RESERVATION = f"arn:aws:ec2:{REGION}:{ACCOUNT}:capacity-reservation/cr-0123456789abcdef0"
QUOTA_ROLE = f"{ROLE}/aws-service-role/servicequotas.amazonaws.com/AWSServiceRoleForServiceQuotas"

# Each boto3 call src/alertx/cli makes: (module, operation, IAM action, a resource it names).
REQUIRED = [
    ("bucket", "head_bucket", "s3:ListBucket", BUCKET),
    ("bucket", "get_bucket_location", "s3:GetBucketLocation", BUCKET),
    ("bucket", "create_bucket", "s3:CreateBucket", BUCKET),
    ("bucket", "put_public_access_block", "s3:PutBucketPublicAccessBlock", BUCKET),
    ("bucket", "put_bucket_ownership_controls", "s3:PutBucketOwnershipControls", BUCKET),
    ("bucket", "put_bucket_versioning", "s3:PutBucketVersioning", BUCKET),
    ("bucket", "get_bucket_versioning", "s3:GetBucketVersioning", BUCKET),
    ("bucket", "put_bucket_encryption", "s3:PutEncryptionConfiguration", BUCKET),
    ("bucket", "put_bucket_tagging", "s3:PutBucketTagging", BUCKET),
    ("bucket", "list_buckets", "s3:ListAllMyBuckets", "*"),
    ("bucket", "list_objects_v2", "s3:ListBucket", BUCKET),
    ("bucket", "list_object_versions", "s3:ListBucketVersions", BUCKET),
    ("bucket", "get_object", "s3:GetObject", f"{OBJECTS}/stack.json"),
    ("alert_email", "get_object", "s3:GetObject", f"{OBJECTS}/terraform.tfvars.json"),
    ("bucket", "head_object", "s3:GetObject", f"{OBJECTS}/teardown.lock"),
    ("bucket", "put_object", "s3:PutObject", f"{OBJECTS}/deploy.lock"),
    ("bucket", "delete_object", "s3:DeleteObject", f"{OBJECTS}/deploy.lock"),
    ("bucket", "delete_objects", "s3:DeleteObjectVersion", f"{OBJECTS}/terraform.tfstate"),
    ("teardown", "delete_bucket", "s3:DeleteBucket", BUCKET),
    ("requests", "invoke", "lambda:InvokeFunction", f"{LAMBDA}:alertx-settings:live"),
    ("teardown", "get_function_concurrency", "lambda:GetFunctionConcurrency", f"{LAMBDA}:alertx-cycle"),
    ("teardown", "put_function_concurrency", "lambda:PutFunctionConcurrency", f"{LAMBDA}:alertx-settings"),
    ("teardown", "delete_function_concurrency", "lambda:DeleteFunctionConcurrency", f"{LAMBDA}:alertx-cycle"),
    ("teardown", "get_function_configuration", "lambda:GetFunctionConfiguration", f"{LAMBDA}:alertx-settings"),
    ("resources", "get_function_event_invoke_config", "lambda:GetFunctionEventInvokeConfig", f"{LAMBDA}:alertx-cycle"),
    ("resources", "get_alias", "lambda:GetAlias", f"{LAMBDA}:alertx-settings:live"),
    ("teardown", "get_schedule", "scheduler:GetSchedule", f"{SCHEDULER}:schedule/alertx/alertx-cycle"),
    ("teardown", "update_schedule", "scheduler:UpdateSchedule", f"{SCHEDULER}:schedule/alertx/alertx-cycle"),
    ("teardown", "update_schedule", "iam:PassRole", f"{ROLE}/alertx-scheduler"),
    ("resources", "get_schedule_group", "scheduler:GetScheduleGroup", f"{SCHEDULER}:schedule-group/alertx"),
    ("teardown", "describe_table", "dynamodb:DescribeTable", f"{TABLE}/alertx-state"),
    ("teardown", "scan", "dynamodb:Scan", f"{TABLE}/alertx-config"),
    ("teardown", "scan", "dynamodb:Scan", f"{TABLE}/alertx-state"),
    ("teardown", "get_item", "dynamodb:GetItem", f"{TABLE}/alertx-config"),
    ("resources", "get_role", "iam:GetRole", f"{ROLE}/alertx-cycle"),
    ("resources", "get_role_policy", "iam:GetRolePolicy", f"{ROLE}/alertx-settings"),
    ("resources", "get_topic_attributes", "sns:GetTopicAttributes", TOPIC),
    ("resources", "list_subscriptions_by_topic", "sns:ListSubscriptionsByTopic", TOPIC),
    ("alert_email", "list_subscriptions_by_topic", "sns:ListSubscriptionsByTopic", TOPIC),
    ("alert_email", "subscribe", "sns:Subscribe", TOPIC),
    ("resources", "describe_log_groups", "logs:DescribeLogGroups", "*"),
    ("resources", "describe_alarms", "cloudwatch:DescribeAlarms", "*"),
    ("teardown", "describe_regions", "ec2:DescribeRegions", "*"),
    ("teardown", "describe_capacity_reservations", "ec2:DescribeCapacityReservations", "*"),
    ("teardown", "get_groups_for_capacity_reservation", "ec2:GetGroupsForCapacityReservation", RESERVATION),
    ("teardown", "cancel_capacity_reservation", "ec2:CancelCapacityReservation", RESERVATION),
    ("teardown", "delete_tags", "ec2:DeleteTags", RESERVATION),
    ("groups", "get_group", "resource-groups:GetGroup", f"arn:aws:resource-groups:{REGION}:{ACCOUNT}:group/gpu-training"),
    ("groups", "get_group_configuration", "resource-groups:GetGroupConfiguration",
     f"arn:aws:resource-groups:{REGION}:{ACCOUNT}:group/gpu-training"),
    ("questions", "request_service_quota_increase", "servicequotas:RequestServiceQuotaIncrease",
     f"arn:aws:servicequotas:{REGION}:{ACCOUNT}:ec2/L-DB2E81BA"),
]


def blocks() -> list[str]:
    text = DOC.read_text().split("## The policy", 1)[1].split("## Adapting it", 1)[0]
    return re.findall(r"^```json\n(.*?)^```", text, re.M | re.S)


def policy() -> list[dict[str, Any]]:
    return [s for block in blocks() for s in json.loads(block)["Statement"]]


def test_the_caller_table_names_the_settings_status_reads() -> None:
    # status reads the saved settings for the alert email (src/alertx/cli/alert_email.py).
    rows = [line for line in DOC.read_text().splitlines() if line.startswith("| `status`") and "GetObject" in line]
    assert any("`<name>/terraform.tfvars.json`" in row for row in rows), rows


def test_two_managed_policies_fit_the_longest_stack_name() -> None:
    documents = blocks()
    assert len(documents) == 2
    for block in documents:
        rendered = re.sub(r"alertx(?!:stack)", "a" * 32, block)
        assert len(json.dumps(json.loads(rendered), separators=(",", ":"))) <= 6144


def test_each_documented_statement_appears_once() -> None:
    expected = """StateBucket StateObjects BucketCreationDate StackRoles PassRolesToLambda
        PassRoleToScheduler StackLambdas InvokeSettings StackTables TeardownReadsRequests StackTopic
        StackLogs StackAlarm StackSchedule DeleteScheduleGroup ListsWithoutResourceScope FileQuotaIncreases FirstQuotaIncrease
        CheckGroups TeardownReads TeardownReadsGroupsOfReservations TeardownOwnReservations""".split()
    assert sorted(s["Sid"] for s in policy()) == sorted(expected)


def listed(value: str | list[str]) -> list[str]:
    return [value] if isinstance(value, str) else value


def allowing(action: str, resource: str, statements: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """The Allow statements that name ``action`` on ``resource``, by IAM's wildcards."""
    return [
        s for s in (policy() if statements is None else statements)
        if s["Effect"] == "Allow"
        and any(fnmatchcase(action.lower(), a.lower()) for a in listed(s["Action"]))
        and any(fnmatchcase(resource, r) for r in listed(s["Resource"]))
    ]


@pytest.mark.parametrize(("module", "operation", "action", "resource"), REQUIRED)
def test_the_policy_grants_each_call_the_cli_makes(module: str, operation: str, action: str, resource: str) -> None:
    # A stale line would pass for a call the CLI no longer makes.
    assert re.search(rf"\b{operation}\b", (ROOT / "src/alertx/cli" / f"{module}.py").read_text()), operation
    assert allowing(action, resource), (action, resource)


def test_the_first_quota_increase_can_create_the_service_quotas_role() -> None:
    # A fresh account has no AWSServiceRoleForServiceQuotas: the first increase makes it.
    (statement,) = allowing("iam:CreateServiceLinkedRole", QUOTA_ROLE)
    assert statement["Condition"] == {"StringEquals": {"iam:AWSServiceName": "servicequotas.amazonaws.com"}}
    assert not allowing("iam:CreateServiceLinkedRole", f"{ROLE}/aws-service-role/ec2.amazonaws.com/AWSServiceRoleForEC2")


def test_the_ec2_writes_need_the_stacks_tag() -> None:
    for action in ("ec2:CancelCapacityReservation", "ec2:DeleteTags"):
        for statement in allowing(action, RESERVATION):
            assert statement["Condition"] == {"StringEquals": {"aws:ResourceTag/alertx:stack": "alertx"}}


# Teardown only reads the tables (describe_table, scan, get_item): the Requests change through
# the settings Lambda, and the state through the Cycle and the settings Lambda, never directly.
@pytest.mark.parametrize("table", ["alertx-config", "alertx-state"])
@pytest.mark.parametrize("action", ["dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem",
                                    "dynamodb:BatchWriteItem", "dynamodb:PartiQLUpdate"])
def test_the_policy_never_writes_an_item_of_the_tables(table: str, action: str) -> None:
    assert not allowing(action, f"{TABLE}/{table}")


@pytest.mark.parametrize(("action", "resource"), [
    # The email subscription is its own ARN, under the topic's.
    ("sns:GetSubscriptionAttributes", f"{TOPIC}:0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"),
    ("sns:Unsubscribe", f"{TOPIC}:0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"),
    ("sns:Subscribe", TOPIC),
    ("iam:CreateRole", f"{ROLE}/alertx-cycle"),
    ("iam:PutRolePolicy", f"{ROLE}/alertx-settings"),
    ("iam:PassRole", f"{ROLE}/alertx-cycle"),
    ("logs:CreateLogGroup", f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:/aws/lambda/alertx-cycle"),
    ("logs:PutRetentionPolicy", f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:/aws/lambda/alertx-settings:*"),
    ("scheduler:CreateSchedule", f"{SCHEDULER}:schedule/alertx/alertx-cycle"),
    ("scheduler:CreateScheduleGroup", f"{SCHEDULER}:schedule-group/alertx"),
    ("dynamodb:CreateTable", f"{TABLE}/alertx-state"),
    ("dynamodb:UpdateTimeToLive", f"{TABLE}/alertx-config"),
    ("lambda:CreateFunction", f"{LAMBDA}:alertx-cycle"),
    ("lambda:PublishVersion", f"{LAMBDA}:alertx-settings"),
    ("lambda:CreateAlias", f"{LAMBDA}:alertx-settings:live"),
    ("cloudwatch:PutMetricAlarm", f"arn:aws:cloudwatch:{REGION}:{ACCOUNT}:alarm:alertx-cycle-errors"),
    ("s3:PutObject", f"{OBJECTS}/terraform.tfstate.tflock"),
])
def test_the_policy_reaches_each_resource_arn_the_module_makes(action: str, resource: str) -> None:
    assert allowing(action, resource), (action, resource)


def test_terraform_destroy_can_delete_the_schedule_group() -> None:
    # DeleteScheduleGroup authorises scheduler:DeleteSchedule on every schedule of the group, as
    # schedule/<group>/* (v2 live smoke, run 1: AccessDenied on schedule/<name>/*).
    assert allowing("scheduler:DeleteScheduleGroup", f"{SCHEDULER}:schedule-group/alertx")
    assert allowing("scheduler:DeleteSchedule", f"{SCHEDULER}:schedule/alertx/*")
    assert not allowing("scheduler:DeleteSchedule", f"{SCHEDULER}:schedule/alertx-dev/*")


@pytest.mark.parametrize("action", [
    "scheduler:CreateSchedule", "scheduler:GetSchedule", "scheduler:UpdateSchedule",
    "scheduler:ListTagsForResource", "scheduler:TagResource", "scheduler:UntagResource",
])
def test_only_delete_reaches_the_groups_other_schedules(action: str) -> None:
    assert allowing(action, f"{SCHEDULER}:schedule/alertx/alertx-cycle")
    assert not allowing(action, f"{SCHEDULER}:schedule/alertx/another")


# With iam_role_path, as smoke/policy.py applies the adaptation: once a role is deleted, IAM
# authorises a read of it by name on the path-less ARN (v2 live smoke, run 2).
READS_BY_NAME = {"iam:GetRole", "iam:GetRolePolicy", "iam:ListRolePolicies", "iam:ListAttachedRolePolicies",
                 "iam:ListRoleTags", "iam:ListInstanceProfilesForRole"}


def adapted(path: str) -> list[dict[str, Any]]:
    policies = sandbox.render(DOC.read_text(), "alertx", path=path, inputs=SANDBOX)
    return [s for p in policies.values() for s in p["Statement"]]


@pytest.mark.parametrize("role", ["alertx-cycle", "alertx-scheduler", "alertx-settings"])
def test_with_a_path_a_deleted_role_can_be_read_by_name_and_nothing_more(role: str) -> None:
    statements = adapted("/team/")
    iam = {a for s in statements for a in listed(s["Action"]) if a.startswith("iam:")} | {"iam:PassRole"}
    pathless = f"arn:aws:iam::{SANDBOX.account}:role/{role}"
    assert {a for a in iam if allowing(a, pathless, statements)} == READS_BY_NAME
    assert {a for a in iam if allowing(a, f"arn:aws:iam::{SANDBOX.account}:role/team/{role}", statements)} > READS_BY_NAME


def test_without_a_path_nothing_reads_roles_by_name() -> None:
    statements = adapted("/")
    assert "ReadStackRolesByName" not in {s["Sid"] for s in statements}
    (roles,) = [s["Resource"] for s in statements if s["Sid"] == "StackRoles"]
    assert roles == [f"arn:aws:iam::{SANDBOX.account}:role/alertx-{r}" for r in ("cycle", "scheduler", "settings")]


@pytest.mark.parametrize("path", ["/", "/team/", SANDBOX.iam_path])
def test_the_adapted_policies_fit_the_longest_stack_name(path: str) -> None:
    for rendered in sandbox.render(DOC.read_text(), "a" * 32, path=path, inputs=SANDBOX).values():
        assert len(json.dumps(rendered, separators=(",", ":"))) <= 6144


@pytest.mark.parametrize(("action", "resource"), [
    ("iam:PutRolePolicy", f"{ROLE}/alertx-dev-cycle"),  # another stack's role
    ("logs:DeleteLogGroup", f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:/aws/lambda/alertx-dev-cycle"),
    ("lambda:UpdateFunctionCode", f"{LAMBDA}:alertx-dev-cycle"),
])
def test_the_policy_stays_off_a_stack_whose_name_starts_with_this_ones(action: str, resource: str) -> None:
    assert not allowing(action, resource), (action, resource)
