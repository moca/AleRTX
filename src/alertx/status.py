"""What a stack's Requests are doing now, as the settings Lambda reads it for ``status``,
``release`` and the activity ``request ls`` shows.

A Request's state is kept by its owner key, ``<name>~<id>`` (``alertx.config.request_key``):
removing a Request and adding the same name again starts another generation, under a new
key, while the earlier one may still hold or have pending work. Each generation is read on
its own, with its display name, and older ones are told apart by their Request id. They are
found three ways: the document's current Requests; the current item's memory of removed ones
(``removed``, ``removed_keys``); and the pending-work index (``alertx.store.OUTSTANDING_INDEX``),
one small Query rather than a Scan, which finds every Hold and pending work even after that
memory was cleared by a manual write or trimmed.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from alertx.aws import Boto3Aws
from alertx.config import MANAGED_BY_TAG, STACK_TAG, Mode, Request, candidate_key, display_key, key_owner, request_id_of, request_key
from alertx.engine import CandidatesState, Hold, RequestState
from alertx.ports import Aws
from alertx.quota import RegionalQuota
from alertx.store import DynamoStateStore
from alertx.validation import RESERVATION_ID, matches, reserved_tag_key, validate_request


@dataclass(frozen=True)
class Generation:
    """One Request as its owner key keeps it: the current one of its name, or an earlier one."""

    owner: str
    """``<name>~<id>``, or the name of a manual entry without an id."""
    entry: Mapping[str, Any] | None
    """Its entry in the current document; None: removed."""
    shared: CandidatesState
    states: Mapping[str, RequestState] = field(default_factory=dict)
    """Each of its Candidates' state, by Candidate key."""
    document_read: bool = True
    """False: the Requests document couldn't be read, so whether it is current is unknown."""

    @property
    def name(self) -> str:
        return display_key(self.owner)

    @property
    def request_id(self) -> int | None:
        return request_id_of(self.owner)

    @property
    def current(self) -> bool | None:
        """Whether it is in the current document; None: unknown, as the document couldn't be read."""
        return self.entry is not None if self.document_read else None

    def holds(self) -> list[tuple[str, Hold]]:
        """Its Candidates' live Holds, with their Candidate keys."""
        return [(key, state.hold) for key, state in sorted(self.states.items()) if state.hold is not None]


def candidate_keys(owner: str, candidates: Any) -> set[str]:
    """The state keys of the document Candidates ``candidates`` of the Request ``owner``."""
    return {candidate_key(owner, c["instance_type"], c["region"]) for c in (candidates if isinstance(candidates, list) else [])
            if isinstance(c, dict) and isinstance(c.get("instance_type"), str) and isinstance(c.get("region"), str)}


def generations(
    store: DynamoStateStore,
    requests: Iterable[Any] | None,
    removed: Mapping[str, list[str]],
    retained: Mapping[str, list[str]],
    *,
    name: str | None = None,
) -> list[Generation]:
    """Every generation of the Request ``name`` (None: of every name) that the document's
    ``requests`` (None: it couldn't be read), the removed-Request memory or the pending-work
    index knows, current ones first, each with its Candidates' state read consistently."""
    entries: dict[str, Mapping[str, Any]] = {}
    keys: dict[str, set[str]] = {}
    for raw in requests or []:
        if isinstance(raw, dict) and isinstance(raw.get("name"), str) and name in (None, raw["name"]):
            owner = request_key(raw["name"], raw.get("id"))
            entries[owner] = raw
            keys[owner] = candidate_keys(owner, raw.get("candidates"))
    for removed_name, owners in removed.items():
        if name in (None, removed_name):
            for owner in owners:
                keys.setdefault(owner, set())
    page, after = store.outstanding_page()
    while True:
        for key in page:
            if name in (None, display_key(key_owner(key))):
                keys.setdefault(key_owner(key), set()).add(key)
        if after is None:
            break
        page, after = store.outstanding_page(after)
    found = []
    for owner in sorted(keys, key=lambda o: (o not in entries, display_key(o), request_id_of(o) or 0)):
        shared, states, _ = store.peek_activity(owner, keys[owner].union(retained.get(owner, [])))
        found.append(Generation(owner, entries.get(owner), shared, states, document_read=requests is not None))
    return found


def activity(generation: Generation, configured: Iterable[Request], now: datetime) -> str:
    """What the current Request ``generation``, whose Candidates as the Cycle runs them are
    ``configured`` (none: it is skipped), is doing now, in a few words."""
    candidates = list(configured)
    # Every stored Hold, read from the state whatever the Request is now: one it skips too.
    if holding := "; ".join(_holding(hold) for _, hold in generation.holds()):
        return holding if candidates else f"skipped, {holding}"
    if not candidates:
        return "skipped"
    if generation.shared.finished:
        return "finished"
    first = candidates[0]
    if first.deadline is not None and now >= first.deadline:
        return "deadline passed"
    if first.search_schedule is not None and not first.search_schedule.includes(now):
        return "outside schedule"
    states = [generation.states.get(c.name, RequestState()) for c in candidates]
    if all(s.quota_blocked for s in states):
        return "quota-blocked"
    cooling = [s.cooldown_until for s in states if s.cooldown_until is not None and s.cooldown_until > now]
    if len(cooling) == len(states):
        return f"cooldown until {min(cooling).isoformat()}"
    return "searching"


def _holding(hold: Hold) -> str:
    """A stored Hold in a few words: its ID, its end and each group's join state."""
    until = f"until {hold.end_date.isoformat()}" if hold.end_date else "open-ended"
    # The groups the Hold was made with, as its Request named them then: not the edited ones.
    groups = (", groups " + ", ".join(f"{g}: {'joined' if g in hold.joined else 'not joined'}"
                                      for g in hold.request.groups) if hold.request.groups else "")
    return f"holding {hold.reservation_id} {until}{groups}"


def pending_work(generation: Generation, *, hold_probes_only: bool = False) -> list[dict[str, Any]]:
    """Its Candidates' Probe intents, Pending releases and unsent Alerts (a Hold is reported
    with the Holds)."""
    found: list[dict[str, Any]] = []
    for key, state in sorted(generation.states.items()):
        where = {"request": generation.name, "request_id": generation.request_id, "owner": generation.owner,
                 "current": generation.current, "candidate": display_key(key)}
        if (intent := state.probe_intent) is not None and (not hold_probes_only or intent.request.mode is Mode.HOLD):
            # The mode saved with the intent: the Request may since be removed or edited.
            found.append(where | {"kind": "probe_intent", "region": intent.request.region,
                                  "instance_type": intent.request.instance_type,
                                  "mode": intent.request.mode.value})
        if (release := state.pending_release) is not None and (not hold_probes_only or release.request.mode is Mode.HOLD):
            found.append(where | {"kind": "pending_release", "reservation": release.reservation_id,
                                  "region": release.request.region})
        if hold_probes_only:
            continue
        for alert in state.pending_alerts:
            found.append(where | {"kind": "alert", "alert": alert.kind.value})
    return found


def free_quota(aws: Aws, wanted: Iterable[tuple[str, str]], *, breakdown: bool = False) -> list[dict[str, Any]]:
    """The free On-Demand vCPUs of each family quota that the (region, instance type) pairs
    ``wanted`` count against, as the Cycle's quota gate counts them (``alertx.quota``); a
    region whose reads fail reports its error instead."""
    cache: dict[tuple[Any, ...], Any] = {}

    async def cached(fn: Callable[..., Any], *args: Any) -> Any:
        if (fn, *args) not in cache:
            cache[(fn, *args)] = fn(*args)
        return cache[(fn, *args)]

    async def measure() -> list[dict[str, Any]]:
        found: dict[tuple[str, str], dict[str, Any]] = {}
        for region, instance_type in sorted(set(wanted)):
            one = Request("status", instance_type, 1, region, None, request_candidates="status")
            try:
                aws.prepare_region(region)
                quota = await RegionalQuota().check(one, aws, cached)
            except Exception as exc:
                found.setdefault((region, ""), {"region": region, "error": str(exc) or repr(exc)})
                continue
            if quota is not None:
                found[(region, quota.code)] = {"region": region, "quota": quota.name, "code": quota.code,
                                               "value": quota.value, "free": quota.free}
                if breakdown:
                    found[(region, quota.code)].update(running=quota.running, reserved=quota.reserved)
        return list(found.values())

    return asyncio.run(measure())


class Refused(ValueError):
    """A lookup input that AWS cannot serve, such as a type with no offering in the region: the
    admin's to change, so the settings Lambda answers it as a refusal, not as a failure."""

    @property
    def errors(self) -> list[str]:
        return [str(self)]


def _reference_lookup(aws: Boto3Aws, event: dict[str, Any]) -> dict[str, Any]:
    kind, region = event.get("instance_type"), event.get("region")
    like = event.get("like")
    if "like" in event and not matches(RESERVATION_ID, like):
        raise Refused("Invalid reference reservation ID")
    if "references" in event and (event["references"] is not True or like):
        raise Refused("references must be true and used without like")
    if not matches(r"[a-z]{2}(-[a-z]+)+-[0-9]+", region):
        raise Refused("Invalid region")
    assert isinstance(region, str)
    aws.prepare_region(region)
    account = aws.account_id()
    key, value = MANAGED_BY_TAG
    eligible = [
        r
        for r in aws.reference_reservations(region, like, kind)
        if r.owner_id == account
        and r.state in ("active", "pending")
        and STACK_TAG not in r.tags
        and r.tags.get(key) != value
    ]
    if like is None:
        return {"references": sorted(r.reservation_id for r in eligible if r.state == "active")}
    for r in eligible:
        if r.reservation_id == like:
            reference = dict(
                like=like,
                platform=r.platform,
                tenancy=r.tenancy,
                instance_type=r.instance_type,
                availability_zone_ids=[r.zone_id],
                tags={k: v for k, v in r.tags.items() if not reserved_tag_key(k)},
            )
            if r.placement_group_arn:
                reference["placement_group_arn"] = r.placement_group_arn
            return {"reference": reference, "matching": r.matching}
    raise Refused("Reference must be an active or pending reservation you own, created outside AleRTX")


def lookup(aws: Boto3Aws, event: dict[str, Any]) -> dict[str, Any]:
    """Read one prospective Candidate through the settings role."""
    kind, region = event.get("instance_type"), event.get("region")
    if "like" in event or "references" in event:
        return _reference_lookup(aws, event)
    candidate = dict(instance_type=kind, region=region, instance_count=1, partial=False)
    checked = validate_request(dict(name="lookup", mode="notify", candidates=[candidate]))
    if isinstance(checked, list):
        raise Refused("; ".join(checked))
    assert isinstance(kind, str) and isinstance(region, str)
    aws.prepare_region(region)
    offered = set()
    token = None
    while True:
        page, token = aws.offering_page(region, kind, token)
        offered.update(page)
        if not token:
            break
    if not offered:
        raise Refused(f"{kind} has no offering in {region}. Choose another type or region.")
    zones = {z: name for z, name in aws.zone_names(region).items() if z in offered}
    return {"facts": aws.instance_facts(region, kind), "zones": zones,
            "frequency": int(os.environ["ALERTX_PROBE_FREQUENCY_MINUTES"]),
            "cooldown": int(os.environ["ALERTX_NOTIFY_COOLDOWN_MINUTES"]),
            "quota": free_quota(aws, [(region, kind)], breakdown=True)}
