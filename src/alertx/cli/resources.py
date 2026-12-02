"""The stack's module resources in AWS, each looked up by its identity: every resource of
``terraform.physical``'s table, observed present, absent or unknown. Teardown asks two questions
of it, both fail-closed: whether the stack is intact (a decline sets it running again only then),
and whether it is empty (cleanup, and forgetting a stack without its bucket, only then)."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from . import stacks, terraform

GONE = ("NoSuchEntity", "ResourceNotFoundException", "NotFound", "NotFoundException")
"""The error codes that say a resource doesn't exist."""
CONDITIONAL = ("aws_sns_topic_subscription.alert_email",)
"""The module makes the email subscription only when an alert email is configured."""


MESSAGE_CAP = 200
"""How much of AWS's error message an unreadable resource keeps: enough for the enhanced
access-denied message's policy type and resource, on one line."""
ACCESS_KEY = re.compile(r"\b(?:AKIA|ASIA|AIDA|AROA)[A-Z0-9]{12,}\b")
"""An access key or principal ID, the one kind of credential identifier an error message can carry.
A secret key or session token never appears in one; a long base64-like run (both cases and a
digit, as they are) is dropped too, while ARNs and role paths stay readable."""
OPAQUE = re.compile(r"(?<![A-Za-z0-9+/=])(?=[A-Za-z0-9+/=]*[0-9])(?=[A-Za-z0-9+/=]*[a-z])"
                    r"(?=[A-Za-z0-9+/=]*[A-Z])[A-Za-z0-9+/=]{40,}")


def unreadable(error: dict[str, Any]) -> str:
    """Why a lookup failed, from AWS's ``Error``: its code, then a short form of its message
    (left out when it only restates the code), credential identifiers redacted."""
    code = str(error.get("Code", ""))
    message = " ".join(str(error.get("Message", "")).split())
    message = OPAQUE.sub("<redacted>", ACCESS_KEY.sub("<redacted>", message))
    if message.replace(" ", "").lower() in ("", code.lower()):
        return f"unreadable: {code}"
    if len(message) > MESSAGE_CAP:
        message = message[: MESSAGE_CAP - 1].rstrip() + "…"
    return f"unreadable: {code}: {message}"


class Unknown(Exception):
    """A resource that exists, but not as a whole one: a table or schedule group being deleted."""


@dataclass(frozen=True)
class Observed:
    label: str
    state: str
    """``present``, ``absent`` or ``unknown``."""
    why: str = ""
    """Why it is unknown: unreadable, or being deleted."""
    conditional: bool = False

    def __str__(self) -> str:
        return f"{self.label} ({self.why})" if self.state == "unknown" else self.label


@dataclass(frozen=True)
class Inventory:
    observed: list[Observed]

    @property
    def missing(self) -> list[str]:
        """What keeps the stack from being intact: each resource not seen present (one the
        module makes only with some settings may be absent), an unknown one too."""
        return [str(o) for o in self.observed
                if o.state == "unknown" or (o.state == "absent" and not o.conditional)]

    @property
    def left(self) -> list[str]:
        """What keeps the stack from being empty: each resource not seen absent."""
        return [str(o) for o in self.observed if o.state != "absent"]

    def intact(self) -> bool:
        return not self.missing

    def empty(self) -> bool:
        return not self.left


def observe(session: Any, stack: "stacks.Stack", *, email_optional: bool = False) -> Inventory:
    """Every module resource of ``stack``, looked up in its account and region now."""
    found = []
    for resource, names in terraform.physical_names(stack).items():
        kind = resource.split(".")[0]
        label, lookup = probe(session, stack, kind, names)
        try:
            state, why = ("present" if lookup() else "absent"), ""
        except ClientError as exc:
            error = exc.response["Error"]
            state, why = ("absent", "") if error["Code"] in GONE else ("unknown", unreadable(error))
        except BotoCoreError as exc:
            state, why = "unknown", f"unreadable: {type(exc).__name__}"
        except Unknown as exc:
            state, why = "unknown", str(exc)
        found.append(Observed(label, state, why, email_optional and resource in CONDITIONAL))
    return Inventory(found)


def probe(session: Any, stack: "stacks.Stack", kind: str, n: dict[str, str]) -> tuple[str, Callable[[], bool]]:
    """How the resource of ``kind`` named ``n`` (its physical identity) is called, and the
    lookup that says whether it exists: an error of GONE says it doesn't, any other, unknown."""

    def client(service: str) -> Any:
        return session.client(service, region_name=stack.region)

    def found(call: Callable[..., Any], **params: Any) -> Callable[[], bool]:
        return lambda: call(**params) is not None

    def table() -> bool:
        if client("dynamodb").describe_table(TableName=n["name"])["Table"].get("TableStatus") == "DELETING":
            raise Unknown("being deleted")
        return True

    def subscribed() -> bool:
        pages = client("sns").get_paginator("list_subscriptions_by_topic").paginate(TopicArn=n["topic_arn"])
        return any(s["Protocol"] == n["protocol"] for page in pages for s in page["Subscriptions"])

    def grouped() -> bool:
        if client("scheduler").get_schedule_group(Name=n["name"]).get("State") == "DELETING":
            raise Unknown("being deleted")
        return True

    def logged() -> bool:
        pages = client("logs").get_paginator("describe_log_groups").paginate(logGroupNamePrefix=n["name"])
        return any(g["logGroupName"] == n["name"] for page in pages for g in page["logGroups"])

    match kind:
        case "aws_iam_role":
            return f"IAM role {n['name']}", found(client("iam").get_role, RoleName=n["name"])
        case "aws_iam_role_policy":
            return f"IAM policy {n['role']}/{n['name']}", found(client("iam").get_role_policy, RoleName=n["role"],
                                                                PolicyName=n["name"])
        case "aws_dynamodb_table":
            return f"table {n['name']}", table
        case "aws_sns_topic":
            return f"SNS topic {n['name']}", found(
                client("sns").get_topic_attributes, TopicArn=f"arn:aws:sns:{stack.region}:{stack.account}:{n['name']}")
        case "aws_sns_topic_subscription":
            return f"email subscription to {n['topic_arn'].rsplit(':', 1)[1]}", subscribed
        case "aws_cloudwatch_log_group":
            return f"log group {n['name']}", logged
        case "aws_lambda_function":
            return f"Lambda {n['function_name']}", found(client("lambda").get_function_configuration,
                                                         FunctionName=n["function_name"])
        case "aws_lambda_function_event_invoke_config":  # unqualified, as physical names it
            return f"invoke config of {n['function_name']}", found(
                client("lambda").get_function_event_invoke_config, FunctionName=n["function_name"])
        case "aws_lambda_alias":
            return f"Lambda alias {n['function_name']}:{n['name']}", found(
                client("lambda").get_alias, FunctionName=n["function_name"], Name=n["name"])
        case "aws_cloudwatch_metric_alarm":
            return f"alarm {n['alarm_name']}", lambda: bool(
                client("cloudwatch").describe_alarms(AlarmNames=[n["alarm_name"]])["MetricAlarms"])
        case "aws_scheduler_schedule_group":
            return f"schedule group {n['name']}", grouped
        case "aws_scheduler_schedule":
            return f"schedule {n['group_name']}/{n['name']}", found(
                client("scheduler").get_schedule, GroupName=n["group_name"], Name=n["name"])
    raise ValueError(f"No lookup for the module's {kind}: add one to alertx.cli.resources.")
