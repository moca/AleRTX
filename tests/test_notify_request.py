"""Scenario tests: one notify Request (pinned AZ ID, all-or-nothing) over many cycles."""

from datetime import timedelta

from harness import World, notify_request


def test_scarce_for_three_cycles_then_available_sends_one_available_alert(world: World) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=range(0, 3))

    for _ in range(3):
        world.run_cycle()
    assert world.alerts() == []
    assert world.reservations() == []

    world.run_cycle()

    alerts = world.alerts()
    assert [(a.kind, a.request) for a in alerts] == [("available", "g4dn")]
    assert "1 x g4dn.xlarge" in alerts[0].subject
    assert "us-east-1" in alerts[0].message and "use1-az1" in alerts[0].message
    reservations = world.reservations()
    assert [
        (
            r["State"],
            r["InstanceType"],
            r["AvailabilityZoneId"],
            r["TotalInstanceCount"],
            r["InstancePlatform"],
            r["Tenancy"],
            r["InstanceMatchCriteria"],
        )
        for r in reservations
    ] == [("cancelled", "g4dn.xlarge", "use1-az1", 1, "Linux/UNIX", "default", "targeted")]


def test_no_probe_during_cooldown_then_one_gone_alert_until_capacity_is_back(world: World) -> None:
    world.configure(
        requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")],
        probe_frequency_minutes=5,
        notify_cooldown_minutes=30,
    )
    # Cycle 0 succeeds; capacity is gone for cycles 1 to 16 and back at cycle 17.
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=range(1, 17))
    cooldown_ends = world.now + timedelta(minutes=30)

    world.run_cycle()
    assert [a.kind for a in world.alerts()] == ["available"]

    world.run_cycles_until(cooldown_ends)
    assert world.alerts() == []
    assert world.probe_attempts == 1  # none during the cooldown

    world.run_cycle()
    assert world.probe_attempts == 2
    alerts = world.alerts()
    assert [(a.kind, a.request) for a in alerts] == [("gone", "g4dn")]
    assert "1 x g4dn.xlarge" in alerts[0].subject
    # True even for a Request that is skipped or removed by now: it only probes if configured.
    assert alerts[0].message.endswith(
        "If this Request is configured and valid, AleRTX keeps probing it and sends an Alert "
        "when it is available again.\n"
    )

    for _ in range(10):
        attempts = world.probe_attempts
        world.run_cycle()
        assert world.probe_attempts == attempts + 1
    assert world.alerts() == []

    world.run_cycle()
    assert [a.kind for a in world.alerts()] == ["available"]


def test_capacity_scarce_across_many_cycles_sends_no_alert(world: World) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=range(0, 50))

    for _ in range(50):
        world.run_cycle()

    assert world.probe_attempts == 50
    assert world.alerts() == []
    assert world.reservations() == []


def test_capacity_available_across_many_cycles_sends_one_available_alert(world: World) -> None:
    world.configure(
        requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")],
        probe_frequency_minutes=5,
        notify_cooldown_minutes=30,
    )

    world.run_cycles_until(world.now + timedelta(hours=4))

    # One Probe per cooldown: at 0, 30, ... 210 minutes.
    assert world.probe_attempts == 8
    assert [a.kind for a in world.alerts()] == ["available"]
    assert [r["State"] for r in world.reservations()] == ["cancelled"] * 8


def test_every_reservation_carries_managed_by_and_the_extra_tags(world: World) -> None:
    world.configure(
        name="a",
        requests=[
            notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1"),
            notify_request("g6e", "g6e.xlarge", 2, "use1-az2"),
        ],
        extra_tags={"Project": "llm-train", "CostCenter": "42"},
    )

    world.run_cycle()

    reservations = world.reservations()
    assert len(reservations) == 2
    tokens = {
        c.params["InstanceType"]: c.params["ClientToken"]
        for c in world.ec2_calls_of("CreateCapacityReservation")
    }
    for r in reservations:
        assert {t["Key"]: t["Value"] for t in r["Tags"]} == {
            "ManagedBy": "AleRTX",
            "alertx:stack": "a",
            "Project": "llm-train",
            "CostCenter": "42",
            # Its Create's own token, so a reservation can be found without its reply.
            "alertx:client-token": tokens[r["InstanceType"]],
        }


def test_an_alert_whose_publish_fails_is_sent_next_cycle_without_probing_again(
    world: World,
) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.error("Publish", "InternalError", cycles=[0])
    result = world.run_cycle()
    assert result["transient_requests"] == ["g4dn"]
    assert world.alerts() == []

    world.run_cycle()

    assert world.probe_attempts == 1
    assert [a.kind for a in world.alerts()] == ["available"]
