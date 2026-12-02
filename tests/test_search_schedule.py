"""Request schedules at the Cycle boundary."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from harness import World, deadline, duration, hold_request, notify_request


def test_search_window_spans_midnight_and_skips_weekend(world: World) -> None:
    request = notify_request("night", "g4dn.xlarge", 1, "use1-az1")
    request["search_schedule"] = dict(timezone="Europe/Paris", days=["FRI"], slots=["22:00-06:00"])
    world.configure(requests=[request], notify_cooldown_minutes=0)
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=range(10))
    for instant, attempts in [
        ("2026-03-27T20:59", 0),
        ("2026-03-27T21:00", 1),
        ("2026-03-28T04:59", 2),
        ("2026-03-28T05:00", 2),
        ("2026-03-28T21:00", 2),
        ("2026-04-03T20:00", 3),
    ]:
        world.now = datetime.fromisoformat(instant).replace(tzinfo=UTC)
        world.run_cycle()
        assert world.probe_attempts == attempts


def test_deadline_alert_once_while_closed(world: World) -> None:

    world.now = datetime(2026, 3, 29, 1, tzinfo=UTC)
    world.configure(
        requests=[
            hold_request(
                "gpu",
                "g4dn.xlarge",
                1,
                "use1-az1",
                deadline(world.now),
                search_schedule=dict(timezone="UTC", days=["MON"], slots=["00:00-01:00"]),
            )
        ]
    )
    world.run_cycle()
    world.run_cycle()
    assert [a.kind for a in world.alerts()] == ["deadline_passed"]
    assert world.probe_attempts == 0


def test_logs_each_transition_across_dst_jump(
    world: World, capsys: "pytest.CaptureFixture[str]"
) -> None:
    request = notify_request(
        "gpu",
        "g4dn.xlarge",
        1,
        "use1-az1",
        search_schedule=dict(timezone="Europe/Paris", days=["SUN"], slots=["03:00-03:10"]),
    )
    world.configure(requests=[request])
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=range(10))
    world.now = datetime(2026, 3, 29, 0, 50, tzinfo=UTC)
    for _ in range(6):
        world.run_cycle()
    assert world.probe_attempts == 2
    assert schedule_transitions(capsys) == [
        {"request": world.keys["gpu"], "open": False},
        {"request": world.keys["gpu"], "open": True},
        {"request": world.keys["gpu"], "open": False},
    ]


def schedule_transitions(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [
        record["search_schedule"]
        for line in capsys.readouterr().out.splitlines()
        if "search_schedule" in (record := json.loads(line))
    ]


def one_minute(at: datetime) -> dict[str, object]:
    return dict(
        timezone="UTC",
        days=[at.strftime("%a").upper()],
        slots=[f"{at:%H:%M}-{at + timedelta(minutes=1):%H:%M}"],
    )


def test_closed_partial_hold_waits_to_grow(world: World, holds_in_use: None) -> None:
    world.configure(
        requests=[
            hold_request(
                "gpu",
                "g4dn.xlarge",
                4,
                "use1-az1",
                partial=True,
                search_schedule=one_minute(world.now),
            )
        ]
    )
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", count=4, cycles=[0])
    world.run_cycle()
    world.run_cycle()
    assert [a.kind for a in world.alerts()] == ["hold"]
    assert not world.ec2_calls_of("ModifyCapacityReservation")


def test_lost_create_replays_and_hold_ends_while_closed(world: World, holds_in_use: None) -> None:
    start = world.now
    world.configure(
        requests=[
            hold_request(
                "gpu", "g4dn.xlarge", 1, "use1-az1", duration(1), search_schedule=one_minute(start)
            )
        ]
    )
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    assert world.run_cycle()["transient_requests"] == ["gpu"]
    world.run_cycle()
    first, replay = world.ec2_calls_of("CreateCapacityReservation")
    assert first.params == replay.params
    assert [a.kind for a in world.alerts()] == ["hold"]
    assert world.reservations()[0]["State"] == "active"
    world.now = start + timedelta(hours=1)
    world.run_cycle()
    assert [a.kind for a in world.alerts()] == ["hold_ended"]
    assert world.reservations()[0]["State"] == "cancelled"


@pytest.mark.usefixtures("holds_in_use")
def test_open_transition_survives_lost_create_reply(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    start = world.now.replace(hour=12, minute=0)
    world.now = start
    schedule = dict(timezone="UTC", days=[start.strftime("%a").upper()], slots=["12:00-13:00"])
    world.configure(requests=[hold_request("gpu", "g4dn.xlarge", 1, "use1-az1", search_schedule=schedule)])
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    assert world.run_cycle()["transient_requests"] == ["gpu"]
    world.run_cycle()
    assert [a.kind for a in world.alerts()] == ["hold"]
    assert schedule_transitions(capsys) == [{"request": world.keys["gpu"], "open": True}]


def test_hold_request_opens_for_all_candidates_in_priority_order(world: World) -> None:
    schedule = one_minute(world.now + timedelta(minutes=5))
    entries = [hold_request(name, instance, 1, "use1-az1", request_candidates="gpu", search_schedule=schedule)
               for name, instance in [("first", "g4dn.xlarge"), ("second", "g6e.xlarge")]]
    world.configure(requests=entries, candidates=[dict(name="gpu", mode="hold")])
    world.run_cycle()
    assert world.probe_attempts == 0
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=[1])
    world.run_cycle()
    assert [c.params["InstanceType"] for c in world.ec2_calls_of("CreateCapacityReservation")] == [
        "g4dn.xlarge", "g6e.xlarge",
    ]
    assert [(a.kind, a.request) for a in world.alerts()] == [("hold", "second")]


def test_uninstalled_zone_still_allows_hold_to_end(
    world: World, holds_in_use: None, capsys: pytest.CaptureFixture[str]
) -> None:
    request = hold_request("gpu", "g4dn.xlarge", 1, "use1-az1", duration(1))
    world.configure(requests=[request])
    world.run_cycle(next_after=timedelta(hours=1))
    request["search_schedule"] = dict(timezone="Europe/Unknown", days=["MON"], slots=["08:00-18:00"])
    world.configure(requests=[request])
    for _ in range(3):
        world.run_cycle()
    alerts = world.alerts()
    assert [a.kind for a in alerts] == ["hold", "hold_ended", "schedule_timezone_unresolved"]
    assert ("Request gpu is not searching: its search schedule time zone Europe/Unknown is not known "
            "to the Lambda runtime. Fix `search_schedule.timezone` and write the Request again.") in alerts[-1].message
    diagnostic = {"search_schedule_unresolved": {"request": world.keys["gpu"], "timezone": "Europe/Unknown"}}
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [r for r in records if "search_schedule_unresolved" in r] == [diagnostic] * 3
    request["search_schedule"]["timezone"] = "Europe/Pariss"
    world.configure(requests=[request])
    world.run_cycle()
    assert [a.kind for a in world.alerts()] == ["schedule_timezone_unresolved"]
    assert world.probe_attempts == 1
    request["search_schedule"] = one_minute(world.now)
    world.configure(requests=[request])
    world.run_cycle()
    assert world.probe_attempts == 1  # an open slot doesn't restart the finished Request


def test_notify_gone_check_waits_for_next_open_slot(world: World) -> None:
    start = world.now.replace(hour=12, minute=0) + timedelta(days=1)
    world.now = start
    request = notify_request(
        "gpu",
        "g4dn.xlarge",
        1,
        "use1-az1",
        search_schedule=dict(
            timezone="UTC",
            days=[start.strftime("%a").upper()],
            slots=["12:00-12:01", "12:15-12:30"],
        ),
    )
    world.configure(requests=[request], notify_cooldown_minutes=10)
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=range(1, 5))
    world.run_cycle()
    assert [a.kind for a in world.alerts()] == ["available"]
    world.run_cycle()
    world.run_cycle()
    assert world.probe_attempts == 1
    assert not world.alerts()
    world.run_cycle()
    assert [a.kind for a in world.alerts()] == ["gone"]


def test_closed_hold_receives_unused_reminder(world: World) -> None:
    world.configure(
        requests=[
            hold_request("gpu", "g4dn.xlarge", 1, "use1-az1", search_schedule=one_minute(world.now))
        ],
        unused_hold_grace_minutes=1,
    )
    world.run_cycle()
    world.run_cycle()
    assert [a.kind for a in world.alerts()] == ["hold", "unused_hold"]
    assert world.probe_attempts == 1


def test_closed_candidates_share_the_request_deadline(world: World) -> None:
    end = deadline(world.now + timedelta(minutes=5))
    schedule = one_minute(world.now)
    entries = [hold_request(name, instance, 1, "use1-az1", end, request_candidates="gpu", search_schedule=schedule)
               for name, instance in [("first", "g4dn.xlarge"), ("later", "g6e.xlarge")]]
    world.configure(requests=entries, candidates=[dict(name="gpu", mode="hold")])
    for entry in entries:
        world.faults.no_capacity(entry["instance_type"], "use1-az1", cycles=[0])
    world.run_cycle()
    world.run_cycle()
    assert sorted((a.kind, a.request) for a in world.alerts()) == [
        ("deadline_passed", "first"), ("deadline_passed", "later"),
    ]
    world.run_cycle()
    assert not world.alerts()
