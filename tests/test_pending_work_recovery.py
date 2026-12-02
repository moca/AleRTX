"""Scenario tests: pending work of a Request that no longer runs (removed from the Requests
document, or skipped as not yet active) is finished from the saved Request, and never probes
again."""

import time
from collections import Counter
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from typing import Any

import boto3
import pytest

from alertx import engine, store, timing
from alertx.engine import (
    Alert, AlertKind, Hold, HoldEndReason, PendingRelease, ProbeIntent, RequestState,
)
from alertx.store import DynamoStateStore
from harness import World, candidate_saves, config_of, duration, hold_request, notify_request
from test_any_az import hide_tag_lookups

HEALTHY = notify_request("healthy", "g5.xlarge", 1, "use1-az2")
"""A Request that stays configured; scarce, so every cycle probes it."""


SKIPS: dict[str, dict[str, Any]] = {
    "invalid": {"instance_count": 0},
    "not_yet_active": {"stand_in": "x"},
}
"""Edits that make the g4dn Request skipped: one fails validation, one uses a not-yet-active feature."""


MODES: dict[str, Any] = {
    "notify": lambda name: notify_request(name, "g4dn.xlarge", 1, "use1-az1"),
    "hold": lambda name: hold_request(name, "g4dn.xlarge", 1, "use1-az1", hold_end=duration(1)),
}
"""The g4dn Request in each mode: a notify Probe's EndDate and a Hold's saved end are both an hour on."""


def _g4dn_creates(world: World, calls_before: int) -> list[str]:
    """The client token of every g4dn Create sent after ``calls_before`` EC2 calls, raw: a
    same-token replay counts."""
    return [c.params["ClientToken"] for c in world.ec2_calls[calls_before:]
            if c.operation == "CreateCapacityReservation" and c.params["InstanceType"] == "g4dn.xlarge"]


def _cancelled_and_verified(world: World, calls_before: int, reservation_id: str) -> bool:
    """Whether a Cancel of ``reservation_id`` was sent after ``calls_before`` EC2 calls,
    then a read of that reservation."""
    calls = world.ec2_calls[calls_before:]
    cancels = [i for i, c in enumerate(calls) if c.operation == "CancelCapacityReservation"
               and c.params["CapacityReservationId"] == reservation_id]
    return bool(cancels) and any(
        c.operation == "DescribeCapacityReservations"
        and reservation_id in c.params.get("CapacityReservationIds", [])
        for c in calls[cancels[0] + 1:]
    )


def _g4dn_tokens(world: World) -> list[str]:
    """The client tokens of the g4dn Creates sent, once each and in order (retries reuse one)."""
    return list(dict.fromkeys(c.params["ClientToken"] for c in world.ec2_calls_of("CreateCapacityReservation")
                              if c.params["InstanceType"] == "g4dn.xlarge"))


@pytest.mark.parametrize("mode", MODES, ids=list(MODES))
@pytest.mark.parametrize("skip", SKIPS, ids=list(SKIPS))
@pytest.mark.usefixtures("stand_in_feature", "holds_in_use")
def test_a_skipped_requests_lost_create_is_found_by_its_tag_and_never_sent_again(
    world: World, skip: str, mode: str
) -> None:
    g4dn = MODES[mode]("g4dn")
    world.configure(requests=[g4dn, HEALTHY])
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(100))
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0], when=lambda p: p["InstanceType"] == "g4dn.xlarge")
    created = world.now
    world.run_cycle()  # the Create reaches AWS, its reply is lost
    [token] = _g4dn_tokens(world)
    [reservation] = world.reservations()
    assert reservation["State"] == "active"
    world.configure(requests=[{**g4dn, **SKIPS[skip]}, HEALTHY])
    calls_before = len(world.ec2_calls)

    result = world.run_cycle()  # capacity is free
    world.run_cycle()

    lookup = {"Name": "tag:alertx:client-token", "Values": [token]}
    assert any(lookup in c.params.get("Filters", []) for c in world.ec2_calls[calls_before:])
    assert result["recovered_requests"] == ["g4dn"]
    if mode == "hold":  # adopted as its Hold, kept to its saved end, then ended
        assert [(a.kind, a.request) for a in world.alerts()] == [("hold", "g4dn")]
        assert [r["State"] for r in world.reservations()] == ["active"]
        world.run_cycles_until(created + timedelta(hours=1))
        assert [r["State"] for r in world.reservations()] == ["active"]
        world.run_cycle()
        assert [(a.kind, a.request) for a in world.alerts()] == [("hold_ended", "g4dn")]
    else:
        assert [(a.kind, a.request) for a in world.alerts()] == [("available", "g4dn")]
    world.run_cycle()
    assert _g4dn_creates(world, calls_before) == []
    assert [(r["CapacityReservationId"], r["State"]) for r in world.reservations()] == [
        (reservation["CapacityReservationId"], "cancelled")
    ]
    assert "probe_intent" not in world.stored_request("g4dn")
    assert not world.is_retired("g4dn")


def test_a_removed_requests_pending_release_is_released_from_its_saved_region_and_settled(
    world: World,
) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1"), HEALTHY])
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(3))
    world.faults.error("CancelCapacityReservation", "InternalError", cycles=[0])
    result = world.run_cycle()
    assert result["transient_requests"] == ["g4dn"]
    [reservation] = world.reservations()
    assert reservation["State"] == "active"
    world.configure(requests=[HEALTHY])
    calls_before = len(world.ec2_calls)

    result = world.run_cycle()

    cancels = [
        c for c in world.ec2_calls[calls_before:] if c.operation == "CancelCapacityReservation"
    ]
    assert [(c.params["CapacityReservationId"], c.region) for c in cancels] == [
        (reservation["CapacityReservationId"], "us-east-1")
    ]
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert result["recovered_requests"] == ["g4dn"]
    assert result["transient_requests"] == []
    assert [p["request"] for p in result["probes"]] == ["healthy"]
    assert world.is_settled("g4dn")
    assert [a.kind for a in world.alerts()] == ["available"]

    calls_before = len(world.ec2_calls)
    item_calls_before = len(world.dynamodb_calls)
    result = world.run_cycle()

    assert result["recovered_requests"] == []
    assert world.item_calls("g4dn", since=item_calls_before) == []
    assert {
        c.params.get("InstanceType")
        for c in world.ec2_calls[calls_before:]
        if c.operation == "CreateCapacityReservation"
    } == {"g5.xlarge"}


@pytest.mark.usefixtures("stand_in_feature")
def test_a_skipped_requests_pending_release_is_released_and_the_edited_request_never_probed(
    world: World,
) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1"), HEALTHY])
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(3))
    world.faults.error("CancelCapacityReservation", "InternalError", cycles=[0])
    world.run_cycle()
    [reservation] = world.reservations()
    world.configure(
        requests=[notify_request("g4dn", "g6e.xlarge", 2, "use1-az3", stand_in="x"), HEALTHY]
    )
    calls_before = len(world.ec2_calls)

    result = world.run_cycle()
    world.run_cycle()

    calls = world.ec2_calls[calls_before:]
    assert [
        (c.params["CapacityReservationId"], c.region)
        for c in calls
        if c.operation == "CancelCapacityReservation"
    ] == [(reservation["CapacityReservationId"], "us-east-1")]
    assert {c.params["InstanceType"] for c in calls if c.operation == "CreateCapacityReservation"} == {
        "g5.xlarge"
    }
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert result["recovered_requests"] == ["g4dn"]
    # Another type is another Candidate: the probed one keeps its state.
    assert world.stored_request("g4dn/g4dn.xlarge@us-east-1")["last_outcome"] == "available"
    [alert] = world.alerts()
    assert (alert.kind, alert.request) == ("available", "g4dn")
    assert "1 x g4dn.xlarge in use1-az1" in alert.subject


def test_a_removed_requests_retained_intent_is_found_by_its_tag_and_released(
    world: World,
) -> None:
    world.configure(
        requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1"), HEALTHY],
        extra_tags={"Team": "old"},
    )
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(3))
    world.faults.error("PutItem", "InternalError", cycles=[0], when=candidate_saves)
    result = world.run_cycle()
    assert result["transient_requests"] == ["g4dn", "healthy"]
    [first] = [c.params for c in world.ec2_calls if c.params.get("InstanceType") == "g4dn.xlarge"]
    [reservation] = world.reservations()
    assert reservation["State"] == "active"
    world.configure(requests=[HEALTHY], extra_tags={"Team": "new"})
    calls_before = len(world.ec2_calls)

    result = world.run_cycle()

    lookup = {"Name": "tag:alertx:client-token", "Values": [first["ClientToken"]]}
    assert any(lookup in c.params.get("Filters", []) for c in world.ec2_calls[calls_before:])
    assert len([c for c in world.ec2_calls_of("CreateCapacityReservation")
                if c.params["InstanceType"] == "g4dn.xlarge"]) == 1
    assert [(r["CapacityReservationId"], r["State"]) for r in world.reservations()] == [
        (reservation["CapacityReservationId"], "cancelled")
    ]
    assert {"Key": "Team", "Value": "old"} in world.reservations()[0]["Tags"]
    assert result["recovered_requests"] == ["g4dn"]
    assert world.is_settled("g4dn")
    assert [(a.kind, a.request) for a in world.alerts()] == [("available", "g4dn")]


@pytest.mark.parametrize(
    "edited",
    [[HEALTHY], [notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1", stand_in="x"), HEALTHY],
     [notify_request("g4dn", "g4dn.xlarge", 0, "use1-az1"), HEALTHY]],
    ids=["removed", "skipped", "invalid"],
)
@pytest.mark.usefixtures("stand_in_feature")
def test_a_request_that_no_longer_runs_and_has_no_pending_work_costs_no_aws_calls(
    world: World, edited: list[dict[str, object]]
) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1"), HEALTHY])
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=[0])
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(3))
    world.run_cycle()
    assert world.stored_request("g4dn")["last_outcome"] == "no_capacity"
    world.configure(requests=edited)
    ec2_before, dynamodb_before = len(world.ec2_calls), len(world.dynamodb_calls)

    result = world.run_cycle()

    assert result["recovered_requests"] == []
    assert world.item_calls("g4dn", since=dynamodb_before) == []
    assert {
        c.params.get("InstanceType")
        for c in world.ec2_calls[ec2_before:]
        if c.operation == "CreateCapacityReservation"
    } == {"g5.xlarge"}


def test_a_removed_request_in_a_region_no_request_uses_any_more_is_released_there(
    world: World,
) -> None:
    world.configure(
        requests=[notify_request("west", "g4dn.xlarge", 1, "usw2-az1", region="us-west-2"), HEALTHY]
    )
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(2))
    world.faults.no_op("CancelCapacityReservation", cycles=[0])
    world.run_cycle()
    world.configure(requests=[HEALTHY])
    calls_before = len(world.ec2_calls)

    result = world.run_cycle()

    assert result["recovered_requests"] == ["west"]
    [cancel] = [
        c for c in world.ec2_calls[calls_before:] if c.operation == "CancelCapacityReservation"
    ]
    assert cancel.region == "us-west-2"
    assert [r["State"] for r in world.reservations("us-west-2")] == ["cancelled"]


def test_recovery_that_fails_again_keeps_the_pending_release_for_the_next_cycle(
    world: World,
) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1"), HEALTHY])
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(3))
    world.faults.error("CancelCapacityReservation", "InternalError", cycles=[0, 1])
    world.run_cycle()
    world.configure(requests=[HEALTHY])

    result = world.run_cycle()

    assert result["transient_requests"] == ["g4dn"]
    assert [p["request"] for p in result["probes"]] == ["healthy"]
    assert "pending_release" in world.stored_request("g4dn")
    result = world.run_cycle()
    assert result["recovered_requests"] == ["g4dn"]
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert world.is_settled("g4dn")


def test_a_failed_lookup_of_pending_work_leaves_the_configured_requests_running(
    world: World,
) -> None:
    world.configure(requests=[HEALTHY])
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=[0])
    world.faults.error("Query", "InternalServerError", cycles=[0])

    result = world.run_cycle()

    assert result["transient_requests"] == []
    assert [p["request"] for p in result["probes"]] == ["healthy"]


def test_an_overlapping_invocation_does_not_recover_a_request_again_after_it_is_settled(
    world: World,
) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.no_op("CancelCapacityReservation", cycles=[0])
    world.run_cycle()
    world.configure(requests=[])

    # The second invocation recovers and retires the Request after the first has read it.
    world.run_overlapping_cycle(second_starts_after="GetItem")

    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert [(a.kind, a.request) for a in world.alerts()] == [("available", "g4dn")]
    assert world.is_settled("g4dn")


def test_a_denied_lookup_keeps_the_only_record_of_a_live_reservation_until_it_is_released(
    world: World,
) -> None:
    west = notify_request("west", "g4dn.xlarge", 1, "usw2-az1", region="us-west-2")
    world.configure(requests=[west, HEALTHY])
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(3))
    world.faults.error("PutItem", "InternalError", cycles=[0], when=candidate_saves)
    world.run_cycle()  # Create succeeds in us-west-2; the save that records it fails
    [reservation] = world.reservations("us-west-2")
    assert reservation["State"] == "active"
    world.configure(requests=[HEALTHY])
    world.faults.error("DescribeCapacityReservations", "UnauthorizedOperation", cycles=[1])

    result = world.run_cycle()

    assert result["transient_requests"] == ["west"]
    assert result["recovered_requests"] == []
    assert "probe_intent" in world.stored_request("west")
    assert "UnauthorizedOperation" in world.stored_request("west")["last_error"]
    assert [r["State"] for r in world.reservations("us-west-2")] == ["active"]

    result = world.run_cycle()

    assert result["recovered_requests"] == ["west"]
    assert [(r["CapacityReservationId"], r["State"]) for r in world.reservations("us-west-2")] == [
        (reservation["CapacityReservationId"], "cancelled")
    ]
    assert world.is_settled("west")


@pytest.mark.parametrize("mode", MODES, ids=list(MODES))
@pytest.mark.parametrize("skip", SKIPS, ids=list(SKIPS))
@pytest.mark.usefixtures("stand_in_feature")
def test_a_skipped_requests_lost_create_that_created_nothing_is_given_up_with_one_alert_and_never_sent(
    world: World, skip: str, mode: str
) -> None:
    g4dn = MODES[mode]("g4dn")
    world.configure(requests=[g4dn, HEALTHY])
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(100))
    world.faults.error("CreateCapacityReservation", "InternalError", cycles=[0])
    created = world.now
    world.run_cycle()  # g4dn's Create fails uncertainly: its intent is kept, nothing was created
    [token] = _g4dn_tokens(world)
    assert "probe_intent" in world.stored_request("g4dn")
    world.configure(requests=[{**g4dn, **SKIPS[skip]}, HEALTHY])
    lookup = {"Name": "tag:alertx:client-token", "Values": [token]}
    calls_before = len(world.ec2_calls)
    first_lookup = world.now

    # Capacity is free throughout. The intent is given up only after enough empty lookups
    # over long enough, and a notify one only past its EndDate plus AWS's expiry grace too
    # (ADR 0003, 0004).
    looked_up_at = []
    while world.now < (first_lookup + timedelta(minutes=60) if mode == "hold" else created + timedelta(hours=2)):
        seen, at = len(world.ec2_calls), world.now
        world.run_cycle()
        if any(lookup in c.params.get("Filters", []) for c in world.ec2_calls[seen:]):
            looked_up_at.append(at)
    assert "probe_intent" in world.stored_request("g4dn")
    assert world.alerts() == []
    seen, at = len(world.ec2_calls), world.now
    world.run_cycle()
    assert any(lookup in c.params.get("Filters", []) for c in world.ec2_calls[seen:])
    looked_up_at.append(at)

    assert len(looked_up_at) >= 3
    assert looked_up_at[-1] - looked_up_at[0] >= timedelta(minutes=60)
    assert "probe_intent" not in world.stored_request("g4dn")
    [alert] = world.alerts()
    assert (alert.kind, alert.request) == ("create_not_found", "g4dn")
    world.run_cycle()
    assert world.alerts() == []  # once
    assert _g4dn_creates(world, calls_before) == []  # including the Cycle after the give-up
    assert world.reservations() == []
    assert not world.is_retired("g4dn")

    world.configure(requests=[g4dn, HEALTHY])  # valid again: probed as configured
    world.run_cycle()
    assert [t == token for t in _g4dn_tokens(world)] == [True, False]


def test_a_claimant_that_read_a_request_before_it_was_retired_and_re_added_cannot_claim_it(
    world: World,
) -> None:
    # A review's three-store race: a stale reader, a Cycle that retires the removed Request,
    # and a Cycle that runs it again once it is re-added, all on the emulator's table.
    stale, retirer, readder = (
        DynamoStateStore(boto3.client("dynamodb"), world.table_name) for _ in range(3)
    )
    config = config_of([notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    request = config.requests[0]
    lease = timedelta(minutes=2)
    seed = DynamoStateStore(boto3.client("dynamodb"), world.table_name)
    seed.load("g4dn")
    assert seed.claim("g4dn", world.now, world.now + lease, None)
    seed.save("g4dn", RequestState(pending_alerts=(Alert(AlertKind.AVAILABLE, request),)), end_lease=True)

    stale.load("g4dn")  # reads the item before it is retired
    retirer.load("g4dn")
    assert retirer.claim("g4dn", world.now, world.now + lease, None)
    retirer.retire("g4dn")
    tombstone = world.stored_request("g4dn")
    # No store path deletes the tombstone, nor a later version of it, nor sets it to expire.
    stale.record_error("g4dn", "TimeoutError", world.now)
    with pytest.raises(engine.StateConflict):
        stale.save("g4dn", RequestState(), end_lease=True)
    with pytest.raises(engine.StateConflict):
        stale.retire("g4dn")
    retirer.record_error("g4dn", "TimeoutError", world.now)
    assert world.is_retired("g4dn")
    assert world.stored_request("g4dn") == tombstone
    assert readder.load("g4dn") == RequestState()
    intent = ProbeIntent("token", request, world.now + timedelta(hours=1), config.create_tags(request))
    assert readder.claim("g4dn", world.now, world.now + lease, intent)
    readder.save("g4dn", RequestState(probe_intent=intent))

    assert not stale.claim("g4dn", world.now, world.now + lease, None)
    assert world.stored_request("g4dn")["probe_intent"]["client_token"] == "token"
    # The re-added Request's claim and save continue the tombstone's version sequence.
    assert int(world.stored_request("g4dn")["version"]) == int(tombstone["version"]) + 2


def test_a_diagnostic_after_the_retire_completed_leaves_the_tombstone_alone(
    world: World,
) -> None:
    # As when a Request's timeout fires while its retire is in flight.
    store = DynamoStateStore(boto3.client("dynamodb"), world.table_name)
    store.load("g4dn")
    assert store.claim("g4dn", world.now, world.now + timedelta(minutes=2), None)
    store.retire("g4dn")

    store.record_error("g4dn", "TimeoutError", world.now)

    assert world.is_retired("g4dn")


def test_discovery_starts_no_page_past_the_deadline_and_finishes_the_next_cycle(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.configure(requests=[
        notify_request("a", "g4dn.xlarge", 1, "use1-az1"),
        notify_request("b", "g5.xlarge", 1, "use1-az1"),
    ])
    world.faults.no_op("CancelCapacityReservation", cycles=[0])
    world.run_cycle()  # two Pending releases, one index page each below
    world.configure(requests=[])
    monkeypatch.setattr(store, "PAGE_ITEMS", 1)
    monkeypatch.setattr(engine, "REQUEST_BUDGET_SECONDS", 1.0)
    monkeypatch.setattr(engine, "CALL_SECONDS", 0.3)
    queries_before = sum(1 for op, _ in world.dynamodb_calls if op == "Query")
    # The first page leaves less than a call's allowance before the deadline.
    world.faults.before_call("Query", lambda _: time.sleep(0.8), cycles=[1])
    started = time.monotonic()

    world.run_cycle()

    assert time.monotonic() - started < 1.0 + timing.CREATE_CALL_SECONDS + 0.3
    assert sum(1 for op, _ in world.dynamodb_calls if op == "Query") == queries_before + 1
    assert [r["State"] for r in world.reservations()] == ["active", "active"]

    result = world.run_cycle()

    assert result["recovered_requests"] == ["a", "b"]
    assert [r["State"] for r in world.reservations()] == ["cancelled", "cancelled"]


def test_every_store_write_indexes_an_item_if_and_only_if_it_has_pending_work(
    world: World,
) -> None:
    config = config_of([notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    request = config.requests[0]
    lease = timedelta(minutes=2)
    intent = ProbeIntent("token", request, world.now + timedelta(hours=1), config.create_tags(request))
    alert = Alert(AlertKind.AVAILABLE, request)
    release = PendingRelease("cr-0123", request, world.now)
    hold = Hold("cr-0456", request, world.now, end_date=None)
    ended = Alert(AlertKind.HOLD_ENDED, request, hold, reason=HoldEndReason.ENDED)
    client = boto3.client("dynamodb")
    s = DynamoStateStore(client, world.table_name)

    def indexed_iff_pending(step: str) -> None:
        item = world.stored_request("g4dn")
        pending = {"probe_intent", "pending_release", "pending_alerts", "hold"} & set(item)
        assert ("outstanding" in item) == bool(pending), (step, item)

    claims = iter(range(10))

    def claim(work: ProbeIntent | None) -> None:
        at = world.now + next(claims) * lease  # each claim after the last one's lease
        s.load("g4dn")
        assert s.claim("g4dn", at, at + lease, work)

    # An item with pending work but without the index attribute, however it came about.
    client.put_item(TableName=world.table_name, Item={
        "pk": {"S": "request#g4dn"}, "version": {"N": "1"},
        "pending_release": {"M": store._pending_release_to_item(release)},
    })
    claim(None)
    indexed_iff_pending("claim without an intent, work loaded")
    s.record_error("g4dn", "InternalError", world.now)
    indexed_iff_pending("record_error, work kept")
    claim(None)
    s.save("g4dn", RequestState(), end_lease=True)
    indexed_iff_pending("save without work")
    claim(None)
    indexed_iff_pending("claim without an intent or work")
    s.record_error("g4dn", "InternalError", world.now)
    indexed_iff_pending("record_error without work")
    claim(intent)
    indexed_iff_pending("claim with an intent")
    s.save("g4dn", RequestState(pending_release=release))
    indexed_iff_pending("save with a pending release")
    s.save("g4dn", RequestState(pending_alerts=(alert,)))
    indexed_iff_pending("save with a pending Alert")
    s.save("g4dn", RequestState(hold=hold, pending_alerts=(alert, ended)))
    assert s.load("g4dn").pending_alerts == (alert, ended)
    indexed_iff_pending("save with a Hold and two pending Alerts, in order")
    s.save("g4dn", RequestState(pending_alerts=(ended,)))
    indexed_iff_pending("save with the last pending Alert")
    s.save("g4dn", RequestState(hold=hold), end_lease=True)
    indexed_iff_pending("save with a Hold")
    claim(None)
    indexed_iff_pending("claim without an intent, Hold loaded")
    s.record_error("g4dn", "InternalError", world.now)
    indexed_iff_pending("record_error, Hold kept")
    claim(None)
    s.save("g4dn", RequestState(), end_lease=True)
    indexed_iff_pending("save that clears the work")
    claim(None)
    s.retire("g4dn")
    indexed_iff_pending("retire")


def test_list_read_type_error_keeps_the_last_alert_queued_for_retry(world: World) -> None:
    world.configure(requests=[MODES["hold"]("gpu")])
    world.run_cycle(next_after=timedelta(hours=1))
    assert [a.kind for a in world.alerts()] == ["hold"]
    world.configure(requests=[])

    def fail_list_read(params: dict[str, Any]) -> None:
        if params["Key"]["pk"]["S"].startswith("candidates#"):
            raise TypeError("unexpected list value")

    world.faults.before_call("GetItem", fail_list_read, cycles=[1])
    result = world.run_cycle()

    assert result["transient_requests"] == ["gpu"]
    assert world.alerts() == []
    item = world.stored_request("gpu")
    assert item["pending_alerts"] and item["outstanding"]
    assert "unexpected list value" in item["last_error"]

    world.run_cycle()
    assert [(a.kind, a.request) for a in world.alerts()] == [("hold_ended", "gpu")]
    assert world.is_retired("gpu")


# Compare healthy reads with short denials (1–4 Cycles) and a sustained denial (20).
@pytest.mark.parametrize("denied_cycles", [0, 1, 2, 3, 4, 20])
def test_recovery_publishes_in_the_first_cycle_after_removal(world: World, denied_cycles: int) -> None:
    world.configure(requests=[MODES["notify"]("a"), MODES["notify"]("b"), MODES["hold"]("gpu")])
    world.faults.no_op("CancelCapacityReservation", cycles=[0])
    world.run_cycle(next_after=timedelta(hours=1))  # MODES["hold"] ends its Hold after one hour.
    assert [(a.kind, a.request) for a in world.alerts()] == [("hold", "gpu")]
    world.configure(requests=[])
    world.faults.error(
        "GetItem", "AccessDeniedException", cycles=range(1, denied_cycles + 1),
        when=lambda params: params["Key"]["pk"]["S"].startswith("candidates#"),
    )
    world.run_cycle()
    assert Counter((a.kind, a.request) for a in world.alerts()) == {
        ("available", "a"): 1, ("available", "b"): 1, ("hold_ended", "gpu"): 1,
    }
    for _ in range(denied_cycles):  # Through the first Cycle after reads recover.
        world.run_cycle()
    assert world.alerts() == []
    for name in ("a", "b"):
        assert world.is_settled(name)
    if denied_cycles:
        assert world.is_settled("gpu")
    else:
        assert world.is_retired("gpu")


GATE_TIMEOUT_SECONDS = 10


@pytest.mark.parametrize("cutoff_save", ["pending_alert", "final"])
def test_removed_candidates_settle_across_a_budget_cutoff(
    world: World, monkeypatch: pytest.MonkeyPatch, cutoff_save: str, caplog: pytest.LogCaptureFixture
) -> None:
    names = list("abcdef")
    world.configure(requests=[notify_request(n, "g4dn.xlarge", 1, "use1-az1") for n in names])
    world.faults.no_op("CancelCapacityReservation", cycles=[0])
    world.run_cycle()
    assert [r["State"] for r in world.reservations()] == ["active"] * 6
    world.configure(requests=[])
    monkeypatch.setattr(store, "PAGE_ITEMS", 1)
    second_page = Event()
    budget_spent = Event()
    gate_timeouts: list[str] = []
    # Patch only the engine clock, as in test_hold_groups.py:904.
    monkeypatch.setattr(engine, "time", SimpleNamespace(
        monotonic=lambda: engine.REQUEST_BUDGET_SECONDS if budget_spent.is_set() else 0.0,
    ))

    # Block page two until the first Candidate admits the selected save.
    def block_page(params: dict[str, Any]) -> None:
        if "ExclusiveStartKey" in params:
            second_page.set()
            if not budget_spent.wait(GATE_TIMEOUT_SECONDS):
                gate_timeouts.append("page two waited for the cutoff save")

    def cut_budget_at_save(params: dict[str, Any]) -> None:
        item = params["Item"]
        if not candidate_saves(params) or "pending_release" in item:
            return
        if ("pending_alerts" in item) == (cutoff_save == "pending_alert"):
            if not second_page.wait(GATE_TIMEOUT_SECONDS):
                gate_timeouts.append("cutoff save waited for page two")
            budget_spent.set()

    world.faults.before_call("Query", block_page, cycles=[1])
    world.faults.before_call("PutItem", cut_budget_at_save, cycles=[1])
    first = world.run_cycle()
    assert not gate_timeouts
    assert budget_spent.is_set()
    assert "for retirement" not in caplog.text
    if cutoff_save == "pending_alert":
        [interrupted] = [n for n in names if world.stored_request(n).get("pending_alerts")]
        assert interrupted in first["transient_requests"]
        assert world.stored_request_candidates(interrupted)["in_flight"]["candidate"] == interrupted
    else:
        [finished] = first["recovered_requests"]
        assert world.is_settled(finished)
    recovered = [first["recovered_requests"], world.run_cycle()["recovered_requests"]]

    assert sorted(n for cycle in recovered for n in cycle) == names
    assert [r["State"] for r in world.reservations()] == ["cancelled"] * 6
    assert Counter(a.request for a in world.alerts()) == dict.fromkeys(names, 1)
    assert all(world.is_settled(n) for n in names)


INVALID_EDITS: dict[str, dict[str, Any]] = {
    "mac": {"instance_type": "mac2.metal"},
    "typo": {"regoin": "us-east-1"},
    "bad_count": {"instance_count": 0},
}


@pytest.mark.parametrize("edit", INVALID_EDITS, ids=list(INVALID_EDITS))
def test_standalone_hold_ends_at_saved_end_after_turning_invalid(world: World, edit: str) -> None:
    world.configure(requests=[hold_request("gpu", "g4dn.xlarge", 1, "use1-az1", duration(1)), HEALTHY])
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(1000))
    created = world.now
    world.run_cycle()
    assert [(a.kind, a.request) for a in world.alerts()] == [("hold", "gpu")]
    world.configure(requests=[{**hold_request("gpu", "g4dn.xlarge", 1, "use1-az1", duration(1)),
                               **INVALID_EDITS[edit]}, HEALTHY])
    world.run_cycles_until(created + timedelta(hours=1))
    assert [r["State"] for r in world.reservations()] == ["active"]
    world.run_cycle()
    assert [(a.kind, a.request) for a in world.alerts()] == [("hold_ended", "gpu")]
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert [c.params["InstanceType"] for c in world.ec2_calls_of("CreateCapacityReservation")
            if c.params["InstanceType"] != "g5.xlarge"] == ["g4dn.xlarge"]
    assert not world.is_retired("gpu")


GROUP_BREAKS: dict[str, dict[str, Any]] = {
    "hold_end_differs": {"hold_end": duration(5)},
    "matching_differs": {"instance_match_criteria": "targeted"},
    "duplicate_identity": {"instance_type": "g6e.xlarge", "availability_zone_ids": ["use1-az2"]},
}


@pytest.mark.parametrize("brk", GROUP_BREAKS, ids=list(GROUP_BREAKS))
def test_group_winner_hold_ends_at_saved_end_after_group_turns_invalid(world: World, brk: str) -> None:
    def entries(extra: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            hold_request("first", "g6e.xlarge", 1, "use1-az1", duration(1), request_candidates="gpus"),
            {**hold_request("second", "g4dn.xlarge", 1, "use1-az1", duration(1), request_candidates="gpus"),
             **extra},
            HEALTHY,
        ]

    world.configure(candidates=[{"name": "gpus", "mode": "hold"}], requests=entries({}))
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(1000))
    created = world.now
    world.run_cycle()
    assert [(a.kind, a.request) for a in world.alerts()] == [("hold", "first")]
    world.configure(candidates=[{"name": "gpus", "mode": "hold"}], requests=entries(GROUP_BREAKS[brk]))
    world.run_cycles_until(created + timedelta(hours=1))
    assert [r["State"] for r in world.reservations()] == ["active"]
    world.run_cycle()
    assert [(a.kind, a.request) for a in world.alerts()] == [("hold_ended", "first")]
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    creates = [c.params["InstanceType"] for c in world.ec2_calls_of("CreateCapacityReservation")
               if c.params["InstanceType"] != "g5.xlarge"]
    assert creates == ["g6e.xlarge"]
    assert not world.is_retired("first")


def test_pending_release_is_released_after_turning_invalid(world: World) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1"), HEALTHY])
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(3))
    world.faults.error("CancelCapacityReservation", "InternalError", cycles=[0])
    world.run_cycle()
    [reservation] = world.reservations()
    world.configure(requests=[notify_request("g4dn", "mac2.metal", 1, "use1-az1"), HEALTHY])
    calls_before = len(world.ec2_calls)
    result = world.run_cycle()
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    world.run_cycle()
    calls = world.ec2_calls[calls_before:]
    assert [c.params["CapacityReservationId"] for c in calls
            if c.operation == "CancelCapacityReservation"] == [reservation["CapacityReservationId"]]
    assert {c.params["InstanceType"] for c in calls if c.operation == "CreateCapacityReservation"} == {"g5.xlarge"}
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert result["recovered_requests"] == ["g4dn"]
    assert not world.is_retired("g4dn")


@pytest.mark.parametrize("mode", MODES, ids=list(MODES))
@pytest.mark.usefixtures("stand_in_feature")
def test_a_request_valid_again_in_the_expiry_grace_settles_its_lost_create_and_sends_no_other(
    world: World, mode: str
) -> None:
    g4dn = MODES[mode]("g4dn")
    world.configure(requests=[g4dn, HEALTHY])
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(10))
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0], when=lambda p: p["InstanceType"] == "g4dn.xlarge")
    world.run_cycle(timedelta(minutes=59))  # the Create reaches AWS, its reply is lost
    [reservation] = world.reservations()
    calls_before = len(world.ec2_calls)
    world.configure(requests=[{**g4dn, **SKIPS["invalid"]}, HEALTHY])
    hide_tag_lookups(world, cycles=[1])

    world.run_cycle()  # minute 59: skipped, the tag lookup reads empty
    assert "probe_intent" in world.stored_request("g4dn")
    world.configure(requests=[g4dn, HEALTHY])  # minute 64: valid again, past the EndDate, inside AWS's grace
    world.run_cycle()
    if mode == "notify":
        world.run_cycle()
        assert [(a.kind, a.request) for a in world.alerts()] == [("available", "g4dn")]
    else:  # adopted, and ended in the same Cycle: its saved end was minute 60
        hold, ended = world.alerts()
        assert [(a.kind, a.request) for a in (hold, ended)] == [("hold", "g4dn"), ("hold_ended", "g4dn")]
        assert "Request 'g4dn' is finished" in ended.message  # the Hold finished it
        world.run_cycle()
        assert _g4dn_creates(world, calls_before) == []

    assert _g4dn_creates(world, calls_before) == []
    assert [(r["CapacityReservationId"], r["State"]) for r in world.reservations()] == [
        (reservation["CapacityReservationId"], "cancelled")
    ]
    assert _cancelled_and_verified(world, calls_before, reservation["CapacityReservationId"])
    assert "probe_intent" not in world.stored_request("g4dn")


@pytest.mark.parametrize("found", ["expired", "cancelled", "active"])
@pytest.mark.usefixtures("stand_in_feature")
def test_a_skipped_requests_lost_create_found_ended_is_settled_without_a_gone_alert(
    world: World, found: str
) -> None:
    g4dn = notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")
    world.configure(requests=[g4dn, HEALTHY], notify_cooldown_minutes=0)
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(10))
    world.run_cycle()
    assert [(a.kind, a.request) for a in world.alerts()] == [("available", "g4dn")]
    world.faults.reply_lost("CreateCapacityReservation", cycles=[1], when=lambda p: p["InstanceType"] == "g4dn.xlarge")
    world.run_cycle(timedelta(minutes=65))  # the next Probe's reply is lost
    [_, reservation] = world.reservations()
    world.configure(requests=[{**g4dn, **SKIPS["invalid"]}, HEALTHY], notify_cooldown_minutes=0)
    calls_before = len(world.ec2_calls)
    if found != "active":
        def ended(page: dict[str, Any]) -> None:
            for r in page["CapacityReservations"]:
                r["State"] = found

        world.faults.edit_response("DescribeCapacityReservations", ended, cycles=[2])

    world.run_cycle()  # minute 66: past the EndDate, inside AWS's expiry grace
    world.run_cycle()

    assert _g4dn_creates(world, calls_before) == []
    assert world.alerts() == []  # still available as last seen: no "gone", no repeated "available"
    assert world.stored_request("g4dn")["last_outcome"] == "available"
    assert "probe_intent" not in world.stored_request("g4dn")
    if found == "active":
        assert _cancelled_and_verified(world, calls_before, reservation["CapacityReservationId"])
        assert world.reservations()[1]["State"] == "cancelled"


@pytest.mark.parametrize("skip", SKIPS, ids=list(SKIPS))
@pytest.mark.parametrize("zones", ["use1-az1", None], ids=["pinned", "any_az"])
@pytest.mark.usefixtures("stand_in_feature")
def test_a_skipped_hold_found_late_by_its_tag_is_adopted_and_ends_at_its_saved_end(
    world: World, skip: str, zones: Any
) -> None:
    gpu = hold_request("gpu", "g4dn.xlarge", 1, zones, hold_end=duration(1))
    reminders = {"unused_hold_grace_minutes": 13, "unused_hold_repeat_hours": 0.5}
    world.configure(requests=[gpu, HEALTHY], **reminders)
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(1000))
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0], when=lambda p: p["InstanceType"] == "g4dn.xlarge")
    created = world.now
    world.run_cycle()
    [reservation] = world.reservations()
    calls_before = len(world.ec2_calls)
    world.configure(requests=[{**gpu, **SKIPS[skip]}, HEALTHY], **reminders)
    hide_tag_lookups(world, cycles=range(1, 4))  # three empty lookups, minutes 5 to 15

    for _ in range(3):
        world.run_cycle()
        assert "probe_intent" in world.stored_request("gpu")
        assert world.alerts() == []
    world.run_cycle()  # minute 20: found
    assert [(a.kind, a.request) for a in world.alerts()][0] == ("hold", "gpu")
    world.run_cycles_until(created + timedelta(hours=1, minutes=10))

    assert _g4dn_creates(world, calls_before) == []
    assert [(r["CapacityReservationId"], r["State"]) for r in world.reservations()] == [
        (reservation["CapacityReservationId"], "cancelled")
    ]
    alerts = [(a.kind, a.request) for a in world.alerts()]
    assert ("unused_hold", "gpu") in alerts
    assert alerts[-1] == ("hold_ended", "gpu")
    assert ("create_not_found", "gpu") not in alerts


def _found_failed(world: World, cycles: list[int]) -> None:
    """Make every reservation AWS describes in ``cycles`` read as ``failed``."""
    def failed(page: dict[str, Any]) -> None:
        for r in page["CapacityReservations"]:
            r["State"] = "failed"

    world.faults.edit_response("DescribeCapacityReservations", failed, cycles=cycles)


def test_a_lost_create_in_an_az_no_longer_listed_found_failed_is_a_miss_then_a_new_success_alerts(
    world: World,
) -> None:
    g4dn = notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")
    world.configure(requests=[g4dn, HEALTHY], notify_cooldown_minutes=0)
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(10))
    world.run_cycle()
    assert [(a.kind, a.request) for a in world.alerts()] == [("available", "g4dn")]
    world.faults.reply_lost("CreateCapacityReservation", cycles=[1], when=lambda p: p["InstanceType"] == "g4dn.xlarge")
    world.run_cycle()  # the next Probe's reply is lost
    world.configure(requests=[{**g4dn, "availability_zone_ids": ["use1-az3"]}, HEALTHY], notify_cooldown_minutes=0)
    _found_failed(world, cycles=[2])

    world.run_cycle()  # the lost Create is found failed; a fresh Probe in use1-az3 succeeds
    world.run_cycle()

    assert [(a.kind, a.request) for a in world.alerts()] == [("gone", "g4dn"), ("available", "g4dn")]
    assert world.stored_request("g4dn")["last_outcome"] == "available"
    assert "probe_intent" not in world.stored_request("g4dn")


def test_a_removed_requests_lost_create_found_failed_sends_gone(world: World) -> None:
    g4dn = notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")
    world.configure(requests=[g4dn, HEALTHY], notify_cooldown_minutes=0)
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(10))
    world.run_cycle()
    assert [(a.kind, a.request) for a in world.alerts()] == [("available", "g4dn")]
    world.faults.reply_lost("CreateCapacityReservation", cycles=[1], when=lambda p: p["InstanceType"] == "g4dn.xlarge")
    world.run_cycle()  # the next Probe's reply is lost
    world.configure(requests=[HEALTHY], notify_cooldown_minutes=0)
    _found_failed(world, cycles=[2])

    result = world.run_cycle()

    assert result["recovered_requests"] == ["g4dn"]
    assert [(a.kind, a.request) for a in world.alerts()] == [("gone", "g4dn")]
