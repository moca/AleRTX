"""Scenario tests: an unfinished Probe intent is sent again with exactly its first request,
and an intent that can no longer create anything never stops a Request probing."""

from datetime import timedelta

from harness import World, candidate_saves, notify_request

HEALTHY = notify_request("healthy", "g5.xlarge", 1, "use1-az2")
"""A Request configured after the broken one; scarce, so every cycle probes it."""


def _probes_of(world: World, instance_type: str, since: int = 0) -> int:
    return sum(
        1
        for c in world.ec2_calls[since:]
        if c.operation == "CreateCapacityReservation" and c.params["InstanceType"] == instance_type
    )


def test_a_rejected_create_lets_the_corrected_request_probe_the_next_cycle(world: World) -> None:
    world.configure(requests=[notify_request("g4dn", "bad.type", 1, "use1-az1"), HEALTHY])
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(3))
    result = world.run_cycle()
    assert result["transient_requests"] == ["g4dn"]
    assert world.stored_request("healthy")["last_outcome"] == "no_capacity"
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1"), HEALTHY])
    calls_before = len(world.ec2_calls)

    world.run_cycle()

    assert [a.kind for a in world.alerts()] == ["available"]
    assert [(r["InstanceType"], r["State"]) for r in world.reservations()] == [
        ("g4dn.xlarge", "cancelled")
    ]

    world.run_cycle()

    assert _probes_of(world, "g5.xlarge", since=calls_before) == 2


def test_once_a_failed_creates_end_date_and_expiry_grace_have_passed_it_is_dropped_and_the_cycle_after_probes_afresh(
    world: World,
) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1"), HEALTHY])
    world.faults.no_capacity("g5.xlarge", "use1-az2", cycles=range(3))
    world.faults.error("CreateCapacityReservation", "RequestLimitExceeded", cycles=[0])
    # AWS keeps a limited reservation up to an hour past its EndDate: until then the
    # intent is only looked up (docs/adr/0004-hold-mode.md).
    result = world.run_cycle(next_after=timedelta(hours=2))
    assert result["transient_requests"] == ["g4dn"]
    assert world.stored_request("healthy")["last_outcome"] == "no_capacity"
    attempts = [
        c.params
        for c in world.ec2_calls
        if c.operation == "CreateCapacityReservation" and c.params["InstanceType"] == "g4dn.xlarge"
    ]
    failed = attempts[0]
    assert len(attempts) > 1 and all(call == failed for call in attempts)
    calls_before = len(world.ec2_calls)

    world.run_cycle()  # settling the leftover intent is this Cycle's only work for g4dn

    assert "probe_intent" not in world.stored_request("g4dn")
    assert _probes_of(world, "g4dn.xlarge", since=calls_before) == 0
    assert world.alerts() == []
    calls_before = len(world.ec2_calls)
    cycle_start = world.now

    world.run_cycle()

    [probe] = [
        c.params
        for c in world.ec2_calls[calls_before:]
        if c.operation == "CreateCapacityReservation" and c.params["InstanceType"] == "g4dn.xlarge"
    ]
    assert probe["ClientToken"] != failed["ClientToken"]
    assert probe["EndDate"] == cycle_start + timedelta(hours=1)
    assert [a.kind for a in world.alerts()] == ["available"]
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert _probes_of(world, "g5.xlarge", since=calls_before) == 1


def test_a_replay_sends_the_tags_of_the_first_create_after_the_tags_are_edited(
    world: World,
) -> None:
    world.configure(
        requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")], extra_tags={"Team": "old"}
    )
    world.faults.error("PutItem", "InternalError", cycles=[0], when=candidate_saves)
    result = world.run_cycle()
    assert result["transient_requests"] == ["g4dn"]
    world.configure(
        requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")], extra_tags={"Team": "new"}
    )

    world.run_cycle()

    [reservation] = world.reservations()
    assert reservation["State"] == "cancelled"
    assert {"Key": "Team", "Value": "old"} in reservation["Tags"]


def test_no_capacity_replay_retains_the_original_token(world: World) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.error("PutItem", "InternalError", cycles=[0], when=candidate_saves)
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=[1])
    world.run_cycle()
    intent = world.stored_request("g4dn")["probe_intent"]
    world.run_cycle()
    assert world.stored_request("g4dn")["probe_intent"] == intent
    world.run_cycle()
    assert [r["State"] for r in world.reservations()] == ["cancelled"]


def test_replay_alerts_for_the_original_request_until_its_intent_retires(world: World) -> None:
    # Another count is the same Candidate: its saved Create is replayed as it was saved.
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 1, "use1-az1")])
    world.run_cycle(next_after=timedelta(days=1))
    world.faults.error("CreateCapacityReservation", "RequestLimitExceeded", cycles=[1])
    assert world.run_cycle()["transient_requests"] == ["gpu"]
    intent = world.stored_request("gpu")["probe_intent"]
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 2, "use1-az1")])
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=[2])

    assert world.run_cycle()["alerts"] == [{"request": "gpu", "kind": "gone"}]

    assert world.stored_request("gpu")["probe_intent"] == intent
    gone = next(alert for alert in world.alerts() if alert.kind == "gone")
    assert "1 x g4dn.xlarge" in gone.subject and "Count: 1\n" in gone.message
    replayed = world.ec2_calls_of("CreateCapacityReservation")[-1].params
    assert (replayed["InstanceCount"], replayed["ClientToken"]) == (1, intent["client_token"])


def test_an_edited_type_never_replays_the_original_create_and_waits_for_it(world: World) -> None:
    # Another instance type is another Candidate (decision 7 of the Candidates-for-every-Request change): the original one's
    # saved Create is only looked up, never sent again, and its Request probes the new
    # Candidate only once that Create is settled.
    original = notify_request("gpu", "g4dn.xlarge", 1, "use1-az1")
    world.configure(requests=[original])
    world.run_cycle(next_after=timedelta(days=1))
    assert [a.kind for a in world.alerts()] == ["available"]
    world.faults.error("CreateCapacityReservation", "RequestLimitExceeded", cycles=[1])
    assert world.run_cycle()["transient_requests"] == ["gpu"]
    probed = world.keys["gpu"]
    intent = world.stored_request(probed)["probe_intent"]
    sent = _probes_of(world, "g4dn.xlarge")
    world.configure(requests=[notify_request("gpu", "g5.xlarge", 1, "use1-az1")])

    assert world.run_cycle()["alerts"] == []
    assert world.stored_request(probed)["probe_intent"]["client_token"] == intent["client_token"]
    assert (_probes_of(world, "g4dn.xlarge"), _probes_of(world, "g5.xlarge")) == (sent, 0)
    assert world.run_cycle(next_after=timedelta(days=1))["alerts"] == []
    world.run_cycle()
    assert _probes_of(world, "g5.xlarge") == 0
    world.run_cycle()

    assert "probe_intent" not in world.stored_request(probed)
    assert [a.kind for a in world.alerts()] == ["create_not_found", "available"]
    assert (_probes_of(world, "g4dn.xlarge"), _probes_of(world, "g5.xlarge")) == (sent, 1)
