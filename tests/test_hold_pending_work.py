"""Scenario tests: a Hold is pending work. It is never lost on the way to being saved, and it
runs to its own end even once its Request is edited, removed or skipped.

A scenario whose Alert list would include unused-Hold reminders opts into the
``holds_in_use`` fixture: an instance runs in its Holds (tests/test_unused_hold.py covers
the reminders)."""

from datetime import datetime, timedelta
from typing import Any

import boto3
import pytest

from harness import World, candidate_saves, deadline, duration, hold_request, notify_request

HEALTHY = notify_request("healthy", "g5.xlarge", 1, "use1-az2")
"""A Request that stays configured; scarce, so every cycle probes it."""


def _creates(world: World, instance_type: str, since: int = 0) -> list[dict[str, Any]]:
    return [
        c.params
        for c in world.ec2_calls[since:]
        if c.operation == "CreateCapacityReservation" and c.params["InstanceType"] == instance_type
    ]


@pytest.mark.usefixtures("holds_in_use")
def test_a_hold_whose_create_reply_was_lost_is_recovered_as_a_hold(world: World) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1", duration(2))])
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    created = world.now
    assert world.run_cycle()["transient_requests"] == ["g6e"]
    [reservation] = world.reservations()
    assert reservation["State"] == "active"

    world.run_cycle()
    for _ in range(5):
        world.run_cycle()

    assert [(r["CapacityReservationId"], r["State"]) for r in world.reservations()] == [
        (reservation["CapacityReservationId"], "active")
    ]
    [alert] = world.alerts()
    assert alert.kind == "hold" and reservation["CapacityReservationId"] in alert.message
    first, replay = _creates(world, "g6e.xlarge")
    assert replay == first
    # Created when EC2 created it, not when the replay found it.
    hold = world.stored_request("g6e")["hold"]
    assert datetime.fromisoformat(hold["created_at"]) == reservation["StartDate"]
    assert not any(c.operation == "CancelCapacityReservation" for c in world.ec2_calls)
    # It ends when its Create asked, not two hours after the replay.
    world.run_cycles_until(created + timedelta(hours=2))
    assert world.alerts() == []
    world.run_cycle()
    assert [a.kind for a in world.alerts()] == ["hold_ended"]


@pytest.mark.parametrize("then", ["configured", "removed"])
def test_a_hold_whose_create_reply_was_lost_is_ended_even_once_its_end_has_passed(
    world: World, then: str
) -> None:
    # AWS keeps a limited reservation up to an hour past its EndDate: an intent whose end
    # has passed may still hold a live, billing Hold. Its Create isn't sent again (EC2 may
    # reject a past EndDate): the reservation is looked up by its client-token tag.
    ends = world.now + timedelta(minutes=3)
    request = hold_request("g6e", "g6e.xlarge", 1, "use1-az1", deadline(ends))
    world.configure(requests=[request, HEALTHY])
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(10))
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    world.faults.error("CreateCapacityReservation", "InvalidParameterValue", cycles=range(1, 10))
    assert "g6e" in world.run_cycle()["transient_requests"]
    [reservation] = world.reservations()
    world.configure(requests=[request, HEALTHY] if then == "configured" else [HEALTHY])

    world.run_cycle()  # minute 5: two minutes past its end

    assert [(r["CapacityReservationId"], r["State"]) for r in world.reservations()] == [
        (reservation["CapacityReservationId"], "cancelled")
    ]
    hold, ended = world.alerts()
    assert (hold.kind, ended.kind) == ("hold", "hold_ended")
    assert reservation["CapacityReservationId"] in hold.message
    for _ in range(3):
        world.run_cycle()
    assert world.alerts() == []
    assert len(_creates(world, "g6e.xlarge")) == 1  # never sent again
    assert len(world.ec2_calls_of("CancelCapacityReservation")) == 1
    assert "outstanding" not in world.stored_request("g6e")


@pytest.mark.parametrize("then", ["configured", "removed"])
def test_a_hold_whose_replay_found_no_capacity_is_still_found_by_its_client_token(
    world: World, then: str
) -> None:
    # Outside EC2's idempotency contract: the first send created an open-ended reservation,
    # its reply was lost, and the replay of the same token answers no capacity.
    request = hold_request("g6e", "g6e.xlarge", 1, "use1-az1")
    world.configure(requests=[request, HEALTHY])
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(10))
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=[1])
    world.run_cycle()
    [reservation] = world.reservations()
    world.configure(requests=[request, HEALTHY] if then == "configured" else [HEALTHY])

    for _ in range(4):
        world.run_cycle()

    assert [(r["CapacityReservationId"], r["State"]) for r in world.reservations()] == [
        (reservation["CapacityReservationId"], "active")
    ]
    hold = world.stored_request("g6e")["hold"]
    assert hold["reservation_id"] == reservation["CapacityReservationId"]
    assert datetime.fromisoformat(hold["created_at"]) == reservation["StartDate"]
    [alert] = world.alerts()
    assert alert.kind == "hold" and reservation["CapacityReservationId"] in alert.message
    assert len(_creates(world, "g6e.xlarge")) == (1 if then == "removed" else 2)


def test_a_failed_client_token_lookup_keeps_the_hold_intent(world: World) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1")])
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=[1])
    world.faults.error("DescribeCapacityReservations", "RequestLimitExceeded", cycles=[1])
    world.run_cycle()
    [reservation] = world.reservations()

    assert world.run_cycle()["transient_requests"] == ["g6e"]
    assert "probe_intent" in world.stored_request("g6e")
    world.run_cycle()

    assert world.stored_request("g6e")["hold"]["reservation_id"] == reservation["CapacityReservationId"]
    assert [r["State"] for r in world.reservations()] == ["active"]
    assert [a.kind for a in world.alerts()] == ["hold"]


def test_a_hold_ends_on_time_while_its_alerts_cannot_be_published_and_both_follow_in_order(
    world: World,
) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1", duration(0.05))])
    world.faults.error("Publish", "InternalError", cycles=range(3))
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=range(1, 10))
    world.run_cycle()
    [reservation] = world.reservations()

    world.run_cycle()  # three minutes have passed

    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert len(world.ec2_calls_of("CancelCapacityReservation")) == 1
    world.run_cycle()
    assert world.alerts() == []
    world.run_cycle()  # SNS is back
    world.run_cycle()

    hold, ended = world.alerts()
    assert (hold.kind, ended.kind) == ("hold", "hold_ended")
    assert reservation["CapacityReservationId"] in hold.message
    assert "AleRTX cancelled it at its end time" in ended.message
    assert "outstanding" not in world.stored_request("g6e")


@pytest.mark.usefixtures("holds_in_use")
@pytest.mark.parametrize(
    "edited",
    [[HEALTHY], [hold_request("g6e", "g6e.xlarge", 1, None, duration(2), stand_in="x"), HEALTHY],
     [hold_request("g6e", "g6e.xlarge", 0, None, duration(2)), HEALTHY]],
    ids=["removed", "skipped", "invalid"],
)
@pytest.mark.usefixtures("stand_in_feature")
def test_the_hold_of_a_request_that_no_longer_runs_ends_on_time_without_a_probe(
    world: World, edited: list[dict[str, Any]]
) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1", duration(2)), HEALTHY])
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(100))
    created = world.now
    world.run_cycle()
    [reservation] = world.reservations()
    world.configure(requests=edited)

    world.run_cycles_until(created + timedelta(hours=2))
    assert [r["State"] for r in world.reservations()] == ["active"]
    assert [a.kind for a in world.alerts()] == ["hold"]
    result = world.run_cycle()

    assert result["recovered_requests"] == ["g6e"]
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    [ended] = world.alerts()
    assert (ended.kind, ended.request) == ("hold_ended", "g6e")
    assert reservation["CapacityReservationId"] in ended.message
    for _ in range(5):
        world.run_cycle()
    assert len(_creates(world, "g6e.xlarge")) == 1
    assert world.alerts() == []
    if edited == [HEALTHY]:
        assert world.is_retired("g6e")
    else:
        assert "hold" not in world.stored_request("g6e")


@pytest.mark.parametrize("lost", ["reply", "save"])
@pytest.mark.parametrize("then", ["configured", "removed"])
def test_a_hold_created_but_not_recorded_is_found_again_and_kept(
    world: World, lost: str, then: str
) -> None:
    request = hold_request("g6e", "g6e.xlarge", 1, "use1-az1")
    world.configure(requests=[request, HEALTHY])
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(10))
    if lost == "reply":
        world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    else:
        world.faults.error("PutItem", "InternalError", cycles=[0], when=candidate_saves)
    assert "g6e" in world.run_cycle()["transient_requests"]
    [reservation] = world.reservations()
    world.alerts()
    world.configure(requests=[request, HEALTHY] if then == "configured" else [HEALTHY])

    for _ in range(4):
        world.run_cycle()

    assert [(r["CapacityReservationId"], r["State"]) for r in world.reservations()] == [
        (reservation["CapacityReservationId"], "active")
    ]
    assert not any(c.operation == "CancelCapacityReservation" for c in world.ec2_calls)
    assert len(_creates(world, "g6e.xlarge")) == (1 if then == "removed" else 2)
    [alert] = world.alerts()
    assert alert.kind == "hold" and reservation["CapacityReservationId"] in alert.message
    assert world.stored_request("g6e")["hold"]["reservation_id"] == reservation["CapacityReservationId"]
    assert "outstanding" in world.stored_request("g6e")


def test_a_hold_created_pending_is_kept_once_it_is_active(world: World) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1", duration(2))])
    world.faults.report_state("CreateCapacityReservation", ["pending"], cycles=[0])
    created = world.now

    world.run_cycle()

    assert [r["State"] for r in world.reservations()] == ["active"]
    assert [a.kind for a in world.alerts()] == ["hold"]
    assert world.stored_request("g6e")["hold"]["end_date"] == (created + timedelta(hours=2)).isoformat()


def test_a_hold_whose_provisioning_check_failed_is_kept_once_it_reads_active(
    world: World,
) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1", duration(2))])
    world.faults.report_state("CreateCapacityReservation", ["pending"], cycles=[0])
    world.faults.error("DescribeReservationState", "InternalError", cycles=[0])
    created = world.now
    assert world.run_cycle()["transient_requests"] == ["g6e"]
    assert world.alerts() == []

    for _ in range(3):
        world.run_cycle()

    assert [r["State"] for r in world.reservations()] == ["active"]
    assert not any(c.operation == "CancelCapacityReservation" for c in world.ec2_calls)
    [alert] = world.alerts()
    assert alert.kind == "hold"
    assert world.stored_request("g6e")["hold"]["end_date"] == (created + timedelta(hours=2)).isoformat()
    assert world.probe_attempts == 1


def test_a_hold_still_provisioning_after_the_checks_is_not_capacity(world: World) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1")])
    world.faults.report_state("CreateCapacityReservation", ["pending"], cycles=[0])
    world.faults.report_state("DescribeReservationState", ["pending"] * 3, cycles=[0])

    world.run_cycle()

    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert world.alerts() == []
    assert world.stored_request("g6e")["last_outcome"] == "no_capacity"
    assert "hold" not in world.stored_request("g6e")


def test_a_no_capacity_replay_of_a_hold_probe_lets_the_next_cycle_probe_afresh(
    world: World,
) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1", duration(2))])
    world.faults.error("CreateCapacityReservation", "UnauthorizedOperation", cycles=[0])
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=[1, 2])
    world.run_cycle()
    assert "probe_intent" in world.stored_request("g6e")

    world.run_cycle()  # the replay finds no capacity, and its lookup nothing
    assert "probe_intent" in world.stored_request("g6e")
    world.run_cycle()  # so do the next Cycle's

    assert "probe_intent" not in world.stored_request("g6e")
    assert len(_creates(world, "g6e.xlarge")) == 3
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1", duration(3))])
    created = world.now
    world.run_cycle()

    first, *replays, fresh = _creates(world, "g6e.xlarge")
    assert [r["ClientToken"] for r in replays] == [first["ClientToken"]] * 2
    assert fresh["ClientToken"] != first["ClientToken"]
    [reservation] = world.reservations()
    assert reservation["EndDate"] == created + timedelta(hours=3)
    assert [a.kind for a in world.alerts()] == ["hold"]


@pytest.mark.usefixtures("holds_in_use")
@pytest.mark.parametrize(
    "edited",
    [
        notify_request("g6e", "g6e.xlarge", 1, "use1-az1"),
        hold_request("g6e", "g6e.xlarge", 1, "use1-az1", duration(10), instance_match_criteria="targeted"),
        hold_request("g6e", "g6e.xlarge", 1, "use1-az1"),
        hold_request("g6e", "g6e.xlarge", 1, "usw2-az1", duration(10), region="us-west-2"),
    ],
    ids=["to_notify", "longer_duration", "to_open", "to_other_region"],
)
def test_an_edited_requests_hold_keeps_its_own_end_and_the_edit_never_probes(
    world: World, edited: dict[str, Any]
) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1", duration(2))])
    created = world.now
    world.run_cycle()
    world.alerts()
    world.configure(requests=[edited])

    world.run_cycles_until(created + timedelta(hours=2))
    assert [r["State"] for r in world.reservations()] == ["active"]
    assert world.probe_attempts == 1
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=[world.cycle])
    world.run_cycle()
    assert [a.kind for a in world.alerts()] == ["hold_ended"]
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    [cancel] = world.ec2_calls_of("CancelCapacityReservation")
    assert cancel.region == "us-east-1"

    for _ in range(3):
        world.run_cycle()

    # Its first Hold finished the Request, as it was then: the edit never probes.
    assert world.probe_attempts == 1
    assert world.alerts() == []


def _end_two_hour_hold(world: World) -> None:
    """Make a two-hour Hold and run the Cycles up to its end."""
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1", duration(2))])
    created = world.now
    world.run_cycle()
    world.alerts()
    world.run_cycles_until(created + timedelta(hours=2))
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=range(world.cycle, world.cycle + 3))


@pytest.mark.usefixtures("holds_in_use")
@pytest.mark.parametrize("second_starts_after", ["GetItem", "UpdateItem"])
def test_overlapping_invocations_end_a_hold_with_one_cancel_and_one_alert(
    world: World, second_starts_after: str
) -> None:
    _end_two_hour_hold(world)

    world.run_overlapping_cycle(second_starts_after=second_starts_after)
    world.run_cycle()

    assert len(world.ec2_calls_of("CancelCapacityReservation")) == 1
    assert [a.kind for a in world.alerts()] == ["hold_ended"]
    assert [r["State"] for r in world.reservations()] == ["cancelled"]


@pytest.mark.usefixtures("holds_in_use")
def test_a_cancel_whose_reply_was_lost_ends_the_hold_as_alertxs_own(world: World) -> None:
    _end_two_hour_hold(world)
    world.faults.reply_lost("CancelCapacityReservation", cycles=[world.cycle])
    assert world.run_cycle()["transient_requests"] == ["g6e"]
    assert world.alerts() == []

    world.run_cycle()
    world.run_cycle()

    assert len(world.ec2_calls_of("CancelCapacityReservation")) == 1
    [ended] = world.alerts()
    assert "AleRTX cancelled it at its end time" in ended.message


@pytest.mark.usefixtures("holds_in_use")
def test_a_cancel_that_does_not_take_is_sent_again_next_cycle_with_one_alert(
    world: World,
) -> None:
    _end_two_hour_hold(world)
    world.faults.no_op("CancelCapacityReservation", cycles=[world.cycle])
    assert world.run_cycle()["transient_requests"] == ["g6e"]
    assert [r["State"] for r in world.reservations()] == ["active"]
    assert world.alerts() == []

    world.run_cycle()
    world.run_cycle()

    assert len(world.ec2_calls_of("CancelCapacityReservation")) == 2
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert [a.kind for a in world.alerts()] == ["hold_ended"]


def test_a_notify_request_edited_to_hold_sends_no_gone_alert(world: World) -> None:
    world.configure(
        requests=[notify_request("g6e", "g6e.xlarge", 1, "use1-az1")], notify_cooldown_minutes=0
    )
    world.run_cycle()
    assert [a.kind for a in world.alerts()] == ["available"]
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1")])
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=[1])

    world.run_cycle()
    world.run_cycle()

    assert [a.kind for a in world.alerts()] == ["hold"]


def test_a_queued_hold_alert_is_delivered_while_its_hold_cannot_be_checked(world: World) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1")])
    world.faults.error("Publish", "InternalError", cycles=[0])
    world.faults.error("DescribeCapacityReservations", "UnauthorizedOperation", cycles=range(1, 4))
    world.run_cycle()
    [reservation] = world.reservations()
    assert world.alerts() == []

    assert world.run_cycle()["transient_requests"] == ["g6e"]

    [alert] = world.alerts()
    assert alert.kind == "hold" and reservation["CapacityReservationId"] in alert.message
    stored = world.stored_request("g6e")
    assert stored["hold"]["reservation_id"] == reservation["CapacityReservationId"]
    assert "UnauthorizedOperation" in stored["last_error"]
    assert "pending_alerts" not in stored
    for _ in range(3):
        world.run_cycle()
    assert world.alerts() == []
    assert [r["State"] for r in world.reservations()] == ["active"]
    assert "hold" in world.stored_request("g6e")


@pytest.mark.parametrize("then", ["configured", "removed"])
def test_an_overdue_hold_intent_that_created_nothing_is_dropped_once_aws_would_have_expired_it(
    world: World, then: str
) -> None:
    ends = world.now + timedelta(minutes=3)
    g6e = hold_request("g6e", "g6e.xlarge", 1, "use1-az1", deadline(ends))
    world.configure(requests=[g6e, HEALTHY])
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(100))
    world.faults.error("CreateCapacityReservation", "UnauthorizedOperation", cycles=[0])
    assert "g6e" in world.run_cycle()["transient_requests"]
    world.configure(requests=[g6e, HEALTHY] if then == "configured" else [HEALTHY])

    # EC2 expires a limited reservation at most an hour after its EndDate.
    world.run_cycles_until(ends + timedelta(hours=1))
    assert "probe_intent" in world.stored_request("g6e")
    assert world.alerts() == []
    world.run_cycle()

    assert "probe_intent" not in world.stored_request("g6e")
    if then == "configured":
        assert world.alerts() == []  # the Cycle that drops the intent only does that
        world.run_cycle()
        assert [a.kind for a in world.alerts()] == ["deadline_passed"]
    else:
        assert [a.kind for a in world.alerts()] == ["create_not_found"]
    for _ in range(3):
        world.run_cycle()
    assert world.alerts() == []
    assert len(_creates(world, "g6e.xlarge")) == 1  # never sent again
    assert world.reservations() == []
    if then == "removed":
        assert world.is_settled("g6e")


def _create_tagged(world: World, client_token: str, **overrides: Any) -> str:
    """Create, outside AleRTX, an open-ended reservation that carries ``client_token``'s
    tag and is otherwise like the g6e Request's, but for ``overrides``; returns its ID."""
    params: dict[str, Any] = {
        "InstanceType": "g6e.xlarge",
        "InstancePlatform": "Linux/UNIX",
        "AvailabilityZoneId": "use1-az1",
        "InstanceCount": 1,
        "EndDateType": "unlimited",
        "TagSpecifications": [
            {
                "ResourceType": "capacity-reservation",
                "Tags": [{"Key": "alertx:client-token", "Value": client_token}, {"Key": "alertx:stack", "Value": "alertx"}],
            }
        ],
        **overrides,
    }
    reservation_id: str = boto3.client("ec2").create_capacity_reservation(**params)[
        "CapacityReservation"
    ]["CapacityReservationId"]
    return reservation_id


def _another_owner(response: dict[str, Any]) -> None:
    for reservation in response.get("CapacityReservations", []):
        reservation["OwnerId"] = "111122223333"


@pytest.mark.parametrize(
    "unlike",
    [
        {"InstanceType": "g6e.2xlarge"},
        {"AvailabilityZoneId": "use1-az2"},
        {"InstanceCount": 2},
        {"InstancePlatform": "Windows"},
        {"Tenancy": "dedicated"},
        "placement_group",
        "owner",
    ],
    ids=["instance_type", "availability_zone_id", "instance_count", "platform", "tenancy", "group", "owner"],
)
def test_a_reservation_tagged_with_a_hold_intents_token_but_unlike_it_is_left_alone(
    world: World, unlike: dict[str, Any] | str
) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1")])
    world.faults.error("CreateCapacityReservation", "UnauthorizedOperation", cycles=[0])
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=range(1, 10))
    world.run_cycle()  # the Create never reached EC2
    token = world.stored_request("g6e")["probe_intent"]["client_token"]
    if unlike == "placement_group":
        def other_group(response: dict[str, Any]) -> None:
            for reservation in response.get("CapacityReservations", []):
                reservation["PlacementGroupArn"] = "arn:aws:ec2:us-east-1:123456789012:placement-group/other"
        world.faults.edit_response("DescribeCapacityReservations", other_group, cycles=range(1, 10))
        other = _create_tagged(world, token)
    elif unlike == "owner":
        world.faults.edit_response("DescribeCapacityReservations", _another_owner, cycles=range(1, 10))
        other = _create_tagged(world, token)
    else:
        assert isinstance(unlike, dict)
        other = _create_tagged(world, token, **unlike)

    for _ in range(4):
        world.run_cycle()

    assert [(r["CapacityReservationId"], r["State"]) for r in world.reservations()] == [
        (other, "active")
    ]
    assert world.ec2_calls_of("CancelCapacityReservation") == []
    assert world.alerts() == []
    assert "hold" not in world.stored_request("g6e")


def test_two_reservations_that_match_a_hold_intent_are_neither_taken_nor_cancelled(
    world: World,
) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1")])
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=range(1, 10))
    world.run_cycle()
    [reservation] = world.reservations()
    token = world.stored_request("g6e")["probe_intent"]["client_token"]
    copy = _create_tagged(world, token)

    for _ in range(3):
        assert world.run_cycle()["transient_requests"] == ["g6e"]

    stored = world.stored_request("g6e")
    assert reservation["CapacityReservationId"] in stored["last_error"]
    assert copy in stored["last_error"]
    assert stored["probe_intent"]["client_token"] == token
    assert "hold" not in stored
    assert [r["State"] for r in world.reservations()] == ["active", "active"]
    assert world.ec2_calls_of("CancelCapacityReservation") == []
    assert world.alerts() == []


def _nothing_found(response: dict[str, Any]) -> None:
    response["CapacityReservations"] = []


@pytest.mark.parametrize("then", ["configured", "removed"])
def test_a_hold_that_one_client_token_lookup_misses_is_found_by_the_next(
    world: World, then: str
) -> None:
    # EC2 is eventually consistent: a read can miss a reservation that exists.
    request = hold_request("g6e", "g6e.xlarge", 1, "use1-az1")
    world.configure(requests=[request, HEALTHY])
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(10))
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=range(1, 10))
    world.faults.edit_response("DescribeCapacityReservations", _nothing_found, cycles=[1])
    world.run_cycle()
    [reservation] = world.reservations()
    world.configure(requests=[request, HEALTHY] if then == "configured" else [HEALTHY])

    world.run_cycle()  # the replay finds no capacity, and the lookup nothing
    assert "probe_intent" in world.stored_request("g6e")
    for _ in range(3):
        world.run_cycle()

    assert [(r["CapacityReservationId"], r["State"]) for r in world.reservations()] == [
        (reservation["CapacityReservationId"], "active")
    ]
    assert world.stored_request("g6e")["hold"]["reservation_id"] == reservation["CapacityReservationId"]
    assert [a.kind for a in world.alerts()] == ["hold"]


def test_a_hold_a_replay_found_still_provisioning_keeps_ec2s_start_date(world: World) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1", duration(2))])
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    world.faults.report_state("CreateCapacityReservation", ["pending"], cycles=[1])
    world.faults.error("DescribeCapacityReservations", "InternalError", cycles=[1])
    world.run_cycle()
    [reservation] = world.reservations()
    assert world.run_cycle()["transient_requests"] == ["g6e"]  # the replay reads it pending

    world.run_cycle()  # it reads active

    hold = world.stored_request("g6e")["hold"]
    assert hold["reservation_id"] == reservation["CapacityReservationId"]
    assert datetime.fromisoformat(hold["created_at"]) == reservation["StartDate"]
    assert [a.kind for a in world.alerts()] == ["hold"]


def test_a_hold_that_one_describe_cannot_find_stays_tracked(world: World) -> None:
    # EC2 is eventually consistent: a describe just after Create may not find it yet.
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1")])
    world.faults.error("CreateCapacityReservation", "UnauthorizedOperation", cycles=[0])
    world.faults.report_state("DescribeCapacityReservations", [None], cycles=[1])
    world.run_cycle()  # the Create never reached EC2

    world.run_cycle()  # the replay creates it active; the Hold's check reads NotFound

    [reservation] = world.reservations()
    stored = world.stored_request("g6e")
    assert stored["hold"]["reservation_id"] == reservation["CapacityReservationId"]
    assert "outstanding" in stored
    for _ in range(3):
        world.run_cycle()
    assert [(r["CapacityReservationId"], r["State"]) for r in world.reservations()] == [
        (reservation["CapacityReservationId"], "active")
    ]
    assert world.stored_request("g6e")["hold"]["reservation_id"] == reservation["CapacityReservationId"]
    assert [a.kind for a in world.alerts()] == ["hold"]
    assert {c["ClientToken"] for c in _creates(world, "g6e.xlarge")} == {
        c["ClientToken"] for c in _creates(world, "g6e.xlarge")[:1]
    }


@pytest.mark.usefixtures("holds_in_use")
def test_a_cancelled_hold_that_its_check_cannot_find_ends_once_it_reads_released(
    world: World,
) -> None:
    _end_two_hour_hold(world)
    world.faults.report_state("DescribeCapacityReservations", ["active", None], cycles=[world.cycle])

    world.run_cycle()  # cancelled at its end; the check after the Cancel reads NotFound

    assert world.alerts() == []
    assert world.stored_request("g6e")["hold"]["ending"] is True
    world.run_cycle()
    [ended] = world.alerts()
    assert "AleRTX cancelled it at its end time" in ended.message
    assert len(world.ec2_calls_of("CancelCapacityReservation")) == 1
    assert "hold" not in world.stored_request("g6e")


def test_a_hold_whose_cancel_fails_ends_once_two_spaced_describes_cannot_find_it(
    world: World,
) -> None:
    # E.g. a role that may only cancel reservations still tagged as AleRTX's.
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1", duration(1))])
    created = world.now
    world.run_cycle()
    [reservation] = world.reservations()
    world.alerts()
    world.run_cycles_until(created + timedelta(hours=1))
    boto3.client("ec2").cancel_capacity_reservation(
        CapacityReservationId=reservation["CapacityReservationId"]
    )
    cycles = range(world.cycle, world.cycle + 4)
    world.faults.error("DescribeCapacityReservations", "InvalidCapacityReservationId.NotFound", cycles=cycles)
    world.faults.error("CancelCapacityReservation", "UnauthorizedOperation", cycles=cycles)
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=cycles)

    for _ in cycles:
        world.run_cycle()

    assert [a.kind for a in world.alerts()] == ["hold_ended"]
    stored = world.stored_request("g6e")
    assert "hold" not in stored
    assert "outstanding" not in stored


def test_a_hold_read_active_between_two_misses_stays_tracked(world: World) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1", duration(1))])
    created = world.now
    world.run_cycle()
    [reservation] = world.reservations()
    world.alerts()
    world.run_cycles_until(created + timedelta(minutes=55))
    world.faults.report_state("DescribeCapacityReservations", [None], cycles=[world.cycle])
    world.run_cycle()
    # Minute 60: read active, a Cancel that never reaches EC2, and a check that misses it.
    world.faults.report_state("DescribeCapacityReservations", ["active", None], cycles=[world.cycle])
    world.faults.error(
        "CancelCapacityReservation", "InvalidCapacityReservationId.NotFound", cycles=[world.cycle]
    )
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=range(world.cycle, world.cycle + 3))

    world.run_cycle()

    assert world.alerts() == []
    assert world.stored_request("g6e")["hold"]["reservation_id"] == reservation["CapacityReservationId"]
    world.run_cycle()
    assert [a.kind for a in world.alerts()] == ["hold_ended"]
    assert [r["State"] for r in world.reservations()] == ["cancelled"]


@pytest.mark.usefixtures("holds_in_use")
def test_a_hold_its_release_check_reads_active_after_a_miss_stays_tracked(world: World) -> None:
    _end_two_hour_hold(world)
    for cycle in (world.cycle, world.cycle + 1):
        # The check misses it, the Cancel doesn't take, and the checks after it read active.
        world.faults.report_state("DescribeCapacityReservations", [None], cycles=[cycle])
        world.faults.no_op("CancelCapacityReservation", cycles=[cycle])
    assert world.run_cycle()["transient_requests"] == ["g6e"]

    assert world.run_cycle()["transient_requests"] == ["g6e"]

    assert world.alerts() == []
    assert world.stored_request("g6e")["hold"]["ending"] is True
    world.run_cycle()
    assert [a.kind for a in world.alerts()] == ["hold_ended"]
    assert [r["State"] for r in world.reservations()] == ["cancelled"]


@pytest.mark.parametrize("then", ["configured", "removed"])
def test_an_overdue_hold_its_lookup_finds_provisioning_is_ended_in_the_same_cycle(
    world: World, then: str
) -> None:
    ends = world.now + timedelta(minutes=3)
    request = hold_request("g6e", "g6e.xlarge", 1, "use1-az1", deadline(ends))
    world.configure(requests=[request])
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    world.faults.report_state("DescribeCapacityReservations", ["pending"], cycles=[1])  # the lookup
    world.run_cycle()
    [reservation] = world.reservations()
    world.configure(requests=[request] if then == "configured" else [])

    world.run_cycle()  # minute 5: the lookup reads it pending, its check active

    assert [(r["CapacityReservationId"], r["State"]) for r in world.reservations()] == [
        (reservation["CapacityReservationId"], "cancelled")
    ]
    assert [a.kind for a in world.alerts()] == ["hold", "hold_ended"]
    assert len(world.ec2_calls_of("CancelCapacityReservation")) == 1


def _two_pages(world: World, first: str, second: str, cycles: range) -> None:
    """Make each client-token lookup during ``cycles`` answer in two pages: ``first`` on
    the first page, with a NextToken, and ``second`` on the next."""
    page = {"number": 0}

    def before(params: dict[str, Any]) -> None:
        page["number"] = 0 if "Filters" not in params else 2 if params.pop("NextToken", None) else 1

    def edit(response: dict[str, Any]) -> None:
        if page["number"] == 0:
            return
        kept = first if page["number"] == 1 else second
        response["CapacityReservations"] = [
            r for r in response["CapacityReservations"] if r["CapacityReservationId"] == kept
        ]
        if page["number"] == 1:
            response["NextToken"] = "page-2"

    world.faults.before_call("DescribeCapacityReservations", before, cycles=cycles)
    world.faults.edit_response("DescribeCapacityReservations", edit, cycles=cycles)


@pytest.mark.parametrize("then", ["configured", "removed"])
def test_two_reservations_on_two_pages_that_match_a_hold_intent_are_neither_taken_nor_cancelled(
    world: World, then: str
) -> None:
    ends = world.now + timedelta(minutes=3)
    request = hold_request("g6e", "g6e.xlarge", 1, "use1-az1", deadline(ends))
    world.configure(requests=[request])
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    world.run_cycle()
    [reservation] = world.reservations()
    token = world.stored_request("g6e")["probe_intent"]["client_token"]
    copy = _create_tagged(world, token)
    _two_pages(world, copy, reservation["CapacityReservationId"], range(1, 10))
    world.configure(requests=[request] if then == "configured" else [])

    for _ in range(2):
        assert world.run_cycle()["transient_requests"] == ["g6e"]

    stored = world.stored_request("g6e")
    assert reservation["CapacityReservationId"] in stored["last_error"]
    assert copy in stored["last_error"]
    assert stored["probe_intent"]["client_token"] == token
    assert [r["State"] for r in world.reservations()] == ["active", "active"]
    assert world.ec2_calls_of("CancelCapacityReservation") == []
    assert world.alerts() == []


def test_two_empty_client_token_lookups_a_second_apart_keep_the_hold_intent(
    world: World,
) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1")])
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=[1, 2])
    world.faults.edit_response("DescribeCapacityReservations", _nothing_found, cycles=[1, 2])
    world.run_cycle()
    [reservation] = world.reservations()

    world.run_cycle(next_after=timedelta(seconds=1))
    world.run_cycle()  # e.g. the Lambda invoked again by hand, a second later

    assert "probe_intent" in world.stored_request("g6e")
    for _ in range(2):
        world.run_cycle()
    assert [(r["CapacityReservationId"], r["State"]) for r in world.reservations()] == [
        (reservation["CapacityReservationId"], "active")
    ]
    assert world.stored_request("g6e")["hold"]["reservation_id"] == reservation["CapacityReservationId"]
    assert len({c["ClientToken"] for c in _creates(world, "g6e.xlarge")}) == 1
    assert [a.kind for a in world.alerts()] == ["hold"]
