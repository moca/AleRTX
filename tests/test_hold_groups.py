"""Capacity Reservation groups (GLOSSARY): a Hold joins its Request's groups once it is
active, with only its own ARN; a join that fails or is pending keeps the Hold, sends one
Alert with the command to join by hand, and is retried each Cycle. A Hold leaves its groups
only by being cancelled: AWS removes a cancelled reservation from its groups at once.

Seam: the Cycle on the emulator, read back as the groups' members, the Alerts and the stored
state. The fault layer models what the emulator lacks (a cancelled member leaving at once).
``guard_groups`` (every test) fails a join of any other reservation and any call that
creates, deletes or leaves a user's group. Misses real IAM and real AWS timing.
"""

from __future__ import annotations

from typing import Any

import pytest
from botocore.exceptions import ClientError

from harness import World, capacity_group, group_members, hold_request, invoke, joining, request

HOLD_TYPE = "g5.xlarge"


def grouped(*groups: str, **extra: Any) -> dict[str, Any]:
    return request("train", "hold", [{"instance_type": HOLD_TYPE, "instance_count": 1,
                                      "availability_zone_ids": ["use1-az1"]}], groups=list(groups), **extra)


def hold_arn(world: World) -> str:
    [hold] = [r for r in world.reservations() if r["InstanceType"] == HOLD_TYPE]
    return str(hold["CapacityReservationArn"])


def stored_hold(world: World) -> dict[str, Any]:
    return dict(world.stored_request(f"train/{HOLD_TYPE}@us-east-1")["hold"])


def meant(world: World, name: str, hold_id: str | None = None) -> Any:
    """As the port's join of the Hold ``hold_id`` (default: the one stored) of the Candidate
    ``name`` means it: what ``guard_groups`` binds each GroupResources to."""
    key = world.keys.get(name, name)
    return joining(key, hold_id or str(world.stored_request(name)["hold"]["reservation_id"]))


def joins(world: World) -> list[dict[str, Any]]:
    """Every GroupResources the stack sent, with its parameters."""
    return [c.params for c in world.group_calls if c.operation == "GroupResources"]


def answer_join(world: World, outcome: str, *, cycles: list[int]) -> None:
    """Make AWS answer each GroupResources ``outcome`` ("Failed" or "Pending") in these
    cycles, without the resource joining."""
    sent: list[str] = []

    def answer(response: dict[str, Any]) -> None:
        arn = sent.pop()
        response.update(Succeeded=[], Failed=[], Pending=[])
        if outcome == "Failed":
            response["Failed"] = [{"ResourceArn": arn, "ErrorCode": "InternalError", "ErrorMessage": "Scripted failure"}]
        else:
            response["Pending"] = [{"ResourceArn": arn}]

    world.faults.before_call("GroupResources", lambda params: sent.extend(params["ResourceArns"]), cycles=cycles)
    world.faults.no_op("GroupResources", cycles=cycles)
    world.faults.edit_response("GroupResources", answer, cycles=cycles)


def test_an_active_hold_joins_each_of_its_requests_groups_with_only_its_own_arn(
    world: World, holds_in_use: None
) -> None:
    pool = capacity_group("pool")
    other = capacity_group("other")
    world.configure(requests=[grouped("pool", other)])

    world.run_cycle()

    arn = hold_arn(world)
    assert group_members("pool") == [arn] and group_members(other) == [arn]
    assert joins(world) == [{"Group": pool, "ResourceArns": [arn]}, {"Group": other, "ResourceArns": [arn]}]
    assert [a.kind for a in world.alerts()] == ["hold"]
    assert stored_hold(world)["joined"] == ["pool", other]
    world.run_cycle()
    assert len(joins(world)) == 2  # joined once: never again
    assert world.alerts() == []


def test_a_hold_still_provisioning_joins_nothing_until_it_is_active(world: World, holds_in_use: None) -> None:
    capacity_group("pool")
    world.configure(requests=[grouped("pool")])
    world.faults.report_state("CreateCapacityReservation", ["pending"], cycles=[0])
    world.faults.report_state("DescribeReservationState", ["pending"] * 3, cycles=[0])

    world.run_cycle()

    assert joins(world) == [] and group_members("pool") == []


def test_a_hold_whose_provisioning_read_was_cut_short_is_saved_before_it_joins(
    world: World, holds_in_use: None
) -> None:
    capacity_group("pool")
    world.configure(requests=[grouped("pool")])
    world.faults.report_state("CreateCapacityReservation", ["pending"], cycles=[0])
    world.faults.error("DescribeReservationState", "InternalError", cycles=[0])
    world.run_cycle()  # its Pending release saved, provisioning; its read failed
    assert joins(world) == []

    world.run_cycle()  # read active: the Hold, saved before its join (the guard reads the table)

    assert group_members("pool") == [hold_arn(world)]
    assert stored_hold(world)["joined"] == ["pool"] and world.probe_attempts == 1


def test_a_hold_a_lost_create_reply_left_is_saved_before_it_joins(world: World, holds_in_use: None) -> None:
    capacity_group("pool")
    world.configure(requests=[grouped("pool")])
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    world.run_cycle()  # created; the Cycle never hears so: only its intent is saved
    assert joins(world) == []

    world.run_cycle()  # the replay finds it: the Hold, saved before its join (the guard reads the table)

    assert group_members("pool") == [hold_arn(world)]
    assert stored_hold(world)["joined"] == ["pool"] and world.probe_attempts == 2


@pytest.mark.parametrize("outcome", ["Failed", "Pending"])
def test_a_join_not_done_keeps_the_hold_alerts_once_with_the_command_and_retries_each_cycle(
    world: World, holds_in_use: None, outcome: str
) -> None:
    capacity_group("pool")
    world.configure(requests=[grouped("pool")])
    answer_join(world, outcome, cycles=[0, 1, 2])

    world.run_cycle()
    world.run_cycle()
    world.run_cycle()

    arn = hold_arn(world)
    kinds = [a.kind for a in world.alerts()]
    assert kinds == ["hold", "group_join_failed"]
    assert len(joins(world)) == 3 and world.probe_attempts == 1  # retried; never a second Hold
    assert [r["State"] for r in world.reservations()] == ["active"]
    assert group_members("pool") == []
    world.run_cycle()  # AWS answers Succeeded again
    assert group_members("pool") == [arn]
    assert world.alerts() == [] and world.probe_attempts == 1
    assert "join_error" not in stored_hold(world) and stored_hold(world)["joined"] == ["pool"]
    assert "last_error" not in world.stored_request(f"train/{HOLD_TYPE}@us-east-1")


def test_a_join_failed_alert_gives_the_exact_command(world: World, holds_in_use: None) -> None:
    capacity_group("pool")
    world.configure(requests=[grouped("pool")])
    answer_join(world, "Failed", cycles=[0])

    world.run_cycle()

    [alert] = [a for a in world.alerts() if a.kind == "group_join_failed"]
    assert (
        f"aws resource-groups group-resources --group=pool --resource-arns {hold_arn(world)} --region us-east-1"
        in alert.message
    )
    assert "Scripted failure" in alert.message
    assert "Scripted failure" in world.stored_request(f"train/{HOLD_TYPE}@us-east-1")["last_error"]


def test_a_group_named_with_a_leading_hyphen_gets_a_command_the_aws_cli_parses(stack: World, holds_in_use: None) -> None:
    from test_status import status

    capacity_group("-pool")
    stack.write_document({"requests": [grouped("-pool")]})
    answer_join(stack, "Failed", cycles=[0])
    stack.run_cycle()
    arn = hold_arn(stack)
    command = f"aws resource-groups group-resources --group=-pool --resource-arns {arn} --region us-east-1"

    [alert] = [a for a in stack.alerts() if a.kind == "group_join_failed"]
    [hold] = status(stack)["holds"]

    assert command in alert.message  # `--group -pool` would read -pool as an option, not a value
    assert hold["groups"] == [{"group": "-pool", "joined": False, "command": command}]


def test_a_stored_request_naming_a_group_by_name_and_arn_joins_it_once_and_both_count_joined(
    world: World, holds_in_use: None
) -> None:
    pool = capacity_group("pool")
    world.configure(requests=[grouped("pool", pool)])  # saved before the CLI refused aliases

    world.run_cycle()

    assert group_members("pool") == [hold_arn(world)]
    assert len(joins(world)) == 1
    assert stored_hold(world)["joined"] == ["pool", pool]
    assert [a.kind for a in world.alerts()] == ["hold"]


def test_a_missing_group_is_a_readable_error_and_one_alert_and_the_hold_is_kept(
    world: World, holds_in_use: None
) -> None:
    world.configure(requests=[grouped("gone")])

    world.run_cycle()
    world.run_cycle()

    kinds = [a.kind for a in world.alerts()]
    assert kinds == ["hold", "group_join_failed"]
    stored = world.stored_request(f"train/{HOLD_TYPE}@us-east-1")
    assert stored["last_error"] == (
        "Hold of Request 'train' did not join Capacity Reservation group 'gone': "
        "no such group in us-east-1"
    )
    assert [r["State"] for r in world.reservations()] == ["active"]
    assert joins(world) == []  # GetGroup found nothing to join
    capacity_group("gone")  # the user creates it: the next Cycle joins it
    world.run_cycle()
    assert group_members("gone") == [hold_arn(world)]
    assert world.alerts() == []


def test_a_hold_joins_the_groups_its_request_had_when_it_was_created(world: World, holds_in_use: None) -> None:
    capacity_group("pool")
    capacity_group("later")
    world.configure(requests=[grouped("pool")])
    answer_join(world, "Pending", cycles=[0])
    world.run_cycle()

    world.configure(requests=[grouped("later")])
    world.run_cycle()

    assert group_members("pool") == [hold_arn(world)] and group_members("later") == []


def test_a_notify_probe_joins_no_group(world: World) -> None:
    capacity_group("pool")
    world.configure(requests=[])
    world.write_document({"requests": [  # as by hand: no CLI or settings Lambda check
        request("watch", "notify", [{"instance_type": HOLD_TYPE, "instance_count": 1,
                                     "availability_zone_ids": ["use1-az1"]}], groups=["pool"]),
    ]})

    world.run_cycle()

    assert world.group_calls == [] and group_members("pool") == []


def test_a_hold_past_its_end_is_cancelled_not_joined_and_leaves_its_groups(world: World, holds_in_use: None) -> None:
    capacity_group("pool")
    world.configure(requests=[grouped("pool", hold_end={"kind": "duration", "hours": 0.05, "deadline": None})])
    world.run_cycle()
    arn = hold_arn(world)
    assert group_members("pool") == [arn]

    world.run_cycle()

    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert group_members("pool") == []
    assert len(joins(world)) == 1


@pytest.fixture
def stack(world: World, monkeypatch: pytest.MonkeyPatch) -> World:
    """The settings Lambda's environment, as terraform/settings.tf sets it, on the World's tables."""
    monkeypatch.setenv("ALERTX_STACK", world.name)
    monkeypatch.setenv("ALERTX_CONFIG_TABLE", world.config_table_name)
    monkeypatch.setenv("ALERTX_STATE_TABLE", world.table_name)
    monkeypatch.setenv("ALERTX_PROBE_FREQUENCY_MINUTES", "5")
    world.set_settings()
    return world


def test_a_released_holds_membership_is_gone_after_its_verified_cancel(stack: World, holds_in_use: None) -> None:
    capacity_group("pool")
    stack.write_document({"requests": [grouped("pool")]})
    stack.run_cycle()
    assert group_members("pool") == [hold_arn(stack)]
    before = len(stack.group_calls)

    answer = invoke("release", name="train")

    assert answer["ok"] and answer["released"] == "verified", answer
    assert [r["State"] for r in stack.reservations()] == ["cancelled"]
    assert group_members("pool") == []
    assert stack.group_calls[before:] == []  # the settings Lambda makes no group call


def test_a_released_hold_is_never_joined(stack: World, holds_in_use: None) -> None:
    capacity_group("pool")
    stack.write_document({"requests": [grouped("pool")]})
    answer_join(stack, "Pending", cycles=[0])
    stack.run_cycle()
    stack.alerts()
    before = len(joins(stack))

    assert invoke("release", name="train")["released"] == "verified"
    stack.run_cycle()
    stack.run_cycle()

    assert len(joins(stack)) == before  # the pending join stopped when the release started
    assert group_members("pool") == []
    assert [a.kind for a in stack.alerts()] == ["hold_ended"]


def test_a_verified_release_drops_the_holds_queued_join_failed_alert(stack: World, holds_in_use: None) -> None:
    capacity_group("pool")
    stack.write_document({"requests": [grouped("pool")]})
    answer_join(stack, "Pending", cycles=[0])
    stack.faults.error("Publish", "InternalError", cycles=[0])  # its Alerts stay queued
    stack.run_cycle()
    assert stack.alerts() == []

    assert invoke("release", name="train", now=stack.now)["released"] == "verified"
    stack.run_cycle()

    assert [a.kind for a in stack.alerts()] == ["hold", "hold_ended"]  # no instructions to join a cancelled one


def test_a_hold_past_its_end_with_a_pending_join_is_never_joined(world: World, holds_in_use: None) -> None:
    capacity_group("pool")
    world.configure(requests=[grouped("pool", hold_end={"kind": "duration", "hours": 0.05, "deadline": None})])
    answer_join(world, "Pending", cycles=[0])
    world.run_cycle()
    before = len(joins(world))
    world.faults.no_op("CancelCapacityReservation", cycles=[1, 2])

    world.run_cycle()  # past its end: its Cancel is sent, and doesn't take
    world.run_cycle()  # sent again: still no join

    assert [r["State"] for r in world.reservations()] == ["active"]
    assert len(joins(world)) == before and group_members("pool") == []


def test_a_hold_being_released_is_not_joined_while_its_cancel_is_unverified(stack: World, holds_in_use: None) -> None:
    capacity_group("pool")
    stack.write_document({"requests": [grouped("pool")]})
    answer_join(stack, "Pending", cycles=[0])
    stack.faults.error("Publish", "InternalError", cycles=[0])
    stack.run_cycle()
    before = len(joins(stack))
    stack.faults.no_op("CancelCapacityReservation", cycles=[99, 1])
    stack.faults.cycle = 99
    try:
        assert invoke("release", name="train", now=stack.now)["released"] != "verified"
    finally:
        stack.faults.cycle = None

    stack.run_cycle()  # the Cancel is sent again, and still doesn't take: no join

    assert [r["State"] for r in stack.reservations()] == ["active"]
    assert len(joins(stack)) == before and group_members("pool") == []
    assert "group_join_failed" not in [a.kind for a in stack.alerts()]
    from test_status import status

    [hold] = status(stack)["holds"]
    assert hold["groups"] == [{"group": "pool", "joined": False, "stopped": True}]  # no command to join it


def test_hold_groups_round_trip_through_a_hand_written_hold_request(world: World, holds_in_use: None) -> None:
    capacity_group("pool")
    world.configure(requests=[hold_request("g5", HOLD_TYPE, 1, "use1-az1", groups=["pool"])])

    world.run_cycle()

    [hold] = world.reservations()
    assert group_members("pool") == [hold["CapacityReservationArn"]]


@pytest.mark.expects_group_violations
def test_the_guard_fails_a_join_of_a_reservation_alertx_did_not_create(world: World) -> None:
    import boto3

    capacity_group("pool")
    reservation = boto3.client("ec2").create_capacity_reservation(
        InstanceType=HOLD_TYPE, InstancePlatform="Linux/UNIX", AvailabilityZoneId="use1-az1", InstanceCount=1,
    )["CapacityReservation"]

    with pytest.raises(AssertionError, match="not a Hold AleRTX created"):
        boto3.client("resource-groups").group_resources(Group="pool", ResourceArns=[reservation["CapacityReservationArn"]])
    with pytest.raises(AssertionError, match="changes a user's group"):
        boto3.client("resource-groups").delete_group(Group="pool")


def test_status_shows_each_group_joined_or_not_with_the_command_and_calls_no_group(
    stack: World, holds_in_use: None
) -> None:
    from test_status import status

    capacity_group("pool")
    stack.write_document({"requests": [grouped("pool", "gone")]})
    stack.run_cycle()
    arn = hold_arn(stack)
    before = len(stack.group_calls)

    [hold] = status(stack)["holds"]

    assert hold["groups"] == [
        {"group": "pool", "joined": True},
        {"group": "gone", "joined": False,
         "command": f"aws resource-groups group-resources --group=gone --resource-arns {arn} --region us-east-1"},
    ]
    assert hold["join_error"] == (
        "Hold of Request 'train' did not join Capacity Reservation group 'gone': no such group in us-east-1"
    )
    assert stack.group_calls[before:] == []


@pytest.mark.expects_group_violations
def test_the_guard_fails_a_join_of_anything_but_a_hold_sent_to_a_group_its_request_names(
    world: World, holds_in_use: None
) -> None:
    import boto3

    pool = capacity_group("pool")
    capacity_group("spare")
    world.configure(requests=[
        grouped("pool"),
        hold_request("other", "g6.xlarge", 1, "use1-az1"),
        request("watch", "notify", [{"instance_type": "g4dn.xlarge", "instance_count": 1,
                                     "availability_zone_ids": ["use1-az1"]}]),
    ])
    world.run_cycle()
    reservations = {r["InstanceType"]: r for r in world.reservations()}
    arns = {t: r["CapacityReservationArn"] for t, r in reservations.items()}
    groups = boto3.client("resource-groups")
    train, other = f"train/{HOLD_TYPE}@us-east-1", "other/g6.xlarge@us-east-1"
    watch = ("watch/g4dn.xlarge@us-east-1", reservations["g4dn.xlarge"]["CapacityReservationId"])

    for group, arn, (name, hold_id), why in [
        ("pool", arns["g4dn.xlarge"], watch, "not a Hold"),  # the notify Probe's
        ("pool", arns["g6.xlarge"], (other, None), "doesn't name"),  # another Request's Hold
        ("spare", arns[HOLD_TYPE], (train, None), "doesn't name"),  # the right Hold, the wrong group
        (pool, arns[HOLD_TYPE], (train, None), None),  # its own group, by ARN: allowed
    ]:
        with world.calling(), meant(world, name, hold_id):
            if why is None:
                groups.group_resources(Group=group, ResourceArns=[arn])
            else:
                with pytest.raises(AssertionError, match=why):
                    groups.group_resources(Group=group, ResourceArns=[arn])
    with pytest.raises(AssertionError, match="outside any stack's Cycle"):  # e.g. the settings Lambda's
        groups.group_resources(Group=pool, ResourceArns=[arns[HOLD_TYPE]])


def test_a_join_whose_reply_was_lost_is_found_a_member_and_recorded_joined(world: World, holds_in_use: None) -> None:
    capacity_group("pool")
    world.configure(requests=[grouped("pool")])
    world.faults.reply_lost("GroupResources", cycles=[0])  # it joins; the Cycle never hears so

    world.run_cycle()
    world.run_cycle()

    assert group_members("pool") == [hold_arn(world)]
    assert stored_hold(world)["joined"] == ["pool"]
    assert [a.kind for a in world.alerts()] == ["hold"]  # never "group_join_failed"
    assert len(joins(world)) == 1  # a member is never sent again


def test_a_join_whose_save_failed_is_found_a_member_next_cycle_and_not_sent_again(
    world: World, holds_in_use: None
) -> None:
    capacity_group("pool")
    world.configure(requests=[grouped("pool")])

    def fail_joined_saves(params: dict[str, Any]) -> None:
        if "joined" in params["Item"].get("hold", {}).get("M", {}):
            raise ClientError({"Error": {"Code": "ValidationException", "Message": "Scripted."}}, "PutItem")

    world.faults.before_call("PutItem", fail_joined_saves, cycles=[0])
    world.run_cycle()
    assert "joined" not in stored_hold(world)  # the join landed; its record didn't

    world.run_cycle()

    assert stored_hold(world)["joined"] == ["pool"]
    assert len(joins(world)) == 1
    assert "group_join_failed" not in [a.kind for a in world.alerts()]


def test_a_queued_alert_of_a_kind_this_build_doesnt_know_is_skipped_and_logged_not_raised(
    world: World, holds_in_use: None, caplog: pytest.LogCaptureFixture
) -> None:
    capacity_group("pool")
    world.configure(requests=[grouped("pool", hold_end={"kind": "duration", "hours": 0.05, "deadline": None})])
    world.faults.error("Publish", "InternalError", cycles=[0])
    world.run_cycle()  # the Hold, its "hold" Alert queued: SNS failed
    dynamodb = world._dynamodb
    key = {"pk": {"S": world.pk(f"train/{HOLD_TYPE}@us-east-1")}}
    item = dynamodb.get_item(TableName=world.table_name, Key=key, ConsistentRead=True)["Item"]
    [queued] = item["pending_alerts"]["L"]
    later = {"M": {**queued["M"], "kind": {"S": "a_kind_from_a_later_build"}}}
    item["pending_alerts"] = {"L": [later, queued]}
    dynamodb.put_item(TableName=world.table_name, Item=item)

    world.run_cycle()  # past its end: cancelled, and the known Alert sent

    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert [a.kind for a in world.alerts()] == ["hold", "hold_ended"]
    assert "a_kind_from_a_later_build" in caplog.text


def test_a_definite_join_failure_is_kept_when_a_later_groups_read_times_out_and_that_group_is_tried_again(
    world: World, holds_in_use: None
) -> None:
    capacity_group("pool")
    world.configure(requests=[grouped("gone", "pool")])
    world.faults.error("ListGroupResources", "ThrottlingException", cycles=[0],
                       when=lambda params: params["Group"].endswith("/pool"))

    world.run_cycle()

    stored = world.stored_request(f"train/{HOLD_TYPE}@us-east-1")
    assert "'gone': no such group in us-east-1" in stored["hold"]["join_error"]
    assert "'pool' not read" in stored["last_error"] and "'gone'" in stored["last_error"]
    assert [a.kind for a in world.alerts()] == ["hold", "group_join_failed"]

    world.run_cycle()

    assert stored_hold(world)["joined"] == ["pool"]
    assert "'pool'" not in world.stored_request(f"train/{HOLD_TYPE}@us-east-1")["last_error"]
    assert world.alerts() == []  # one Alert for 'gone', once


def test_a_join_never_spends_the_budget_its_save_needs(
    world: World, holds_in_use: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from alertx import engine

    capacity_group("first")
    capacity_group("second")
    world.configure(requests=[grouped("first", "second")])
    world.run_cycle()  # the Hold, joined to both: its next Cycles only read it
    budget, call = 3.0, 0.4
    monkeypatch.setattr(engine, "REQUEST_BUDGET_SECONDS", budget)
    monkeypatch.setattr(engine, "CALL_SECONDS", call)
    world._dynamodb.update_item(  # as if both joins had been lost
        TableName=world.table_name, Key={"pk": {"S": world.pk(f"train/{HOLD_TYPE}@us-east-1")}},
        UpdateExpression="REMOVE #h.joined", ExpressionAttributeNames={"#h": "hold"},
    )

    def slow(params: dict[str, Any]) -> None:
        if params["Group"].endswith("/first"):
            time.sleep(budget - 3 * call)  # what is left is less than a read and its save

    world.faults.before_call("ListGroupResources", slow, cycles=[world.cycle])
    world.run_cycle()

    stored = world.stored_request(f"train/{HOLD_TYPE}@us-east-1")
    assert stored["hold"]["joined"] == ["first"]
    assert "'second' not read" in stored["last_error"]


def test_the_resource_groups_client_is_made_on_the_invocation_thread(
    world: World, holds_in_use: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from threading import current_thread, main_thread

    import boto3.session

    capacity_group("pool")
    world.configure(requests=[grouped("pool")])
    client, built = boto3.session.Session.client, []

    def capture(session: Any, service: str, **kwargs: Any) -> Any:
        built.append((service, current_thread() is main_thread()))
        return client(session, service, **kwargs)

    monkeypatch.setattr(boto3.session.Session, "client", capture)
    world.run_cycle()

    # Only the engine's: the harness's guard reads EC2 and the state as each join is sent.
    assert [on_main for service, on_main in built if service == "resource-groups"] == [True]
    assert group_members("pool") == [hold_arn(world)]


def test_a_failing_resource_groups_client_never_stops_ec2_work_in_its_region(
    world: World, holds_in_use: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from alertx import handler

    capacity_group("pool")
    world.configure(requests=[
        grouped("pool", hold_end={"kind": "duration", "hours": 0.05, "deadline": None}),
        request("watch", "notify", [{"instance_type": "g4dn.xlarge", "instance_count": 1,
                                     "availability_zone_ids": ["use1-az1"]}]),
    ])
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=[0])
    world.run_cycle()  # the Hold, joined; the notify Request finds nothing
    world.alerts()
    client = handler._client

    def failing(session: Any, service: str, region: str | None = None, **kwargs: Any) -> Any:
        if service == "resource-groups":
            raise RuntimeError("Scripted resource-groups client failure")
        return client(session, service, region, **kwargs)

    failing.cache_clear = client.cache_clear  # type: ignore[attr-defined]  # as conftest's teardown expects
    monkeypatch.setattr(handler, "_client", failing)
    world.run_cycle()  # past the Hold's end: its Cancel is sent; the notify Request probes

    assert [r["State"] for r in world.reservations() if r["InstanceType"] == HOLD_TYPE] == ["cancelled"]
    assert sorted(a.kind for a in world.alerts()) == ["available", "hold_ended"]


@pytest.mark.expects_group_violations
def test_the_guard_fails_another_stacks_hold_in_this_stacks_cycle_even_for_the_same_pool(
    world: World, faults: Any, holds_in_use: None
) -> None:
    import boto3

    capacity_group("pool")
    world.configure(requests=[grouped("pool")])
    other = World(faults, name="other")
    other.configure(requests=[grouped("pool")])
    world.run_cycle()
    other.run_cycle()  # both stacks hold, and both Holds are in the same pool
    mine, theirs = (str(world.stored_request(f"train/{HOLD_TYPE}@us-east-1")["hold"]["reservation_id"]),
                    str(other.stored_request(f"train/{HOLD_TYPE}@us-east-1")["hold"]["reservation_id"]))
    arns = {r["CapacityReservationId"]: r["CapacityReservationArn"] for r in world.reservations()}
    assert sorted(group_members("pool")) == sorted(arns.values())
    groups = boto3.client("resource-groups")

    train = f"train/{HOLD_TYPE}@us-east-1"
    with world.calling():
        with meant(world, train, theirs), pytest.raises(AssertionError, match="not a Hold stack 'alertx' stores"):
            groups.group_resources(Group="pool", ResourceArns=[arns[theirs]])
        with meant(world, train):
            groups.group_resources(Group="pool", ResourceArns=[arns[mine]])
    with other.calling(), meant(other, train, mine):
        with pytest.raises(AssertionError, match="not a Hold stack 'other' stores"):
            groups.group_resources(Group="pool", ResourceArns=[arns[mine]])


@pytest.mark.expects_group_violations
def test_the_guard_compares_the_whole_group_arn_not_its_name(world: World, holds_in_use: None) -> None:
    import boto3

    pool = capacity_group("pool")
    elsewhere = capacity_group("pool", region="us-west-2")
    world.configure(requests=[grouped("pool")])
    world.run_cycle()
    arn = hold_arn(world)
    groups = boto3.client("resource-groups")
    foreign = pool.replace(":000000000000:", ":111111111111:")
    assert foreign != pool

    with world.calling(), meant(world, f"train/{HOLD_TYPE}@us-east-1"):
        for group in (elsewhere, foreign):  # the same name: another region's, another account's
            with pytest.raises(AssertionError, match="doesn't name"):
                groups.group_resources(Group=group, ResourceArns=[arn])
        groups.group_resources(Group=pool, ResourceArns=[arn])


def test_two_holds_of_one_stack_in_the_same_pool_both_join(world: World, holds_in_use: None) -> None:
    capacity_group("pool")
    world.configure(requests=[
        grouped("pool"),
        request("infer", "hold", [{"instance_type": "g6.xlarge", "instance_count": 1,
                                   "availability_zone_ids": ["use1-az1"]}], groups=["pool"]),
    ])

    world.run_cycle()

    assert sorted(group_members("pool")) == sorted(r["CapacityReservationArn"] for r in world.reservations())


@pytest.mark.expects_group_violations
def test_the_guard_fails_a_join_that_sends_another_requests_hold_of_the_same_stack_and_pool(
    world: World, holds_in_use: None, groups_guarded: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from alertx.aws import Boto3Aws

    capacity_group("pool")
    world.configure(requests=[
        grouped("pool"),
        request("infer", "hold", [{"instance_type": "g6.xlarge", "instance_count": 1,
                                   "availability_zone_ids": ["use1-az1"]}], groups=["pool"]),
    ])
    answer_join(world, "Pending", cycles=[0])
    world.run_cycle()
    assert group_members("pool") == []
    train = str(stored_hold(world)["reservation_id"])
    infer = str(world.stored_request("infer/g6.xlarge@us-east-1")["hold"]["reservation_id"])
    arns = {r["CapacityReservationId"]: r["CapacityReservationArn"] for r in world.reservations()}
    real = Boto3Aws.reservation_arn

    def swapped(aws: Boto3Aws, region: str, reservation_id: str) -> str:
        if reservation_id == infer:
            raise RuntimeError("Scripted: infer's ARN unreadable")
        return arns[infer] if reservation_id == train else real(aws, region, reservation_id)

    monkeypatch.setattr(Boto3Aws, "reservation_arn", swapped)  # train's join sends infer's ARN
    world.run_cycle()

    assert len(groups_guarded) == 1 and f"not the Hold {train}" in groups_guarded[0], groups_guarded
    assert group_members("pool") == []
    assert "joined" not in stored_hold(world)


def paged_membership(world: World, *, cycles: list[int], slow: float = 0.0) -> None:
    """Make AWS answer each ListGroupResources in two pages in these cycles: the first empty,
    with a NextToken (after ``slow`` seconds), the second the group's members."""
    import time

    paged: list[bool] = []

    def first_or_second(params: dict[str, Any]) -> None:
        paged.append("NextToken" in params)
        if params.pop("NextToken", None) is None:
            time.sleep(slow)

    def page(response: dict[str, Any]) -> None:
        if not paged.pop():
            response.update(Resources=[], ResourceIdentifiers=[], NextToken="page-2")

    world.faults.before_call("ListGroupResources", first_or_second, cycles=cycles)
    world.faults.edit_response("ListGroupResources", page, cycles=cycles)


def forget_joins(world: World) -> None:
    world._dynamodb.update_item(  # as if its joins had been lost
        TableName=world.table_name, Key={"pk": {"S": world.pk(f"train/{HOLD_TYPE}@us-east-1")}},
        UpdateExpression="REMOVE #h.joined", ExpressionAttributeNames={"#h": "hold"},
    )


def test_a_member_found_on_a_later_membership_page_is_joined_and_not_sent_again(
    world: World, holds_in_use: None
) -> None:
    capacity_group("pool")
    world.configure(requests=[grouped("pool")])
    world.run_cycle()
    forget_joins(world)
    paged_membership(world, cycles=[1])

    world.run_cycle()

    assert stored_hold(world)["joined"] == ["pool"] and len(joins(world)) == 1
    assert [c.params.get("NextToken") for c in world.group_calls if c.operation == "ListGroupResources"][-2:] == [
        None, "page-2"]


def test_a_membership_page_never_starts_past_its_admission_and_the_group_is_unknown(
    world: World, holds_in_use: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from alertx import engine

    capacity_group("pool")
    world.configure(requests=[grouped("pool")])
    world.run_cycle()
    budget, call = 3.0, 0.4
    monkeypatch.setattr(engine, "REQUEST_BUDGET_SECONDS", budget)
    monkeypatch.setattr(engine, "CALL_SECONDS", call)
    forget_joins(world)
    paged_membership(world, cycles=[1], slow=budget - 3 * call)  # what is left can't admit page 2
    before = len(world.group_calls)

    world.run_cycle()

    lists = [c for c in world.group_calls[before:] if c.operation == "ListGroupResources"]
    assert [c.params.get("NextToken") for c in lists] == [None]  # page 2 was never sent
    stored = world.stored_request(f"train/{HOLD_TYPE}@us-east-1")
    assert "joined" not in stored["hold"] and "join_error" not in stored["hold"]  # unknown, not "not a member"
    assert "'pool' not read" in stored["last_error"]
    assert len(joins(world)) == 1
    world.run_cycle()  # tried again, with the budget: a member
    assert stored_hold(world)["joined"] == ["pool"] and len(joins(world)) == 1


def test_release_discovery_builds_a_join_command_from_the_describe_it_admitted_never_an_identity_read(
    stack: World, holds_in_use: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from botocore.client import BaseClient
    from test_release import RELEASE_CYCLE
    from test_settings_lambda import invoke

    capacity_group("pool")
    stack.write_document({"requests": [grouped("pool")]})
    answer_join(stack, "Failed", cycles=[0])
    stack.run_cycle()
    sent: list[str] = []
    send = BaseClient._make_api_call

    def recorded(client: Any, operation: str, params: dict[str, Any]) -> Any:
        sent.append(f"{client.meta.service_model.service_name}:{operation}")
        return send(client, operation, params)

    monkeypatch.setattr(BaseClient, "_make_api_call", recorded)
    stack.faults.cycle = RELEASE_CYCLE
    try:
        [hold] = invoke("release", name="train", preview=True)["holds"]
    finally:
        stack.faults.cycle = None

    assert hold["groups"] == [{"group": "pool", "joined": False,
                               "command": f"aws resource-groups group-resources --group=pool --resource-arns "
                                          f"{hold_arn(stack)} --region us-east-1"}]
    assert "sts:GetCallerIdentity" not in sent  # after the admitted describe: unadmitted (ADR 0002)


def test_a_throttled_membership_read_between_two_failed_joins_sends_no_second_alert(
    world: World, holds_in_use: None
) -> None:
    capacity_group("pool")
    world.configure(requests=[grouped("pool")])
    answer_join(world, "Failed", cycles=[0, 2])
    world.faults.error("ListGroupResources", "ThrottlingException", cycles=[1])

    world.run_cycle()  # fails: its Alert
    world.run_cycle()  # unknown: no Alert, and the latch stays
    world.run_cycle()  # fails again: the same unresolved Hold, no second Alert

    assert [a.kind for a in world.alerts()].count("group_join_failed") == 1
    assert stored_hold(world)["join_alerted"] is True


def test_a_queued_join_failed_alert_is_dropped_once_the_hold_joins(world: World, holds_in_use: None) -> None:
    capacity_group("pool")
    world.configure(requests=[grouped("pool")])
    answer_join(world, "Pending", cycles=[0])
    world.faults.error("Publish", "InternalError", cycles=[0])
    world.run_cycle()  # pending, not a member: its Alert queued, SNS down
    assert [a["kind"] for a in world.stored_request(f"train/{HOLD_TYPE}@us-east-1")["pending_alerts"]] == [
        "hold", "group_join_failed"]

    world.run_cycle()  # a member now (the join landed): its instructions would be wrong

    assert stored_hold(world)["joined"] == ["pool"]
    assert [a.kind for a in world.alerts()] == ["hold"]


def test_a_group_saved_by_name_and_arn_gets_one_join_per_cycle_and_its_result_counts_for_both(
    world: World, holds_in_use: None
) -> None:
    pool = capacity_group("pool")
    world.configure(requests=[grouped("pool", pool)])  # saved before the CLI refused aliases
    answer_join(world, "Pending", cycles=[0])

    world.run_cycle()

    assert len(joins(world)) == 1  # one write to the one group, not one per alias
    hold = stored_hold(world)
    assert "joined" not in hold and hold["join_error"].count("Pending") <= 1
    world.run_cycle()
    assert stored_hold(world)["joined"] == ["pool", pool] and len(joins(world)) == 2


@pytest.mark.parametrize("state", ["cancelled", "expired", "failed"])
def test_status_offers_no_join_command_for_a_reservation_ec2_reads_ended(
    stack: World, holds_in_use: None, state: str
) -> None:
    from test_release import RELEASE_CYCLE
    from test_status import status

    capacity_group("pool")
    stack.write_document({"requests": [grouped("pool")]})
    answer_join(stack, "Failed", cycles=[0])
    stack.run_cycle()
    stack.faults.report_state("DescribeReservationState", [state], cycles=[RELEASE_CYCLE])  # ended by hand since

    [hold] = status(stack)["holds"]

    assert hold["state"] == state
    assert hold["groups"] == [{"group": "pool", "joined": False, "stopped": True}]


def test_queued_join_commands_reflect_partial_reconciliation(world: World, holds_in_use: None) -> None:
    capacity_group("first")
    world.configure(requests=[grouped("first", "missing")])
    answer_join(world, "Pending", cycles=[0])
    world.faults.error("Publish", "InternalError", cycles=[0])
    world.run_cycle()
    world.run_cycle()
    [alert] = [alert for alert in world.alerts() if alert.kind == "group_join_failed"]
    assert "--group=missing" in alert.message
    assert "--group=first" not in alert.message


def test_initial_reservation_arn_read_leaves_time_to_save(
    world: World, holds_in_use: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from alertx import engine
    from alertx.aws import Boto3Aws

    capacity_group("pool")
    world.configure(requests=[grouped("pool")])
    answer_join(world, "Pending", cycles=[0])
    world.run_cycle()
    calls = []
    original = Boto3Aws.reservation_arn

    def observed(self: Boto3Aws, region: str, reservation_id: str) -> str:
        calls.append(reservation_id)
        return original(self, region, reservation_id)

    monkeypatch.setattr(Boto3Aws, "reservation_arn", observed)
    monkeypatch.setattr(engine, "REQUEST_BUDGET_SECONDS", 4.0)
    monkeypatch.setattr(engine, "CALL_SECONDS", 0.7)
    elapsed = [0.0]
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))
    world.faults.before_call("DescribeCapacityReservations", lambda _: elapsed.__setitem__(0, 2.25), cycles=[1])
    world.run_cycle()
    assert calls == []
    assert "ARN could not be read" in stored_hold(world)["join_unknown"]
