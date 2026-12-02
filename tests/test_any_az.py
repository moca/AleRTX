from collections.abc import Iterable
from datetime import timedelta
from threading import Event
from typing import Any

import pytest

from harness import World, deadline, hold_request, notify_request


def three_offerings(world: World) -> list[str]:
    zones = ["use1-az1", "use1-az2", "use1-az3", "use1-az10"]
    world.faults.edit_response(
        "DescribeInstanceTypeOfferings",
        lambda page: page.update(
            InstanceTypeOfferings=[
                dict(Location=z, InstanceType="g4dn.xlarge") for z in reversed(zones)
            ]
        ),
        cycles=[0],
    )
    return zones


@pytest.mark.parametrize("mode", ["notify", "hold"])
def test_third_offering_has_capacity(world: World, mode: str) -> None:
    factory = hold_request if mode == "hold" else notify_request
    world.configure(requests=[factory("gpu", "g4dn.xlarge", 1, None)])
    zones = three_offerings(world)
    for zone in zones[:2]:
        world.faults.no_capacity("g4dn.xlarge", zone, cycles=[0])
    world.run_cycle()
    calls = world.ec2_calls_of("CreateCapacityReservation")
    assert [c.params["AvailabilityZoneId"] for c in calls] == zones[:3]
    assert len({c.params["ClientToken"] for c in calls}) == 3
    (alert,) = world.alerts()
    assert zones[2] in alert.message
    (reservation,) = world.reservations()
    assert reservation["AvailabilityZoneId"] == zones[2]
    if mode == "hold":
        assert world.stored_request("gpu")["hold"]["request"]["availability_zone_ids"] == [zones[2]]
    assert reservation["State"] == ("active" if mode == "hold" else "cancelled")


@pytest.mark.parametrize("mode", ["hold", "notify"])
@pytest.mark.parametrize("removed", [True, False])
def test_lost_second_az_reply_recovers_the_same_reservation(world: World, mode: str, removed: bool) -> None:
    factory = hold_request if mode == "hold" else notify_request
    world.configure(requests=[factory("gpu", "g4dn.xlarge", 1, None)])
    three_offerings(world)
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=[0])
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    assert world.run_cycle()["transient_requests"] == ["gpu"]
    if removed:
        world.configure(requests=[])
    world.run_cycle()
    first, second, *replays = world.ec2_calls_of("CreateCapacityReservation")
    assert first.params["AvailabilityZoneId"] == "use1-az1"
    assert second.params["AvailabilityZoneId"] == "use1-az2"
    assert [call.params for call in replays] == ([] if removed else [second.params])
    (reservation,) = world.reservations()
    assert reservation["State"] == ("active" if mode == "hold" else "cancelled")
    if removed:
        lookup = {"Name": "tag:alertx:client-token", "Values": [second.params["ClientToken"]]}
        assert any(lookup in c.params.get("Filters", []) for c in world.ec2_calls_of("DescribeCapacityReservations"))
        if mode == "hold":
            assert world.stored_request("gpu")["hold"]["reservation_id"] == reservation["CapacityReservationId"]
        else:
            assert world.is_settled("gpu")


def test_replay_miss_in_one_az_does_not_announce_request_gone(world: World) -> None:
    from datetime import timedelta

    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 1, None)])
    world.run_cycle(next_after=timedelta(hours=1))
    assert [a.kind for a in world.alerts()] == ["available"]
    world.faults.error("CreateCapacityReservation", "UnauthorizedOperation", cycles=[1])
    assert world.run_cycle()["transient_requests"] == ["gpu"]
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=[2, 3, 4])
    for _ in range(3):
        world.run_cycle()
    assert world.alerts() == []
    assert world.reservations()[-1]["AvailabilityZoneId"] == "use1-az2"


def test_server_error_after_create_followed_by_limit_keeps_the_hold_intent(world: World) -> None:
    from typing import Any
    from botocore.exceptions import ClientError

    world.configure(requests=[hold_request("gpu", "g4dn.xlarge", 1, None)])

    def server_error(_: dict[str, Any]) -> None:
        raise ClientError(
            {"Error": {"Code": "InternalError"}, "ResponseMetadata": {"HTTPStatusCode": 500}},
            "CreateCapacityReservation",
        )

    attempts: list[dict[str, Any]] = []

    def quota_on_retry(params: dict[str, Any]) -> None:
        if attempts:
            raise ClientError(
                {"Error": {"Code": "CapacityReservationLimitExceeded"}}, "CreateCapacityReservation"
            )
        attempts.append(params)

    world.faults.before_call("CreateCapacityReservation", quota_on_retry, cycles=[0])
    world.faults.edit_response("CreateCapacityReservation", server_error, cycles=[0])
    assert world.run_cycle()["transient_requests"] == ["gpu"]
    assert "probe_intent" in world.stored_request("gpu")
    assert world.alerts() == []
    world.run_cycle()
    assert [a.kind for a in world.alerts()] == ["hold"]
    assert len(world.reservations()) == 1


def test_budget_exhaustion_between_azs_preserves_last_capacity_observation(world: World) -> None:
    from datetime import timedelta
    import time
    from typing import Any
    from botocore.exceptions import ClientError

    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 1, None)])
    world.run_cycle(next_after=timedelta(hours=1))
    assert [a.kind for a in world.alerts()] == ["available"]

    def slow_miss(_: dict[str, Any]) -> None:
        time.sleep(1.25)
        raise ClientError(
            {"Error": {"Code": "InsufficientInstanceCapacity"}}, "CreateCapacityReservation"
        )

    class Context:
        def get_remaining_time_in_millis(self) -> int:
            # Seven seconds to work after drain, diagnostics, and return reserve.
            return 17000

    world.faults.before_call("CreateCapacityReservation", slow_miss, cycles=[1])
    assert world.run_cycle(context=Context())["transient_requests"] == ["gpu"]
    assert world.probe_attempts == 2
    assert world.alerts() == []
    assert world.stored_request("gpu")["last_outcome"] == "available"
    world.run_cycle()
    assert world.probe_attempts == 3
    assert world.alerts() == []


@pytest.mark.parametrize("zone, attempts", [(None, 2), ("use1-az1", 1)])
def test_rejected_probe_records_error_and_tries_remaining_offerings(world: World, zone: str | None, attempts: int) -> None:
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 1, zone)])
    world.faults.error("CreateCapacityReservation", "InvalidParameterValue", cycles=[0])
    result = world.run_cycle()
    assert result["transient_requests"] == ["gpu"]
    assert "InvalidParameterValue" in world.stored_request("gpu")["last_error"]
    assert world.probe_attempts == attempts
    assert "probe_intent" not in world.stored_request("gpu")
    assert world.alerts() == []


def test_notify_replay_retires_intent_after_two_empty_token_lookups(world: World) -> None:
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 1, None)])
    world.faults.error("CreateCapacityReservation", "UnauthorizedOperation", cycles=[0])
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=[1, 2])
    assert world.run_cycle()["transient_requests"] == ["gpu"]
    world.run_cycle()
    assert "unseen_since" in world.stored_request("gpu")["probe_intent"]
    world.run_cycle()
    assert "probe_intent" not in world.stored_request("gpu")
    reads = world.ec2_calls_of("DescribeCapacityReservations")
    token = world.ec2_calls_of("CreateCapacityReservation")[0].params["ClientToken"]
    lookup = {"Name": "tag:alertx:client-token", "Values": [token]}
    assert sum(lookup in call.params.get("Filters", []) for call in reads) == 2
    assert world.alerts() == []


def test_exhausted_offerings_record_misses_and_rejection(world: World) -> None:
    from typing import Any
    from botocore.exceptions import ClientError

    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 1, None)])
    world.run_cycle()
    cycles = list(range(1, 12))
    zones = ["use1-az1", "use1-az2", "use1-az3"]
    world.faults.edit_response("DescribeInstanceTypeOfferings", lambda page: page.update(
        InstanceTypeOfferings=[dict(Location=z, InstanceType="g4dn.xlarge") for z in zones]
    ), cycles=cycles)

    def fail(params: dict[str, Any]) -> None:
        code, status = ("InvalidParameterValue", 400) if params["AvailabilityZoneId"] == zones[1] else (
            "InsufficientInstanceCapacity", 500
        )
        raise ClientError({"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}},
                          "CreateCapacityReservation")

    world.faults.before_call("CreateCapacityReservation", fail, cycles=cycles)
    for _ in cycles:
        result = world.run_cycle()
    assert [alert.kind for alert in world.alerts()] == ["available", "gone"]
    assert result["transient_requests"] == []
    assert world.stored_request("gpu")["last_outcome"] == "no_capacity"
    assert "InvalidParameterValue" in world.stored_request("gpu")["last_error"]


@pytest.mark.parametrize("mode", ["notify", "hold"])
def test_listed_az_ids_are_probed_in_their_order_and_no_other(world: World, mode: str) -> None:
    factory = hold_request if mode == "hold" else notify_request
    world.configure(requests=[factory("gpu", "g4dn.xlarge", 1, ["use1-az3", "use1-az1", "use1-az2"])])
    three_offerings(world)
    world.faults.no_capacity("g4dn.xlarge", "use1-az3", cycles=[0])
    world.run_cycle()
    calls = world.ec2_calls_of("CreateCapacityReservation")
    assert [c.params["AvailabilityZoneId"] for c in calls] == ["use1-az3", "use1-az1"]
    (reservation,) = world.reservations()
    assert reservation["AvailabilityZoneId"] == "use1-az1"
    assert [a.kind for a in world.alerts()] == [mode if mode == "hold" else "available"]


def test_two_listed_az_ids_never_probe_a_third_offered_one(world: World) -> None:
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 1, ["use1-az3", "use1-az10"])])
    three_offerings(world)
    world.faults.no_capacity("g4dn.xlarge", "use1-az3", cycles=[0])
    world.faults.no_capacity("g4dn.xlarge", "use1-az10", cycles=[0])
    world.run_cycle()
    calls = world.ec2_calls_of("CreateCapacityReservation")
    assert [c.params["AvailabilityZoneId"] for c in calls] == ["use1-az3", "use1-az10"]
    assert world.reservations() == []


@pytest.mark.parametrize("mode", ["hold", "notify"])
def test_a_lost_reply_in_the_second_listed_az_is_replayed_there_first(world: World, mode: str) -> None:
    factory = hold_request if mode == "hold" else notify_request
    world.configure(requests=[factory("gpu", "g4dn.xlarge", 1, ["use1-az3", "use1-az1"])])
    three_offerings(world)
    world.faults.no_capacity("g4dn.xlarge", "use1-az3", cycles=[0, 1])
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    assert world.run_cycle()["transient_requests"] == ["gpu"]
    world.run_cycle()
    first, second, replay, *_ = world.ec2_calls_of("CreateCapacityReservation")
    assert first.params["AvailabilityZoneId"] == "use1-az3"
    assert second.params["AvailabilityZoneId"] == "use1-az1"
    assert replay.params == second.params
    (reservation,) = world.reservations()
    assert reservation["AvailabilityZoneId"] == "use1-az1"


def test_a_listed_az_id_that_offers_no_type_is_skipped(world: World, caplog: pytest.LogCaptureFixture) -> None:
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 1, ["use1-az9", "use1-az2"])])
    three_offerings(world)
    world.run_cycle()
    calls = world.ec2_calls_of("CreateCapacityReservation")
    assert [c.params["AvailabilityZoneId"] for c in calls] == ["use1-az2"]
    assert "use1-az9 offers no g4dn.xlarge" in caplog.text


def test_listed_az_ids_none_of_which_offer_the_type_leave_the_request_transient(world: World) -> None:
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 1, ["use1-az8", "use1-az9"])])
    three_offerings(world)
    assert world.run_cycle()["transient_requests"] == ["gpu"]
    assert world.probe_attempts == 0
    error = world.stored_request("gpu")["last_error"]
    assert "use1-az8" in error and "use1-az9" in error
    assert world.alerts() == []


@pytest.mark.usefixtures("holds_in_use")
@pytest.mark.parametrize("mode", ["notify", "hold"])
@pytest.mark.parametrize("closed", [False, True], ids=["continuous", "closed"])
def test_a_lost_create_reply_in_an_az_id_edited_out_of_the_list_is_found_not_sent_again(
    world: World, mode: str, closed: bool
) -> None:
    factory = hold_request if mode == "hold" else notify_request
    world.configure(requests=[factory("gpu", "g4dn.xlarge", 1, ["use1-az1", "use1-az2"])])
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    world.run_cycle()
    (reservation,) = world.reservations()
    edited = factory("gpu", "g4dn.xlarge", 1, ["use1-az2", "use1-az3"])
    if closed:
        closed_day = (world.now + timedelta(days=1)).strftime("%a").upper()
        edited["search_schedule"] = dict(timezone="UTC", days=[closed_day], slots=["08:00-18:00"])
    world.configure(requests=[edited])
    world.run_cycle()
    assert len(world.ec2_calls_of("CreateCapacityReservation")) == 1
    (after,) = world.reservations()
    assert after["CapacityReservationId"] == reservation["CapacityReservationId"]
    assert after["State"] == ("active" if mode == "hold" else "cancelled")
    (alert,) = world.alerts()
    assert alert.kind == ("hold" if mode == "hold" else "available")


@pytest.mark.parametrize("mode", ["notify", "hold"])
def test_an_unanswered_create_in_an_az_id_edited_out_of_the_list_is_never_sent_there_again(
    world: World, mode: str
) -> None:
    factory = hold_request if mode == "hold" else notify_request
    world.configure(requests=[factory("gpu", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.error("CreateCapacityReservation", "InternalError", cycles=[0])
    world.run_cycle()
    assert "probe_intent" in world.stored_request("gpu")
    world.configure(requests=[factory("gpu", "g4dn.xlarge", 1, "use1-az2")])
    world.run_cycle(timedelta(minutes=30))  # lookups at minutes 5, 35 and 155 find nothing
    world.run_cycle(timedelta(hours=2))
    world.run_cycle()
    assert [a.kind for a in world.alerts()] == ["create_not_found"]
    world.run_cycle()
    zones = [c.params["AvailabilityZoneId"] for c in world.ec2_calls_of("CreateCapacityReservation")]
    assert set(zones[:-1]) == {"use1-az1"} and zones[-1] == "use1-az2"
    assert [r["AvailabilityZoneId"] for r in world.reservations()] == ["use1-az2"]


def hide_tag_lookups(world: World, cycles: Iterable[int]) -> None:
    """During these cycles every client-token tag lookup reads empty: EC2's Describe has
    not caught up with the Create yet."""
    world.faults.edit_response(
        "DescribeByClientTokenTag",
        lambda page: page.update(CapacityReservations=[]),
        cycles=cycles,
    )


def lose_a_create_then_move_the_request(world: World, mode: str, moved: dict[str, Any]) -> str:
    """Cycle 0 (minute 0) creates a reservation (a Hold's open-ended) whose reply is lost;
    then the Request is edited to ``moved``'s AZ ID or region. Returns the Create's client token."""
    factory = hold_request if mode == "hold" else notify_request
    world.configure(requests=[factory("gpu", "g4dn.xlarge", 1, "use1-az1")], probe_frequency_minutes=1)
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    world.run_cycle()
    (create,) = world.ec2_calls_of("CreateCapacityReservation")
    world.configure(requests=[factory("gpu", "g4dn.xlarge", 1, **moved)], probe_frequency_minutes=1)
    return str(create.params["ClientToken"])


@pytest.mark.usefixtures("holds_in_use")
def test_a_lost_hold_create_two_empty_lookups_cannot_retire_starts_no_second_hold(
    world: World,
) -> None:
    lose_a_create_then_move_the_request(world, "hold", {"zones": "use1-az2"})
    hide_tag_lookups(world, cycles=range(1, 4))
    for _ in range(3):  # minutes 1, 2 and 3
        world.run_cycle()
    assert "probe_intent" in world.stored_request("gpu")
    assert len(world.ec2_calls_of("CreateCapacityReservation")) == 1
    assert [r["AvailabilityZoneId"] for r in world.reservations()] == ["use1-az1"]
    assert world.alerts() == []


@pytest.mark.usefixtures("holds_in_use")
def test_a_lost_hold_create_its_lookup_finds_at_minute_20_is_adopted_as_the_hold(world: World) -> None:
    lose_a_create_then_move_the_request(world, "hold", {"zones": "use1-az2"})
    hide_tag_lookups(world, cycles=range(1, 4))
    for _ in range(2):
        world.run_cycle()
    world.run_cycle(timedelta(minutes=17))  # minute 3; the next lookup is at minute 20
    world.run_cycle()
    (reservation,) = world.reservations()
    assert reservation["State"] == "active"
    hold = world.stored_request("gpu")["hold"]
    assert hold["reservation_id"] == reservation["CapacityReservationId"]
    assert "probe_intent" not in world.stored_request("gpu")
    assert [a.kind for a in world.alerts()] == ["hold"]
    assert len(world.ec2_calls_of("CreateCapacityReservation")) == 1


@pytest.mark.usefixtures("holds_in_use")
def test_a_lost_hold_create_never_found_is_given_up_after_an_hour_with_one_alert(world: World) -> None:
    token = lose_a_create_then_move_the_request(world, "hold", {"zones": "use1-az2"})
    hide_tag_lookups(world, cycles=range(1, 100))
    world.run_cycle()
    world.run_cycle(timedelta(minutes=58))  # minutes 1, 2 and 60: less than an hour of misses
    world.run_cycle()
    assert "probe_intent" in world.stored_request("gpu")
    assert world.alerts() == []
    world.run_cycle()  # minute 61
    (alert,) = world.alerts()
    assert alert.kind == "create_not_found"
    assert (
        "AleRTX could not find the reservation from an interrupted Create in AZ ID "
        "use1-az1 (us-east-1a), region us-east-1. If one exists it carries tag "
        f"alertx:client-token={token}; `teardown` lists it."
    ) in alert.message
    assert len(world.ec2_calls_of("CreateCapacityReservation")) == 1
    world.run_cycle()
    zones = [c.params["AvailabilityZoneId"] for c in world.ec2_calls_of("CreateCapacityReservation")]
    assert zones == ["use1-az1", "use1-az2"]
    assert [a.kind for a in world.alerts()] == ["hold"]


def test_a_moved_notify_candidate_probes_the_cycle_after_recovery_finds_its_create(world: World) -> None:
    lose_a_create_then_move_the_request(world, "notify", {"zones": "use2-az1", "region": "us-east-2"})
    hide_tag_lookups(world, cycles=[1, 2])
    world.run_cycle()
    world.run_cycle()
    world.run_cycle(timedelta(minutes=17))  # minute 3: Recovery finds and releases it
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert [(a.kind, a.subject.split(": ")[-1]) for a in world.alerts()] == [
        ("available", "1 x g4dn.xlarge in use1-az1"),
    ]
    assert "probe_intent" not in world.stored_request("gpu/g4dn.xlarge@us-east-1")
    assert world.run_cycle()["transient_requests"] == []  # minute 20
    assert [(a.kind, a.subject.split(": ")[-1]) for a in world.alerts()] == [
        ("available", "1 x g4dn.xlarge in use2-az1"),
    ]


@pytest.mark.parametrize("order", ["request_first", "recovery_first", "during_read"])
def test_a_lost_notify_create_in_a_region_moved_from_is_looked_up_until_aws_would_expire_it(
    world: World, order: str
) -> None:
    token = lose_a_create_then_move_the_request(world, "notify", {"zones": "use2-az1", "region": "us-east-2"})
    probed = "gpu/g4dn.xlarge@us-east-1"
    hide_tag_lookups(world, cycles=range(1, 100))
    world.run_cycle()
    world.run_cycle()
    world.run_cycle(timedelta(minutes=17))  # minute 3
    world.run_cycle(timedelta(minutes=41))  # minute 20
    world.run_cycle(timedelta(minutes=60))  # minute 61: past an hour of misses, not AWS's expiry
    assert "probe_intent" in world.stored_request(probed)
    assert world.alerts() == []
    assert world.reservations("us-east-2") == []
    request_ready, published, timed_out = Event(), Event(), Event()

    def wait(gate: Event) -> None:
        if not gate.wait(30):
            timed_out.set()

    def on_query(params: dict[str, Any]) -> None:
        if params.get("IndexName") == "outstanding":
            wait(request_ready)

    def on_save(params: dict[str, Any]) -> None:
        if params["Item"]["pk"]["S"] == "candidates#gpu":
            request_ready.set()

    def on_read(params: dict[str, Any]) -> None:
        key = params["Key"]["pk"]["S"]
        if order == "recovery_first" and key == world.pk("gpu/g4dn.xlarge@us-east-2"):
            wait(published)
        elif order == "during_read" and key == world.pk(probed) and not request_ready.is_set():
            # Let Recovery load and settle while the Request's consistent read is outstanding.
            request_ready.set()
            wait(published)

    if order != "recovery_first":
        world.faults.before_call("Query", on_query, cycles=[6])
    if order == "request_first":
        world.faults.before_call("PutItem", on_save, cycles=[6])
    else:
        world.faults.before_call("GetItem", on_read, cycles=[6])
    world.faults.edit_response("Publish", lambda _: published.set(), cycles=[6])
    report = world.run_cycle()  # minute 121: AWS would have expired it
    assert not timed_out.is_set()
    assert published.is_set() and (order == "recovery_first" or request_ready.is_set())
    assert report["probes"] == [] and report["transient_requests"] == []
    assert "in_flight" in world.stored_request_candidates("gpu")
    (alert,) = world.alerts()
    assert alert.kind == "create_not_found"
    assert f"region us-east-1. If one exists it carries tag alertx:client-token={token};" in alert.message
    assert alert.message.endswith(
        "If this Request is configured and valid, AleRTX probes it again from the next Cycle, "
        "in the AZ IDs it lists now.\n"
    )
    assert len(world.ec2_calls_of("CreateCapacityReservation")) == 1
    assert world.run_cycle()["transient_requests"] == []
    regions = [c.params["AvailabilityZoneId"] for c in world.ec2_calls_of("CreateCapacityReservation")]
    assert regions == ["use1-az1", "use2-az1"]


@pytest.mark.usefixtures("holds_in_use")
def test_two_empty_lookups_an_hour_apart_do_not_give_up_a_lost_create(world: World) -> None:
    lose_a_create_then_move_the_request(world, "hold", {"zones": "use1-az2"})
    hide_tag_lookups(world, cycles=range(1, 100))
    world.run_cycle(timedelta(minutes=60))  # minute 1
    world.run_cycle()  # minute 61: two lookups
    assert "probe_intent" in world.stored_request("gpu")
    assert world.alerts() == []
    world.run_cycle()  # minute 62: the third
    assert [a.kind for a in world.alerts()] == ["create_not_found"]


@pytest.mark.usefixtures("holds_in_use")
def test_a_deadline_due_when_a_lost_create_is_given_up_is_alerted_in_the_next_cycle(world: World) -> None:
    passed = world.now + timedelta(minutes=30)
    lose_a_create_then_move_the_request(world, "hold", {"zones": "use1-az2", "hold_end": deadline(passed)})
    hide_tag_lookups(world, cycles=range(1, 100))
    world.run_cycle()
    world.run_cycle(timedelta(minutes=58))  # minutes 1, 2 and 60
    world.run_cycle()
    assert world.alerts() == []
    world.run_cycle()  # minute 61: giving up is this Cycle's only work
    assert [a.kind for a in world.alerts()] == ["create_not_found"]
    world.run_cycle()
    assert [a.kind for a in world.alerts()] == ["deadline_passed"]
    world.run_cycle()
    assert world.alerts() == []
    assert len(world.ec2_calls_of("CreateCapacityReservation")) == 1


def test_a_lost_notify_create_found_expired_after_a_region_move_is_settled_not_given_up(world: World) -> None:
    lose_a_create_then_move_the_request(world, "notify", {"zones": "use2-az1", "region": "us-east-2"})
    hide_tag_lookups(world, cycles=range(1, 6))
    def expired(page: dict[str, Any]) -> None:
        for reservation in page["CapacityReservations"]:
            reservation["State"] = "expired"

    world.faults.edit_response("DescribeCapacityReservations", expired, cycles=[6])
    for _ in range(2):  # minutes 1 and 2
        world.run_cycle()
    world.run_cycle(timedelta(minutes=17))  # minute 3
    world.run_cycle(timedelta(minutes=41))  # minute 20
    world.run_cycle(timedelta(minutes=60))  # minute 61
    world.run_cycle()  # minute 121: the tag lookup finds it expired
    assert world.alerts() == []
    assert "probe_intent" not in world.stored_request("gpu")
    assert len(world.ec2_calls_of("CreateCapacityReservation")) == 1
    world.run_cycle()
    zones = [c.params["AvailabilityZoneId"] for c in world.ec2_calls_of("CreateCapacityReservation")]
    assert zones == ["use1-az1", "use2-az1"]


@pytest.mark.parametrize("mode", ["hold", "notify"])
def test_removed_request_settles_unfound_create_once(world: World, mode: str) -> None:
    factory = hold_request if mode == "hold" else notify_request
    world.configure(requests=[factory("gpu", "g4dn.xlarge", 1, "use1-az1")], probe_frequency_minutes=1)
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    world.run_cycle()
    world.configure(requests=[], probe_frequency_minutes=1)
    hide_tag_lookups(world, cycles=range(1, 10))
    world.run_cycle(timedelta(hours=1))  # first empty lookup at minute 1
    world.run_cycle()  # two misses over an hour are insufficient
    assert "probe_intent" in world.stored_request("gpu")
    if mode == "notify":
        world.run_cycle(timedelta(hours=1))  # third miss before EndDate plus grace
        assert "probe_intent" in world.stored_request("gpu")
    world.run_cycle()
    world.run_cycle()
    assert world.is_settled("gpu")
    assert [alert.kind for alert in world.alerts()] == ["create_not_found"]
    assert len(world.ec2_calls_of("CreateCapacityReservation")) == 1
