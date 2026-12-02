"""The notifier: publishes Alerts to the stack's SNS topic. Every email format lives here."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from alertx.config import display_key, Request
from alertx.engine import Alert, AlertKind, Hold, HoldEndReason, join_command
from alertx.ports import CLIENT_TOKEN_TAG, InstanceMatchCriteria

PRICING_URL = "https://aws.amazon.com/ec2/pricing/on-demand/"
_HOLD_BILLING = (
    "The Hold is billed at the On-Demand rate until it ends or is cancelled, "
    "whether or not instances run in it.\n"
    f"On-Demand prices: {PRICING_URL}\n"
)


class SnsNotifier:
    def __init__(self, sns: Any, topic_arn: str) -> None:
        self._sns = sns
        self._topic_arn = topic_arn

    def send(self, alert: Alert) -> None:
        match alert.kind:
            case AlertKind.TAG_LIMIT:
                self._publish(alert, headline="exceeds the EC2 tag limit", footer=alert.tag_error)
            case AlertKind.QUOTA_BLOCKED:
                self._publish(
                    alert,
                    headline="is quota-blocked",
                    footer="Fix your quota:\n" + alert.quota_message,
                )
            case AlertKind.AVAILABLE:
                self.available(alert)
            case AlertKind.GONE:
                self.gone(alert)
            case AlertKind.HOLD:
                self.hold(alert)
            case AlertKind.HOLD_GROWN:
                self.hold_grown(alert)
            case AlertKind.HOLD_ENDED:
                self.hold_ended(alert)
            case AlertKind.UNUSED_HOLD:
                self.unused_hold(alert)
            case AlertKind.SCHEDULE_TIMEZONE_UNRESOLVED:
                self._publish(
                    alert, headline="has an unresolved search schedule time zone",
                    footer=(f"Request {display_key(alert.request.request_candidates)} is not "
                            f"searching: its search schedule time zone {alert.unresolved_timezone} is "
                            "not known to the Lambda runtime. Fix `search_schedule.timezone` and "
                            "write the Request again."),
                )
            case AlertKind.DEADLINE_PASSED:
                self.deadline_passed(alert)
            case AlertKind.CREATE_NOT_FOUND:
                self.create_not_found(alert)
            case AlertKind.GROUP_JOIN_FAILED:
                self.group_join_failed(alert)

    def available(self, alert: Alert) -> None:
        self._publish(
            alert,
            headline="is available right now",
            footer=(
                _launch(alert)
                + "AleRTX released the Probe's capacity reservation at once; "
                "launch soon, capacity can go quickly.\n"
                f"On-Demand prices: {PRICING_URL}\n"
            ),
        )

    def gone(self, alert: Alert) -> None:
        self._publish(
            alert,
            headline="is gone again",
            footer=(
                "If this Request is configured and valid, AleRTX keeps probing it and sends an Alert "
                "when it is available again.\n"
            ),
        )

    def hold(self, alert: Alert) -> None:
        assert alert.hold is not None
        self._publish(
            alert,
            headline="is held for you",
            details=_hold_details(alert.hold),
            footer=_launch(alert) + _HOLD_BILLING + _manual_move(alert.hold) + (
                f"\nThis Hold finishes Request {display_key(alert.hold.request.request_candidates)!r}: AleRTX no "
                "longer probes it. Adding the Request again starts a new search."
                "\n"
            ),
        )

    def hold_grown(self, alert: Alert) -> None:
        assert alert.hold is not None
        hold = alert.hold
        self._publish(
            alert,
            headline=f"has grown: the Hold now has {_count(hold.request)}",
            details=_hold_details(hold),
            footer=(
                _launch(alert)
                + _HOLD_BILLING
                + (
                    "\nAleRTX keeps trying to grow it toward the full count in later Cycles.\n"
                    if hold.request.instance_count < hold.request.wanted
                    else ""
                )
            ),
        )

    def hold_ended(self, alert: Alert) -> None:
        assert alert.hold is not None and alert.reason is not None
        reason = _END_REASONS[alert.reason]
        self._publish(
            alert,
            headline="is no longer held",
            details=(
                f"Reservation ID: {alert.hold.reservation_id}\n"
                + f"The Hold has ended: {reason}.\n"
            ),
            # A Request's first Hold finishes it (docs/adr/0012-a-hold-request-ends-at-its-first-hold.md).
            footer=(
                f"Request {display_key(alert.hold.request.request_candidates)!r} is finished: AleRTX "
                "no longer probes it. Adding the Request again starts a new search.\n"
            ),
        )

    def unused_hold(self, alert: Alert) -> None:
        assert alert.hold is not None
        hold = alert.hold
        release = (
            "If you no longer need it, cancel it:\n"
            f"  aws ec2 cancel-capacity-reservation --region {hold.request.region} "
            f"--capacity-reservation-id {hold.reservation_id}\n"
        )
        self._publish(
            alert,
            headline="is held, but no instance is using it",
            details=_hold_details(hold),
            footer=(
                f"{_HOLD_BILLING}\n"
                f"{release}\n"
                "AleRTX reminds you again while it stays unused, and stops once an "
                "instance uses it.\n"
            ),
        )

    def deadline_passed(self, alert: Alert) -> None:
        assert alert.request.deadline is not None
        self._publish(
            alert,
            headline="was not found before the deadline",
            details=f"Deadline: {_time(alert.request.deadline)}\n",
            footer=(
                "AleRTX no longer probes this Request. To look again, set a new deadline "
                "in the Requests document.\n"
            ),
        )

    def create_not_found(self, alert: Alert) -> None:
        w = alert.request
        zone = f"{w.zone_id} ({alert.zone_name})" if alert.zone_name else w.zone_id
        self._publish(
            alert,
            headline="was not found after an interrupted Create",
            footer=(
                f"AleRTX could not find the reservation from an interrupted Create in AZ ID {zone}, "
                f"region {w.region}. If one exists it carries tag {CLIENT_TOKEN_TAG}={alert.client_token}; "
                "`teardown` lists it.\n"
                "If this Request is configured and valid, AleRTX probes it again from the next Cycle, "
                "in the AZ IDs it lists now.\n"
            ),
        )

    def group_join_failed(self, alert: Alert) -> None:
        assert alert.hold is not None
        hold = alert.hold
        commands = "".join(
            f"  {join_command(group, alert.reservation_arn, hold.request.region)}\n"
            for group in hold.unjoined
        )
        self._publish(
            alert,
            headline="is held, but has not joined all its Capacity Reservation groups",
            details=_hold_details(hold) + f"{hold.join_error}.\n",
            footer=(
                "AleRTX keeps the Hold, and tries the join again each Cycle while the Hold lasts. "
                "To join it now, run:\n" + commands
            ),
        )

    def _publish(self, alert: Alert, *, headline: str, footer: str, details: str = "") -> None:
        w = alert.reported
        count = _count(w)
        subject = (
            f"AleRTX: {display_key(w.name)} {alert.kind.value}: "
            f"{count} x {w.instance_type} in {_zones(w)}"
        )
        message = (
            f"Capacity for Candidate {display_key(w.name)!r} {headline}.\n\n"
            f"Instance type: {w.instance_type}\n"
            f"Count: {count}\n"
            f"Region: {w.region}\n"
            f"AZ ID: {_zones(w, alert.zone_name)}\n"
            f"Request: {display_key(w.request_candidates)}\n"
            f"{details}\n"
            f"{footer}"
        )
        self._sns.publish(
            TopicArn=self._topic_arn,
            Subject=subject[:100],  # SNS rejects longer subjects
            Message=message,
            # Load-bearing: the scenario-test harness reads Alerts back by these attributes.
            MessageAttributes={
                "alert_kind": {"DataType": "String", "StringValue": alert.kind.value},
                "request": {"DataType": "String", "StringValue": display_key(alert.request.name)},
            },
        )


def requests_changed(
    sns: Any, topic_arn: str, stack: str, *, op: str, name: str | None, version: int, before: int, after: int,
    restored: int | None = None,
) -> None:
    """Email a write of the Requests document, from the settings Lambda (alertx.settings): the
    one sign that someone else can write this stack's Requests. It names the changed Request
    (or, for a restore, which has no one ``name``, counts the Requests ``restored``) and counts
    the Requests ``before`` and ``after``, never the rest of the document."""
    changed = f"Request: {name}" if name is not None else f"Requests restored: {restored}"
    attributes = {"alert_kind": {"DataType": "String", "StringValue": "requests_changed"}}
    if name is not None:  # the attribute names a Request wherever it appears
        attributes["request"] = {"DataType": "String", "StringValue": name}
    sns.publish(
        TopicArn=topic_arn,
        Subject=f"AleRTX {stack}: Requests changed (v{version})"[:100],
        Message=(
            f"Op: {op}\n"
            f"{changed}\n"
            f"Version: v{version - 1} → v{version}\n"
            f"Requests: {before} → {after}\n"
            "\n"
            "If you didn't make this change, someone else can invoke the settings Lambda of stack "
            f"{stack}: review who may call lambda:InvokeFunction on {stack}-settings, and restore a "
            "good version from the config table's history.\n"
        ),
        # As _publish's: the scenario-test harness reads every email back by these attributes.
        MessageAttributes=attributes,
    )


_END_REASONS = {
    HoldEndReason.ENDED: "AleRTX cancelled it at its end time",
    HoldEndReason.EXPIRED: "AWS expired it",
    HoldEndReason.CANCELLED: "it was cancelled outside AleRTX",
    HoldEndReason.FAILED: "AWS reports it failed",
    HoldEndReason.GONE: "AWS no longer reports it as active",
    HoldEndReason.RELEASED: "you released it with alertx release, and AleRTX cancelled it",
}


def _hold_details(hold: Hold) -> str:
    matching = (
        "open (matching instances launch into it automatically)"
        if hold.request.instance_match_criteria is InstanceMatchCriteria.OPEN
        else "targeted (launch instances into it by its reservation ID)"
    )
    end = (
        f"{_time(hold.end_date)} (AleRTX cancels it then)"
        if hold.end_date is not None
        else "open-ended (it lasts until you cancel it)"
    )
    return (
        f"Reservation ID: {hold.reservation_id}\n"
        f"Instance matching: {matching}\n"
        f"Ends: {end}\n"
    )


def _zones(request: Request, zone_name: str | None = None) -> str:
    """The Request's AZ IDs; its one AZ ID with its name in the account, if known."""
    if request.availability_zone_ids is None:
        return "any"
    if request.zone_id is not None and zone_name:
        return f"{request.zone_id} ({zone_name} in your account)"
    return ", ".join(request.availability_zone_ids)


def _launch(alert: Alert) -> str:
    """Where to launch into the capacity: its AZ ID, which subnets are in."""
    w = alert.reported
    return f"Launch into a subnet in AZ ID {_zones(w, alert.zone_name)}.\n" if w.zone_id else ""


def _time(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def _count(request: Request) -> str:
    """The instance count asked for or held: "2 of 4" short of the configured count, "6 (above
    4)" past it (a Hold grown by hand)."""
    if request.full_count is None:
        return str(request.instance_count)
    if request.instance_count < request.full_count:
        return f"{request.instance_count} of {request.full_count}"
    return f"{request.instance_count} (above {request.full_count})"


def _manual_move(hold: Hold) -> str:
    """Render the manual Move command for a Hold with a reference."""
    request = hold.request
    if not request.like:
        return ""
    return (
        "\nTo move capacity yourself, both reservations must be active, owned by your account, and have the "
        "same end time/date type (manual or the same specific time), instance type, platform, AZ, tenancy and "
        "placement group. Unused capacity moves first. To move used capacity, both reservations and the "
        "instances must use open eligibility, and reservations must share with the same accounts.\n"
        f"This command assumes {request.like} still exists with the same end-date type, tenancy and platform. "
        "If you move all of the capacity from the source reservation, the Capacity Reservation will be automatically canceled.\n"
        f"aws ec2 move-capacity-reservation-instances --source-capacity-reservation-id {hold.reservation_id} "
        f"--destination-capacity-reservation-id {request.like} --instance-count {request.instance_count} "
        f"--region {request.region}\n"
    )
