"""Scenario tests: a notify Probe's reservation is released and checked, or it is recorded
as pending release until a later cycle releases it."""

from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest

from alertx.aws import RESERVATION_NOT_FOUND
from alertx.aws_faults import FaultLayer
from harness import World, candidate_saves, notify_request


def _calls(world: World, *operations: str) -> list[tuple[str, Any]]:
    """The stack's EC2 calls to these operations, as (operation, reservation ID)."""
    return [
        (op, params.get("CapacityReservationId") or params.get("CapacityReservationIds", [None])[0])
        for op, params, _ in world.ec2_calls
        if op in operations
        and (op != "DescribeCapacityReservations" or "CapacityReservationIds" in params)
    ]


def test_a_cancel_that_does_not_take_sends_no_alert_and_records_the_pending_release(
    world: World,
) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.no_op("CancelCapacityReservation", cycles=[0])

    result = world.run_cycle()
    assert result["transient_requests"] == ["g4dn"]

    assert world.alerts() == []
    [reservation] = world.reservations()
    assert reservation["State"] == "active"
    rid = reservation["CapacityReservationId"]
    calls = _calls(world, "CancelCapacityReservation", "DescribeCapacityReservations")
    assert calls[0] == ("CancelCapacityReservation", rid)
    assert ("DescribeCapacityReservations", rid) in calls[1:]
    assert world.stored_request("g4dn")["pending_release"]["reservation_id"] == rid


@pytest.mark.parametrize("first_state", ["active", "cancelling"])
def test_a_cancel_that_reads_unreleased_at_first_is_checked_again_and_sends_the_alert(
    world: World, first_state: str
) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.report_state("DescribeReservationState", [first_state], cycles=[0])

    world.run_cycle()

    assert [a.kind for a in world.alerts()] == ["available"]
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert "pending_release" not in world.stored_request("g4dn")


@pytest.mark.parametrize(
    "script_fault",
    [
        lambda f: f.no_op("CancelCapacityReservation", cycles=[0]),
        lambda f: f.error("CancelCapacityReservation", "InternalError", cycles=[0]),
        lambda f: f.error("DescribeReservationState", "InternalError", cycles=[0]),
    ],
    ids=["cancel-does-not-take", "cancel-fails", "describe-fails"],
)
def test_the_next_cycle_releases_a_pending_reservation_then_sends_its_available_alert(
    world: World, script_fault: Callable[[FaultLayer], None]
) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    script_fault(world.faults)
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=[2])
    result = world.run_cycle()
    assert result["transient_requests"] == ["g4dn"]
    assert world.alerts() == []

    world.run_cycle()

    assert world.probe_attempts == 1
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert "pending_release" not in world.stored_request("g4dn")
    assert [a.kind for a in world.alerts()] == ["available"]

    world.run_cycle()  # scarce, but still in the cooldown the Probe in cycle 0 started

    assert world.probe_attempts == 1
    assert world.alerts() == []


@pytest.mark.parametrize(
    "script_vanished",
    [
        lambda f: f.error("DescribeCapacityReservations", RESERVATION_NOT_FOUND, cycles=[1, 2]),
        lambda f: (
            f.report_state("DescribeCapacityReservations", ["active", None], cycles=[1]),
            f.error("CancelCapacityReservation", RESERVATION_NOT_FOUND, cycles=[1]),
        ),
    ],
    ids=["describe-not-found", "cancel-not-found"],
)
def test_a_pending_reservation_aws_no_longer_knows_a_probe_frequency_apart_counts_as_released(
    world: World, script_vanished: Callable[[FaultLayer], object]
) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.no_op("CancelCapacityReservation", cycles=[0])
    result = world.run_cycle()
    assert result["transient_requests"] == ["g4dn"]
    script_vanished(world.faults)

    world.run_cycle()  # not found once: maybe not visible yet
    assert "pending_release" in world.stored_request("g4dn")
    assert world.alerts() == []
    world.run_cycle()

    assert "pending_release" not in world.stored_request("g4dn")
    assert [a.kind for a in world.alerts()] == ["available"]
    world.run_cycles_until(world.now + timedelta(minutes=30))
    assert world.probe_attempts == 2


def test_a_pending_reservation_whose_cancel_fails_counts_as_released_after_two_spaced_misses(
    world: World,
) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.no_op("CancelCapacityReservation", cycles=[0])
    world.run_cycle()
    world.faults.error("DescribeCapacityReservations", RESERVATION_NOT_FOUND, cycles=range(1, 5))
    world.faults.error("CancelCapacityReservation", "UnauthorizedOperation", cycles=range(1, 5))

    for _ in range(4):
        world.run_cycle()

    assert "pending_release" not in world.stored_request("g4dn")
    assert [a.kind for a in world.alerts()] == ["available"]


def test_a_pending_reservation_its_release_check_reads_active_after_a_miss_stays_pending(
    world: World,
) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.no_op("CancelCapacityReservation", cycles=[0, 1, 2])
    for cycle in (1, 2):
        # The read misses it, and the checks after the Cancel read active.
        world.faults.report_state("DescribeCapacityReservations", [None], cycles=[cycle])
    world.run_cycle()
    world.run_cycle()

    world.run_cycle()

    assert "pending_release" in world.stored_request("g4dn")
    assert world.alerts() == []
    world.run_cycle()
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert [a.kind for a in world.alerts()] == ["available"]


@pytest.mark.parametrize("released_state", ["expired", "failed"])
def test_a_pending_reservation_that_expired_or_failed_counts_as_released(
    world: World, released_state: str
) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.no_op("CancelCapacityReservation", cycles=[0])
    result = world.run_cycle()
    assert result["transient_requests"] == ["g4dn"]
    world.faults.report_state("DescribeCapacityReservations", [released_state], cycles=[1])
    calls_before = len(world.ec2_calls)

    world.run_cycle()

    assert "CancelCapacityReservation" not in [c.operation for c in world.ec2_calls[calls_before:]]
    assert "pending_release" not in world.stored_request("g4dn")
    assert [a.kind for a in world.alerts()] == ["available"]


def test_a_probe_reservation_created_pending_counts_as_available_once_it_is_active(
    world: World,
) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.report_state("CreateCapacityReservation", ["pending"], cycles=[0])

    world.run_cycle()

    assert [a.kind for a in world.alerts()] == ["available"]
    [reservation] = world.reservations()
    assert reservation["State"] == "cancelled"
    rid = reservation["CapacityReservationId"]
    assert _calls(world, "DescribeCapacityReservations", "CancelCapacityReservation")[:2] == [
        ("DescribeCapacityReservations", rid),
        ("CancelCapacityReservation", rid),
    ]


def test_a_probe_reservation_created_pending_that_fails_is_no_capacity(world: World) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.report_state("CreateCapacityReservation", ["pending"], cycles=[0])
    world.faults.report_state("DescribeReservationState", ["failed"], cycles=[0])

    world.run_cycle()

    assert world.alerts() == []
    [reservation] = world.reservations()
    rid = reservation["CapacityReservationId"]
    assert ("DescribeCapacityReservations", rid) in _calls(world, "DescribeCapacityReservations")
    stored = world.stored_request("g4dn")
    assert stored["last_outcome"] == "no_capacity"
    assert "pending_release" not in stored


def test_a_probe_whose_provisioning_check_failed_counts_as_available_once_it_reads_active(
    world: World,
) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.report_state("CreateCapacityReservation", ["pending"], cycles=[0])
    world.faults.error("DescribeReservationState", "InternalError", cycles=[0])
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=[2])
    result = world.run_cycle()
    assert result["transient_requests"] == ["g4dn"]

    world.run_cycle()

    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert [a.kind for a in world.alerts()] == ["available"]

    world.run_cycle()  # scarce, but still in the cooldown the Probe in cycle 0 started

    assert world.probe_attempts == 1
    assert world.alerts() == []


def test_a_probe_whose_provisioning_check_failed_is_no_capacity_once_it_reads_failed(
    world: World,
) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.report_state("CreateCapacityReservation", ["pending"], cycles=[0])
    world.faults.error("DescribeReservationState", "InternalError", cycles=[0])
    world.faults.report_state("DescribeCapacityReservations", ["failed"], cycles=[1])
    result = world.run_cycle()
    assert result["transient_requests"] == ["g4dn"]

    world.run_cycle()

    assert world.alerts() == []
    stored = world.stored_request("g4dn")
    assert stored["last_outcome"] == "no_capacity"
    assert "pending_release" not in stored


def test_a_probe_reservation_is_limited_to_end_an_hour_after_the_cycle(world: World) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    cycle_start = world.now

    world.run_cycle()

    [reservation] = world.reservations()
    assert reservation["EndDateType"] == "limited"
    assert reservation["EndDate"] == cycle_start + timedelta(hours=1)


def test_an_sdk_retry_of_a_probe_creates_no_second_reservation(world: World) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.response_lost("CreateCapacityReservation", cycles=[0])

    world.run_cycle()

    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert [a.kind for a in world.alerts()] == ["available"]


def test_pending_work_keeps_the_request_as_it_was_probed_after_the_request_is_edited(
    world: World,
) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.no_op("CancelCapacityReservation", cycles=[0])
    world.faults.error("Publish", "InternalError", cycles=[1])
    result = world.run_cycle()
    assert result["transient_requests"] == ["g4dn"]
    world.configure(
        requests=[notify_request("g4dn", "g6e.xlarge", 2, "usw2-az1", region="us-west-2")]
    )
    calls_before = len(world.ec2_calls)

    result = world.run_cycle()
    assert result["transient_requests"] == ["g4dn"]
    cleanup = world.ec2_calls[calls_before:]
    world.run_cycle()

    assert cleanup and {c.region for c in cleanup} == {"us-east-1"}
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    # Another type and region is another Candidate (decision 7 of the Candidates-for-every-Request change), with no Cooldown of
    # its own: it probes in the Cycle after the previous release.
    assert [(c.params["InstanceType"], c.region) for c in world.ec2_calls[calls_before:]
            if c.operation == "CreateCapacityReservation"] == [("g6e.xlarge", "us-west-2")]
    alert, moved = world.alerts()
    assert alert.kind == "available"
    assert "1 x g4dn.xlarge in use1-az1" in alert.subject
    assert "Region: us-east-1" in alert.message
    assert (moved.kind, "2 x g6e.xlarge in usw2-az1" in moved.subject) == ("available", True)


def test_a_reservation_whose_save_failed_is_found_again_and_released_next_cycle(
    world: World,
) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.error("PutItem", "InternalError", cycles=[0], when=candidate_saves)
    result = world.run_cycle()
    assert result["transient_requests"] == ["g4dn"]

    assert world.run_cycle()["alerts"] == [{"request": "g4dn", "kind": "available"}]

    assert [r["State"] for r in world.reservations()] == ["cancelled"]

    world.run_cycle()

    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert [a.kind for a in world.alerts()] == ["available"]
