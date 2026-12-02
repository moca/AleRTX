"""The stack's alert email subscription, as SNS reports it: ``alertx status`` and ``alertx deploy``
warn while it is unconfirmed, because SNS drops every Alert sent to it meanwhile.

AWS keeps an email subscription ``PendingConfirmation`` until its link is clicked. Its token
lasts about 2 to 3 days. A Subscribe with the same topic, protocol and endpoint sends a new
confirmation email for a pending subscription.
"""

from dataclasses import dataclass
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from . import stacks

EMAIL = ("email", "email-json")
PENDING = "PendingConfirmation"
NOT_CONFIRMED = ("Alert email: not confirmed. Alerts are not delivered until you click Confirm subscription "
                 "in the email from AWS Notifications. To send it again: alertx deploy")


@dataclass(frozen=True)
class AlertEmail:
    state: str
    """``pending`` (some email subscription is unconfirmed), ``confirmed``, ``none`` (no email
    subscription) or ``unknown`` (the read failed)."""
    reason: str = ""
    """Why it is unknown."""
    pending: tuple[dict[str, str], ...] = ()
    """The unconfirmed subscriptions, as SNS lists them."""

    def line(self) -> str | None:
        """What ``status`` and ``deploy`` say of it, if anything."""
        if self.state == "pending":
            return NOT_CONFIRMED
        if self.state == "unknown":
            return f"Alert email: unknown ({self.reason})"
        return None

    def to_json(self) -> dict[str, Any]:
        return {"state": self.state, **({"reason": self.reason} if self.reason else {}),
                "pending": [s["Endpoint"] for s in self.pending]}


def topic_arn(stack: stacks.Stack) -> str:
    """The stack's ``<name>-alerts`` topic: the stack output, or its ARN by name."""
    return stack.outputs.get("alert_topic_arn") or f"arn:aws:sns:{stack.region}:{stack.account}:{stack.name}-alerts"


def read(session: Any, stack: stacks.Stack, topic: str | None = None) -> AlertEmail:
    """The email subscriptions of the stack's topic (``sns:ListSubscriptionsByTopic``). Never
    raises: a denied or failed read is ``unknown``, with its reason."""
    try:
        sns = session.client("sns", region_name=stack.region)
        pages = sns.get_paginator("list_subscriptions_by_topic").paginate(TopicArn=topic or topic_arn(stack))
        emails = [s for page in pages for s in page.get("Subscriptions", []) if s.get("Protocol") in EMAIL]
    except ClientError as exc:
        error = exc.response.get("Error", {})
        return AlertEmail("unknown", f"{error.get('Code', 'error')}: {error.get('Message', '')}".rstrip(": "))
    except (BotoCoreError, OSError, ValueError) as exc:
        return AlertEmail("unknown", str(exc) or type(exc).__name__)
    pending = tuple(s for s in emails if s.get("SubscriptionArn") == PENDING)
    if pending:
        return AlertEmail("pending", pending=pending)
    return AlertEmail("confirmed" if emails else "none")


def resend(session: Any, stack: stacks.Stack, subscription: dict[str, str]) -> None:
    """Ask SNS to send the confirmation email again: Subscribe with the same topic, protocol
    and endpoint (``sns:Subscribe``)."""
    session.client("sns", region_name=stack.region).subscribe(
        TopicArn=subscription["TopicArn"], Protocol=subscription["Protocol"], Endpoint=subscription["Endpoint"])
