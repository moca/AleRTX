"""``release``: the settings Lambda ends a Hold now, through the engine's own Hold end under
the Request's Lease (docs/adr/0013-release-cancels-through-the-settings-lambda.md), run
in-process against the emulator as the CLI invokes it."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import boto3
import pytest
from harness import World, guard_reference, invoke, request


TRAINING = request("training", "hold", candidates=[{"instance_type": "g4dn.xlarge", "instance_count": 1}])


@pytest.fixture
def stack(world: World, monkeypatch: pytest.MonkeyPatch) -> World:
    """The settings Lambda's environment, as terraform/settings.tf sets it, on the World's tables."""
    monkeypatch.setenv("ALERTX_STACK", world.name)
    monkeypatch.setenv("ALERTX_CONFIG_TABLE", world.config_table_name)
    monkeypatch.setenv("ALERTX_STATE_TABLE", world.table_name)
    monkeypatch.setenv("ALERTX_PROBE_FREQUENCY_MINUTES", "5")
    world.set_settings()
    return world


@pytest.fixture
def cancels(stack: World) -> list[str]:
    """The reservation ID of every Cancel anyone sends from now on: the settings Lambda's and
    the Cycle's."""
    sent: list[str] = []

    def record(params: dict[str, Any], **_: Any) -> None:
        sent.append(params["CapacityReservationId"])

    boto3.DEFAULT_SESSION.events.register("provide-client-params.ec2.CancelCapacityReservation", record)
    return sent


RELEASE_CYCLE = 99
"""The fault layer's cycle number for an invocation of the settings Lambda (``released``)."""


def released(world: World, **fields: Any) -> dict[str, Any]:
    """``release``, invoked at the World's time, with the faults scripted for ``RELEASE_CYCLE``."""
    world.faults.cycle = RELEASE_CYCLE
    try:
        return invoke("release", now=world.now, **fields)
    finally:
        world.faults.cycle = None


def held(world: World, raw: dict[str, Any] = TRAINING) -> str:
    """Add ``raw`` and run the Cycle that holds it: its reservation ID."""
    assert invoke("add", request=raw)["ok"]
    world.run_cycle()
    [hold] = [a for a in world.alerts() if a.kind == "hold"]
    [reservation] = [r for r in world.reservations() if r["State"] == "active"]
    return str(reservation["CapacityReservationId"])


def test_release_cancels_the_hold_verifies_it_and_sends_its_alert_once(stack: World, cancels: list[str]) -> None:
    reservation = held(stack)

    answer = invoke("release", name="training", reservation=reservation)

    assert answer["ok"] is True and answer["released"] == "verified", answer
    assert [r["State"] for r in stack.reservations()] == ["cancelled"]
    [ended] = stack.alerts()
    assert ended.kind == "hold_ended"
    assert "you released it with alertx release" in ended.message
    assert "hold" not in stack.stored_request("training~1/g4dn.xlarge@us-east-1")
    stack.run_cycle()
    assert stack.alerts() == []
    assert cancels == [reservation]


def test_a_second_release_finds_nothing_to_release(stack: World, cancels: list[str]) -> None:
    reservation = held(stack)
    assert invoke("release", name="training")["released"] == "verified"
    stack.alerts()

    assert invoke("release", name="training") == {"api": 1, "ok": True, "holds": []}
    assert invoke("release", reservation=reservation) == {"api": 1, "ok": True, "holds": []}
    assert cancels == [reservation]
    assert stack.alerts() == []


def test_a_reservation_without_this_stacks_tag_is_refused_and_never_cancelled(
    stack: World, cancels: list[str]
) -> None:
    reservation = held(stack)
    boto3.client("ec2").delete_tags(Resources=[reservation], Tags=[{"Key": "alertx:stack"}])

    [preview] = invoke("release", name="training", preview=True)["holds"]
    answer = invoke("release", name="training")

    assert preview["this_stack"] is False
    assert answer == {"api": 1, "ok": False, "errors": [
        f"{reservation} doesn't carry this stack's tag alertx:stack=alertx: AleRTX only releases its own Holds. "
        "Nothing was cancelled.",
    ]}
    assert cancels == []
    assert [r["State"] for r in stack.reservations()] == ["active"]
    assert "released_at" not in stack.stored_request("training~1/g4dn.xlarge@us-east-1")["hold"]


def test_a_removed_requests_hold_is_released_by_its_name_and_its_state_retired(stack: World) -> None:
    reservation = held(stack)
    assert invoke("rm", name="training", based_on=1)["ok"]

    [hold] = invoke("release", name="training", preview=True)["holds"]
    answer = invoke("release", name="training")

    assert (hold["reservation"], hold["current"], hold["request_id"]) == (reservation, False, 1)
    assert answer["released"] == "verified"
    assert [a.kind for a in stack.alerts() if a.kind != "requests_changed"] == ["hold_ended"]
    assert stack.is_retired("training~1/g4dn.xlarge@us-east-1")


def test_a_removed_hold_is_still_found_once_a_manual_write_cleared_the_removed_memory(stack: World) -> None:
    reservation = held(stack)
    assert invoke("rm", name="training", based_on=1)["ok"]
    stack.config_version = 2
    stack.write_document({"requests": []})  # as a manual write does: no removed, no removed_keys

    answer = invoke("release", name="training")

    assert answer["released"] == "verified"
    assert [h["reservation"] for h in answer["holds"]] == [reservation]


def two_generations(world: World) -> tuple[str, str]:
    """A Hold of ``training`` removed, and another of the same name added since: the earlier
    reservation, and the later one."""
    first = held(world)
    assert invoke("rm", name="training", based_on=1)["ok"]
    assert invoke("add", request=TRAINING, confirm_version=2)["ok"]
    world.run_cycle()
    [later] = [r["CapacityReservationId"] for r in world.reservations() if r["CapacityReservationId"] != first]
    world.alerts()
    return first, later


def test_two_generations_holding_are_both_listed_and_neither_is_released_by_name(
    stack: World, cancels: list[str]
) -> None:
    first, later = two_generations(stack)

    answer = invoke("release", name="training")

    assert "released" not in answer
    assert [(h["reservation"], h["current"], h["request_id"]) for h in answer["holds"]] == [
        (later, True, 3), (first, False, 1),
    ]
    assert cancels == []


def test_two_generations_release_the_one_reservation_named(stack: World, cancels: list[str]) -> None:
    first, later = two_generations(stack)

    answer = invoke("release", name="training", reservation=first)

    assert answer["released"] == "verified"
    assert cancels == [first]
    assert {r["CapacityReservationId"]: r["State"] for r in stack.reservations()} == {
        first: "cancelled", later: "active",
    }
    assert [h["reservation"] for h in invoke("release", name="training", preview=True)["holds"]] == [later]


def test_a_second_hold_since_the_preview_refuses_a_release_by_name(stack: World, cancels: list[str]) -> None:
    first = held(stack)
    [preview] = invoke("release", name="training", preview=True)["holds"]
    assert invoke("rm", name="training", based_on=1)["ok"]
    assert invoke("add", request=TRAINING, confirm_version=2)["ok"]
    stack.run_cycle()
    [later] = [r["CapacityReservationId"] for r in stack.reservations() if r["CapacityReservationId"] != first]

    answer = invoke("release", name="training", expected_reservation=preview["reservation"])

    assert "released" not in answer and answer["changed"] is True, answer
    assert [h["reservation"] for h in answer["holds"]] == [later, first]
    assert cancels == []


def test_another_hold_than_the_previewed_one_refuses_a_release_by_name(stack: World, cancels: list[str]) -> None:
    first, later = two_generations(stack)
    assert invoke("release", reservation=first)["released"] == "verified"

    answer = invoke("release", name="training", expected_reservation=first)

    assert "released" not in answer and answer["changed"] is True, answer
    assert [h["reservation"] for h in answer["holds"]] == [later]
    assert cancels == [first]
    assert states_of(stack) == {first: "cancelled", later: "active"}


@pytest.mark.parametrize("op", ["release", "status"])
def test_a_field_the_op_doesnt_know_is_refused_and_nothing_is_cancelled(
    stack: World, cancels: list[str], op: str
) -> None:
    # A field a later CLI adds for safety is never ignored by an earlier settings Lambda.
    reservation = held(stack)

    known = {"name": "training", "expected_reservation": reservation} if op == "release" else {"brief": True}
    answer = invoke(op, **known, expected_generation=1)

    assert answer["ok"] is False and answer["errors"] == [
        f"unknown field 'expected_generation' in {op}; update the settings Lambda with `alertx deploy`"
    ], answer
    assert cancels == []
    assert states_of(stack) == {reservation: "active"}


def test_a_lost_publish_reply_sends_the_release_alert_once_and_at_most_once_more_from_the_next_cycle(
    stack: World, cancels: list[str]
) -> None:
    reservation = held(stack)
    stack.faults.reply_lost("Publish", cycles=[RELEASE_CYCLE], sdk_retries=True)

    answer = released(stack, name="training")

    assert answer["released"] == "started", answer
    assert [a.kind for a in stack.alerts()] == ["hold_ended"]
    stack.run_cycle()
    assert [a.kind for a in stack.alerts()] in ([], ["hold_ended"])  # the Publish took: at least once
    stack.run_cycle()
    assert stack.alerts() == []
    assert cancels == [reservation]
    assert "hold" not in stack.stored_request("training~1/g4dn.xlarge@us-east-1")


def test_the_preview_counts_the_instances_aws_reports_the_hold_has_now(stack: World) -> None:
    reservation = held(stack)
    # As a partial Hold grows when its Modify's reply, or the state write after it, is lost.
    boto3.client("ec2").modify_capacity_reservation(CapacityReservationId=reservation, InstanceCount=2)
    assert int(stack.stored_request("training~1/g4dn.xlarge@us-east-1")["hold"]["request"]["instance_count"]) == 1

    [preview] = invoke("release", name="training", preview=True)["holds"]

    assert (preview["instance_count"], preview["count_observed"], preview["total"], preview["used"]) == (2, True, 2, 0)


def test_the_preview_says_the_count_is_the_saved_one_when_aws_cant_be_read(stack: World) -> None:
    held(stack)
    stack.faults.error("DescribeReservationState", "InternalError", cycles=[RELEASE_CYCLE])

    [preview] = released(stack, name="training", preview=True)["holds"]

    assert (preview["instance_count"], preview["count_observed"], preview["total"]) == (1, False, None)


@pytest.mark.parametrize("read", [
    ["expired"] * 8,  # before the release, and throughout it
    ["active"] * 3 + ["expired"],  # active until the check that follows the Cancel
], ids=["expired-throughout", "expired-at-verification"])
def test_a_hold_aws_reports_expired_ends_as_expired_whatever_the_release_sent(stack: World, read: list[str]) -> None:
    held(stack)
    stack.faults.report_state("DescribeReservationState", read, cycles=[RELEASE_CYCLE])

    answer = released(stack, name="training")

    assert (answer["released"], answer["ended"]) == ("verified", "expired"), answer
    [ended] = stack.alerts()
    assert ended.kind == "hold_ended" and "AWS expired it" in ended.message, ended.message


def test_a_verified_release_says_the_hold_was_cancelled(stack: World) -> None:
    held(stack)

    answer = invoke("release", name="training")

    assert (answer["released"], answer["ended"]) == ("verified", "released")


def claims(params: dict[str, Any]) -> bool:
    return "lease_until" in params.get("UpdateExpression", "")


def test_a_lost_claim_reply_says_the_lease_is_uncertain_and_cancels_nothing(stack: World, cancels: list[str]) -> None:
    held(stack)
    stack.faults.reply_lost("UpdateItem", cycles=[RELEASE_CYCLE], when=claims, sdk_retries=True)

    answer = released(stack, name="training")

    assert answer["ok"] is False
    assert "a Cycle is working" not in answer["error"]
    assert answer["error"].startswith(
        "whether this release took Request training's Lease is unknown (Read timeout on endpoint URL: "
        '"scripted by the fault layer"), so nothing was cancelled'
    ), answer
    assert cancels == []


def states_of(world: World) -> dict[str, str]:
    return {r["CapacityReservationId"]: r["State"] for r in world.reservations()}


def test_a_cycle_during_the_release_skips_the_leased_request_so_one_cancel_and_one_alert(
    stack: World, cancels: list[str]
) -> None:
    reservation = held(stack)
    cycles: list[dict[str, Any]] = []
    stack.faults.before_call("CancelCapacityReservation", lambda _: cycles.append(stack.run_cycle(timedelta(0))),
                             cycles=[RELEASE_CYCLE])

    answer = released(stack, name="training")

    assert [c["alerts"] for c in cycles] == [[]]
    assert cancels == [reservation]
    assert answer["released"] == "verified"
    assert [a.kind for a in stack.alerts()] == ["hold_ended"]
    stack.run_cycle()
    assert cancels == [reservation] and stack.alerts() == []


def test_a_release_while_a_cycle_has_the_request_does_nothing_and_says_so(
    stack: World, cancels: list[str]
) -> None:
    held(stack)
    answers: list[dict[str, Any]] = []

    def release_once(_: Any) -> None:
        if not answers:  # the release's own describes run this script too
            answers.append({})
            answers[0] = invoke("release", now=stack.now, name="training")

    stack.faults.before_call("DescribeReservationState", release_once, cycles=[1])

    stack.run_cycle()

    assert [a["error"] for a in answers] == [
        "a Cycle is working on Request training right now, so nothing was done: run the command again in a minute",
    ]
    assert cancels == []
    assert "released_at" not in stack.stored_request("training~1/g4dn.xlarge@us-east-1")["hold"]


def test_a_release_not_seen_released_is_finished_by_the_next_cycle_with_one_alert(
    stack: World, cancels: list[str]
) -> None:
    reservation = held(stack)
    stack.faults.no_op("CancelCapacityReservation", cycles=[RELEASE_CYCLE])

    answer = released(stack, name="training")

    assert answer["released"] == "started"
    assert stack.alerts() == []
    assert [r["State"] for r in stack.reservations()] == ["active"]
    stack.run_cycle()
    assert cancels == [reservation, reservation]
    assert [r["State"] for r in stack.reservations()] == ["cancelled"]
    [ended] = stack.alerts()
    assert ended.kind == "hold_ended" and "you released it with alertx release" in ended.message


def test_reference_is_read_only_through_add_growth_release_and_removal(stack: World, monkeypatch: pytest.MonkeyPatch) -> None:
    ec2 = boto3.client("ec2")
    original = ec2.create_capacity_reservation(
        InstanceType="g4dn.xlarge",
        InstancePlatform="Windows",
        AvailabilityZoneId="use1-az1",
        InstanceCount=1,
        Tenancy="dedicated",
        InstanceMatchCriteria="targeted",
        TagSpecifications=[{"ResourceType": "capacity-reservation", "Tags": [{"Key": "project", "Value": "gpu"}]}],
    )["CapacityReservation"]
    ref = original["CapacityReservationId"]
    guard_reference(ref, monkeypatch)
    assert ref in invoke("lookup", references=True, region="us-east-1")["references"]
    reading = invoke("lookup", like=ref, region="us-east-1")
    item = reading["reference"] | dict(instance_count=4, region="us-east-1", partial=True)
    assert invoke("add", request=request("train", "hold", [item], instance_match_criteria=reading["matching"]))["ok"]
    stack.faults.no_capacity("g4dn.xlarge", "use1-az1", count=4, cycles=[0])
    stack.run_cycle()
    stack.run_cycle()
    [hold] = [r for r in stack.reservations() if r["CapacityReservationId"] != ref]
    assert hold["TotalInstanceCount"] == 4 and stack.ec2_calls_of("ModifyCapacityReservation")
    for key in ("InstancePlatform", "Tenancy", "InstanceType", "AvailabilityZoneId", "InstanceMatchCriteria"):
        assert hold[key] == original[key]
    assert invoke("release", reservation=ref).get("holds") == []
    assert invoke("release", name="train")["released"] == "verified"
    assert invoke("rm", name="train", based_on=invoke("ls")["version"])["ok"]
    stack.run_cycle()
    restored = request("restored", "notify", [item])
    assert invoke("restore", requests=[json.dumps(restored)], based_on=invoke("ls")["version"])["ok"]
    edited = restored | {"candidates": [item | {"instance_count": 1}]}
    answer = invoke("edit", name="restored", request=edited, based_on=invoke("ls")["version"])
    assert answer["ok"], answer
    assert invoke("status")["ok"]
    stack.run_cycle()
    assert ec2.describe_capacity_reservations(CapacityReservationIds=[ref])['CapacityReservations'][0] == original
