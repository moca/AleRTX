"""Reference attributes survive a Cycle and its persisted Probe intent."""

import pytest

from harness import World


@pytest.mark.parametrize("mode", ["notify", "hold"])
def test_reference_probe_attributes_and_hold_only_tags(world: World, mode: str) -> None:
    ref = "cr-0123456789abcdef0"
    item = dict(
        instance_type="g5.xlarge",
        instance_count=2,
        region="us-east-1",
        partial=False,
        availability_zone_ids=["use1-az1"],
        like=ref,
        platform="Windows",
        tenancy="dedicated",
        tags={"Project": "training"},
    )
    world.configure(requests=[dict(name="train", mode=mode, candidates=[item])])
    world.run_cycle()
    [reservation] = world.reservations()
    assert reservation["InstancePlatform"] == "Windows"
    assert reservation["Tenancy"] == "dedicated"
    assert (reservation["InstanceType"], reservation["AvailabilityZoneId"]) == ("g5.xlarge", "use1-az1")
    tags = {t["Key"]: t["Value"] for t in reservation["Tags"]}
    assert tags.get("Project") == ("training" if mode == "hold" else None)
    assert reservation["State"] == ("active" if mode == "hold" else "cancelled")
    assert all(ref not in str(c.params) for c in world.ec2_calls if not c.operation.startswith("Describe"))


@pytest.mark.parametrize("mode", ["hold", "notify"])
def test_create_passes_placement_group_at_ec2_boundary(world: World, mode: str) -> None:
    group = "arn:aws:ec2:us-east-1:123456789012:placement-group/gpu"
    item = dict(
        instance_type="g5.xlarge",
        instance_count=1,
        region="us-east-1",
        partial=False,
        availability_zone_ids=["use1-az1"],
        placement_group_arn=group,
    )
    world.configure(requests=[dict(name="group", mode=mode, candidates=[item])])
    world.run_cycle()
    [create] = world.ec2_calls_of("CreateCapacityReservation")
    assert create.params["PlacementGroupArn"] == group


def test_hold_alert_offers_manual_move(world: World) -> None:
    ref = "cr-0123456789abcdef0"
    item = dict(
        instance_type="g5.xlarge",
        instance_count=2,
        region="us-east-1",
        partial=False,
        availability_zone_ids=["use1-az1"],
        like=ref,
    )
    world.configure(requests=[dict(name="move", mode="hold", candidates=[item])])
    world.run_cycle()
    [hold] = world.reservations()
    [alert] = world.alerts()
    assert (
        f"aws ec2 move-capacity-reservation-instances --source-capacity-reservation-id {hold['CapacityReservationId']} "
        f"--destination-capacity-reservation-id {ref} --instance-count 2 --region us-east-1"
    ) in alert.message
    assert "same end" in alert.message
    assert "If you move all of the capacity from the source reservation" in alert.message
    assert "will be automatically canceled" in alert.message
    assert f"{ref} still exists with the same end-date type, tenancy and platform" in alert.message


@pytest.mark.parametrize(("stack_count", "retry_alert"), [(46, False), (47, False), (47, True)])
def test_cycle_checks_candidate_create_tag_limit(world: World, stack_count: int, retry_alert: bool) -> None:
    item = dict(
        instance_type="g5.xlarge",
        instance_count=1,
        region="us-east-1",
        partial=False,
        availability_zone_ids=["use1-az1"],
        tags={"team": "training"},
    )
    world.configure(
        requests=[dict(name="train", mode="hold", candidates=[item])], extra_tags={str(i): "stack" for i in range(stack_count)}
    )
    if retry_alert:
        world.faults.error("Publish", "InternalError", cycles=[0])
    world.run_cycle()
    if stack_count == 46:
        [reservation] = world.reservations()
        assert len(reservation["Tags"]) == 50
        return
    world.run_cycle()
    if retry_alert:
        world.run_cycle()
    [alert] = world.alerts()
    assert "51 tags" in alert.message
    assert not world.ec2_calls_of("CreateCapacityReservation")
    assert "50" in world.stored_request("train/g5.xlarge@us-east-1")["last_error"]


def test_hold_tag_precedence(world: World) -> None:
    item = dict(
        instance_type="g5.xlarge",
        instance_count=1,
        region="us-east-1",
        partial=False,
        availability_zone_ids=["use1-az1"],
        tags={"team": "copied", "project": "copied"},
    )
    world.configure(
        requests=[dict(name="train", mode="hold", tags={"project": "request"}, candidates=[item])],
        extra_tags={"team": "stack", "project": "stack"},
    )
    world.run_cycle()
    [reservation] = world.reservations()
    tags = {t["Key"]: t["Value"] for t in reservation["Tags"]}
    stored = world.stored_request("train/g5.xlarge@us-east-1")["hold"]["request"]
    assert stored["tags"] == [["team", "copied"], ["project", "copied"]]
    assert stored["hold_tags"] == [["project", "request"]]
    assert tags["team"] == "copied" and tags["project"] == "request"
    assert tags["ManagedBy"] == "AleRTX" and tags["alertx:stack"] == world.name


def test_ownership_tags_win_at_create_even_if_an_input_conflicts() -> None:
    from dataclasses import replace
    from alertx.config import Config

    candidate = dict(instance_type="g5.xlarge", instance_count=1, region="us-east-1", partial=False)
    config = Config.from_payload({"name": "lab"}, [dict(name="train", mode="hold", candidates=[candidate])])
    request = replace(config.requests[0], copied_tags=(("ManagedBy", "copied"), ("alertx:stack", "copied")))
    assert config.create_tags(request) == {'ManagedBy': 'AleRTX', 'alertx:stack': 'lab'}


@pytest.mark.parametrize("expired", [False, True])
def test_tag_limit_after_edit_or_deadline(world: World, expired: bool) -> None:
    from harness import deadline, hold_request

    held = hold_request("train", "g5.xlarge", 1, "use1-az1", tags={"team": "gpu"})
    stack_tags = {str(i): "stack" for i in range(47)}
    if expired:
        held["hold_end"] = deadline(world.now)
    world.configure(requests=[held], extra_tags=stack_tags)
    world.run_cycle()
    if expired:
        assert [alert.kind for alert in world.alerts()] == ["deadline_passed"]
        return
    assert [alert.kind for alert in world.alerts()] == ["tag_limit"]
    held["search_schedule"] = dict(timezone="UTC", days=["MON"], slots=["00:00-00:01"])
    world.configure(requests=[held], extra_tags=stack_tags)
    world.run_cycle()
    held.pop("tags")
    world.configure(requests=[held], extra_tags=stack_tags)
    world.run_cycle()
    assert "last_error" not in world.stored_request("train")
    assert world.probe_attempts == 0
    held.pop("search_schedule")
    held["tags"] = {"team": "gpu"}
    world.configure(requests=[held], extra_tags=stack_tags)
    world.run_cycle()
    assert [alert.kind for alert in world.alerts()] == ["tag_limit"]
