"""Scenario tests: unused-Hold reminders. A Hold that no instance uses gets one
"unused Hold" Alert once the grace has passed, then one every repeat interval, until an
instance uses it; unused again, its grace starts over."""

from datetime import datetime, timedelta
from typing import Any

import pytest

from alertx.config import Config
from harness import World, duration, hold_request, notify_request

HEALTHY = notify_request("healthy", "g5.xlarge", 1, "use1-az2")
"""A Request that stays configured; scarce, so every cycle probes it."""

REMINDERS = {"unused_hold_grace_minutes": 13, "unused_hold_repeat_hours": 0.5}
"""Grace counts from EC2's StartDate, a few seconds after the Cycle that created the Hold:
13 minutes after it falls before the Cycle at minute 15, so reminders are due at minutes
15, 45, 75 and so on."""


def reminder_times(world: World, start: datetime, until: datetime) -> list[timedelta]:
    """Run cycles up to ``until``; the times, from ``start``, of the cycles that published
    an unused-Hold Alert (each at most one)."""
    times: list[timedelta] = []
    while world.now < until:
        at = world.now
        world.run_cycle()
        kinds = [a.kind for a in world.alerts()]
        assert kinds.count("unused_hold") <= 1, kinds
        if "unused_hold" in kinds:
            times.append(at - start)
    return times


def minutes(*values: int) -> list[timedelta]:
    return [timedelta(minutes=v) for v in values]


def test_an_unused_hold_gets_one_reminder_after_the_grace_then_one_every_repeat_interval(
    world: World,
) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 2, "use1-az1")], **REMINDERS)
    created = world.now

    times = reminder_times(world, created, created + timedelta(hours=2))

    assert times == minutes(15, 45, 75, 105)
    [reservation] = world.reservations()
    assert reservation["State"] == "active"
    assert world.probe_attempts == 1


def test_an_unused_hold_reminder_says_what_is_billing_and_how_to_cancel_it(world: World) -> None:
    world.configure(
        requests=[hold_request("g6e", "g6e.xlarge", 2, "use1-az1", duration(4))], **REMINDERS
    )
    created = world.now
    world.run_cycle()
    [reservation] = world.reservations()
    reservation_id = reservation["CapacityReservationId"]
    assert [a.kind for a in world.alerts()] == ["hold"]

    world.run_cycles_until(created + timedelta(minutes=20))

    [reminder] = world.alerts()
    assert (reminder.kind, reminder.request) == ("unused_hold", "g6e")
    for field in (
        reservation_id,
        "AZ ID: use1-az1",
        "Instance type: g6e.xlarge",
        "Count: 2",
        "Ends: " + (created + timedelta(hours=4)).strftime("%Y-%m-%d %H:%M UTC"),
        "billed at the On-Demand rate",
        "aws ec2 cancel-capacity-reservation --region us-east-1 "
        f"--capacity-reservation-id {reservation_id}",
    ):
        assert field in reminder.message
    assert "unused" in reminder.subject


def test_an_open_ended_unused_hold_reminder_says_it_is_open_ended(world: World) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1")], **REMINDERS)
    created = world.now
    world.run_cycles_until(created + timedelta(minutes=20))

    hold, reminder = world.alerts()
    assert (hold.kind, reminder.kind) == ("hold", "unused_hold")
    assert "open-ended" in reminder.message


def test_grace_and_repeat_come_from_the_stack_settings_with_the_contract_defaults() -> None:
    configured = Config.from_payload(
        {"name": "alertx", "unused_hold_grace_minutes": 90, "unused_hold_repeat_hours": 1.5}, []
    )
    defaults = Config.from_payload({"name": "alertx"}, [])

    assert (configured.unused_hold_grace, configured.unused_hold_repeat) == (
        timedelta(minutes=90), timedelta(hours=1.5)
    )
    assert (defaults.unused_hold_grace, defaults.unused_hold_repeat) == (
        timedelta(minutes=60), timedelta(hours=6)
    )


def test_reminders_stop_once_an_instance_uses_the_hold_and_its_grace_restarts_when_unused(
    world: World,
) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 2, "use1-az1")], **REMINDERS)
    created = world.now
    world.holds_in_use(cycles=range(4, 13))  # minutes 20 to 60

    times = reminder_times(world, created, created + timedelta(hours=2, minutes=30))

    # Unused again from minute 65: a new grace, then the repeats from its end.
    assert times == minutes(15, 80, 110, 140)


def test_a_hold_used_from_the_start_gets_no_reminder(world: World) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 2, "use1-az1")], **REMINDERS)
    created = world.now
    world.holds_in_use(cycles=range(1000))

    assert reminder_times(world, created, created + timedelta(hours=3)) == []


@pytest.mark.parametrize(
    "edited",
    [[HEALTHY], [hold_request("g6e", "g6e.xlarge", 1, None, stand_in="x"), HEALTHY]],
    ids=["removed", "skipped"],
)
@pytest.mark.usefixtures("stand_in_feature")
def test_the_hold_of_a_request_that_no_longer_runs_still_gets_reminders(
    world: World, edited: list[dict[str, Any]]
) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1"), HEALTHY], **REMINDERS)
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(1000))
    created = world.now
    world.run_cycle()
    world.configure(requests=edited, **REMINDERS)

    times = reminder_times(world, created, created + timedelta(hours=1, minutes=30))

    assert times == minutes(15, 45, 75)
    g6e_creates = [
        c for c in world.ec2_calls_of("CreateCapacityReservation")
        if c.params["InstanceType"] == "g6e.xlarge"
    ]
    assert len(g6e_creates) == 1  # its Hold is checked, never probed afresh
    assert [r["State"] for r in world.reservations()] == ["active"]


def test_a_hold_past_its_end_is_ended_not_reminded(world: World) -> None:
    # Due both its end and a reminder in the same Cycle: the end wins. Its end is 15 minutes
    # after the Cycle that created it; its grace ends 14 minutes after EC2's StartDate, a
    # few seconds later, so both are due at minute 15.
    world.configure(
        requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1", duration(0.25))],
        unused_hold_grace_minutes=14, unused_hold_repeat_hours=1,
    )
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=range(1, 100))
    created = world.now
    world.run_cycles_until(created + timedelta(minutes=15))
    assert [a.kind for a in world.alerts()] == ["hold"]

    world.run_cycle()  # minute 15: its end and its grace's

    assert [a.kind for a in world.alerts()] == ["hold_ended"]
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    world.run_cycles_until(created + timedelta(hours=2))
    assert world.alerts() == []


def test_a_reminder_that_cannot_be_published_does_not_hold_up_the_hold_s_end(
    world: World,
) -> None:
    world.configure(
        requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1", duration(0.5))], **REMINDERS
    )
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=range(1, 100))
    world.faults.error("Publish", "InternalError", cycles=range(3, 9))  # minutes 15 to 40
    created = world.now
    world.run_cycles_until(created + timedelta(minutes=30))
    assert [a.kind for a in world.alerts()] == ["hold"]
    assert [r["State"] for r in world.reservations()] == ["active"]

    world.run_cycle()  # minute 30: its end, with the reminder still queued

    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert len(world.ec2_calls_of("CancelCapacityReservation")) == 1
    world.run_cycles_until(created + timedelta(minutes=45))  # SNS is back at minute 45
    world.run_cycle()
    # Its end supersedes the reminder still queued: only "Hold ended" is owed.
    [ended] = world.alerts()
    assert ended.kind == "hold_ended"
    assert "AleRTX cancelled it at its end time" in ended.message
    assert "outstanding" not in world.stored_request("g6e")


@pytest.mark.parametrize("second_starts_after", ["GetItem", "UpdateItem"])
def test_overlapping_invocations_send_one_reminder(world: World, second_starts_after: str) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1")], **REMINDERS)
    created = world.now
    world.run_cycles_until(created + timedelta(minutes=15))
    assert [a.kind for a in world.alerts()] == ["hold"]

    world.run_overlapping_cycle(second_starts_after=second_starts_after)  # minute 15
    world.run_cycle()
    world.run_cycle()

    assert [a.kind for a in world.alerts()] == ["unused_hold"]


def test_a_hold_found_by_a_replay_counts_its_grace_from_ec2s_start_date(world: World) -> None:
    # The Create's reply is lost at minute 0; the replay finds the Hold at minute 5. Its
    # grace of 17 minutes counts from its StartDate (minute 0 and a few seconds), so the
    # first reminder is due at minute 20, not minute 25.
    world.configure(
        requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1")],
        unused_hold_grace_minutes=17, unused_hold_repeat_hours=0.5,
    )
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    created = world.now

    times = reminder_times(world, created, created + timedelta(hours=1))

    assert times == minutes(20, 50)


def _start_date_at(at: datetime) -> Any:
    def edit(response: dict[str, Any]) -> None:
        response["CapacityReservation"]["StartDate"] = at

    return edit


@pytest.mark.parametrize("provisioning", [False, True], ids=["active", "provisioning"])
def test_a_fresh_hold_counts_its_grace_from_ec2s_start_date(
    world: World, provisioning: bool
) -> None:
    # EC2's StartDate is 41 seconds after the Cycle that created the Hold: a 15-minute grace
    # ends at minute 15 and 41 seconds, so the Cycle at minute 15 is too early.
    world.configure(
        requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1")],
        unused_hold_grace_minutes=15, unused_hold_repeat_hours=0.5,
    )
    created = world.now
    world.faults.edit_response(
        "CreateCapacityReservation", _start_date_at(created + timedelta(seconds=41)), cycles=[0]
    )
    if provisioning:
        world.faults.report_state("CreateCapacityReservation", ["pending"], cycles=[0])

    times = reminder_times(world, created, created + timedelta(hours=1))

    assert times == minutes(20, 50)


def queued_kinds(world: World, name: str) -> list[str]:
    """The kinds of the Alerts a Request's saved state still owes, oldest first."""
    return [a["kind"] for a in world.stored_request(name).get("pending_alerts", [])]


def test_an_sns_outage_queues_at_most_one_reminder_per_hold(world: World) -> None:
    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1")], **REMINDERS)
    world.faults.error("Publish", "InternalError", cycles=range(0, 60))  # 5 hours
    created = world.now

    while world.now < created + timedelta(hours=5):
        world.run_cycle()
        assert queued_kinds(world, "g6e").count("unused_hold") <= 1
    assert queued_kinds(world, "g6e") == ["hold", "unused_hold"]
    assert world.alerts() == []

    world.run_cycle()  # SNS is back

    assert [a.kind for a in world.alerts()] == ["hold", "unused_hold"]
    assert "outstanding" in world.stored_request("g6e")  # its Hold is still active
    assert queued_kinds(world, "g6e") == []


def test_a_hold_that_ends_while_sns_is_down_owes_no_reminder_after_its_end(world: World) -> None:
    world.configure(
        requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1", duration(2))], **REMINDERS
    )
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=range(1, 100))
    world.faults.error("Publish", "InternalError", cycles=range(0, 30))  # 2.5 hours
    created = world.now
    world.run_cycles_until(created + timedelta(hours=2))
    assert queued_kinds(world, "g6e") == ["hold", "unused_hold"]

    world.run_cycle()  # its end, SNS still down

    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert queued_kinds(world, "g6e") == ["hold", "hold_ended"]
    world.run_cycles_until(created + timedelta(hours=2, minutes=30))
    world.run_cycle()  # SNS is back
    assert [a.kind for a in world.alerts()] == ["hold", "hold_ended"]
    assert "outstanding" not in world.stored_request("g6e")


def test_an_unused_hold_cancelled_at_its_end_but_read_not_found_gets_no_reminder(
    world: World,
) -> None:
    # Its end (minute 45) and a repeat (44 minutes and a few seconds after its StartDate)
    # are both due at minute 45. The Cancel's verifying describe reads it not found, so it
    # is kept one more Cycle; that Cycle's earlier active read must earn no reminder.
    world.configure(
        requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1", duration(0.75))],
        unused_hold_grace_minutes=14, unused_hold_repeat_hours=0.5,
    )
    world.faults.no_capacity("g6e.xlarge", "use1-az1", cycles=range(1, 100))
    created = world.now
    world.run_cycles_until(created + timedelta(minutes=45))
    assert [a.kind for a in world.alerts()] == ["hold", "unused_hold"]
    world.faults.report_state("DescribeCapacityReservations", ["active", None], cycles=[world.cycle])

    world.run_cycle()  # minute 45: its end and a repeat both due
    world.run_cycle()
    world.run_cycle()

    assert [a.kind for a in world.alerts()] == ["hold_ended"]


@pytest.mark.parametrize(
    "setting",
    [
        {"unused_hold_repeat_hours": 0},
        {"unused_hold_repeat_hours": 0.0000000001},
        {"unused_hold_grace_minutes": 0},
        {"unused_hold_grace_minutes": 0.000000001},
    ],
    ids=["repeat-zero", "repeat-rounds-to-zero", "grace-zero", "grace-rounds-to-zero"],
)
def test_a_grace_or_repeat_that_rounds_to_nothing_is_rejected(setting: dict[str, float]) -> None:
    with pytest.raises(ValueError, match=next(iter(setting))):
        Config.from_payload({"name": "alertx", **setting}, [])


def test_a_reading_with_more_available_than_total_is_not_unused(world: World) -> None:
    # Unused means available == total exactly: an inconsistent reading earns no reminder.
    def more_available(response: dict[str, Any]) -> None:
        for reservation in response.get("CapacityReservations", []):
            reservation["AvailableInstanceCount"] = reservation["TotalInstanceCount"] + 1

    world.configure(requests=[hold_request("g6e", "g6e.xlarge", 1, "use1-az1")], **REMINDERS)
    world.faults.edit_response("DescribeReservationState", more_available, cycles=range(1000))
    created = world.now

    assert reminder_times(world, created, created + timedelta(hours=1)) == []
