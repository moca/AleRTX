"""The settings Lambda's state ops, ``release`` and ``status``: they read the state and write
no Requests document (``alertx.settings`` reads it for them, as a ``Document``).

``release`` cancels a Hold through the engine's own Hold end, under the Lease
(``alertx.engine.release_hold``, docs/adr/0013-release-cancels-through-the-settings-lambda.md),
on the Cycle's transport (``alertx.aws.CLIENT_CONFIG``). ``status`` reports the stack, its
Requests by owner key (``alertx.status``), their Holds, pending work and free quota. A Hold
goes to the CLI as a ``DescribedHold``.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, TypedDict

import boto3

from alertx.aws import CLIENT_CONFIG, Boto3Aws
from alertx.config import STACK_TAG, Config, Request, display_key
from alertx.engine import (
    RELEASE_CLEANUP_SECONDS, Hold, LeaseUnknown, ReleaseOutcome, RequestState, growth_target, join_command,
    release_hold,
)
from alertx.notifier import SnsNotifier
from alertx.ports import ReservationReading, ReservationState
from alertx.status import Generation, activity, free_quota, generations, pending_work
from alertx.store import DynamoStateStore
from alertx.timing import CALL_SECONDS

RESERVATION_ID = re.compile(r"cr-[0-9a-f]{8,17}")
ENVELOPE = ("api", "op", "op_id")
"""The fields of every op's event (``alertx.settings``)."""


def known(event: dict[str, Any], op: str, *fields: str) -> None:
    """Refuse a field ``op`` doesn't know: a later CLI's safety field, such as
    ``expected_reservation``, is never ignored by this Lambda (docs/adr/0013-release-cancels-through-the-settings-lambda.md)."""
    for field in event:
        if field not in (*ENVELOPE, *fields):
            raise Refused(f"unknown field {field!r} in {op}; update the settings Lambda with `alertx deploy`")


class Refused(Exception):
    """The op can't be done as asked: the reasons go back to the admin."""

    def __init__(self, *errors: str) -> None:
        super().__init__(*errors)
        self.errors = list(errors)


OUT_OF_TIME = {
    "release": "Release not started: time ran out while looking up the Hold; nothing was cancelled. Try again.",
    "status": "Status not read: time ran out while reading the state. Try again.",
}


class OutOfTime(Exception):
    """The invocation's time ran out while finding the Holds, before any claim: a call was
    not started (``admit``)."""


def admit(deadline: float) -> None:
    """Start a call of the Holds' discovery only while ``deadline`` (``time.monotonic``) leaves
    time for it and for a release's cleanup (``alertx.engine.RELEASE_CLEANUP_SECONDS``), as
    the engine starts its own calls."""
    if deadline - time.monotonic() < CALL_SECONDS + RELEASE_CLEANUP_SECONDS:
        raise OutOfTime()


class Admitted:
    """A boto3 client on the Cycle's transport (``CLIENT_CONFIG``: one attempt, bounded), each
    call of which is ``admit``-ted first."""

    def __init__(self, client: Any, deadline: float) -> None:
        self._client = client
        self._deadline = deadline

    def __getattr__(self, name: str) -> Any:
        method = getattr(self._client, name)
        if not callable(method):
            return method

        def admitted(*args: Any, **kwargs: Any) -> Any:
            admit(self._deadline)
            return method(*args, **kwargs)

        return admitted


class DescribedHold(TypedDict):
    """A Hold as the settings Lambda answers it and the CLI shows it: before releasing it, and
    in ``status``. The EC2 fields are None where AWS couldn't be read."""

    request: str
    request_id: int | None
    owner: str
    current: bool | None
    """Whether its Request is in the current document; None: the document couldn't be read."""
    candidate: str
    reservation: str
    instance_type: str
    instance_count: int
    """What a Cancel ends: the count AWS reports now, or the saved one if AWS couldn't be read."""
    count_observed: bool
    region: str
    availability_zone_id: str | None
    started: str
    end: str | None
    released_at: str | None
    state: str | None
    total: int | None
    used: int | None
    this_stack: bool | None
    full_count: int | None
    """The count a Cycle would grow this partial Hold to with its Candidate as configured now
    (``alertx.engine.growth_target``); None if it would not grow it."""
    groups: list[DescribedGroup]
    """Its Request's Capacity Reservation groups, as the Hold's Request names them."""
    join_error: str
    """Why the last try left some unjoined; "" once all are joined."""


class DescribedGroup(TypedDict, total=False):
    group: str
    joined: bool
    command: str
    """For one not joined: the command that joins it by hand, if its ARN was read."""
    stopped: bool
    """For one not joined: the Hold is ending or released, and is never joined: no command."""


@dataclass(frozen=True)
class Document:
    """What the state ops read of the Requests document."""

    requests: list[Any] | None
    """Its Requests; None: it couldn't be read, which never stops a release or a status."""
    unread: str | None
    """``missing`` or ``unavailable`` when it couldn't be read: its Requests may be current or removed."""
    removed: Mapping[str, list[str]]
    retained: Mapping[str, list[str]]

    def said(self) -> dict[str, str]:
        """What an answer says of the document."""
        return {"document": self.unread} if self.unread else {}


def _aws() -> Boto3Aws:
    return Boto3Aws(
        lambda region: boto3.client("ec2", region_name=region, config=CLIENT_CONFIG),
        sts=boto3.client("sts", config=CLIENT_CONFIG),
        quota_client=lambda region: boto3.client("service-quotas", region_name=region, config=CLIENT_CONFIG),
    )


def _store(dynamodb: Any) -> DynamoStateStore:
    return DynamoStateStore(dynamodb, os.environ["ALERTX_STATE_TABLE"])


def _config(requests: list[Any] | None) -> Config:
    """The Config a Cycle builds from ``requests`` (None: the document can't be read, so
    nothing is retired), with the settings a release or status needs."""
    payload = {"name": os.environ["ALERTX_STACK"],
               "probe_frequency_minutes": int(os.environ["ALERTX_PROBE_FREQUENCY_MINUTES"])}
    return Config.from_payload(payload, requests)


def _generations(store: DynamoStateStore, document: Document, name: str | None) -> list[Generation]:
    """The Generations of ``name`` (None: every name)."""
    return generations(store, document.requests, document.removed, document.retained, name=name)


def _described(aws: Boto3Aws, generation: Generation, key: str, hold: Hold, deadline: float,
               now: datetime, config: Config) -> DescribedHold:
    """A Hold with what EC2 reports of it now; ``config``: the Requests as a Cycle runs them
    now, which decide whether it may grow."""
    held = hold.request
    admit(deadline)
    try:
        aws.prepare_region(held.region)
        reading = aws.capacity_reservation(held.region, hold.reservation_id)
    except Exception as exc:
        print(json.dumps({"settings_describe_failed": {"reservation": hold.reservation_id, "error": repr(exc)}}))
        reading = None
    return {
        "request": generation.name, "request_id": generation.request_id, "owner": generation.owner,
        "current": generation.current, "candidate": display_key(key), "reservation": hold.reservation_id,
        # A lost Modify reply can leave AWS's count above the saved one.
        "instance_type": held.instance_type, "instance_count": reading.total_instance_count if reading else held.instance_count,
        "count_observed": reading is not None, "region": held.region,
        "availability_zone_id": held.zone_id, "started": hold.created_at.isoformat(),
        "end": hold.end_date.isoformat() if hold.end_date else None,
        "released_at": hold.released_at.isoformat() if hold.released_at else None,
        "state": reading.state.value if reading else None,
        "total": reading.total_instance_count if reading else None,
        "used": reading.total_instance_count - reading.available_instance_count if reading else None,
        "this_stack": reading.tags.get(STACK_TAG) == os.environ["ALERTX_STACK"] if reading else None,
        # As far as a Cycle would grow it now: the current Candidate may have changed.
        "full_count": growth_target(hold, _configured(config, key),
                                    reading.total_instance_count if reading else held.instance_count),
        "groups": _groups(hold, reading, now), "join_error": hold.join_error,
    }


def _configured(config: Config, key: str) -> Request | None:
    """The Candidate ``key`` as a Cycle runs it now; None: it no longer runs."""
    return next((request for request in config.requests if request.name == key), None)


def _groups(hold: Hold, reading: ReservationReading | None, now: datetime) -> list[DescribedGroup]:
    """The Hold's groups, joined or not as the Cycle found: read from the state; the command's
    ARN is the one the admitted describe ``reading`` found (None: unread, so no command). An
    ending, released or past-its-end Hold's join is stopped, as is one EC2 reads in any state
    but active (cancelled, expired, failed by hand since): it gets no command to join it."""
    if not hold.request.groups:
        return []
    region = hold.request.region
    stopped = hold.ending or hold.released_at is not None or (hold.end_date is not None and hold.end_date <= now) or (
        reading is not None and reading.state is not ReservationState.ACTIVE)
    arn = reading.arn if reading else None
    described: list[DescribedGroup] = []
    for group in hold.request.groups:
        if group in hold.joined:
            described.append({"group": group, "joined": True})
        elif stopped:
            described.append({"group": group, "joined": False, "stopped": True})
        elif arn is None:
            described.append({"group": group, "joined": False})
        else:
            described.append({"group": group, "joined": False, "command": join_command(group, arn, region)})
    return described


def release(dynamodb: Any, document: Document, event: dict[str, Any], now: datetime, deadline: float) -> dict[str, Any]:
    """``{"name": ..., "reservation": ..., "expected_reservation": ..., "preview": bool}``:
    the Holds that match (the Request's, of every Generation of its name, or the one
    reservation), each described; and, unless ``preview``, if exactly one matches, and it is
    the ``expected_reservation`` the operator confirmed (if given), it is released
    (``released``: ``verified`` or ``started``) by ``deadline`` (``time.monotonic``). Any
    other Hold than the one confirmed answers ``changed``, and nothing is released. A second
    release finds no Hold to release."""
    known(event, "release", "name", "reservation", "expected_reservation", "preview")
    name, reservation, expected = event.get("name"), event.get("reservation"), event.get("expected_reservation")
    if (name is None and reservation is None) or (name is not None and not isinstance(name, str)) or any(
        r is not None and not (isinstance(r, str) and RESERVATION_ID.fullmatch(r)) for r in (reservation, expected)
    ):
        raise Refused("Name a Request, a reservation (cr-…), or both.")
    # The engine's transport, as the Cycle's: a lost reply is never sent again by the SDK.
    client = boto3.client("dynamodb", config=CLIENT_CONFIG)
    found = _generations(_store(Admitted(client, deadline)), document, name)
    aws = _aws()
    holds = [(g, key, hold) for g in found for key, hold in g.holds() if reservation in (None, hold.reservation_id)]
    config = _config(document.requests)
    described = [_described(aws, g, key, hold, deadline, now, config) for g, key, hold in holds]
    if event.get("preview") is True:
        pending = [work for g in found for work in pending_work(g, hold_probes_only=True)]
        return {"holds": described, "pending_hold_probes": pending, **document.said()}
    if expected is not None and [hold.reservation_id for _, _, hold in holds] != [expected]:
        return {"holds": described, "changed": True}  # since the operator confirmed it
    if len(holds) != 1:
        return {"holds": described}
    [(generation, key, hold)] = holds
    stack = os.environ["ALERTX_STACK"]
    notifier = SnsNotifier(boto3.client("sns", config=CLIENT_CONFIG), os.environ["ALERTX_TOPIC_ARN"])
    try:
        result = release_hold(config, key, hold.reservation_id, now, aws, _store(client), notifier,
                              deadline=deadline)
    except LeaseUnknown as exc:
        raise RuntimeError(f"whether this release took Request {generation.name}'s Lease is unknown ({exc}), "
                           "so nothing was cancelled: if it did, the Lease runs out within a few minutes. "
                           "Run the command again then.") from exc
    match result.outcome:
        case ReleaseOutcome.VERIFIED | ReleaseOutcome.STARTED:
            return {"holds": described, "released": result.outcome.value,
                    **({"ended": result.ended.value} if result.ended else {})}
        case ReleaseOutcome.NOT_HELD:
            return {"holds": []}  # it ended since it was read
        case ReleaseOutcome.BUSY:
            raise RuntimeError(f"a Cycle is working on Request {generation.name} right now, so nothing was done: "
                               "run the command again in a minute")
        case ReleaseOutcome.NOT_FOUND:
            raise Refused(f"AWS doesn't report {hold.reservation_id} now, so nothing was cancelled. "
                          "If it's gone, the next Cycles end the Hold and email you.")
        case ReleaseOutcome.NOT_OURS:
            raise Refused(f"{hold.reservation_id} doesn't carry this stack's tag {STACK_TAG}={stack}: "
                          "AleRTX only releases its own Holds. Nothing was cancelled.")


def status(dynamodb: Any, document: Document, event: dict[str, Any], now: datetime, deadline: float) -> dict[str, Any]:
    """The stack, each Generation of each Request (current ones first) with its activity and
    its Candidates' last Probes, the live Holds, the pending work and the free quota of each
    region and family in use. ``{"brief": true}`` reads the state only: no Holds, quota or
    account (``request ls``)."""
    known(event, "status", "brief")
    found = _generations(_store(Admitted(boto3.client("dynamodb", config=CLIENT_CONFIG), deadline)), document, None)
    config = _config(document.requests)
    configured: dict[str, list[Any]] = {}
    for candidate in config.requests:
        configured.setdefault(candidate.request_candidates, []).append(candidate)
    rows = []
    for generation in found:
        listed = [c.name for c in configured.get(generation.owner, [])]
        keys = [*listed, *sorted(set(generation.states) - set(listed))]
        candidates = []
        for key in keys:
            state = generation.states.get(key, RequestState())
            candidates.append({
                "candidate": display_key(key), "listed": key in listed,
                "last_probe": state.last_probe.value if state.last_probe else None,
                "probed_at": state.probed_at.isoformat() if state.probed_at else None,
                "quota_blocked": state.quota_blocked[0] if state.quota_blocked else None,
            })
        rows.append({
            "name": generation.name, "request_id": generation.request_id, "owner": generation.owner,
            "current": generation.current,
            "retained_holds": [hold.reservation_id for _, hold in generation.holds()] if generation.current is False else [],
            "mode": generation.entry.get("mode") if generation.entry is not None else None,
            "finished": generation.shared.finished,
            "activity": (activity(generation, configured.get(generation.owner, []), now) if generation.current
                         else "removed" if generation.current is False else "unknown: Requests document unavailable"),
            "candidates": candidates,
        })
    holds = [(g, key, hold) for g in found for key, hold in g.holds()]
    probes = [s.probed_at for g in found for s in g.states.values() if s.probed_at is not None]
    answer: dict[str, Any] = {
        "stack": {"name": config.name, "probe_frequency_minutes": int(config.probe_frequency.total_seconds() // 60),
                  "last_probe": max(probes).isoformat() if probes else None},
        "requests": rows,
        "pending": [work for g in found for work in pending_work(g)],
        **document.said(),
    }
    if event.get("brief") is True:
        return answer
    aws = _aws()
    wanted = {(c.region, c.instance_type) for c in config.requests}
    wanted |= {(hold.request.region, hold.request.instance_type) for _, _, hold in holds}
    answer["stack"] |= {"account": aws.account_id(), "region": boto3.session.Session().region_name}
    return answer | {
        "holds": [_described(aws, g, key, hold, deadline, now, config) for g, key, hold in holds],
        "quota": free_quota(aws, wanted),
    }
