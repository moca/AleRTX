"""The state store: one DynamoDB item per configuration entry and one shared item for a Request’s Candidates, written with
conditional writes.

Table: on-demand, partition key ``pk`` (S). A Candidate uses ``request#<name>~<id>/<type>@<region>``.
Its Request uses ``candidates#<name>~<id>`` for the lease, finished flag, winner and
in-flight Candidate. Manual entries without a Request id omit ``~<id>``.
An item with pending work (a Probe intent, a Pending release, pending Alerts or a Hold) also has
``outstanding``, the key of the sparse, keys-only index of the same name: one Query of it
finds the Requests whose work a Cycle must finish, whether or not they are still configured
(docs/adr/0003-pending-work-index.md).
Every write is conditional on the version this store last read or wrote, so two
overlapping invocations can't silently overwrite each other's state. Versions only go
up: a retired Request's item becomes a tombstone (``retired``) with the next version instead
of being deleted, and it is kept for good.

Before a cycle works on a Request it claims it: one conditional write that leases the Request
to that cycle from the claim (``leased_at``) until ``lease_until``. Another
invocation that loaded the same version loses the write, and one that loads while the
lease is live skips the Request, so only one of them probes. The lease ends with the last
save of the cycle; if the invocation dies, it runs out by itself.

Alerts are at least once. The outcome, cooldown and pending Alerts (a list, oldest first)
are saved together before the first is published, and each is removed once published. If
a publish succeeds but its acknowledgement is lost, or removing it fails, the next cycle
publishes the same Alert again. A Request's Alerts are published in order; the standard
SNS topic doesn't promise to deliver them in that order.
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from alertx.aws import error_code
from alertx.config import HoldEnd, HoldEndKind, Mode, Request, display_key, key_owner
from alertx.engine import (
    Alert,
    AlertKind,
    Hold,
    CandidatesReadError,
    CandidatesState,
    HoldEndReason,
    InFlight,
    PendingRelease,
    ProbeIntent,
    StateConflict,
    RequestState,
)
from alertx.ports import DEFAULT_TENANCY, INSTANCE_PLATFORM, InstanceMatchCriteria, ProbeOutcome

_CONDITION_FAILED = "ConditionalCheckFailedException"


def _same_version(version: int) -> str:
    """The condition that the item is as this store last read or wrote it (``:v``). Only a
    Request loaded without an item (version 0) may find none: an item deleted since it was
    read fails the write instead of being created again."""
    return "attribute_not_exists(pk) OR version = :v" if version == 0 else "version = :v"


_KEY_PREFIX = "request#"
_CANDIDATES_PREFIX = "candidates#"

OUTSTANDING_INDEX = "outstanding"
"""The sparse index of items with pending work, and the attribute it is keyed on; only
those items have it. terraform/main.tf creates the index and terraform/iam.tf grants Query
on it (tests/test_terraform_module.py checks both use this name)."""
_OUTSTANDING = {"S": "yes"}

PAGE_ITEMS = 100
"""Items per Query page: each page is one call within a single call's allowance."""


def _key(request_name: str) -> dict[str, Any]:
    return {"pk": {"S": f"{_KEY_PREFIX}{request_name}"}}


def _request_candidates_key(request_candidates_name: str) -> dict[str, Any]:
    return {"pk": {"S": f"{_CANDIDATES_PREFIX}{request_candidates_name}"}}


class DynamoStateStore:
    def __init__(self, dynamodb: Any, table_name: str) -> None:
        self._dynamodb = dynamodb
        self._table = table_name
        self._claimed: set[str] = set()
        self._retired: set[str] = set()
        """Requests this store retired: it records no diagnostics on their tombstones."""
        self._versions: dict[str, int] = {}
        self._leases: dict[str, dict[str, Any]] = {}
        """The lease attributes this store holds or last read, per Request."""
        self._pending: set[str] = set()
        """Requests whose item had pending work when this store last read it."""
        self._candidates: dict[str, tuple[int, dict[str, Any]]] = {}
        """Per list: the version and lease attributes this store last read or wrote."""

    def outstanding_page(self, start: Any = None) -> tuple[list[str], Any]:
        """One page of the names of the Requests whose items have pending work, from
        ``start`` (None: the first page), and where the next page starts (None: this was
        the last). The index is eventually consistent, so a name can lag a save by a
        moment; ``load`` reads the item itself."""
        page = self._dynamodb.query(
            TableName=self._table,
            IndexName=OUTSTANDING_INDEX,
            KeyConditionExpression=f"{OUTSTANDING_INDEX} = :o",
            ExpressionAttributeValues={":o": _OUTSTANDING},
            Limit=PAGE_ITEMS,
            **({"ExclusiveStartKey": start} if start is not None else {}),
        )
        names = [item["pk"]["S"].removeprefix(_KEY_PREFIX) for item in page.get("Items", [])]
        return names, page.get("LastEvaluatedKey")

    def load(self, request_name: str) -> RequestState:
        item = self._dynamodb.get_item(
            TableName=self._table, Key=_key(request_name), ConsistentRead=True
        ).get("Item")
        if item is None:
            self._versions[request_name] = 0
            self._leases[request_name] = {}
            self._pending.discard(request_name)
            return RequestState()
        self._versions[request_name] = int(item["version"]["N"])
        self._leases[request_name] = {
            k: item[k] for k in ("leased_at", "lease_until") if k in item
        }
        state = _from_item(item)
        if state.has_pending_work:
            self._pending.add(request_name)
        else:
            self._pending.discard(request_name)
        return state

    def claim(
        self, request_name: str, now: datetime, until: datetime, intent: ProbeIntent | None
    ) -> bool:
        """Lease the loaded Request to this cycle from ``now``, the claim time, until ``until``, and
        record ``intent`` (if set) in the same write. If the item then has pending work, the
        claim also puts it in the index, so no write leaves pending work out of it.

        False if another invocation holds a live lease or changed the Request since it was
        loaded; the caller then leaves the Request alone this cycle."""
        held_until = self._leases.get(request_name, {}).get("lease_until")
        if held_until is not None and now < datetime.fromisoformat(held_until["S"]):
            return False
        version = self._versions.get(request_name, 0)
        lease = {"leased_at": {"S": now.isoformat()}, "lease_until": {"S": until.isoformat()}}
        indexed = intent is not None or request_name in self._pending
        values: dict[str, Any] = {":o": _OUTSTANDING} if indexed else {}
        if intent is not None:
            values[":i"] = {"M": _intent_to_item(intent)}
        try:
            self._dynamodb.update_item(
                TableName=self._table,
                Key=_key(request_name),
                UpdateExpression="SET leased_at = :c, lease_until = :u, version = :next"
                + (", probe_intent = :i" if intent is not None else "")
                + (f", {OUTSTANDING_INDEX} = :o" if indexed else "")
                # A Request re-added after it was retired: its item is no longer a tombstone.
                + " REMOVE retired",
                ConditionExpression=_same_version(version),
                ExpressionAttributeValues={
                    ":c": lease["leased_at"],
                    ":u": lease["lease_until"],
                    ":v": {"N": str(version)},
                    ":next": {"N": str(version + 1)},
                    **values,
                },
            )
        except ClientError as e:
            if error_code(e) == _CONDITION_FAILED:
                return False
            raise
        self._versions[request_name] = version + 1
        self._leases[request_name] = lease
        self._claimed.add(request_name)
        return True

    def load_request_candidates(self, request_candidates_name: str) -> CandidatesState:
        item = self._dynamodb.get_item(
            TableName=self._table, Key=_request_candidates_key(request_candidates_name), ConsistentRead=True
        ).get("Item")
        if item is None:
            self._candidates[request_candidates_name] = (0, {})
            return CandidatesState()
        lease = {k: item[k] for k in ("leased_at", "lease_until") if k in item}
        self._candidates[request_candidates_name] = (int(item["version"]["N"]), lease)
        return _request_candidates_from_item(item)

    def peek(self, request_name: str) -> RequestState:
        """The Request's state as saved now, read for another Request's sake: this store doesn't
        take the read as its own, so the Request's own run, in this Cycle or another, keeps
        its version and lease."""
        item = self._dynamodb.get_item(
            TableName=self._table, Key=_key(request_name), ConsistentRead=True
        ).get("Item")
        return RequestState() if item is None else _from_item(item)

    def peek_request_candidates(self, request_candidates_name: str) -> CandidatesState:
        """The list's state as saved now, read as ``peek`` reads a Request."""
        try:
            item = self._dynamodb.get_item(
                TableName=self._table, Key=_request_candidates_key(request_candidates_name), ConsistentRead=True
            ).get("Item")
        except (ClientError, BotoCoreError) as exc:
            raise CandidatesReadError(str(exc)) from exc
        return CandidatesState() if item is None else _request_candidates_from_item(item)

    def peek_activity(self, owner: str, keys: set[str]) -> tuple[CandidatesState, dict[str, RequestState], datetime | None]:
        return self.peek_activities({owner: keys})[owner]

    def peek_activities(self, owners: dict[str, set[str]]) -> dict[str, tuple[CandidatesState, dict[str, RequestState], datetime | None]]:
        """Read shared and Candidate state together, including any referenced detached Candidates."""
        keys = {key for retained in owners.values() for key in retained}
        items = self._batch_items([*(_request_candidates_key(owner) for owner in owners), *(_key(k) for k in sorted(keys))])
        shared_states = {}
        missing: set[str] = set()
        for owner, retained in owners.items():
            item = items.get(_request_candidates_key(owner)["pk"]["S"], {})
            shared = _request_candidates_from_item(item)
            lease = datetime.fromisoformat(item["lease_until"]["S"]) if "lease_until" in item else None
            references = (shared.winner, shared.in_flight.candidate if shared.in_flight else None)
            candidates = retained.union(k for k in references if k and key_owner(k) == owner)
            missing.update(candidates - keys)
            shared_states[owner] = shared, candidates, lease
        if missing:
            items.update(self._batch_items([_key(k) for k in sorted(missing)]))
        return {owner: (shared, {k: _from_item(items[_KEY_PREFIX + k]) for k in candidates if _KEY_PREFIX + k in items}, lease)
                for owner, (shared, candidates, lease) in shared_states.items()}

    def _batch_items(self, keys: list[dict[str, Any]]) -> dict[str, Any]:
        items: dict[str, Any] = {}
        for start in range(0, len(keys), 100):
            request_items = {self._table: {"Keys": keys[start:start + 100], "ConsistentRead": True}}
            for attempt in range(5):
                if attempt:
                    # Full jitter, at most 375 ms of sleep across four retries per batch.
                    time.sleep(random.uniform(0, 0.025 * 2 ** (attempt - 1)))
                reply = self._dynamodb.batch_get_item(RequestItems=request_items)
                items.update((row["pk"]["S"], row) for row in reply["Responses"].get(self._table, []))
                request_items = reply.get("UnprocessedKeys", {})
                if not request_items:
                    break
            else:
                raise RuntimeError("DynamoDB repeatedly left state keys unprocessed")
        return items

    def claim_request_candidates(self, request_candidates_name: str, now: datetime, until: datetime) -> bool:
        """Lease the loaded list to this cycle, as ``claim`` leases a Request: False if another
        invocation holds a live lease or changed the list since it was loaded."""
        version, held = self._candidates.get(request_candidates_name, (0, {}))
        if "lease_until" in held and now < datetime.fromisoformat(held["lease_until"]["S"]):
            return False
        lease = {"leased_at": {"S": now.isoformat()}, "lease_until": {"S": until.isoformat()}}
        try:
            self._dynamodb.update_item(
                TableName=self._table,
                Key=_request_candidates_key(request_candidates_name),
                UpdateExpression="SET leased_at = :c, lease_until = :u, version = :next",
                ConditionExpression=_same_version(version),
                ExpressionAttributeValues={
                    ":c": lease["leased_at"],
                    ":u": lease["lease_until"],
                    ":v": {"N": str(version)},
                    ":next": {"N": str(version + 1)},
                },
            )
        except ClientError as e:
            if error_code(e) == _CONDITION_FAILED:
                return False
            raise
        self._candidates[request_candidates_name] = (version + 1, lease)
        return True

    def save_request_candidates(self, request_candidates_name: str, state: CandidatesState, *, end_lease: bool = False) -> None:
        """Save the claimed list's state, keeping the lease unless ``end_lease``."""
        version, held = self._candidates.get(request_candidates_name, (0, {}))
        lease = {} if end_lease else held
        item: dict[str, Any] = {**_request_candidates_key(request_candidates_name), **lease, "version": {"N": str(version + 1)}}
        if state.finished:
            item["finished"] = {"BOOL": True}
        if state.winner is not None:
            item["winner"] = {"S": state.winner}
        if state.reservation_id is not None:
            item["reservation_id"] = {"S": state.reservation_id}
        if state.in_flight is not None:
            item["in_flight"] = {"M": _in_flight_to_item(state.in_flight)}
        try:
            self._dynamodb.put_item(
                TableName=self._table,
                Item=item,
                ConditionExpression=_same_version(version),
                ExpressionAttributeValues={":v": {"N": str(version)}},
            )
        except ClientError as e:
            if error_code(e) == _CONDITION_FAILED:
                raise StateConflict(f"Request {display_key(request_candidates_name)!r} changed while leased") from e
            raise
        self._candidates[request_candidates_name] = (version + 1, lease)

    def record_error(self, name: str, message: str, at: datetime) -> None:
        if name in self._retired:
            return  # e.g. a retire that completed after its Request timed out
        held_until = self._leases.get(name, {}).get("lease_until")
        if name not in self._claimed and held_until and at < datetime.fromisoformat(held_until["S"]):
            return
        version = self._versions.get(name, 0)
        try:
            self._dynamodb.update_item(
                TableName=self._table, Key=_key(name), ConditionExpression=_same_version(version),
                UpdateExpression="SET last_error = :error, transient_at = :at, version = :next",
                ExpressionAttributeValues={
                    ":error": {"S": message}, ":at": {"S": at.isoformat()},
                    ":v": {"N": str(version)}, ":next": {"N": str(version + 1)},
                },
            )
        except ClientError as exc:
            if error_code(exc) != _CONDITION_FAILED:
                raise

    def save(self, request_name: str, state: RequestState, *, end_lease: bool = False) -> None:
        """Save the claimed Request's state, keeping the lease unless ``end_lease``."""
        version = self._versions.get(request_name, 0)
        lease = {} if end_lease else self._leases.get(request_name, {})
        try:
            self._dynamodb.put_item(
                TableName=self._table,
                Item={
                    **_key(request_name),
                    **_to_item(state),
                    **lease,
                    "version": {"N": str(version + 1)},
                },
                ConditionExpression=_same_version(version),
                ExpressionAttributeValues={":v": {"N": str(version)}},
            )
        except ClientError as e:
            if error_code(e) == _CONDITION_FAILED:
                raise StateConflict(f"Request {display_key(request_name)!r} changed while leased") from e
            raise
        self._versions[request_name] = version + 1
        self._leases[request_name] = lease

    def retire(self, request_name: str) -> None:
        """Replace the claimed Request's item, if unchanged since this store wrote it, with a
        tombstone: no state, not in the index, the lease ended, and the next version. The
        version sequence goes on, so a store that read the item before it was retired
        fails its writes even after the Request is re-added. The tombstone is never deleted, as
        a deleted one would restart the sequence: a store that read it could then match the
        version of the re-added Request's item and claim it. It is a few bytes."""
        version = self._versions.get(request_name, 0)
        try:
            self._dynamodb.put_item(
                TableName=self._table,
                Item={
                    **_key(request_name),
                    "retired": {"BOOL": True},
                    "version": {"N": str(version + 1)},
                },
                ConditionExpression="version = :v",
                ExpressionAttributeValues={":v": {"N": str(version)}},
            )
        except ClientError as e:
            if error_code(e) == _CONDITION_FAILED:
                raise StateConflict(f"Request {display_key(request_name)!r} changed while leased") from e
            raise
        self._versions[request_name] = version + 1
        self._leases[request_name] = {}
        self._retired.add(request_name)


def state_of(item: Mapping[str, Any]) -> RequestState:
    """The state of the Candidate item ``item`` as DynamoDB answers it, as ``load`` reads it:
    for ``alertx teardown``'s Scan of the table."""
    return _from_item(item)


def _request_candidates_from_item(item: Mapping[str, Any]) -> CandidatesState:
    in_flight = item.get("in_flight", {}).get("M")
    return CandidatesState(
        finished=item.get("finished", {}).get("BOOL", False),
        winner=item.get("winner", {}).get("S"),
        reservation_id=item.get("reservation_id", {}).get("S"),
        in_flight=_in_flight_from_item(in_flight) if in_flight else None,
    )


def _in_flight_to_item(in_flight: InFlight) -> dict[str, Any]:
    item = {
        "candidate": {"S": in_flight.candidate},
        "region": {"S": in_flight.region},
        "instance_type": {"S": in_flight.instance_type},
    }
    for name in ("availability_zone_id", "client_token"):
        if (value := getattr(in_flight, name)) is not None:
            item[name] = {"S": value}
    return item


def _in_flight_from_item(item: Mapping[str, Any]) -> InFlight:
    return InFlight(
        item["candidate"]["S"],
        item["region"]["S"],
        item["instance_type"]["S"],
        *(item.get(name, {}).get("S") for name in ("availability_zone_id", "client_token")),
    )


def _to_item(state: RequestState) -> dict[str, Any]:
    item: dict[str, Any] = {}
    if state.tag_error:
        # A transient Publish failure may replace last_error while its Alert is queued.
        item["tag_error"] = item["last_error"] = {"S": state.tag_error}
    elif state.hold is not None and (state.hold.join_error or state.hold.join_unknown):
        item["last_error"] = {"S": "; ".join(e for e in (state.hold.join_error, state.hold.join_unknown) if e)}
    if state.quota_blocked:
        code, needed = state.quota_blocked
        block = {"code": {"S": code}}
        if needed is not None:
            block["needed"] = {"N": str(needed)}
        item["quota_blocked"] = {"M": block}
    if state.last_outcome is not None:
        item["last_outcome"] = {"S": state.last_outcome.value}
    if state.last_probe is not None:
        item["last_probe"] = {"S": state.last_probe.value}
    if state.probed_at is not None:
        item["probed_at"] = {"S": state.probed_at.isoformat()}
    if state.cooldown_until is not None:
        item["cooldown_until"] = {"S": state.cooldown_until.isoformat()}
    if state.probe_intent is not None:
        item["probe_intent"] = {"M": _intent_to_item(state.probe_intent)}
    if state.pending_release is not None:
        item["pending_release"] = {"M": _pending_release_to_item(state.pending_release)}
    if state.hold is not None:
        item["hold"] = {"M": _hold_to_item(state.hold)}
    if state.passed_deadline is not None:
        item["passed_deadline"] = {"S": state.passed_deadline.isoformat()}
    if state.unresolved_timezone:
        item["unresolved_timezone"] = {"S": state.unresolved_timezone}
    if state.schedule_open is not None:
        item["schedule_open"] = {"BOOL": state.schedule_open}
    if state.won_request_candidates is not None:
        item["won_request_candidates"] = {"S": state.won_request_candidates}
    if state.has_pending_work:
        item[OUTSTANDING_INDEX] = _OUTSTANDING
    if state.pending_alerts:
        item["pending_alerts"] = {"L": [{"M": _alert_to_item(a)} for a in state.pending_alerts]}
    return item


def _from_item(item: Mapping[str, Any]) -> RequestState:
    outcome = item.get("last_outcome")
    cooldown = item.get("cooldown_until")
    probe_intent = item.get("probe_intent")
    pending_release = item.get("pending_release")
    pending_alerts = item.get("pending_alerts", {"L": []})["L"]
    hold = item.get("hold")
    passed_deadline = item.get("passed_deadline")
    block = item.get("quota_blocked", {}).get("M")
    return RequestState(
        tag_error=item.get("tag_error", {}).get("S"),
        quota_blocked=(block["code"]["S"], int(block["needed"]["N"]) if "needed" in block else None) if block else None,
        last_outcome=ProbeOutcome(outcome["S"]) if outcome else None,
        # An item saved before ``last_probe`` was: its Alert baseline is the last Probe's result.
        last_probe=ProbeOutcome(item["last_probe"]["S"]) if "last_probe" in item else (
            ProbeOutcome(outcome["S"]) if outcome else None),
        probed_at=_optional_time(item, "probed_at"),
        cooldown_until=datetime.fromisoformat(cooldown["S"]) if cooldown else None,
        probe_intent=_intent_from_item(probe_intent["M"]) if probe_intent else None,
        pending_release=(
            _pending_release_from_item(pending_release["M"]) if pending_release else None
        ),
        pending_alerts=tuple(a for a in map(_alert_from_item, (a["M"] for a in pending_alerts)) if a),
        hold=_hold_from_item(hold["M"]) if hold else None,
        passed_deadline=(datetime.fromisoformat(passed_deadline["S"]) if passed_deadline else None),
        unresolved_timezone=item.get("unresolved_timezone", {}).get("S"),
        schedule_open=item.get("schedule_open", {}).get("BOOL"),
        won_request_candidates=item.get("won_request_candidates", {}).get("S"),
    )


def _alert_to_item(alert: Alert) -> dict[str, Any]:
    item: dict[str, Any] = {
        "kind": {"S": alert.kind.value},
        "request": {"M": _request_to_item(alert.request)},
    }
    if alert.unresolved_timezone:
        item["unresolved_timezone"] = {"S": alert.unresolved_timezone}
    if alert.tag_error:
        item["tag_error"] = {"S": alert.tag_error}
    if alert.quota_message:
        item["quota_message"] = {"S": alert.quota_message}
    if alert.hold is not None:
        item["hold"] = {"M": _hold_to_item(alert.hold)}
    if alert.reason is not None:
        item["reason"] = {"S": alert.reason.value}
    if alert.client_token:
        item["client_token"] = {"S": alert.client_token}
    if alert.reservation_arn:
        item["reservation_arn"] = {"S": alert.reservation_arn}
    return item


def _alert_from_item(item: Mapping[str, Any]) -> Alert | None:
    """The queued Alert; None, logged, for a kind this build doesn't know (a later one's, read
    after a rollback): it is dropped, so it never stops the Request's work."""
    hold = item.get("hold")
    reason = item.get("reason")
    kind = item.get("kind", {}).get("S")
    if kind not in {k.value for k in AlertKind}:
        logging.getLogger(__name__).error("Dropped a queued Alert of unknown kind %r", kind)
        return None
    return Alert(
        AlertKind(kind),
        _request_from_item(item["request"]["M"]),
        hold=_hold_from_item(hold["M"]) if hold else None,
        reason=HoldEndReason(reason["S"]) if reason else None,
        unresolved_timezone=item.get("unresolved_timezone", {}).get("S"),
        tag_error=item.get("tag_error", {}).get("S", ""),
        quota_message=item.get("quota_message", {}).get("S", ""),
        client_token=item.get("client_token", {}).get("S", ""),
        reservation_arn=item.get("reservation_arn", {}).get("S", ""),
    )


def _hold_to_item(hold: Hold) -> dict[str, Any]:
    item: dict[str, Any] = {
        "reservation_id": {"S": hold.reservation_id},
        "request": {"M": _request_to_item(hold.request)},
        "created_at": {"S": hold.created_at.isoformat()},
    }
    if hold.end_date is not None:
        item["end_date"] = {"S": hold.end_date.isoformat()}
    if hold.ending:
        item["ending"] = {"BOOL": True}
    if hold.missing_since is not None:
        item["missing_since"] = {"S": hold.missing_since.isoformat()}
    if hold.in_use:
        item["in_use"] = {"BOOL": True}
    if hold.unused_since is not None:
        item["unused_since"] = {"S": hold.unused_since.isoformat()}
    if hold.reminded_at is not None:
        item["reminded_at"] = {"S": hold.reminded_at.isoformat()}
    if hold.modify_floor is not None:
        item["modify_floor"] = {"N": str(hold.modify_floor)}
    if hold.released_at is not None:
        item["released_at"] = {"S": hold.released_at.isoformat()}
    if hold.joined:
        item["joined"] = {"L": [{"S": g} for g in hold.joined]}
    if hold.join_error:
        item["join_error"] = {"S": hold.join_error}
    if hold.join_unknown:
        item["join_unknown"] = {"S": hold.join_unknown}
    if hold.join_alerted:
        item["join_alerted"] = {"BOOL": True}
    return item


def _optional_time(item: Mapping[str, Any], key: str) -> datetime | None:
    value = item.get(key)
    return datetime.fromisoformat(value["S"]) if value else None


def _hold_from_item(item: Mapping[str, Any]) -> Hold:
    end_date = item.get("end_date")
    missing_since = item.get("missing_since")
    return Hold(
        reservation_id=item["reservation_id"]["S"],
        request=_request_from_item(item["request"]["M"]),
        created_at=datetime.fromisoformat(item["created_at"]["S"]),
        end_date=datetime.fromisoformat(end_date["S"]) if end_date else None,
        ending=item.get("ending", {}).get("BOOL", False),
        missing_since=datetime.fromisoformat(missing_since["S"]) if missing_since else None,
        in_use=item.get("in_use", {}).get("BOOL", False),
        unused_since=_optional_time(item, "unused_since"),
        reminded_at=_optional_time(item, "reminded_at"),
        modify_floor=int(item["modify_floor"]["N"]) if "modify_floor" in item else None,
        released_at=_optional_time(item, "released_at"),
        joined=tuple(g["S"] for g in item.get("joined", {}).get("L", [])),
        join_error=item.get("join_error", {}).get("S", ""),
        join_unknown=item.get("join_unknown", {}).get("S", ""),
        # An earlier build latched on join_error: a Hold it saved with one has had its Alert.
        join_alerted=item.get("join_alerted", {}).get("BOOL", False) or "join_error" in item,
    )


def _intent_to_item(intent: ProbeIntent) -> dict[str, Any]:
    item: dict[str, Any] = {
        "client_token": {"S": intent.client_token},
        "request": {"M": _request_to_item(intent.request)},
        "tags": {"M": {k: {"S": v} for k, v in intent.tags.items()}},
    }
    if intent.searching:
        item["searching"] = {"BOOL": True}
    if intent.end_date is not None:
        item["end_date"] = {"S": intent.end_date.isoformat()}
    if intent.unseen_since is not None:
        item["unseen_since"] = {"S": intent.unseen_since.isoformat()}
    if intent.unseen_lookups:
        item["unseen_lookups"] = {"N": str(intent.unseen_lookups)}
    return item


def _intent_from_item(item: Mapping[str, Any]) -> ProbeIntent:
    end_date = item.get("end_date")
    unseen_since = item.get("unseen_since")
    return ProbeIntent(
        client_token=item["client_token"]["S"],
        request=_request_from_item(item["request"]["M"]),
        end_date=datetime.fromisoformat(end_date["S"]) if end_date else None,
        tags={k: v["S"] for k, v in item["tags"]["M"].items()},
        searching=item.get("searching", {}).get("BOOL", False),
        unseen_since=datetime.fromisoformat(unseen_since["S"]) if unseen_since else None,
        unseen_lookups=int(item["unseen_lookups"]["N"]) if "unseen_lookups" in item else 0,
    )


def _pending_release_to_item(pending: PendingRelease) -> dict[str, Any]:
    item: dict[str, Any] = {
        "reservation_id": {"S": pending.reservation_id},
        "request": {"M": _request_to_item(pending.request)},
        "probed_at": {"S": pending.probed_at.isoformat()},
    }
    if pending.outcome is not None:
        item["outcome"] = {"S": pending.outcome.value}
    if pending.searching:
        item["searching"] = {"BOOL": True}
    if pending.provisioning:
        item["provisioning"] = {"BOOL": True}
    if pending.end_date is not None:
        item["end_date"] = {"S": pending.end_date.isoformat()}
    if pending.created_at is not None:
        item["created_at"] = {"S": pending.created_at.isoformat()}
    if pending.missing_since is not None:
        item["missing_since"] = {"S": pending.missing_since.isoformat()}
    return item


def _pending_release_from_item(item: Mapping[str, Any]) -> PendingRelease:
    outcome = item.get("outcome")
    end_date = item.get("end_date")
    created_at = item.get("created_at")
    missing_since = item.get("missing_since")
    return PendingRelease(
        reservation_id=item["reservation_id"]["S"],
        request=_request_from_item(item["request"]["M"]),
        probed_at=datetime.fromisoformat(item["probed_at"]["S"]),
        outcome=ProbeOutcome(outcome["S"]) if outcome else None,
        searching=item.get("searching", {}).get("BOOL", False),
        provisioning=item.get("provisioning", {}).get("BOOL", False),
        end_date=datetime.fromisoformat(end_date["S"]) if end_date else None,
        created_at=datetime.fromisoformat(created_at["S"]) if created_at else None,
        missing_since=datetime.fromisoformat(missing_since["S"]) if missing_since else None,
    )


def _request_to_item(request: Request) -> dict[str, Any]:
    item: dict[str, Any] = {
        "name": {"S": request.name},
        "instance_type": {"S": request.instance_type},
        "instance_count": {"N": str(request.instance_count)},
        "region": {"S": request.region},
        "request_candidates": {"S": request.request_candidates},
    }
    for key in ("like", "platform", "tenancy", "placement_group_arn"):
        if value := getattr(request, key):
            item[key] = {"S": value}
    if request.copied_tags:
        item["tags"] = {"L": [{"L": [{"S": k}, {"S": v}]} for k, v in request.copied_tags]}
    if request.availability_zone_ids is not None:
        item["availability_zone_ids"] = {"L": [{"S": z} for z in request.availability_zone_ids]}
    if request.partial:
        item["partial"] = {"BOOL": True}
    if request.full_count is not None:
        item["full_count"] = {"N": str(request.full_count)}
    if request.mode is Mode.HOLD:
        item["mode"] = {"S": request.mode.value}
        item["instance_match_criteria"] = {"S": request.instance_match_criteria.value}
        item["hold_end"] = {"M": {"kind": {"S": request.hold_end.kind.value}}}
        if request.hold_end.hours is not None:
            item["hold_end"]["M"]["hours"] = {"N": repr(request.hold_end.hours)}
        if request.hold_end.deadline is not None:
            item["hold_end"]["M"]["deadline"] = {"S": request.hold_end.deadline.isoformat()}
        if request.hold_tags:
            item["hold_tags"] = {"L": [{"L": [{"S": k}, {"S": v}]} for k, v in request.hold_tags]}
        if request.groups:
            item["groups"] = {"L": [{"S": g} for g in request.groups]}
    return item


def _stored_tags(value: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    return tuple((pair["L"][0]["S"], pair["L"][1]["S"]) for pair in value.get("L", []))


def _request_from_item(item: Mapping[str, Any]) -> Request:
    request = Request(
        name=item["name"]["S"],
        instance_type=item["instance_type"]["S"],
        instance_count=int(item["instance_count"]["N"]),
        region=item["region"]["S"],
        availability_zone_ids=(
            tuple(z["S"] for z in item["availability_zone_ids"]["L"])
            if "availability_zone_ids" in item
            else None
        ),
        like=item.get("like", {}).get("S"), platform=item.get("platform", {}).get("S", INSTANCE_PLATFORM),
        tenancy=item.get("tenancy", {}).get("S", DEFAULT_TENANCY), placement_group_arn=item.get("placement_group_arn", {}).get("S"),
        copied_tags=_stored_tags(item.get("tags", {})),
        partial=item.get("partial", {}).get("BOOL", False),
        request_candidates=item["request_candidates"]["S"],
        full_count=int(item["full_count"]["N"]) if "full_count" in item else None,
    )
    if "mode" not in item:
        return request
    end = item["hold_end"]["M"]
    hours = end.get("hours")
    deadline = end.get("deadline")
    return replace(
        request,
        mode=Mode(item["mode"]["S"]),
        instance_match_criteria=InstanceMatchCriteria(item["instance_match_criteria"]["S"]),
        hold_end=HoldEnd(
            HoldEndKind(end["kind"]["S"]),
            hours=float(hours["N"]) if hours else None,
            deadline=datetime.fromisoformat(deadline["S"]) if deadline else None,
        ),
        hold_tags=_stored_tags(item.get("hold_tags", {})),
        groups=tuple(g["S"] for g in item.get("groups", {}).get("L", [])),
    )
