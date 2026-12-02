"""Scenario tests: partial Requests. After a definite no-capacity result a partial Request
asks again in the same AZ ID with the count halved, rounding up (N, ⌈N/2⌉, … 1), each step
its own Probe; a partial Hold then grows toward N in later Cycles."""

from collections.abc import Callable, Iterable
from datetime import timedelta
from typing import Any

import pytest

from harness import World, duration, hold_request, notify_request


def creates(world: World) -> list[tuple[str, int]]:
    """The AZ ID and instance count of every Create the stack sent, in order."""
    return [
        (c.params["AvailabilityZoneId"], c.params["InstanceCount"])
        for c in world.ec2_calls_of("CreateCapacityReservation")
    ]


def test_a_partial_notify_request_halves_until_capacity_and_alerts_k_of_n(world: World) -> None:
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 4, "use1-az1", partial=True)])
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", count=4, cycles=[0])

    world.run_cycle()

    assert creates(world) == [("use1-az1", 4), ("use1-az1", 2)]
    tokens = {c.params["ClientToken"] for c in world.ec2_calls_of("CreateCapacityReservation")}
    assert len(tokens) == 2
    (alert,) = world.alerts()
    assert alert.kind == "available"
    assert "Count: 2 of 4" in alert.message and "use1-az1" in alert.message
    assert "2 of 4 x g4dn.xlarge" in alert.subject
    (reservation,) = world.reservations()
    assert (reservation["TotalInstanceCount"], reservation["State"]) == (2, "cancelled")


def test_failed_halving_steps_never_create_a_reservation(world: World) -> None:
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 5, "use1-az1", partial=True)])
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=[0])

    result = world.run_cycle()

    assert creates(world) == [("use1-az1", 5), ("use1-az1", 3), ("use1-az1", 2), ("use1-az1", 1)]
    assert world.reservations() == []
    assert result["transient_requests"] == []
    assert world.alerts() == []
    assert "probe_intent" not in world.stored_request("gpu")


def test_an_any_az_partial_request_starts_each_az_at_the_full_count(world: World) -> None:
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 4, None, partial=True)])
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=[0])
    world.faults.no_capacity("g4dn.xlarge", "use1-az2", count=4, cycles=[0])

    world.run_cycle()

    assert creates(world) == [
        ("use1-az1", 4), ("use1-az1", 2), ("use1-az1", 1), ("use1-az2", 4), ("use1-az2", 2),
    ]
    (alert,) = world.alerts()
    assert "Count: 2 of 4" in alert.message and "use1-az2" in alert.message


@pytest.mark.parametrize("zone", ["use1-az1", None])
@pytest.mark.parametrize("factory", [notify_request, hold_request])
def test_an_all_or_nothing_request_never_asks_for_fewer_than_its_count(
    world: World, factory: Callable[..., dict[str, Any]], zone: str | None
) -> None:
    world.configure(requests=[factory("gpu", "g4dn.xlarge", 4, zone)])
    for az in ["use1-az1", "use1-az2"]:
        world.faults.no_capacity("g4dn.xlarge", az, count=4, cycles=[0, 1])

    world.run_cycle()
    world.run_cycle()

    assert {count for _, count in creates(world)} == {4}
    assert world.reservations() == []


@pytest.mark.parametrize("removed", [False, True])
@pytest.mark.parametrize("factory", [notify_request, hold_request])
def test_a_lost_reply_on_a_halving_step_recovers_that_step(
    world: World, factory: Callable[..., dict[str, Any]], removed: bool
) -> None:
    world.configure(requests=[factory("gpu", "g4dn.xlarge", 4, "use1-az1", partial=True)])
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", count=4, cycles=[0])
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])

    assert world.run_cycle()["transient_requests"] == ["gpu"]
    assert world.alerts() == []
    if removed:
        world.configure(requests=[])
    world.run_cycle()

    first, step, *replays = world.ec2_calls_of("CreateCapacityReservation")
    assert (first.params["InstanceCount"], step.params["InstanceCount"]) == (4, 2)
    assert [call.params for call in replays] == ([] if removed else [step.params])
    (reservation,) = world.reservations()
    assert reservation["TotalInstanceCount"] == 2
    (alert,) = world.alerts()
    assert "Count: 2 of 4" in alert.message
    if factory is hold_request:
        assert (alert.kind, reservation["State"]) == ("hold", "active")
    else:
        assert (alert.kind, reservation["State"]) == ("available", "cancelled")


def test_a_lost_create_after_quota_frees_up_mid_search_is_replayed_not_sent_afresh(
    world: World,
) -> None:
    from threading import Event

    from botocore.exceptions import ClientError

    world.configure(requests=[
        hold_request("gpu", "g4dn.xlarge", 4, "use1-az1", partial=True),
        hold_request("other", "g4dn.xlarge", 2, "use1-az2"),
    ])
    set_quota(world, 16, cycles=[0, 1])  # 4 x 4 vCPUs
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", count=4, cycles=[0])
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    other_charged, gpu_claiming, other_settled = Event(), Event(), Event()

    def gpu_loads_once_other_is_charged(params: dict[str, Any]) -> None:
        if params["Key"]["pk"]["S"] == world.pk("gpu"):
            assert other_charged.wait(timeout=5)

    def gpu_claims_once_other_has_released_its_charge(params: dict[str, Any]) -> None:
        if params["Key"]["pk"]["S"] == world.pk("gpu") and not gpu_claiming.is_set():
            gpu_claiming.set()
            assert other_settled.wait(timeout=5)

    def other_settles(params: dict[str, Any]) -> None:
        if params["Item"]["pk"]["S"] == world.pk("other"):
            other_settled.set()

    def other_misses_once_gpu_has_fitted(params: dict[str, Any]) -> None:
        if params["AvailabilityZoneId"] == "use1-az2":
            other_charged.set()
            assert gpu_claiming.wait(timeout=5)
            raise ClientError(
                {"Error": {"Code": "InsufficientInstanceCapacity"},
                 "ResponseMetadata": {"HTTPStatusCode": 500}},
                "CreateCapacityReservation",
            )

    world.faults.before_call("GetItem", gpu_loads_once_other_is_charged, cycles=[0])
    world.faults.before_call("UpdateItem", gpu_claims_once_other_has_released_its_charge, cycles=[0])
    world.faults.before_call("PutItem", other_settles, cycles=[0])
    world.faults.before_call("CreateCapacityReservation", other_misses_once_gpu_has_fitted, cycles=[0])

    assert world.run_cycle()["transient_requests"] == ["gpu"]  # its Create(2) took, unanswered
    world.run_cycle()

    gpu = [c.params for c in world.ec2_calls_of("CreateCapacityReservation")
           if c.params["AvailabilityZoneId"] == "use1-az1"]
    assert [p["InstanceCount"] for p in gpu] == [2, 2]
    assert gpu[1] == gpu[0]  # the same Create, token included
    (reservation,) = [r for r in world.reservations() if r["AvailabilityZoneId"] == "use1-az1"]
    assert (reservation["TotalInstanceCount"], reservation["State"]) == (2, "active")
    assert world.stored_request("gpu")["hold"]["reservation_id"] == reservation["CapacityReservationId"]


def modifies(world: World) -> list[int]:
    """The instance count every ModifyCapacityReservation the stack sent asked for."""
    return [c.params["InstanceCount"] for c in world.ec2_calls_of("ModifyCapacityReservation")]


def test_a_partial_hold_grows_toward_the_full_count_with_an_alert_at_each_change(
    world: World, holds_in_use: None
) -> None:
    world.configure(requests=[hold_request("gpu", "g4dn.xlarge", 4, "use1-az1", partial=True)])
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", count=4, cycles=[0])
    world.faults.no_capacity_to_modify(count=4, cycles=[1, 2])

    world.run_cycle()
    (held,) = world.alerts()
    assert held.kind == "hold" and "Count: 2 of 4" in held.message
    assert modifies(world) == []

    world.run_cycle()  # 4 not free, 3 is
    (grown,) = world.alerts()
    assert grown.kind == "hold_grown" and "Count: 3 of 4" in grown.message
    world.run_cycle()  # still not 4
    assert world.alerts() == []
    world.run_cycle()  # capacity appears
    (grown,) = world.alerts()
    assert grown.kind == "hold_grown" and "Count: 4\n" in grown.message
    world.run_cycle()

    assert modifies(world) == [4, 3, 4, 4]
    assert world.probe_attempts == 2
    (reservation,) = world.reservations()
    assert (reservation["TotalInstanceCount"], reservation["State"]) == (4, "active")
    assert world.alerts() == []


def held_two_of_four(world: World, **extra: Any) -> None:
    """Configure a partial hold Request for 4 that the first Cycle holds 2 of."""
    world.configure(
        requests=[hold_request("gpu", "g4dn.xlarge", 4, "use1-az1", partial=True, **extra)]
    )
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", count=4, cycles=[0])
    world.run_cycle()
    assert [a.kind for a in world.alerts()] == ["hold"]


def reported_total(count: int) -> Callable[[dict[str, Any]], None]:
    """A Hold check's describe that doesn't see a Modify yet: EC2 still reports ``count``."""

    def late(response: dict[str, Any]) -> None:
        for reservation in response.get("CapacityReservations", []):
            reservation["TotalInstanceCount"] = reservation["AvailableInstanceCount"] = count

    return late


@pytest.mark.parametrize("zones", [["use1-az2", "use1-az1"], None], ids=["listed", "any"])
def test_a_partial_hold_grows_while_its_az_id_is_one_its_request_lists(
    world: World, holds_in_use: None, zones: list[str] | None
) -> None:
    held_two_of_four(world)
    world.configure(requests=[hold_request("gpu", "g4dn.xlarge", 4, zones, partial=True)])
    world.run_cycle()
    (grown,) = world.alerts()
    assert grown.kind == "hold_grown" and "Count: 4\n" in grown.message
    assert modifies(world) == [4]


def test_a_lost_modify_reply_is_resolved_by_the_next_check(world: World, holds_in_use: None) -> None:
    held_two_of_four(world)
    world.faults.reply_lost("ModifyCapacityReservation", cycles=[1])

    assert world.run_cycle()["transient_requests"] == ["gpu"]
    assert world.alerts() == []
    assert world.stored_request("gpu")["hold"]["modify_floor"] == "4"
    world.run_cycle()
    world.run_cycle()

    assert modifies(world) == [4]
    (grown,) = world.alerts()
    assert grown.kind == "hold_grown" and "Count: 4\n" in grown.message
    (reservation,) = world.reservations()
    assert reservation["TotalInstanceCount"] == 4
    assert "modify_floor" not in world.stored_request("gpu")["hold"]


def test_an_unanswered_modify_is_sent_again_to_the_same_count_before_any_other(
    world: World, holds_in_use: None
) -> None:
    held_two_of_four(world)
    world.faults.no_capacity_to_modify(count=4, cycles=[1, 2])
    world.faults.reply_lost("ModifyCapacityReservation", cycles=[1])  # the Modify to 3 took
    world.faults.edit_response("DescribeReservationState", reported_total(2), cycles=[2])

    assert world.run_cycle()["transient_requests"] == ["gpu"]
    world.run_cycle()  # EC2 still reports 2: the Modify to 3 is sent again, not one to 4
    assert [a.kind for a in world.alerts()] == ["hold_grown"]
    world.run_cycle()

    assert modifies(world) == [4, 3, 3, 4]
    (reservation,) = world.reservations()
    assert reservation["TotalInstanceCount"] == 4
    assert [a.message.count("Count: 4\n") for a in world.alerts()] == [1]


@pytest.mark.parametrize("refusal", ["no_capacity", "quota"])
def test_a_refused_resend_of_a_modify_that_may_have_taken_never_lowers_the_target(
    world: World, holds_in_use: None, refusal: str
) -> None:
    held_two_of_four(world)
    world.faults.reply_lost("ModifyCapacityReservation", cycles=[1])  # the Modify to 4 took
    world.faults.edit_response("DescribeReservationState", reported_total(2), cycles=[2])
    if refusal == "no_capacity":
        world.faults.no_capacity_to_modify(count=4, cycles=[2])
    else:
        world.faults.error("ModifyCapacityReservation", "InstanceLimitExceeded", cycles=[2])

    assert world.run_cycle()["transient_requests"] == ["gpu"]
    world.run_cycle()  # EC2 still reports 2, and refuses the resend: no smaller target
    assert modifies(world) == [4, 4]
    assert world.alerts() == []
    assert world.stored_request("gpu")["hold"]["modify_floor"] == "4"
    world.run_cycle()

    assert modifies(world) == [4, 4]
    (reservation,) = world.reservations()
    assert reservation["TotalInstanceCount"] == 4
    (grown,) = world.alerts()
    assert grown.kind == "hold_grown" and "Count: 4\n" in grown.message
    assert "modify_floor" not in world.stored_request("gpu")["hold"]


def test_reads_that_keep_missing_a_modify_that_took_never_lead_to_a_smaller_target(
    world: World, holds_in_use: None
) -> None:
    held_two_of_four(world)
    world.faults.reply_lost("ModifyCapacityReservation", cycles=[1])  # the Modify to 4 took
    world.faults.edit_response("DescribeReservationState", reported_total(2), cycles=[2, 3])
    world.faults.no_capacity_to_modify(count=4, cycles=[2, 3])

    for _ in range(4):
        world.run_cycle()

    assert modifies(world) == [4, 4, 4]
    (reservation,) = world.reservations()
    assert reservation["TotalInstanceCount"] == 4
    (grown,) = world.alerts()
    assert grown.kind == "hold_grown" and "Count: 4\n" in grown.message
    assert "modify_floor" not in world.stored_request("gpu")["hold"]


def test_lowering_the_count_below_a_modify_that_may_have_taken_stops_growth(
    world: World, holds_in_use: None
) -> None:
    held_two_of_four(world)
    world.faults.reply_lost("ModifyCapacityReservation", cycles=[1])  # the Modify to 4 took
    world.faults.edit_response("DescribeReservationState", reported_total(2), cycles=[2, 3])
    assert world.run_cycle()["transient_requests"] == ["gpu"]
    world.configure(requests=[hold_request("gpu", "g4dn.xlarge", 3, "use1-az1", partial=True)])

    world.run_cycle()
    world.run_cycle()
    assert world.stored_request("gpu")["hold"]["modify_floor"] == "4"
    world.run_cycle()

    assert modifies(world) == [4]
    (reservation,) = world.reservations()
    assert reservation["TotalInstanceCount"] == 4
    (grown,) = world.alerts()
    assert grown.kind == "hold_grown" and "Count: 4" in grown.message


def test_a_modify_that_never_answered_is_never_followed_by_a_smaller_target(
    world: World, holds_in_use: None
) -> None:
    held_two_of_four(world)
    world.faults.error("ModifyCapacityReservation", "InternalError", cycles=[1])  # never took
    world.faults.no_capacity_to_modify(count=4, cycles=[2, 3])

    assert world.run_cycle()["transient_requests"] == ["gpu"]
    world.run_cycle()  # the resend to 4 is refused: nothing smaller
    world.run_cycle()  # still 2, and still nothing smaller: the 4 may yet show

    assert set(modifies(world)) == {4}
    assert world.alerts() == []
    assert world.stored_request("gpu")["hold"]["modify_floor"] == "4"
    (reservation,) = world.reservations()
    assert reservation["TotalInstanceCount"] == 2


def test_a_refusal_after_a_server_error_on_a_modify_is_not_definite(
    world: World, holds_in_use: None
) -> None:
    from botocore.exceptions import ClientError

    held_two_of_four(world)
    attempts: list[dict[str, Any]] = []

    def no_capacity_on_retry(params: dict[str, Any]) -> None:
        if attempts:
            raise ClientError(
                {"Error": {"Code": "InsufficientInstanceCapacity"}}, "ModifyCapacityReservation"
            )
        attempts.append(params)

    def server_error(_: dict[str, Any]) -> None:
        raise ClientError(
            {"Error": {"Code": "InternalError"}, "ResponseMetadata": {"HTTPStatusCode": 500}},
            "ModifyCapacityReservation",
        )

    world.faults.before_call("ModifyCapacityReservation", no_capacity_on_retry, cycles=[1])
    world.faults.edit_response("ModifyCapacityReservation", server_error, cycles=[1])
    assert world.run_cycle()["transient_requests"] == ["gpu"]  # the Modify to 4 took
    assert world.stored_request("gpu")["hold"]["modify_floor"] == "4"
    world.run_cycle()

    assert modifies(world) == [4, 4]
    (reservation,) = world.reservations()
    assert reservation["TotalInstanceCount"] == 4
    (grown,) = world.alerts()
    assert grown.kind == "hold_grown" and "Count: 4\n" in grown.message


def test_a_count_reported_late_never_shrinks_the_hold(world: World, holds_in_use: None) -> None:
    held_two_of_four(world)
    world.faults.no_capacity_to_modify(count=4, cycles=[1, 2, 3])
    world.faults.edit_response("DescribeReservationState", reported_total(2), cycles=[2])

    world.run_cycle()  # grown to 3
    world.run_cycle()  # EC2 reports 2 late; 4 is still not free
    world.run_cycle()

    assert modifies(world) == [4, 3, 4, 4]
    assert [a.kind for a in world.alerts()] == ["hold_grown"]
    assert world.stored_request("gpu")["hold"]["request"]["instance_count"] == "3"
    (reservation,) = world.reservations()
    assert reservation["TotalInstanceCount"] == 3


def test_a_count_raised_by_hand_past_the_full_count_is_held_and_said_so(
    world: World, holds_in_use: None
) -> None:
    held_two_of_four(world)
    world.faults.edit_response("DescribeReservationState", reported_total(6), cycles=[1])

    world.run_cycle()

    assert modifies(world) == []
    (grown,) = world.alerts()
    assert grown.kind == "hold_grown" and "Count: 6 (above 4)\n" in grown.message
    assert "keeps trying to grow" not in grown.message


@pytest.mark.parametrize("seen_late", [False, True])
def test_recovery_ends_a_grow_intent_without_a_modify(
    world: World, holds_in_use: None, seen_late: bool
) -> None:
    held_two_of_four(world)
    world.faults.reply_lost("ModifyCapacityReservation", cycles=[1])
    if seen_late:
        world.faults.edit_response("DescribeReservationState", reported_total(2), cycles=[2])
    assert world.run_cycle()["transient_requests"] == ["gpu"]
    world.configure(requests=[])

    assert world.run_cycle()["recovered_requests"] == ["gpu"]
    # Kept until a read finds the 4: no Modify ever asks for fewer.
    assert world.stored_request("gpu")["hold"].get("modify_floor") == ("4" if seen_late else None)
    world.run_cycle()
    world.run_cycle()

    assert modifies(world) == [4]
    (grown,) = world.alerts()
    assert grown.kind == "hold_grown" and "Count: 4\n" in grown.message
    (reservation,) = world.reservations()
    assert (reservation["TotalInstanceCount"], reservation["State"]) == (4, "active")


@pytest.mark.parametrize(
    "edited",
    [
        [hold_request("gpu", "g4dn.xlarge", 4, "use1-az1")],  # all-or-nothing
        [notify_request("gpu", "g4dn.xlarge", 4, "use1-az1", partial=True)],
        [hold_request("gpu", "g4dn.2xlarge", 4, "use1-az1", partial=True)],
        [hold_request("gpu", "g4dn.xlarge", 4, "use1-az2", partial=True)],
        [hold_request("gpu", "g4dn.xlarge", 4, ["use1-az2", "use1-az3"], partial=True)],
        [],  # removed
    ],
    ids=["all_or_nothing", "notify", "other_type", "other_az", "other_azs", "removed"],
)
def test_a_hold_whose_request_no_longer_grows_it_is_only_read(
    world: World, holds_in_use: None, edited: list[dict[str, Any]]
) -> None:
    held_two_of_four(world)
    # The Hold's Candidate, as first configured: another type is another Candidate.
    held = "gpu/g4dn.xlarge@us-east-1"
    world.faults.reply_lost("ModifyCapacityReservation", cycles=[1])  # the Modify to 4 took
    world.faults.edit_response("DescribeReservationState", reported_total(2), cycles=[2])
    assert world.run_cycle()["transient_requests"] == ["gpu"]
    world.configure(requests=edited)

    assert world.run_cycle()["transient_requests"] == []  # EC2 still reports 2
    assert world.stored_request(held)["hold"]["modify_floor"] == "4"
    assert world.alerts() == []
    world.run_cycle()
    assert "modify_floor" not in world.stored_request(held)["hold"]

    assert modifies(world) == [4]
    (grown,) = world.alerts()
    assert grown.kind == "hold_grown" and "Count: 4\n" in grown.message
    (reservation,) = world.reservations()
    assert (reservation["TotalInstanceCount"], reservation["State"]) == (4, "active")


def test_a_hold_never_grows_past_its_requests_configured_count(
    world: World, holds_in_use: None
) -> None:
    held_two_of_four(world)
    sent = len(modifies(world))
    world.configure(requests=[hold_request("gpu", "g4dn.xlarge", 3, "use1-az1", partial=True)])

    for _ in range(3):
        world.run_cycle()

    assert modifies(world)[sent:] == [3]
    (reservation,) = world.reservations()
    assert reservation["TotalInstanceCount"] == 3


def test_a_count_lowered_below_a_modify_that_never_answered_sends_none_lower(
    world: World, holds_in_use: None
) -> None:
    held_two_of_four(world)
    world.faults.error("ModifyCapacityReservation", "InternalError", cycles=[1])  # never took
    assert world.run_cycle()["transient_requests"] == ["gpu"]
    sent = len(modifies(world))
    world.configure(requests=[hold_request("gpu", "g4dn.xlarge", 3, "use1-az1", partial=True)])

    for _ in range(3):
        world.run_cycle()

    assert modifies(world)[sent:] == []
    (reservation,) = world.reservations()
    assert reservation["TotalInstanceCount"] == 2


def test_a_grown_hold_ends_on_time_as_a_whole(world: World, holds_in_use: None) -> None:
    held_two_of_four(world, hold_end=duration(0.25))
    world.run_cycle()
    assert [a.kind for a in world.alerts()] == ["hold_grown"]

    world.run_cycles_until(world.now + timedelta(minutes=10))

    (ended,) = world.alerts()
    assert ended.kind == "hold_ended" and "Count: 4\n" in ended.message
    (reservation,) = world.reservations()
    assert (reservation["TotalInstanceCount"], reservation["State"]) == (4, "cancelled")
    assert modifies(world) == [4]


def test_unused_hold_reminders_give_the_held_count_and_keep_their_schedule_across_growth(
    world: World,
) -> None:
    created = world.now
    world.configure(
        requests=[hold_request("gpu", "g4dn.xlarge", 4, "use1-az1", partial=True)],
        unused_hold_grace_minutes=13, unused_hold_repeat_hours=0.5,
    )
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", count=4, cycles=[0])
    world.faults.no_capacity_to_modify(count=4, cycles=range(1, 20))

    reminders: list[tuple[timedelta, str]] = []
    while world.now < created + timedelta(hours=1):
        at = world.now
        world.run_cycle()
        reminders += [(at - created, a.message) for a in world.alerts() if a.kind == "unused_hold"]

    assert [at for at, _ in reminders] == [timedelta(minutes=15), timedelta(minutes=45)]
    assert all("Count: 3 of 4" in message for _, message in reminders)


def test_a_reminder_gives_the_count_read_in_the_same_check(world: World) -> None:
    world.configure(
        requests=[hold_request("gpu", "g4dn.xlarge", 4, "use1-az1", partial=True)],
        unused_hold_grace_minutes=13,
    )
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", count=4, cycles=[0])
    world.faults.no_capacity_to_modify(cycles=[1])
    world.faults.reply_lost("ModifyCapacityReservation", cycles=[2])  # the Modify to 4 took
    for _ in range(3):
        world.run_cycle()
    world.alerts()

    world.run_cycle()  # 15 minutes: the reminder is due, and the check reads 4

    grown, reminder = world.alerts()
    assert (grown.kind, reminder.kind) == ("hold_grown", "unused_hold")
    assert "Count: 4\n" in reminder.message


def set_quota(world: World, vcpus: int, cycles: Iterable[int]) -> None:
    def lower(page: dict[str, Any]) -> None:
        for quota in page["Quotas"]:
            quota["Value"] = vcpus

    world.faults.edit_response("ListServiceQuotas", lower, cycles=cycles)


def test_each_halving_step_releases_its_quota_charge_on_a_miss(world: World) -> None:
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 4, "use1-az1", partial=True)])
    set_quota(world, 16, cycles=[0])  # exactly 4 x 4 vCPUs
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", count=4, cycles=[0])

    world.run_cycle()

    assert creates(world) == [("use1-az1", 4), ("use1-az1", 2)]
    assert [a.kind for a in world.alerts()] == ["available"]


@pytest.mark.parametrize("zone", ["use1-az1", None])
def test_a_partial_request_starts_at_the_largest_step_its_quota_fits(
    world: World, zone: str | None
) -> None:
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 4, zone, partial=True)])
    set_quota(world, 8, cycles=[0])  # 2 x 4 vCPUs
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", count=2, cycles=[0])

    world.run_cycle()

    assert creates(world) == [("use1-az1", 2), ("use1-az1", 1)]
    (alert,) = world.alerts()
    assert alert.kind == "available" and "Count: 1 of 4" in alert.message


def test_each_grow_reserves_only_the_instances_it_adds_and_releases_them_on_a_miss(
    world: World, holds_in_use: None
) -> None:
    set_quota(world, 16, cycles=range(3))  # the Hold's 2 x 4 vCPUs leave 8 free
    held_two_of_four(world)
    world.faults.no_capacity_to_modify(count=4, cycles=[1])

    world.run_cycle()

    assert modifies(world) == [4, 3]
    assert [a.kind for a in world.alerts()] == ["hold_grown"]


def test_a_grow_asks_for_the_largest_step_its_quota_fits(
    world: World, holds_in_use: None
) -> None:
    set_quota(world, 12, cycles=[1])  # 4 free once the Hold has 2: one more
    held_two_of_four(world)

    world.run_cycle()

    assert modifies(world) == [3]
    (grown,) = world.alerts()
    assert grown.kind == "hold_grown" and "Count: 3 of 4" in grown.message


def test_a_grow_short_of_quota_for_one_more_alerts_once_and_sends_no_modify(
    world: World, holds_in_use: None
) -> None:
    set_quota(world, 8, cycles=range(1, 4))  # none free once the Hold has 2
    held_two_of_four(world)

    world.run_cycle()
    world.run_cycle()

    assert modifies(world) == []
    (blocked,) = world.alerts()
    assert blocked.kind == "quota_blocked" and "0 free" in blocked.message
    assert "8 needed" in blocked.message


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("platform", "Windows"),
        ("tenancy", "dedicated"),
        ("placement_group_arn", "arn:aws:ec2:us-east-1:123456789012:placement-group/train"),
    ],
)
def test_partial_hold_only_grows_on_its_original_terms(
    world: World, holds_in_use: None, field: str, value: str
) -> None:
    held_two_of_four(world)
    item = dict(
        instance_type="g4dn.xlarge",
        instance_count=4,
        region="us-east-1",
        partial=True,
        availability_zone_ids=["use1-az1"],
    ) | {field: value}
    world.configure(requests=[dict(name="gpu", mode="hold", candidates=[item])])
    world.run_cycle()
    assert modifies(world) == []
