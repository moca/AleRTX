"""Scenario tests: one hold Request with one Candidate (pinned AZ ID, all-or-nothing) over
many cycles. Its first Hold finishes it (docs/adr/0012-a-hold-request-ends-at-its-first-hold.md).

A scenario whose Alert list would include unused-Hold reminders opts into the
``holds_in_use`` fixture: an instance runs in its Holds (tests/test_unused_hold.py covers
the reminders)."""

from datetime import timedelta, timezone
from typing import Any

import boto3
import pytest

from harness import World, deadline, duration, hold_request, notify_request


@pytest.mark.usefixtures("holds_in_use")
def test_a_successful_hold_probe_is_kept_with_one_alert_and_no_probes_while_active(
    world: World,
) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 2, "use1-az1")])
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=[0])
    world.run_cycle()
    assert world.alerts() == []

    world.run_cycle()

    [reservation] = world.reservations()
    assert (
        reservation["State"],
        reservation["InstanceType"],
        reservation["AvailabilityZoneId"],
        reservation["TotalInstanceCount"],
        reservation["InstancePlatform"],
        reservation["Tenancy"],
        reservation["InstanceMatchCriteria"],
    ) == ("active", "g6e.xlarge", "use1-az1", 2, "Linux/UNIX", "default", "open")
    [alert] = world.alerts()
    assert (alert.kind, alert.request) == ("hold", "g6e")
    for field in (reservation["CapacityReservationId"], "use1-az1", "Count: 2", "open"):
        assert field in alert.message
    assert "open-ended" in alert.message
    assert "billed" in alert.message and "On-Demand" in alert.message

    for _ in range(20):
        world.run_cycle()

    assert world.probe_attempts == 2
    assert world.alerts() == []
    assert [r["State"] for r in world.reservations()] == ["active"]


@pytest.mark.usefixtures("holds_in_use")
def test_a_duration_hold_is_ended_by_the_engine_once_it_passes_with_one_alert_and_the_request_is_finished(
    world: World,
) -> None:
    world.configure(
        requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1", duration(2.5))]
    )
    created = world.now
    world.run_cycle()
    [reservation] = world.reservations()
    assert reservation["EndDateType"] == "limited"
    assert reservation["EndDate"] == created + timedelta(hours=2.5)
    [alert] = world.alerts()
    assert "Ends: " + (created + timedelta(hours=2.5)).strftime("%Y-%m-%d %H:%M UTC") in alert.message

    world.run_cycles_until(created + timedelta(hours=2.5))
    assert world.alerts() == []
    assert world.probe_attempts == 1
    assert [r["State"] for r in world.reservations()] == ["active"]

    # The emulator, like AWS, has not expired it yet: the engine ends it itself.
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=[world.cycle + 1])
    world.run_cycle()

    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    [ended] = world.alerts()
    assert (ended.kind, ended.request) == ("hold_ended", "g6e")
    assert reservation["CapacityReservationId"] in ended.message
    assert "AleRTX cancelled it at its end time" in ended.message
    assert "Request 'g6e' is finished" in ended.message
    cancels = [c for c in world.ec2_calls if c.operation == "CancelCapacityReservation"]
    assert len(cancels) == 1

    for _ in range(3):
        world.run_cycle()  # its first Hold finished the Request: it never probes again
    assert world.probe_attempts == 1
    assert world.alerts() == []
    assert [r["State"] for r in world.reservations()] == ["cancelled"]


def test_a_hold_cancelled_outside_alertx_is_detected_with_one_alert_and_the_request_is_finished(
    world: World,
) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1")])
    world.run_cycle()
    [reservation] = world.reservations()
    world.alerts()
    world.run_cycle()
    boto3.client("ec2").cancel_capacity_reservation(
        CapacityReservationId=reservation["CapacityReservationId"]
    )
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=[world.cycle + 1])

    world.run_cycle()

    [ended] = world.alerts()
    assert (ended.kind, ended.request) == ("hold_ended", "g6e")
    assert "cancelled outside AleRTX" in ended.message
    assert "Request 'g6e' is finished" in ended.message
    assert not any(c.operation == "CancelCapacityReservation" for c in world.ec2_calls)
    assert world.probe_attempts == 1

    world.run_cycle()
    world.run_cycle()

    assert world.probe_attempts == 1
    assert world.alerts() == []


@pytest.mark.usefixtures("holds_in_use")
@pytest.mark.parametrize("hours_before_expiry", [1.0, 2.0], ids=["early", "at_its_end"])
def test_a_hold_aws_expired_sends_one_expired_alert_and_is_not_cancelled(
    world: World, hours_before_expiry: float
) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1", duration(2))])
    created = world.now
    world.run_cycle()
    world.alerts()
    world.run_cycles_until(created + timedelta(hours=hours_before_expiry))
    expires_at = world.cycle
    # AWS ends a limited reservation within an hour after its EndDate, and may do so
    # before AleRTX's own end check.
    world.faults.report_state("DescribeCapacityReservations", ["expired"], cycles=[expires_at])
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=range(expires_at, expires_at + 2))

    world.run_cycle()
    world.run_cycle()

    [ended] = world.alerts()
    assert (ended.kind, ended.request) == ("hold_ended", "g6e")
    [reservation] = world.reservations()
    assert ended.message == (
        "Capacity for Candidate 'g6e/g6e.xlarge@us-east-1' is no longer held.\n\n"
        "Instance type: g6e.xlarge\n"
        "Count: 1\n"
        "Region: us-east-1\n"
        "AZ ID: use1-az1 (us-east-1a in your account)\n"
        "Request: g6e\n"
        f"Reservation ID: {reservation['CapacityReservationId']}\n"
        "The Hold has ended: AWS expired it.\n\n"
        "Request 'g6e' is finished: AleRTX no longer probes it. "
        "Adding the Request again starts a new search.\n"
    )
    assert not any(c.operation == "CancelCapacityReservation" for c in world.ec2_calls)
    assert world.probe_attempts == 1


def test_a_failed_hold_check_is_not_an_end(world: World) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1")])
    world.run_cycle()
    world.alerts()
    world.faults.error("DescribeCapacityReservations", "RequestLimitExceeded", cycles=[1])
    world.faults.report_state("DescribeCapacityReservations", [None], cycles=[2])
    world.faults.report_state("DescribeCapacityReservations", [None], cycles=[3])

    result = world.run_cycle()

    assert result["transient_requests"] == ["g6e"]
    assert world.alerts() == []
    assert "hold" in world.stored_request("g6e")
    assert [r["State"] for r in world.reservations()] == ["active"]
    assert world.probe_attempts == 1

    # A reservation AWS no longer knows has ended, however, once a describe a Probe
    # frequency later can't find it either (EC2 reads are eventually consistent).
    world.run_cycle()
    assert world.alerts() == []
    assert "hold" in world.stored_request("g6e")
    world.run_cycle()
    [ended] = world.alerts()
    assert "AWS no longer reports it as active" in ended.message


@pytest.mark.usefixtures("holds_in_use")
@pytest.mark.parametrize(
    "hold_end", [None, {"kind": "open", "hours": None, "deadline": None}], ids=["omitted", "open"]
)
def test_an_open_ended_hold_has_no_end_date_and_is_never_ended_by_alertx(
    world: World, hold_end: dict[str, Any] | None
) -> None:
    world.configure(requests=[{**hold_request("g6e", "g6e.xlarge", 1, "use1-az1"), "hold_end": hold_end}])

    world.run_cycle()
    for _ in range(3):
        world.run_cycle(next_after=timedelta(days=400))

    [reservation] = world.reservations()
    assert reservation["EndDateType"] == "unlimited"
    assert "EndDate" not in reservation
    [create] = [c for c in world.ec2_calls if c.operation == "CreateCapacityReservation"]
    assert create.params["EndDateType"] == "unlimited" and "EndDate" not in create.params
    assert reservation["State"] == "active"
    [alert] = world.alerts()
    assert alert.kind == "hold" and "Ends: open-ended" in alert.message
    assert not any(c.operation == "CancelCapacityReservation" for c in world.ec2_calls)


def test_a_deadline_that_passes_without_capacity_stops_probing_with_one_alert(
    world: World,
) -> None:
    ends = world.now + timedelta(hours=1)
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1", deadline(ends))])
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=range(12))
    world.run_cycles_until(ends)
    assert world.probe_attempts == 12
    assert world.alerts() == []

    # Overlapping invocations, then many later Cycles, with capacity back.
    world.run_overlapping_cycle(second_starts_after="GetItem")
    for _ in range(10):
        world.run_cycle()

    assert world.probe_attempts == 12
    [alert] = world.alerts()
    assert (alert.kind, alert.request) == ("deadline_passed", "g6e")
    assert ends.strftime("%Y-%m-%d %H:%M UTC") in alert.message
    assert world.reservations() == []


def test_a_hold_found_before_the_deadline_ends_at_it_and_the_request_then_stops(
    world: World,
) -> None:
    ends = world.now + timedelta(hours=1)
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1", deadline(ends))])
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=range(3))
    world.run_cycles_until(ends)

    [reservation] = world.reservations()
    assert reservation["EndDate"] == ends
    assert [a.kind for a in world.alerts()] == ["hold"]
    world.run_cycle()
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    [ended] = world.alerts()
    assert ended.kind == "hold_ended" and "no longer probes" in ended.message

    for _ in range(5):
        world.run_cycle()

    assert world.probe_attempts == 4
    assert world.alerts() == []


@pytest.mark.parametrize("edited", ["later_deadline", "to_notify", "removed"])
def test_a_hold_ended_alert_says_the_request_is_finished_however_it_is_configured_now(
    world: World, edited: str
) -> None:
    ends = world.now + timedelta(minutes=30)
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1", deadline(ends))])
    world.run_cycle()
    world.alerts()
    world.configure(
        requests={
            "later_deadline": [
                hold_request("g6e", "g6e.xlarge", 1, "use1-az1", deadline(ends + timedelta(days=1)))
            ],
            "to_notify": [notify_request("g6e", "g6e.xlarge", 1, "use1-az1")],
            "removed": [],
        }[edited]
    )

    world.run_cycles_until(ends)
    world.run_cycle()

    [ended] = world.alerts()
    assert ended.kind == "hold_ended"
    assert ended.message.endswith(
        "Request 'g6e' is finished: AleRTX no longer probes it. "
        "Adding the Request again starts a new search.\n"
    )
    world.run_cycle()
    assert world.probe_attempts == 1


def test_hold_end_dates_are_sent_in_whole_seconds_whatever_the_offset(world: World) -> None:
    at = (world.now + timedelta(hours=3)).astimezone(timezone(timedelta(hours=2)))
    world.configure(
        requests=[
            hold_request("duration", "g6e.xlarge", 1, "use1-az1", duration(2)),
            hold_request("deadline", "g6e.xlarge", 1, "use1-az2", deadline(at)),
        ]
    )
    started = world.now + timedelta(microseconds=250_000)
    world.now = started

    world.run_cycle()

    ends = {
        c.params["AvailabilityZoneId"]: c.params["EndDate"]
        for c in world.ec2_calls_of("CreateCapacityReservation")
    }
    assert ends == {
        "use1-az1": started.replace(microsecond=0) + timedelta(hours=2),
        "use1-az2": at,
    }
    assert {r["AvailabilityZoneId"]: r["EndDate"] for r in world.reservations()} == ends


def test_a_new_deadline_after_one_passed_makes_the_request_probe_again(world: World) -> None:
    ends = world.now + timedelta(minutes=10)
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1", deadline(ends))])
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=range(2))
    world.run_cycles_until(ends)
    world.run_cycle()
    assert [a.kind for a in world.alerts()] == ["deadline_passed"]
    world.configure(
        requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1", deadline(ends + timedelta(days=1)))]
    )

    world.run_cycle()

    assert world.probe_attempts == 3
    assert [a.kind for a in world.alerts()] == ["hold"]
