"""Scenario test: AleRTX never changes a reservation it did not create (ADR 0011). Every
ModifyCapacityReservation it sends, a partial Hold's growth included, targets a reservation
that carries AleRTX's own tag, even with the user's own ODCRs of the same type and AZ ID in
the account."""

from collections.abc import Callable
from typing import Any

import boto3
import pytest

from alertx.config import STACK_TAG, Config
from harness import World, duration, hold_request, notify_request


def users_odcr(instance_type: str, count: int, **tags: str) -> str:
    """A reservation the user made outside AleRTX, in use1-az1."""
    return str(boto3.client("ec2").create_capacity_reservation(
        InstanceType=instance_type, InstancePlatform="Linux/UNIX", AvailabilityZoneId="use1-az1",
        InstanceCount=count, EndDateType="unlimited",
        **({"TagSpecifications": [{
            "ResourceType": "capacity-reservation",
            "Tags": [{"Key": k, "Value": v} for k, v in tags.items()],
        }]} if tags else {}),
    )["CapacityReservation"]["CapacityReservationId"])


def candidate(name: str, instance_type: str, count: int, **extra: Any) -> dict[str, Any]:
    return hold_request(name, instance_type, count, "use1-az1", request_candidates="gpus", **extra)


def test_every_modify_and_cancel_targets_this_stacks_reservations(world: World, holds_in_use: None) -> None:
    users = {users_odcr("g4dn.xlarge", 2): 2, users_odcr("g6e.xlarge", 1, Team="ml"): 1}
    world.configure(
        candidates=[{"name": "gpus", "mode": "hold"}],
        requests=[
            hold_request("partial", "g4dn.xlarge", 4, "use1-az1", partial=True),
            hold_request("any-az", "g6e.xlarge", 2, None, partial=True),
            hold_request("fixed", "g4dn.xlarge", 1, "use1-az1", hold_end=duration(0.25)),
            notify_request("notify", "g5.xlarge", 1, "use1-az1"),
            candidate("first", "g5.xlarge", 3, partial=True),
            candidate("second", "g4dn.xlarge", 1),
        ],
        extra_tags={"Team": "ml"},
    )
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", count=4, cycles=[0])
    world.faults.no_capacity("g6e.xlarge", "use1-az1", count=2, cycles=[0])
    world.faults.no_capacity("g5.xlarge", "use1-az1", count=3, cycles=[0])
    world.faults.no_capacity_to_modify(count=4, cycles=[1])  # a partial Hold grows in steps
    world.faults.reply_lost("ModifyCapacityReservation", cycles=[2])  # and replays a Modify

    for _ in range(6):
        world.run_cycle()

    kinds = [a.kind for a in world.alerts()]
    assert {"hold", "hold_grown", "hold_ended", "available"} <= set(kinds)
    assert len(world.ec2_calls_of("ModifyCapacityReservation")) >= 4
    assert_only_alertxs_reservations_changed(world, users)


def test_a_resent_modify_targets_the_partial_hold_not_the_users_odcr(
    world: World, holds_in_use: None
) -> None:
    users = {users_odcr("g4dn.xlarge", 2): 2}
    world.configure(requests=[hold_request("gpu", "g4dn.xlarge", 4, "use1-az1", partial=True)])
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", count=4, cycles=[0])
    world.faults.no_capacity_to_modify(count=4, cycles=[1, 2])
    world.faults.reply_lost("ModifyCapacityReservation", cycles=[1])  # the Modify to 3 took
    world.faults.edit_response("DescribeReservationState", reported_total(2), cycles=[2])

    for _ in range(4):
        world.run_cycle()  # 2 of 4 held; to 3, reply lost; read 2, so 3 is sent again; to 4

    assert_only_alertxs_reservations_changed(world, users)
    modifies = world.ec2_calls_of("ModifyCapacityReservation")
    assert [c.params["InstanceCount"] for c in modifies] == [4, 3, 3, 4]
    assert len({c.params["CapacityReservationId"] for c in modifies}) == 1


def reported_total(count: int) -> Callable[[dict[str, Any]], None]:
    """A Hold check's describe that doesn't see a Modify yet: EC2 still reports ``count``."""

    def late(response: dict[str, Any]) -> None:
        for reservation in response.get("CapacityReservations", []):
            reservation["TotalInstanceCount"] = reservation["AvailableInstanceCount"] = count

    return late


def assert_only_alertxs_reservations_changed(world: World, users: dict[str, int]) -> None:
    """Every Modify and Cancel in the call log targets a reservation tagged for this stack, and no call
    names the user's ODCRs, which keep their state and count."""
    reservations = {r["CapacityReservationId"]: r for r in world.reservations()}
    key, value = STACK_TAG, world.payload.get("name", "alertx")
    for call in world.ec2_calls_of("ModifyCapacityReservation") + world.ec2_calls_of("CancelCapacityReservation"):
        tags = {t["Key"]: t["Value"] for t in reservations[call.params["CapacityReservationId"]].get("Tags", [])}
        assert tags.get(key) == value, f"Modify sent to {call.params['CapacityReservationId']}, tagged {tags}"
    for rid, count in users.items():
        assert (reservations[rid]["State"], reservations[rid]["TotalInstanceCount"]) == ("active", count)
    touched = {
        rid for c in world.ec2_calls if c.operation != "DescribeCapacityReservations"
        for rid in [c.params.get("CapacityReservationId"), *c.params.get("Resources", [])]
    }
    assert not touched & set(users)


@pytest.mark.parametrize("floor", [False, True], ids=["fresh", "replayed"])
def test_a_hold_whose_alertx_tag_was_removed_is_never_modified(
    world: World, holds_in_use: None, caplog: pytest.LogCaptureFixture, floor: bool
) -> None:
    world.configure(requests=[hold_request("gpu", "g4dn.xlarge", 4, "use1-az1", partial=True)])
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", count=4, cycles=[0])
    if floor:  # the Modify to 3 takes, its reply is lost, and later reads still find 2
        world.faults.no_capacity_to_modify(count=4, cycles=[1])
        world.faults.reply_lost("ModifyCapacityReservation", cycles=[1])
        world.faults.edit_response("DescribeReservationState", reported_total(2), cycles=[2, 3])
    for _ in range(2 if floor else 1):
        world.run_cycle()
    saved = world.stored_request("gpu")["hold"]
    assert ("modify_floor" in saved) is floor
    (hold,) = world.reservations()
    sent = len(world.ec2_calls_of("ModifyCapacityReservation"))
    world.alerts()  # read, so only new Alerts remain
    boto3.client("ec2").delete_tags(
        Resources=[hold["CapacityReservationId"]], Tags=[{"Key": STACK_TAG}]
    )

    caplog.clear()
    world.run_cycle()
    world.run_cycle()

    assert len(world.ec2_calls_of("ModifyCapacityReservation")) == sent
    assert world.alerts() == []
    kept = world.stored_request("gpu")["hold"]
    assert (kept["reservation_id"], kept.get("modify_floor")) == (saved["reservation_id"], saved.get("modify_floor"))
    (after,) = world.reservations()
    assert (after["State"], after["TotalInstanceCount"]) == ("active", hold["TotalInstanceCount"])
    assert sum("no longer carries alertx:stack=alertx" in m for m in caplog.messages) == 2


@pytest.mark.parametrize("key", ["alertx:stack", "alertx:client-token", "ManagedBy", "managedBY", "AlertX:STACK", "AWS:x"])
def test_extra_tags_reject_reserved_keys(key: str) -> None:
    with pytest.raises(ValueError, match=f"extra_tags: key '{key}' is reserved: aws:\\*, alertx:\\* and ManagedBy"):
        Config.from_payload({"name": "alertx", "extra_tags": {key: "foreign"}}, [])


@pytest.mark.parametrize("mode", ["notify", "hold"])
@pytest.mark.parametrize("recovery", [True, False], ids=["recovery", "active"])
@pytest.mark.parametrize("zone", ["use1-az1", None], ids=["pinned", "any-az"])
def test_replay_ignores_foreign_stack_with_matching_token(
    world: World, monkeypatch: pytest.MonkeyPatch, mode: str, recovery: bool, zone: str | None
) -> None:
    decoy_request = hold_request("lost", "g4dn.xlarge", 1, "use1-az1")
    other = World(world.faults, name="b")
    with monkeypatch.context() as env:
        env.setenv("ALERTX_TOPIC_ARN", other.topic_arn)
        other.configure(requests=[decoy_request])
        other.run_cycle()
    decoy = other.stored_request("lost")["hold"]["reservation_id"]

    factory = notify_request if mode == "notify" else hold_request
    request = factory("lost", "g4dn.xlarge", 1, zone, partial=True)
    world.faults.edit_response("DescribeInstanceTypeOfferings", lambda page: page.update(
        InstanceTypeOfferings=[{"Location": "use1-az1", "InstanceType": "g4dn.xlarge"}]
    ), cycles=[0, 1])
    world.configure(name="a", requests=[request])
    world.faults.error("CreateCapacityReservation", "InternalError", cycles=[0])
    world.run_cycle()
    token = world.stored_request("lost")["probe_intent"]["client_token"]
    boto3.client("ec2").create_tags(Resources=[decoy], Tags=[{"Key": "alertx:client-token", "Value": token}])

    if recovery:
        world.configure(name="a", requests=[])
    else:
        world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=[1])
    world.run_cycle()
    assert world.stored_request("lost")["probe_intent"]["client_token"] == token

    assert "hold" not in world.stored_request("lost")
    assert all(alert.kind != "hold" for alert in world.alerts())
    assert_only_alertxs_reservations_changed(world, {decoy: 1})
