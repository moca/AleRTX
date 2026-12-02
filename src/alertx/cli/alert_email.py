"""The stack's alert email subscription, as SNS reports it: ``alertx status`` and ``alertx deploy``
warn while the configured address is unconfirmed or missing, because SNS delivers no Alert to it
meanwhile.

The configured address is the stack setting ``alert_email``. Terraform subscribes it to the
stack's topic with protocol ``email`` (terraform/main.tf). Only that subscription counts: an old
address that is still pending, or another endpoint someone added, is not the alert email.

AWS keeps an email subscription ``PendingConfirmation`` until its link is clicked. Its token
is valid for 2 days, and SNS deletes an unconfirmed subscription after 48 hours: a forgotten
address ends ``missing``. A Subscribe with the same topic, protocol and endpoint sends a new
confirmation email, for a pending subscription or a missing one.
"""

import json
import re
from dataclasses import dataclass
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from . import stacks

PROTOCOL = "email"
PENDING = "PendingConfirmation"


@dataclass(frozen=True)
class AlertEmail:
    state: str
    """Of the configured address: ``confirmed``, ``pending``, ``missing`` (no subscription of it
    on the topic), ``unknown`` (the read failed) or ``none`` (no alert email is configured)."""
    email: str | None = None
    """The configured address."""
    topic: str = ""
    reason: str = ""
    """Why it is unknown."""
    others: int = 0
    """The other subscriptions on the topic, of any protocol."""

    def line(self, deploy: str) -> str | None:
        """What ``status`` and ``deploy`` say of it, if anything; ``deploy``: the command that
        sends the confirmation again."""
        if self.state == "pending":
            return ("Alert email: not confirmed. AWS does not deliver Alerts to this address until you click "
                    f"Confirm subscription in the email from AWS Notifications. To send it again: {deploy}")
        if self.state == "missing":
            return (f"Alert email: {self.email} is not subscribed to the alert topic, so no Alert reaches it. "
                    f"To subscribe it again: {deploy}")
        if self.state == "unknown":
            return f"Alert email: unknown ({self.reason})"
        return None

    def to_json(self) -> dict[str, Any]:
        return {"state": self.state, "email": self.email, **({"reason": self.reason} if self.reason else {}),
                "pending": [self.email] if self.state == "pending" else [], "other_subscriptions": self.others}


def subscribing(changes: list[dict[str, Any]]) -> bool:
    """Whether a Terraform plan's resource ``changes`` create the alert email subscription:
    then the apply subscribes the address, and SNS sends its confirmation email."""
    return any(re.search(r"\baws_sns_topic_subscription\.alert_email(\[0\])?$", c.get("address", ""))
               and "create" in c.get("change", {}).get("actions", []) for c in changes)


def topic_arn(stack: stacks.Stack) -> str:
    """The stack's ``<name>-alerts`` topic: the stack output, or its ARN by name."""
    return stack.outputs.get("alert_topic_arn") or f"arn:aws:sns:{stack.region}:{stack.account}:{stack.name}-alerts"


def configured(session: Any, stack: stacks.Stack) -> tuple[str | None, str]:
    """The stack's configured alert email, and why it is unknown if it is. The saved settings
    (``<name>/terraform.tfvars.json``), which every deploy version writes, are the only source:
    a JSON object is required. A login that cannot read them (the operator policy of
    docs/safety.md) gets unknown."""
    key = f"{stack.name}/terraform.tfvars.json"
    where = f"the saved settings s3://{stack.bucket}/{key}"
    try:
        body = session.client("s3", region_name=stack.region).get_object(
            Bucket=stack.bucket, Key=key, ExpectedBucketOwner=stack.account)["Body"].read()
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "error")
        if code in ("NoSuchKey", "NoSuchBucket"):
            return None, f"{where} are missing; run alertx deploy"
        if code == "AccessDenied":
            return None, "this login cannot read the saved settings"
        return None, f"{where} could not be read ({code}); run alertx deploy"
    except (BotoCoreError, OSError) as exc:
        return None, f"{where} could not be read ({exc}); run alertx deploy"
    try:
        saved = json.loads(body)
    except ValueError:
        return None, f"{where} are not JSON; run alertx deploy"
    if not isinstance(saved, dict):
        return None, f"{where} are not a JSON object; run alertx deploy"
    if "alert_email" not in saved:
        return None, f"{where} have no alert_email; run alertx deploy"
    email = saved["alert_email"]
    if email is not None and not isinstance(email, str):
        return None, f"{where} are invalid: alert_email is not a string; run alertx deploy"
    return email or None, ""


def unknown(reason: str, email: str | None = None) -> AlertEmail:
    return AlertEmail("unknown", email, reason=reason)


def read(session: Any, stack: stacks.Stack, email: str | None) -> AlertEmail:
    """The state of the configured address ``email`` on the stack's topic
    (``sns:ListSubscriptionsByTopic``); no read if none is configured. Never raises: a denied
    or failed read is ``unknown``, with its reason."""
    if not email:
        return AlertEmail("none")
    topic = topic_arn(stack)
    try:
        sns = session.client("sns", region_name=stack.region)
        pages = sns.get_paginator("list_subscriptions_by_topic").paginate(TopicArn=topic)
        listed = [s for page in pages for s in page.get("Subscriptions", [])]
    except ClientError as exc:
        error = exc.response.get("Error", {})
        return unknown(f"{error.get('Code', 'error')}: {error.get('Message', '')}".rstrip(": "), email)
    except (BotoCoreError, OSError, ValueError) as exc:
        return unknown(str(exc) or type(exc).__name__, email)
    own = [s for s in listed if s.get("Protocol") == PROTOCOL and s.get("Endpoint") == email]
    others = len(listed) - len(own)
    if any(s.get("SubscriptionArn") != PENDING for s in own):
        return AlertEmail("confirmed", email, topic, others=others)
    return AlertEmail("pending" if own else "missing", email, topic, others=others)


def resend(session: Any, stack: stacks.Stack, email: AlertEmail) -> None:
    """Subscribe the configured address, pending or missing, so that SNS sends it a
    confirmation email: the stack's topic, protocol ``email`` and that endpoint (``sns:Subscribe``)."""
    assert email.state in ("pending", "missing") and email.email
    session.client("sns", region_name=stack.region).subscribe(
        TopicArn=email.topic, Protocol=PROTOCOL, Endpoint=email.email)
