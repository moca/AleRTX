"""Collect stack settings from flags, saved tfvars and Click prompts."""

import json
import math
import re
import unicodedata
from decimal import Decimal, InvalidOperation
from typing import Any

import botocore.session
import click
from botocore.exceptions import UnknownRegionError

from alertx.validation import stack_tag_errors

from . import questions

DEFAULTS: dict[str, Any] = dict(
    probe_frequency_minutes=5,
    notify_cooldown_minutes=30,
    unused_hold_grace_minutes=60,
    unused_hold_repeat_hours=6.0,
    extra_tags={},
    reserved_concurrency=1,
    log_retention_days=30,
    iam_role_path="/",
    permissions_boundary_arn=None,
)
QUESTIONS = (
    "alert_email",
    "probe_frequency_minutes",
    "notify_cooldown_minutes",
    "unused_hold_grace_minutes",
    "unused_hold_repeat_hours",
    "extra_tags",
)
RETENTION = [
    1,
    3,
    5,
    7,
    14,
    30,
    60,
    90,
    120,
    150,
    180,
    365,
    400,
    545,
    731,
    1096,
    1827,
    2192,
    2557,
    2922,
    3288,
    3653,
]


LABELS = dict(
    name="Stack name",
    home_region="Home region",
    alert_email="Alert email",
    probe_frequency_minutes="Probe frequency (minutes)",
    notify_cooldown_minutes="Notify cooldown (minutes)",
    unused_hold_grace_minutes="Unused-Hold reminder delay (minutes)",
    unused_hold_repeat_hours="Unused-Hold reminder repeat (hours)",
    extra_tags="Extra tags (JSON)",
)
EXTRA_TAGS_EXAMPLE = '{"team": "ml-platform", "cost-center": "1234"}'
HELP = dict(
    name=[
        "A name for this AleRTX stack: up to 32 letters, digits and hyphens, starting with a letter. "
        "Most of the stack's AWS resource names contain it."
    ],
    home_region=["The AWS region where the stack runs, for example us-east-1. Requests can search other regions too."],
    alert_email=[
        "Where AleRTX sends Alerts, for example ops@example.com. "
        "AWS first emails you a link: open it, then click Confirm subscription."
    ],
    probe_frequency_minutes=["How often AleRTX checks AWS for capacity: every 1 to 60 minutes."],
    notify_cooldown_minutes=[
        "After a Notify Probe finds capacity, how many minutes AleRTX waits before it probes that Candidate again."
    ],
    unused_hold_grace_minutes=[
        "A Hold is a reservation that you pay for. "
        "If no instance uses it, AleRTX reminds you after this many minutes."
    ],
    unused_hold_repeat_hours=["Then it repeats the reminder this often, while no instance uses the Hold."],
    extra_tags=[
        "Your own tags, as JSON. AleRTX adds them to the AWS resources it tags for the stack, "
        "and to every Capacity Reservation (ODCR) it creates. On a Hold, its own tags win on the same key.",
        f"Example: {EXTRA_TAGS_EXAMPLE}. Use {{}} for none. Select workloads on Hold tags, never on these.",
    ],
)
"""The lines a prompt prints just above itself on a terminal: never with --yes, a flag or piped answers."""


def validate_location(key: str, value: str) -> None:
    if key == "name":
        if not re.fullmatch(
            "[A-Za-z][A-Za-z0-9-]{0,31}", value
        ) or value.lower().startswith(("xn--", "sthree-", "amzn-s3-demo-")):
            raise click.BadParameter("Invalid stack name.")
    elif not re.fullmatch(r"[a-z]{2}(-[a-z]+)+-[0-9]+", value):
        raise click.BadParameter("Invalid home region.")
    else:  # the module's partition comes from the provider, but teardown binds each ARN to aws
        try:
            partition = botocore.session.get_session().get_partition_for_region(value)
        except UnknownRegionError:
            partition = "no partition this AWS SDK knows"
        if partition != "aws":
            raise click.BadParameter(f"AleRTX supports the aws partition only: {value} is in {partition}.")


def to_int(value: Any) -> int:
    try:
        number = Decimal(str(value))
        if number.is_finite() and number == number.to_integral_value():
            return int(number)
    except InvalidOperation:
        pass
    raise click.BadParameter(f"Invalid whole number: {value}")


def answer(key: str, flag: Any, default: Any, yes: bool) -> Any:
    if flag is not None:
        return flag
    if yes:
        if default is None:
            raise click.UsageError(f"Supply --{key.replace('_', '-')} with --yes.")
        return default
    if isinstance(default, dict):
        default = json.dumps(default)
    if questions.interactive():
        click.echo("\n".join(HELP[key]))
    return click.prompt(
        LABELS[key],
        default=default,
        type=float if key == "unused_hold_repeat_hours" else str,
    )


MAX_EXTRA_TAGS_BYTES = 2048
"""The most UTF-8 bytes of ``jsonencode(var.extra_tags)``: the settings Lambda's
``ALERTX_EXTRA_TAGS``, within Lambda's 4 KB environment (terraform/settings.tf mirrors it)."""


def environment_bytes(tags: dict[str, str]) -> int:
    """The UTF-8 bytes of Terraform's ``jsonencode(tags)``: of every key and value normalised
    to NFC, as Terraform's strings are (U+FA6C, three bytes, is U+242EE, four), compact, and, as
    Go's JSON, writing ``"``, ``\\``, newline, return, tab, backspace and form feed as two-byte
    escapes, and ``<``, ``>``, ``&``, U+2028, U+2029 and other control characters as six-byte ones."""

    def string(text: str) -> int:
        text = unicodedata.normalize("NFC", text)
        return 2 + sum(
            2 if c in '"\\\n\r\t\b\f'
            else 6 if c in "<>&\u2028\u2029" or c < " "
            else len(c.encode())
            for c in text
        )

    entries = [string(k) + 1 + string(v) for k, v in tags.items()]
    return 2 + sum(entries) + max(len(entries) - 1, 0)


def extra_tags_errors(tags: Any) -> list[str]:
    """Why ``tags`` can't be the stack's ``extra_tags``, as terraform/variables.tf refuses them
    (on a destroy too): an entry or count ``stack_tag_errors`` refuses, or else more than
    ``MAX_EXTRA_TAGS_BYTES`` as JSON."""
    if errors := stack_tag_errors(tags):
        return errors
    if (size := environment_bytes(tags)) > MAX_EXTRA_TAGS_BYTES:
        return [f"extra_tags is too large for the settings Lambda environment ({size} bytes; "
                f"at most {MAX_EXTRA_TAGS_BYTES})"]
    return []


def collect(flags: dict[str, Any], saved: dict[str, Any], yes: bool) -> dict[str, Any]:
    values = DEFAULTS | {
        k: v for k, v in saved.items() if v is not None or k == "reserved_concurrency"
    }
    for key in QUESTIONS:
        values[key] = answer(key, flags.get(key), values.get(key), yes)
    for key in DEFAULTS.keys() - set(QUESTIONS):
        if flags.get(key) is not None:
            values[key] = flags[key]
    if isinstance(values["extra_tags"], str):
        try:
            values["extra_tags"] = json.loads(values["extra_tags"])
        except json.JSONDecodeError as exc:
            raise click.BadParameter(
                "Invalid JSON object.", param_hint="--extra-tags"
            ) from exc
    if errors := extra_tags_errors(values["extra_tags"]):
        raise click.BadParameter("; ".join(errors), param_hint="--extra-tags")
    if not isinstance(values["alert_email"], str) or not re.fullmatch(
        r"[^@\s]+@[^@\s]+\.[^@\s]+", values["alert_email"]
    ):
        raise click.BadParameter("Invalid alert email.")
    if values["reserved_concurrency"] == "null":
        values["reserved_concurrency"] = None
    for key, low, high in [
        ("reserved_concurrency", 1, None),
        ("probe_frequency_minutes", 1, 60),
        ("notify_cooldown_minutes", 0, None),
        ("unused_hold_grace_minutes", 1, None),
    ]:
        if key == "reserved_concurrency" and values[key] is None:
            continue
        values[key] = to_int(values[key])
        n = values[key]
        if type(n) is not int or n < low or (high is not None and n > high):
            raise click.BadParameter(f"Invalid {key}.")
    try:
        repeat = float(values["unused_hold_repeat_hours"])
    except (TypeError, ValueError) as exc:
        raise click.BadParameter("Invalid unused_hold_repeat_hours.") from exc
    if not math.isfinite(repeat) or repeat < 0.0167:
        raise click.BadParameter("Invalid unused_hold_repeat_hours.")
    values["unused_hold_repeat_hours"] = repeat
    values["log_retention_days"] = to_int(values["log_retention_days"])
    if values["log_retention_days"] not in RETENTION:
        raise click.BadParameter("Invalid log_retention_days.")
    path = values["iam_role_path"]
    if (
        not isinstance(path, str)
        or len(path) > 512
        or not re.fullmatch(r"/([!-~]+/)?", path)
    ):
        raise click.BadParameter("Invalid iam_role_path.")
    arn = values["permissions_boundary_arn"]
    if arn is not None and (
        not isinstance(arn, str)
        or not re.match(r"^arn:[a-z-]+:iam::([0-9]{12}|aws):policy/", arn)
    ):
        raise click.BadParameter("Invalid permissions_boundary_arn.")
    return values
