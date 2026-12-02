"""Scenario tests: Requests with multiple Candidates. A list's candidates are probed one after another in list
order, stopping at the first success; a hold list finishes at its first Hold, for good
(docs/adr/0008-candidates.md)."""

from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError

from alertx.engine import CandidatesState, InFlight, PendingRelease, RequestState
from alertx.ports import ProbeOutcome
from alertx.store import DynamoStateStore
from harness import World, deadline, duration, hold_request, notify_request


def candidate(name: str, instance_type: str, count: int, request_candidates: str, **extra: Any) -> dict[str, Any]:
    """A candidate as the module's payload renders it for a hold list."""
    return hold_request(name, instance_type, count, "use1-az1", request_candidates=request_candidates, **extra)


def fail_puts(world: World, pk: str, when: Callable[[dict[str, Any]], bool], cycles: list[int]) -> None:
    """Fail, before it is sent, each PutItem of the item ``pk`` whose item ``when`` matches."""

    def fail(params: dict[str, Any]) -> None:
        if params["Item"]["pk"]["S"] == pk and when(params["Item"]):
            raise ClientError(
                {"Error": {"Code": "InternalServerError", "Message": "Scripted."}}, "PutItem"
            )

    world.faults.before_call("PutItem", fail, cycles=cycles)


def creates(world: World) -> list[str]:
    """The instance type of every Create the stack sent, in order."""
    return [c.params["InstanceType"] for c in world.ec2_calls_of("CreateCapacityReservation")]


@pytest.mark.usefixtures("holds_in_use")
def test_two_candidates_with_capacity_in_the_same_cycle_only_the_first_is_probed_and_held(
    world: World,
) -> None:
    world.configure(
        candidates=[{"name": "gpus", "mode": "hold"}],
        requests=[
            candidate("first", "g6e.xlarge", 1, "gpus"),
            candidate("second", "g4dn.xlarge", 2, "gpus"),
        ],
    )

    world.run_cycle()

    assert creates(world) == ["g6e.xlarge"]
    [reservation] = world.reservations()
    assert (reservation["State"], reservation["InstanceType"]) == ("active", "g6e.xlarge")
    assert [(a.kind, a.request) for a in world.alerts()] == [("hold", "first")]


@pytest.mark.usefixtures("holds_in_use")
def test_candidates_inherit_the_request_candidates_mode_whatever_their_own_mode_field_says(world: World) -> None:
    world.configure(
        candidates=[{"name": "keep", "mode": "hold"}, {"name": "tell", "mode": "notify"}],
        requests=[
            notify_request("says-notify", "g6e.xlarge", 1, "use1-az1", request_candidates="keep"),
            notify_request("says-hold", "g4dn.xlarge", 1, "use1-az1", mode="hold", request_candidates="tell"),
        ],
    )

    # Two Cycles: a list whose admission budget an earlier call ate skips one (ADR 0002).
    for _ in range(2):
        world.run_cycle()

    states = {r["InstanceType"]: r["State"] for r in world.reservations()}
    assert states == {"g6e.xlarge": "active", "g4dn.xlarge": "cancelled"}
    assert sorted((a.kind, a.request) for a in world.alerts()) == [
        ("available", "says-hold"), ("hold", "says-notify"),
    ]


@pytest.mark.usefixtures("holds_in_use")
def test_after_the_first_hold_no_other_candidate_probes_again_even_after_it_ends(
    world: World,
) -> None:
    candidates = [{"name": "gpus", "mode": "hold"}]
    first = candidate("first", "g6e.xlarge", 1, "gpus", hold_end=duration(1))
    second = candidate("second", "g4dn.xlarge", 1, "gpus", hold_end=duration(1))
    world.configure(candidates=candidates, requests=[first, second])
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=[0])
    created = world.now
    world.run_cycle()  # first: no capacity; second: held
    assert creates(world) == ["g6e.xlarge", "g4dn.xlarge"]
    [hold] = world.alerts()
    assert (hold.kind, hold.request) == ("hold", "second")
    assert "Request: gpus" in hold.message
    assert ("This Hold finishes Request 'gpus': AleRTX no longer probes it. "
            "Adding the Request again starts a new search.") in hold.message

    world.run_cycles_until(created + timedelta(hours=1, minutes=30))

    [ended] = world.alerts()
    assert (ended.kind, ended.request) == ("hold_ended", "second")
    assert "Request 'gpus' is finished" in ended.message
    assert creates(world) == ["g6e.xlarge", "g4dn.xlarge"]
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    request_candidates = world.stored_request_candidates("gpus")
    assert (request_candidates["finished"], request_candidates["winner"]) == (True, "second")

    # Nothing restarts it: not a new order, not another mode.
    world.configure(candidates=[{"name": "gpus", "mode": "notify"}], requests=[second, first])
    for _ in range(3):
        world.run_cycle()
    assert creates(world) == ["g6e.xlarge", "g4dn.xlarge"]
    assert world.alerts() == []


@pytest.mark.usefixtures("holds_in_use")
def test_a_partial_hold_finishes_the_request_candidates_and_still_grows_toward_its_full_count(
    world: World,
) -> None:
    world.configure(
        candidates=[{"name": "gpus", "mode": "hold"}],
        requests=[
            candidate("first", "g6e.xlarge", 4, "gpus", partial=True),
            candidate("second", "g4dn.xlarge", 1, "gpus"),
        ],
    )
    for count in (4, 2):
        world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=[0], count=count)

    world.run_cycle()

    assert [c.params["InstanceCount"] for c in world.ec2_calls_of("CreateCapacityReservation")] == [4, 2, 1]
    [hold] = world.alerts()
    assert (hold.kind, hold.request) == ("hold", "first")
    assert world.stored_request_candidates("gpus")["finished"] is True

    world.run_cycle()  # the winner grows, as any partial Hold does

    [reservation] = world.reservations()
    assert reservation["TotalInstanceCount"] == 4
    assert [(a.kind, a.request) for a in world.alerts()] == [("hold_grown", "first")]
    boto3.client("ec2").cancel_capacity_reservation(
        CapacityReservationId=reservation["CapacityReservationId"]
    )
    for _ in range(3):
        world.run_cycle()
    assert [(a.kind, a.request) for a in world.alerts()] == [("hold_ended", "first")]
    assert creates(world) == ["g6e.xlarge"] * 3


def test_a_notify_request_candidates_alerts_for_any_candidate_with_per_candidate_cooldowns_and_never_finishes(
    world: World,
) -> None:
    world.configure(
        candidates=[{"name": "gpus", "mode": "notify"}],
        requests=[
            notify_request("a", "g6e.xlarge", 1, "use1-az1", request_candidates="gpus"),
            notify_request("b", "g4dn.xlarge", 1, "use1-az1", request_candidates="gpus"),
        ],
        notify_cooldown_minutes=30,
    )
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=[6, 7])
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=[7])

    world.run_cycle()  # a: available; b not probed
    assert creates(world) == ["g6e.xlarge"]
    world.run_cycle()  # a in its cooldown: b is probed
    assert creates(world) == ["g6e.xlarge", "g4dn.xlarge"]
    for _ in range(4):  # both in their cooldowns
        world.run_cycle()
    assert world.probe_attempts == 2
    world.run_cycle()  # a: gone; b still in its cooldown
    world.run_cycle()  # a: no capacity, then b: gone
    world.run_cycle()  # a: available again

    assert creates(world) == ["g6e.xlarge", "g4dn.xlarge", "g6e.xlarge", "g6e.xlarge", "g4dn.xlarge", "g6e.xlarge"]
    assert [(a.kind, a.request) for a in world.alerts()] == [
        ("available", "a"), ("available", "b"), ("gone", "a"), ("gone", "b"), ("available", "a"),
    ]
    assert world.stored_request_candidates("gpus").get("finished") is None


@pytest.mark.parametrize(
    "second_starts_after",
    ["GetItem", "UpdateItem"],
    ids=["after-the-first-reads-the-list", "after-the-first-claims-the-list"],
)
def test_of_two_overlapping_invocations_one_probes_the_request_candidates_and_the_other_skips_it(
    world: World, second_starts_after: str
) -> None:
    world.configure(
        candidates=[{"name": "gpus", "mode": "notify"}],
        requests=[
            notify_request("a", "g6e.xlarge", 1, "use1-az1", request_candidates="gpus"),
            notify_request("b", "g4dn.xlarge", 1, "use1-az1", request_candidates="gpus"),
        ],
    )

    world.run_overlapping_cycle(second_starts_after)

    assert creates(world) == ["g6e.xlarge"]
    assert [(a.kind, a.request) for a in world.alerts()] == [("available", "a")]


@pytest.mark.usefixtures("holds_in_use")
def test_a_lost_create_reply_on_the_first_candidate_is_resolved_before_any_other_candidate_probes(
    world: World,
) -> None:
    world.configure(
        candidates=[{"name": "gpus", "mode": "hold"}],
        requests=[candidate("first", "g6e.xlarge", 1, "gpus"), candidate("second", "g4dn.xlarge", 1, "gpus")],
    )
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])

    assert world.run_cycle()["transient_requests"] == ["first"]
    world.run_cycle()  # replays first's Create: its reservation becomes the Hold
    world.run_cycle()

    assert creates(world) == ["g6e.xlarge", "g6e.xlarge"]
    [reservation] = world.reservations()
    assert (reservation["State"], reservation["InstanceType"]) == ("active", "g6e.xlarge")
    assert [(a.kind, a.request) for a in world.alerts()] == [("hold", "first")]
    assert world.stored_request_candidates("gpus")["winner"] == "first"


@pytest.mark.usefixtures("holds_in_use")
def test_a_later_candidates_unresolved_create_blocks_an_earlier_candidate_from_probing(
    world: World,
) -> None:
    world.configure(
        candidates=[{"name": "gpus", "mode": "hold"}],
        requests=[candidate("first", "g6e.xlarge", 1, "gpus"), candidate("second", "g4dn.xlarge", 1, "gpus")],
    )
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=[0])
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    world.run_cycle()  # first: no capacity; second: its reply lost

    world.run_cycle()  # first has capacity now, but second is settled first: its Hold
    for _ in range(3):
        world.run_cycle()

    assert creates(world) == ["g6e.xlarge", "g4dn.xlarge", "g4dn.xlarge"]
    [reservation] = world.reservations()
    assert (reservation["State"], reservation["InstanceType"]) == ("active", "g4dn.xlarge")
    assert [(a.kind, a.request) for a in world.alerts()] == [("hold", "second")]


def test_a_quota_short_for_several_candidates_earns_the_request_candidates_one_alert_per_quota_and_need(
    world: World,
) -> None:
    world.configure(
        candidates=[{"name": "gpus", "mode": "notify"}],
        requests=[
            notify_request("a", "g4dn.xlarge", 2, "use1-az1", request_candidates="gpus"),
            notify_request("b", "g5.xlarge", 2, "use1-az2", request_candidates="gpus"),
            notify_request("c", "g6e.xlarge", 4, "use1-az1", request_candidates="gpus"),
        ],
    )

    def lower(page: dict[str, Any]) -> None:
        for quota in page["Quotas"]:
            quota["Value"] = 2

    world.faults.edit_response("ListServiceQuotas", lower, cycles=range(3))
    for _ in range(3):
        world.run_cycle()

    assert world.probe_attempts == 0
    alerts = world.alerts()
    assert [(a.kind, a.request) for a in alerts] == [("quota_blocked", "a"), ("quota_blocked", "c")]
    assert "8 needed" in alerts[0].message and "16 needed" in alerts[1].message


@pytest.mark.usefixtures("holds_in_use")
def test_a_request_candidates_removed_while_its_hold_is_active_still_ends_the_hold_on_time(
    world: World,
) -> None:
    world.configure(
        candidates=[{"name": "gpus", "mode": "hold"}],
        requests=[
            candidate("first", "g6e.xlarge", 1, "gpus", hold_end=duration(1)),
            candidate("second", "g4dn.xlarge", 1, "gpus", hold_end=duration(1)),
        ],
    )
    created = world.now
    world.run_cycle()
    assert [(a.kind, a.request) for a in world.alerts()] == [("hold", "first")]
    world.configure(requests=[notify_request("other", "p5.48xlarge", 1, "use1-az1")])
    world.faults.no_capacity("p5.48xlarge", "use1-az1", cycles=range(100))

    world.run_cycles_until(created + timedelta(hours=1, minutes=30))

    [ended] = world.alerts()
    assert (ended.kind, ended.request) == ("hold_ended", "first")
    assert "AleRTX cancelled it at its end time" in ended.message
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert [t for t in creates(world) if t != "p5.48xlarge"] == ["g6e.xlarge"]
    assert world.is_retired("first")


def test_the_winners_unused_hold_reminders_never_reactivate_its_siblings(world: World) -> None:
    world.configure(
        candidates=[{"name": "gpus", "mode": "hold"}],
        requests=[candidate("first", "g6e.xlarge", 1, "gpus"), candidate("second", "g4dn.xlarge", 1, "gpus")],
        unused_hold_grace_minutes=13,
        unused_hold_repeat_hours=0.5,
    )
    created = world.now
    world.run_cycle()

    world.run_cycles_until(created + timedelta(hours=1, minutes=10))

    assert [(a.kind, a.request) for a in world.alerts()] == [
        ("hold", "first"), ("unused_hold", "first"), ("unused_hold", "first"),
    ]
    assert creates(world) == ["g6e.xlarge"]


@pytest.mark.usefixtures("holds_in_use")
def test_an_any_az_candidate_tries_its_offerings_before_the_next_candidate(world: World) -> None:
    world.configure(
        candidates=[{"name": "gpus", "mode": "hold"}],
        requests=[
            hold_request("first", "g4dn.xlarge", 1, None, request_candidates="gpus"),
            candidate("second", "g6e.xlarge", 1, "gpus"),
        ],
    )
    world.faults.edit_response(
        "DescribeInstanceTypeOfferings",
        lambda page: page.update(InstanceTypeOfferings=[
            dict(Location=z, InstanceType="g4dn.xlarge") for z in ("use1-az2", "use1-az1")
        ]),
        cycles=[0],
    )
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=[0])

    world.run_cycle()
    world.run_cycle()

    assert [
        (c.params["InstanceType"], c.params["AvailabilityZoneId"])
        for c in world.ec2_calls_of("CreateCapacityReservation")
    ] == [("g4dn.xlarge", "use1-az1"), ("g4dn.xlarge", "use1-az2")]
    assert [(a.kind, a.request) for a in world.alerts()] == [("hold", "first")]


@pytest.mark.usefixtures("holds_in_use")
def test_a_lost_create_in_a_candidates_second_listed_az_id_is_recorded_in_flight_and_replayed_first(
    world: World,
) -> None:
    world.configure(
        candidates=[{"name": "gpus", "mode": "hold"}],
        requests=[
            hold_request("first", "g4dn.xlarge", 1, ["use1-az2", "use1-az1"], request_candidates="gpus"),
            candidate("second", "g6e.xlarge", 1, "gpus"),
        ],
    )
    world.faults.no_capacity("g4dn.xlarge", "use1-az2", cycles=[0, 1])
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])

    assert world.run_cycle()["transient_requests"] == ["first"]
    assert world.stored_request_candidates("gpus")["in_flight"]["availability_zone_id"] == "use1-az1"
    world.run_cycle()

    assert [
        (c.params["InstanceType"], c.params["AvailabilityZoneId"])
        for c in world.ec2_calls_of("CreateCapacityReservation")
    ] == [("g4dn.xlarge", "use1-az2"), ("g4dn.xlarge", "use1-az1"), ("g4dn.xlarge", "use1-az1")]
    assert [(a.kind, a.request) for a in world.alerts()] == [("hold", "first")]
    assert world.stored_request_candidates("gpus")["winner"] == "first"


@pytest.mark.usefixtures("holds_in_use")
def test_a_candidate_removed_after_its_create_reply_was_lost_is_still_the_candidates_winner(
    world: World,
) -> None:
    candidates = [{"name": "gpus", "mode": "hold"}]
    second = candidate("second", "g4dn.xlarge", 1, "gpus")
    world.configure(candidates=candidates, requests=[candidate("first", "g6e.xlarge", 1, "gpus"), second])
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    world.run_cycle()  # first's Create made its reservation; the reply was lost

    world.configure(candidates=candidates, requests=[second])
    for _ in range(3):
        world.run_cycle()

    assert creates(world) == ["g6e.xlarge"]
    [reservation] = [r for r in world.reservations() if r["State"] == "active"]
    assert reservation["InstanceType"] == "g6e.xlarge"
    assert [(a.kind, a.request) for a in world.alerts()] == [("hold", "first")]
    request_candidates = world.stored_request_candidates("gpus")
    assert (request_candidates["finished"], request_candidates["winner"]) == (True, "first")


@pytest.mark.usefixtures("holds_in_use")
def test_a_winner_removed_before_its_request_candidates_recorded_the_win_still_finishes_the_request_candidates(
    world: World,
) -> None:
    candidates = [{"name": "gpus", "mode": "hold"}]
    second = candidate("second", "g4dn.xlarge", 1, "gpus")
    world.configure(candidates=candidates, requests=[candidate("first", "g6e.xlarge", 1, "gpus"), second])
    fail_puts(world, "candidates#gpus", lambda item: "finished" in item, cycles=[0])
    world.run_cycle()  # first's Hold is saved; the Request's shared record of it fails
    assert world.stored_request_candidates("gpus").get("finished") is None

    world.configure(candidates=candidates, requests=[second])
    for _ in range(3):
        world.run_cycle()

    assert creates(world) == ["g6e.xlarge"]
    [reservation] = [r for r in world.reservations() if r["State"] == "active"]
    assert reservation["InstanceType"] == "g6e.xlarge"
    assert [(a.kind, a.request) for a in world.alerts()] == [("hold", "first")]
    request_candidates = world.stored_request_candidates("gpus")
    assert (request_candidates["finished"], request_candidates["winner"]) == (True, "first")


@pytest.mark.usefixtures("holds_in_use")
def test_a_removed_winner_is_not_retired_while_its_request_candidates_has_yet_to_record_the_win(
    world: World,
) -> None:
    candidates = [{"name": "gpus", "mode": "hold"}]
    second = candidate("second", "g4dn.xlarge", 1, "gpus")
    world.configure(candidates=candidates, requests=[candidate("first", "g6e.xlarge", 1, "gpus"), second])
    fail_puts(world, "candidates#gpus", lambda item: "finished" in item, cycles=[0])
    world.run_cycle()  # first's Hold is saved; the Request's shared record of it fails
    [reservation] = world.reservations()
    boto3.client("ec2").cancel_capacity_reservation(
        CapacityReservationId=reservation["CapacityReservationId"]
    )
    world.configure(requests=[])
    for _ in range(2):
        world.run_cycle()  # Recovery ends first's Hold
    assert [(a.kind, a.request) for a in world.alerts()] == [("hold", "first"), ("hold_ended", "first")]

    world.configure(candidates=candidates, requests=[second])
    for _ in range(2):
        world.run_cycle()

    assert creates(world) == ["g6e.xlarge"]
    assert world.alerts() == []
    assert world.stored_request_candidates("gpus")["winner"] == "first"


def test_a_notify_candidate_that_failed_after_finding_capacity_ends_its_candidates_cycle(
    world: World,
) -> None:
    world.configure(
        candidates=[{"name": "gpus", "mode": "notify"}],
        requests=[
            notify_request("a", "g6e.xlarge", 1, "use1-az1", request_candidates="gpus"),
            notify_request("b", "g4dn.xlarge", 1, "use1-az1", request_candidates="gpus"),
        ],
    )
    # a's last write, once its Alert is published, takes effect but its reply is lost.
    world.faults.reply_lost(
        "PutItem", cycles=[0],
        when=lambda params: params["Item"]["pk"]["S"] == world.pk("a") and "lease_until" not in params["Item"],
    )

    assert world.run_cycle()["transient_requests"] == ["a"]

    assert creates(world) == ["g6e.xlarge"]
    assert [(a.kind, a.request) for a in world.alerts()] == [("available", "a")]


def test_a_quota_alert_a_candidate_failed_to_save_is_still_delivered_once_for_the_request_candidates(
    world: World,
) -> None:
    world.configure(
        candidates=[{"name": "gpus", "mode": "notify"}],
        requests=[
            notify_request("a", "g4dn.xlarge", 2, "use1-az1", request_candidates="gpus"),
            notify_request("b", "g5.xlarge", 2, "use1-az2", request_candidates="gpus"),
        ],
    )

    def lower(page: dict[str, Any]) -> None:
        for quota in page["Quotas"]:
            quota["Value"] = 2

    world.faults.edit_response("ListServiceQuotas", lower, cycles=range(3))
    fail_puts(world, world.pk("a"), lambda item: "quota_blocked" in item, cycles=[0])
    for _ in range(3):
        world.run_cycle()

    assert world.probe_attempts == 0
    assert [(a.kind, a.request) for a in world.alerts()] == [("quota_blocked", "b")]


def test_a_request_candidates_whose_item_fails_is_reported_with_a_diagnostic_on_each_candidate(world: World) -> None:
    world.configure(
        candidates=[{"name": "gpus", "mode": "notify"}],
        requests=[
            notify_request("a", "g6e.xlarge", 1, "use1-az1", request_candidates="gpus"),
            notify_request("b", "g4dn.xlarge", 1, "use1-az1", request_candidates="gpus"),
        ],
    )

    def unreadable(params: dict[str, Any]) -> None:
        if params["Key"]["pk"]["S"] == "candidates#gpus":
            raise ClientError({"Error": {"Code": "InternalServerError", "Message": "Scripted."}}, "GetItem")

    world.faults.before_call("GetItem", unreadable, cycles=[0])
    result = world.run_cycle()

    assert (result["transient_candidates"], result["transient_requests"]) == (["gpus"], ["a", "b"])
    assert world.probe_attempts == 0
    assert all("Scripted" in world.stored_request(name)["last_error"] for name in ("a", "b"))

    # Its last write fails once a has found capacity: a's run stands; b, never reached, is
    # transient with the list's failure.
    fail_puts(world, "candidates#gpus", lambda item: "lease_until" not in item, cycles=[1])
    result = world.run_cycle()
    assert (result["transient_candidates"], result["transient_requests"]) == (["gpus"], ["b"])
    assert [(a.kind, a.request) for a in world.alerts()] == [("available", "a")]
    assert "Request gpus" in world.stored_request("b")["last_error"]


@pytest.mark.usefixtures("holds_in_use")
def test_two_candidates_whose_lost_creates_swapped_candidates_both_recover_their_holds(world: World) -> None:
    candidates = [{"name": "left", "mode": "hold"}, {"name": "right", "mode": "hold"}]
    world.configure(
        candidates=candidates,
        requests=[candidate("a", "g6e.xlarge", 1, "left"), candidate("b", "g4dn.xlarge", 1, "right")],
    )
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    world.run_cycle()  # both Creates made their reservations; both replies were lost

    world.configure(
        candidates=candidates,
        requests=[candidate("a", "g6e.xlarge", 1, "right"), candidate("b", "g4dn.xlarge", 1, "left")],
    )
    world.run_cycle()

    assert sorted((a.kind, a.request) for a in world.alerts()) == [("hold", "a"), ("hold", "b")]
    for _ in range(3):
        world.run_cycle()
    # A Candidate is its Request's (type, region): moved to another Request, each is a removed
    # Candidate whose Create is only looked up, never sent again (decision 7 of the Candidates-for-every-Request change).
    assert sorted(creates(world)) == sorted(["g6e.xlarge", "g4dn.xlarge"])
    assert sorted(r["InstanceType"] for r in world.reservations() if r["State"] == "active") == [
        "g4dn.xlarge", "g6e.xlarge",
    ]
    assert world.alerts() == []
    assert {name: world.stored_request_candidates(name)["winner"] for name in ("left", "right")} == {
        "left": "a", "right": "b",
    }


def settled_miss_the_request_candidates_missed_then_a_standalone_hold(world: World) -> None:
    """a, alone in gpus, misses for good, but the list's write that clears it fails; then,
    standalone with gpus gone, a takes an open-ended Hold of its own."""
    world.configure(
        candidates=[{"name": "gpus", "mode": "hold"}],
        requests=[candidate("a", "g6e.xlarge", 1, "gpus")],
    )
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=[0])
    fail_puts(world, "candidates#gpus", lambda item: "lease_until" not in item, cycles=[0])
    world.run_cycle()
    assert world.stored_request_candidates("gpus")["in_flight"]
    world.configure(requests=[hold_request("a", "g6e.xlarge", 1, "use1-az1")])
    world.run_cycle()
    assert [(a.kind, a.request) for a in world.alerts()] == [("hold", "a")]


@pytest.mark.usefixtures("holds_in_use")
def test_a_candidate_whose_settled_miss_the_request_candidates_missed_holds_the_request_candidates_up_no_longer(
    world: World,
) -> None:
    settled_miss_the_request_candidates_missed_then_a_standalone_hold(world)

    world.configure(
        candidates=[{"name": "gpus", "mode": "hold"}],
        requests=[hold_request("a", "g6e.xlarge", 1, "use1-az1"), candidate("b", "g4dn.xlarge", 1, "gpus")],
    )
    world.run_cycle()  # The old miss was already settled when gpus returned.
    assert "in_flight" not in world.stored_request_candidates("gpus")

    assert creates(world) == ["g6e.xlarge", "g6e.xlarge", "g4dn.xlarge"]
    assert [(a.kind, a.request) for a in world.alerts()] == [("hold", "b")]
    assert world.stored_request_candidates("gpus")["winner"] == "b"


@pytest.mark.usefixtures("holds_in_use")
def test_a_request_candidates_that_probes_no_candidate_still_lets_go_of_a_settled_candidate(world: World) -> None:
    settled_miss_the_request_candidates_missed_then_a_standalone_hold(world)
    past = candidate("b", "g4dn.xlarge", 1, "gpus", hold_end=deadline(world.now - timedelta(hours=1)))
    world.configure(
        candidates=[{"name": "gpus", "mode": "hold"}],
        requests=[hold_request("a", "g6e.xlarge", 1, "use1-az1"), past],
    )

    world.run_cycle()  # b is already past its deadline when gpus returns.
    assert creates(world) == ["g6e.xlarge", "g6e.xlarge"]

    assert [(a.kind, a.request) for a in world.alerts()] == [("deadline_passed", "b")]
    assert "in_flight" not in world.stored_request_candidates("gpus")


def won_then_unrecorded(world: World, gpus: dict[str, Any]) -> None:
    """gpus's only Candidate wins it, an hour's Hold; the shared item's finish write fails."""
    world.configure(candidates=[{"name": "gpus", "mode": "hold"}], requests=[gpus])
    fail_puts(world, "candidates#gpus", lambda item: "finished" in item, cycles=[world.cycle])
    world.run_cycle()
    assert world.stored_request_candidates("gpus").get("finished") is None
    assert [(a.kind, a.request) for a in world.alerts()] == [("hold", "first")]


@pytest.mark.usefixtures("holds_in_use")
def test_a_win_its_request_never_recorded_survives_another_requests_win_on_the_same_type_and_region(
    world: World,
) -> None:
    # ADR 0008's v1 known limit, as close as v2 allows: the Candidate item is the Request's own.
    created = world.now
    gpus = candidate("first", "g6e.xlarge", 1, "gpus", hold_end=duration(1))
    won_then_unrecorded(world, gpus)
    world.configure(requests=[])  # gpus removed
    world.run_cycles_until(created + timedelta(hours=1, minutes=30))  # Recovery ends its Hold
    assert [(a.kind, a.request) for a in world.alerts()] == [("hold_ended", "first")]

    other = candidate("second", "g6e.xlarge", 1, "other", hold_end=duration(1))
    world.configure(candidates=[{"name": "other", "mode": "hold"}], requests=[other])
    world.run_cycle()
    assert [(a.kind, a.request) for a in world.alerts()] == [("hold", "second")]

    world.configure(  # gpus returns
        candidates=[{"name": "gpus", "mode": "hold"}, {"name": "other", "mode": "hold"}],
        requests=[gpus, other],
    )
    for _ in range(3):
        world.run_cycle()

    assert creates(world) == ["g6e.xlarge", "g6e.xlarge"]  # one per Candidate
    assert world.alerts() == []
    assert {name: (world.stored_request_candidates(name)["finished"], world.stored_request_candidates(name)["winner"])
            for name in ("gpus", "other")} == {"gpus": (True, "first"), "other": (True, "second")}
    assert world.stored_request("first")["won_request_candidates"] == "gpus"
    assert world.stored_request("second")["won_request_candidates"] == "other"


@pytest.mark.usefixtures("holds_in_use")
def test_a_request_re_added_under_its_name_finds_the_win_it_never_recorded_before_its_hold_ends(
    world: World,
) -> None:
    created = world.now
    gpus = candidate("first", "g6e.xlarge", 1, "gpus", hold_end=duration(1))
    sibling = candidate("sibling", "g4dn.xlarge", 1, "gpus", hold_end=duration(1))
    won_then_unrecorded(world, gpus)
    world.configure(requests=[])  # gpus removed
    world.run_cycle()  # Recovery keeps the Hold
    world.configure(candidates=[{"name": "gpus", "mode": "hold"}], requests=[sibling, gpus])  # re-added
    world.run_cycle()
    assert world.stored_request_candidates("gpus")["winner"] == "first"

    world.run_cycles_until(created + timedelta(hours=1, minutes=30))
    for _ in range(3):
        world.run_cycle()

    assert creates(world) == ["g6e.xlarge"]
    [ended] = world.alerts()
    assert (ended.kind, ended.request) == ("hold_ended", "first")
    assert "Request 'gpus' is finished" in ended.message
    assert [r["State"] for r in world.reservations()] == ["cancelled"]


def seeded(world: World, name: str, state: RequestState) -> None:
    """Save ``state`` as the Candidate ``name``'s item, as a store would."""
    s = DynamoStateStore(boto3.client("dynamodb"), world.table_name)
    s.load(name)
    assert s.claim(name, world.now - timedelta(hours=1), world.now - timedelta(minutes=55), None)
    s.save(name, state, end_lease=True)


def seeded_in_flight(world: World, request_candidates: str, candidate: str) -> None:
    """Save the Request's shared item naming the Candidate ``candidate`` in flight."""
    s = DynamoStateStore(boto3.client("dynamodb"), world.table_name)
    s.load_request_candidates(request_candidates)
    then = world.now - timedelta(hours=1)
    assert s.claim_request_candidates(request_candidates, then, then + timedelta(minutes=5))
    in_flight = InFlight(candidate, "us-east-1", "g6e.xlarge", "use1-az1")
    s.save_request_candidates(request_candidates, CandidatesState(in_flight=in_flight), end_lease=True)


FOREIGN = "gpus/g6e.xlarge@us-east-1"
"""A Candidate key of Request gpus."""


@pytest.mark.usefixtures("holds_in_use")
def test_a_request_never_takes_a_win_recorded_on_another_requests_candidate(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    seeded(world, FOREIGN, RequestState(won_request_candidates="other"))
    seeded_in_flight(world, "other", FOREIGN)
    world.configure(candidates=[{"name": "other", "mode": "hold"}],
                    requests=[candidate("mine", "g4dn.xlarge", 1, "other")])

    for _ in range(2):
        world.run_cycle()

    assert creates(world) == ["g4dn.xlarge"]
    assert [(a.kind, a.request) for a in world.alerts()] == [("hold", "mine")]
    assert world.stored_request_candidates("other")["winner"] == "mine"
    assert f"Refused the win {FOREIGN} records for Request 'other'" in caplog.text


@pytest.mark.usefixtures("holds_in_use")
def test_a_candidates_hold_never_records_a_win_for_a_request_that_does_not_own_it(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.configure(candidates=[{"name": "gpus", "mode": "hold"}],
                    requests=[candidate("mine", "g6e.xlarge", 1, "gpus")])
    [own] = world.config().requests
    assert own.name == FOREIGN
    reservation = boto3.client("ec2").create_capacity_reservation(
        InstanceType="g6e.xlarge", InstancePlatform="Linux/UNIX", AvailabilityZoneId="use1-az1",
        InstanceCount=1, EndDateType="unlimited",
    )["CapacityReservation"]["CapacityReservationId"]
    # A Probe saved for another Request, on another Request's Candidate.
    probed = replace(own, name="other/g6e.xlarge@us-east-1", request_candidates="other")
    ends = world.now + timedelta(hours=1)
    seeded(world, FOREIGN, RequestState(won_request_candidates="gpus", pending_release=PendingRelease(
        reservation, probed, world.now - timedelta(minutes=5), outcome=ProbeOutcome.AVAILABLE,
        end_date=ends,
    )))

    world.run_cycle()

    assert world.stored_request("mine")["won_request_candidates"] == "gpus"
    assert world.stored_request("mine")["hold"]["reservation_id"] == reservation
    assert f"Refused the win {FOREIGN} records for Request 'other'" in caplog.text
    assert world.alerts() == []
    assert creates(world) == []

    world.run_cycles_until(ends + timedelta(minutes=30))

    assert world.stored_request("mine")["won_request_candidates"] == "gpus"
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
