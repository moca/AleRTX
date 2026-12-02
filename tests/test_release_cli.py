"""``alertx release`` and ``alertx status``, end to end on the emulator through the settings
Lambda's live alias, as ``tests/test_request_cli.py`` runs ``alertx request``."""

from __future__ import annotations

import json
import time
import uuid
from datetime import timedelta
from typing import Any

import boto3
import pytest
from click.testing import CliRunner, Result
from harness import World
from test_release import RELEASE_CYCLE, TRAINING
from test_request_cli import SettingsLambda, alertx, settings_lambda  # noqa: F401  (the fixture)

from alertx import settings
from alertx.aws_faults import FaultLayer
from alertx.cli import main, stacks
from alertx.engine import RELEASE_CLEANUP_SECONDS
from alertx.store import DynamoStateStore
from alertx.timing import CALL_SECONDS, RETURN_SECONDS


def holding(world: World) -> str:
    """Add the hold Request ``training`` and run the Cycle that holds it: its reservation."""
    added = alertx("request", "add", "--name", "training", "--mode", "hold", "--candidate", "g4dn.xlarge:1:us-east-1")
    assert added.exit_code == 0, added.output
    before = {r["CapacityReservationId"] for r in world.reservations()}
    world.run_cycle()
    [reservation] = {r["CapacityReservationId"] for r in world.reservations()} - before
    return str(reservation)


def release(*args: str, answer: str | None = None) -> Result:
    return CliRunner().invoke(main, ["release", *args], input=answer)


def states(world: World) -> dict[str, str]:
    return {r["CapacityReservationId"]: r["State"] for r in world.reservations()}


def test_release_shows_the_hold_warns_and_cancels_it_on_yes(world: World, settings_lambda: SettingsLambda) -> None:
    reservation = holding(world)

    released = release("training", answer="yes\n")

    assert released.exit_code == 0, released.output
    assert "Request:      training (Request id 1)\n" in released.output
    assert f"Reservation:  {reservation}\n" in released.output
    assert "Capacity:     g4dn.xlarge × 1, us-east-1, use1-az1\n" in released.output
    assert "Hold end:     open-ended\n" in released.output
    assert "In use:       no instances (0 of 1)\n" in released.output
    assert (
        f"Cancelling {reservation} ends the reservation now. Instances running in it keep running as "
        "On-Demand and are billed at On-Demand rates.\n"
    ) in released.output
    assert "Are you really sure you want to release? Only 'yes' will be accepted: yes\n" in released.output
    assert f"Released {reservation}: Hold ended (AWS reports it cancelled). The Hold ended email is on its way.\n" in released.output
    assert states(world) == {reservation: "cancelled"}


@pytest.mark.parametrize("typed", ["y", "YES", "yes ", ""])
def test_anything_but_exactly_yes_cancels_the_release(world: World, settings_lambda: SettingsLambda, typed: str) -> None:
    reservation = holding(world)

    refused = release("training", answer=f"{typed}\n")

    assert refused.exit_code == 1, refused.output
    assert refused.output.endswith("Release cancelled. Nothing changed.\n")
    assert states(world) == {reservation: "active"}


def test_end_of_input_at_the_prompt_cancels_the_release(world: World, settings_lambda: SettingsLambda) -> None:
    reservation = holding(world)

    closed = release("training", answer="")  # stdin closed before any answer

    assert closed.exit_code == 1, closed.output
    assert closed.output.endswith("Release cancelled. Nothing changed.\n"), closed.output
    assert states(world) == {reservation: "active"}


@pytest.mark.parametrize("read", [
    ["expired"] * 8,  # from the preview on, and throughout the release
    ["active"] * 4 + ["expired"],  # active until the check that follows the Cancel
], ids=["expired-throughout", "expired-at-verification"])
def test_a_hold_aws_reports_expired_is_said_to_have_expired(
    world: World, settings_lambda: SettingsLambda, read: list[str]
) -> None:
    reservation = holding(world)
    world.faults.report_state("DescribeReservationState", read, cycles=[RELEASE_CYCLE])
    settings_lambda.answer = in_release_cycle(world)

    released = release("training", "--yes")

    assert released.exit_code == 0, released.output
    assert released.output.endswith(
        f"Released {reservation}: Hold ended (AWS reports it expired). The Hold ended email is on its way.\n"
    ), released.output


def test_a_hold_aws_reports_failed_is_said_to_have_failed(world: World, settings_lambda: SettingsLambda) -> None:
    reservation = holding(world)
    world.alerts()
    world.faults.report_state("DescribeReservationState", ["failed"] * 8, cycles=[RELEASE_CYCLE])
    settings_lambda.answer = in_release_cycle(world)

    released = release("training", "--yes")

    assert released.exit_code == 0, released.output
    assert released.output.endswith(
        f"Released {reservation}: Hold ended (AWS reports it failed). The Hold ended email is on its way.\n"
    ), released.output
    [ended] = world.alerts()
    assert ended.kind == "hold_ended" and "AWS reports it failed" in ended.message, ended.message


def test_yes_skips_the_prompt(world: World, settings_lambda: SettingsLambda) -> None:
    reservation = holding(world)

    released = release("training", "--yes")

    assert released.exit_code == 0, released.output
    assert "Are you really sure" not in released.output
    assert states(world) == {reservation: "cancelled"}


def test_a_second_release_says_nothing_to_release(world: World, settings_lambda: SettingsLambda) -> None:
    holding(world)
    assert release("training", "--yes").exit_code == 0

    again = release("training", "--yes")

    assert again.exit_code == 0, again.output
    assert again.output == (
        "Nothing to release: no Request named training, current or removed, has a Hold. "
        "To release a reservation by its ID: alertx release --reservation cr-…\n"
    )


def test_two_generations_holding_are_listed_and_need_the_reservation(world: World, settings_lambda: SettingsLambda) -> None:
    first = holding(world)
    assert alertx("request", "rm", "training", "--yes").exit_code == 0
    later = holding_again(world)

    ambiguous = release("training", "--yes")

    assert ambiguous.exit_code == 2, ambiguous.output
    assert f"{later}  training (Request id 3)" in ambiguous.output
    assert f"{first}  earlier training (removed, Request id 1)" in ambiguous.output
    assert "choose one with --reservation" in ambiguous.output
    assert states(world) == {first: "active", later: "active"}

    chosen = release("training", "--reservation", first, "--yes")

    assert chosen.exit_code == 0, chosen.output
    assert "Request:      earlier training (removed, Request id 1)\n" in chosen.output
    assert states(world) == {first: "cancelled", later: "active"}


def test_a_second_hold_inside_the_prompt_refuses_the_release(world: World, settings_lambda: SettingsLambda) -> None:
    first = holding(world)
    late: list[str] = []

    def hold_again_after_the_preview(event: dict[str, Any], context: Any) -> dict[str, Any]:
        answer = settings.handler(event, context)
        if event["op"] == "release" and event.get("preview") and not late:  # while the prompt waits
            assert settings.handler(lambda_event("rm", name="training", based_on=1), None)["ok"]
            assert settings.handler(lambda_event("add", request=TRAINING, confirm_version=2), None)["ok"]
            world.run_cycle()
            late.extend(set(states(world)) - {first})
        return answer

    settings_lambda.answer = hold_again_after_the_preview

    refused = release("training", answer="yes\n")

    assert refused.exit_code == 2, refused.output
    assert f"Reservation:  {first}\n" in refused.output
    assert "The Holds of training changed since you confirmed:" in refused.output
    assert f"{late[0]}  training (Request id 3)" in refused.output
    assert f"{first}  earlier training (removed, Request id 1)" in refused.output
    assert "Nothing was released" in refused.output
    assert states(world) == {first: "active", late[0]: "active"}


class Invocation:
    """A Lambda context with ``remaining_s`` of the invocation left from its creation, on a
    monotonic clock the test can move on."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, remaining_s: float) -> None:
        self.real = time.monotonic
        self.skipped = 0.0
        self.ends = self.real() + remaining_s
        monkeypatch.setattr(time, "monotonic", lambda: self.real() + self.skipped)

    def get_remaining_time_in_millis(self) -> int:
        return int((self.ends - time.monotonic()) * 1000)

    def move_to(self, remaining_s: float) -> None:
        """Move the clock on until only ``remaining_s`` of the invocation is left."""
        self.skipped += max(0.0, self.get_remaining_time_in_millis() / 1000 - remaining_s)


def test_a_budget_that_runs_out_after_the_cancel_hands_the_release_to_the_next_cycle(
    world: World, settings_lambda: SettingsLambda, monkeypatch: pytest.MonkeyPatch
) -> None:
    reservation = holding(world)
    world.alerts()
    cancels: list[str] = []
    invocations: list[Invocation] = []

    def in_an_invocation(event: dict[str, Any], _: Any) -> dict[str, Any]:
        invocations.append(Invocation(monkeypatch, 30.0))
        world.faults.cycle = RELEASE_CYCLE
        try:
            return settings.handler(event, invocations[-1], now=world.now)
        finally:
            world.faults.cycle = None

    def cancelled(params: dict[str, Any], **_: Any) -> None:
        cancels.append(params["CapacityReservationId"])

    def out_of_work_budget(_: dict[str, Any]) -> None:
        # Only the time kept for ending the Lease is left, once the Cancel returns.
        invocations[-1].move_to(RETURN_SECONDS + RELEASE_CLEANUP_SECONDS)

    settings_lambda.answer = in_an_invocation
    boto3.DEFAULT_SESSION.events.register("provide-client-params.ec2.CancelCapacityReservation", cancelled)
    world.faults.edit_response("CancelCapacityReservation", out_of_work_budget, cycles=[RELEASE_CYCLE])

    started = release("training", "--yes")

    assert started.exit_code == 0, started.output
    assert started.output.endswith("Release started; the next Cycle verifies it and emails you.\n")
    assert world.alerts() == []
    args = ["request", "rm", "training"]
    removing = CliRunner().invoke(main, args, input="\n")
    assert reservation in removing.output and "Hold end: open-ended" in removing.output
    assert "Remove the Request and keep the Hold? [y/N]" in removing.output
    world.run_cycle()  # at the release's time, within the Lease it took
    [ended] = world.alerts()
    assert ended.kind == "hold_ended" and "you released it with alertx release" in ended.message
    assert states(world) == {reservation: "cancelled"}
    assert cancels == [reservation]
    after = CliRunner().invoke(main, args, input="\n")
    assert after.output.startswith("Remove training  hold") and "keep the Hold" not in after.output



NEARLY_EXHAUSTED = RETURN_SECONDS + RELEASE_CLEANUP_SECONDS + CALL_SECONDS - 0.5
"""What is left of an invocation that can't start another call and still end a Lease."""


@pytest.mark.parametrize("after", [None, "GetItem", "Query", "BatchGetItem"],
                         ids=["at-start", "after-document-read", "after-index-page", "after-candidate-reads"])
def test_time_that_runs_out_while_looking_up_the_hold_stops_before_any_claim(
    world: World, settings_lambda: SettingsLambda, monkeypatch: pytest.MonkeyPatch, after: str | None
) -> None:
    reservation = holding(world)
    writes: list[str] = []
    late: list[str] = []  # the calls started once the time had run out
    invocations: list[tuple[Invocation, bool]] = []

    def in_an_invocation(event: dict[str, Any], _: Any) -> dict[str, Any]:
        commit = event.get("preview") is not True
        invocations.append((Invocation(monkeypatch, NEARLY_EXHAUSTED if commit and after is None else 30.0), commit))
        world.faults.cycle = RELEASE_CYCLE
        try:
            return settings.handler(event, invocations[-1][0], now=world.now)
        finally:
            world.faults.cycle = None

    def written(params: dict[str, Any], **_: Any) -> None:
        writes.append(params["TableName"])

    def out_of_time(_: dict[str, Any]) -> None:
        invocation, commit = invocations[-1]
        if commit:
            invocation.move_to(NEARLY_EXHAUSTED)

    def started(model: Any, **_: Any) -> None:
        invocation, commit = invocations[-1] if invocations else (None, False)
        if commit and invocation is not None and invocation.get_remaining_time_in_millis() <= NEARLY_EXHAUSTED * 1000:
            late.append(model.name)

    settings_lambda.answer = in_an_invocation
    for operation in ("UpdateItem", "PutItem"):
        boto3.DEFAULT_SESSION.events.register(f"provide-client-params.dynamodb.{operation}", written)
    boto3.DEFAULT_SESSION.events.register("before-call", started)
    if after is not None:
        world.faults.edit_response(after, out_of_time, cycles=[RELEASE_CYCLE])

    stopped = release("training", "--yes")

    assert stopped.exit_code == 1, stopped.output
    assert ("Release not started: time ran out while looking up the Hold; nothing was cancelled. "
            "Try again.") in stopped.output, stopped.output
    assert writes == []  # no claim
    assert late == []
    assert states(world) == {reservation: "active"}


def test_the_preview_shows_the_count_aws_reports_or_labels_the_saved_one(
    world: World, settings_lambda: SettingsLambda
) -> None:
    reservation = holding(world)
    boto3.client("ec2").modify_capacity_reservation(CapacityReservationId=reservation, InstanceCount=2)

    grown = release("training", answer="no\n")

    assert "Capacity:     g4dn.xlarge × 2, us-east-1, use1-az1\n" in grown.output
    assert "In use:       no instances (0 of 2)\n" in grown.output

    world.faults.error("DescribeReservationState", "InternalError", cycles=[RELEASE_CYCLE])
    settings_lambda.answer = in_release_cycle(world)

    unread = release("training", answer="no\n")

    assert "Capacity:     g4dn.xlarge × 1 (as saved: AWS couldn't be read), us-east-1, use1-az1\n" in unread.output
    assert states(world) == {reservation: "active"}


def as_first_answered(answer: Any) -> Any:
    """``answer``, with each Hold as a settings Lambda of an earlier round answered it: the
    saved count, and no ``count_observed``."""

    def earlier(event: dict[str, Any], context: Any) -> dict[str, Any]:
        response: dict[str, Any] = answer(event, context)
        for hold in response.get("holds", []):
            del hold["count_observed"]
            hold["instance_count"] = 1  # as saved
        return response

    return earlier


@pytest.mark.parametrize("command", [("release", "training"), ("status",)], ids=["release", "status"])
def test_an_earlier_lambdas_holds_show_the_count_aws_reports_or_label_the_saved_one(
    world: World, settings_lambda: SettingsLambda, command: tuple[str, ...]
) -> None:
    reservation = holding(world)
    boto3.client("ec2").modify_capacity_reservation(CapacityReservationId=reservation, InstanceCount=2)
    settings_lambda.answer = as_first_answered(in_release_cycle(world))

    grown = CliRunner().invoke(main, list(command), input="no\n")

    assert "g4dn.xlarge × 2, us-east-1, use1-az1" in grown.output, grown.output

    world.faults.error("DescribeReservationState", "InternalError", cycles=[RELEASE_CYCLE])

    unread = CliRunner().invoke(main, list(command), input="no\n")

    assert "g4dn.xlarge × 1 (as saved: AWS couldn't be read), us-east-1, use1-az1" in unread.output, unread.output
    assert states(world) == {reservation: "active"}


def test_a_release_while_a_cycle_has_the_request_says_so(world: World, settings_lambda: SettingsLambda) -> None:
    reservation = holding(world)

    def during_a_cycle(event: dict[str, Any], context: Any) -> dict[str, Any]:
        if event["op"] == "release" and not event.get("preview"):
            cycle = DynamoStateStore(boto3.client("dynamodb"), world.table_name)
            key = "training~1/g4dn.xlarge@us-east-1"
            cycle.load(key)
            assert cycle.claim(key, world.now, world.now + timedelta(minutes=2), None)
        return settings.handler(event, context, now=world.now)

    settings_lambda.answer = during_a_cycle

    busy = release("training", "--yes")

    assert busy.exit_code == 1, busy.output
    assert (
        "failed: a Cycle is working on Request training right now, so nothing was done: run the command again in a minute\n"
    ) in busy.output
    assert states(world) == {reservation: "active"}


def test_a_hold_aws_doesnt_report_is_not_cancelled_and_says_so(world: World, settings_lambda: SettingsLambda) -> None:
    reservation = holding(world)
    world.faults.report_state("DescribeReservationState", [None] * 3, cycles=[RELEASE_CYCLE])
    settings_lambda.answer = in_release_cycle(world)

    unseen = release("training", "--yes")

    assert unseen.exit_code == 2, unseen.output
    assert (f"AWS doesn't report {reservation} now, so nothing was cancelled. "
            "If it's gone, the next Cycles end the Hold and email you.") in unseen.output
    assert states(world) == {reservation: "active"}


def test_ls_without_a_status_op_warns_and_still_lists(world: World, settings_lambda: SettingsLambda) -> None:
    assert alertx("request", "add", "--name", "inference", "--candidate", "g5.xlarge:1:us-east-1").exit_code == 0

    def before_status(event: dict[str, Any], context: Any) -> dict[str, Any]:  # deployed before status was
        if event["op"] == "status":
            return {"api": 1, "ok": False, "error": "unknown op 'status'"}
        return settings.handler(event, context)

    settings_lambda.answer = before_status

    listed = alertx("request", "ls")

    assert listed.exit_code == 0, listed.output
    assert "WARNING: what each Request is doing now is unknown: " in listed.output
    assert "unknown op 'status'" in listed.output
    [row] = [line for line in listed.output.splitlines() if "inference" in line]
    assert "now:" not in row


def in_release_cycle(world: World, context: Any = None) -> Any:
    """The settings Lambda's handler, invoked with ``context`` at the World's time, with the
    faults scripted for ``RELEASE_CYCLE``."""

    def answer(event: dict[str, Any], _: Any) -> dict[str, Any]:
        world.faults.cycle = RELEASE_CYCLE
        try:
            return settings.handler(event, context() if callable(context) else context, now=world.now)
        finally:
            world.faults.cycle = None

    return answer


def lambda_event(op: str, **fields: Any) -> dict[str, Any]:
    return {"api": 1, "op": op, "op_id": str(uuid.uuid4()), **fields}


def holding_again(world: World) -> str:
    """Add ``training`` again beside its earlier Hold, and hold it: the new reservation."""
    added = alertx("request", "add", "--name", "training", "--mode", "hold", "--candidate", "g4dn.xlarge:1:us-east-1",
                   "--yes")
    assert added.exit_code == 0, added.output
    before = set(states(world))
    world.run_cycle()
    [reservation] = set(states(world)) - before
    return reservation


def test_status_with_no_requests(world: World, settings_lambda: SettingsLambda) -> None:
    shown = alertx("status")

    assert shown.exit_code == 0, shown.output
    assert "Probe every 5 min" in shown.output
    assert "No Requests. Add one with: alertx request add\n" in shown.output
    assert "No Holds.\n" in shown.output
    assert "No pending work.\n" in shown.output


def test_status_shows_generations_and_holds_and_json_prints_the_structure(world: World, settings_lambda: SettingsLambda) -> None:
    first = holding(world)
    assert alertx("request", "rm", "training", "--yes").exit_code == 0
    later = holding_again(world)

    shown = alertx("status")
    raw = alertx("status", "--json")

    assert shown.exit_code == 0, shown.output
    assert (f"training (hold, Request id 3): finished, Hold {later} active: open-ended; AWS bills until it ends the "
            f"reservation. To end it: alertx release --reservation {later}\n") in shown.output
    assert "earlier training (removed, Request id 1)\n" in shown.output
    assert f"{first}  earlier training (removed, Request id 1): g4dn.xlarge × 1, us-east-1, use1-az1" in shown.output
    assert [h["reservation"] for h in json.loads(raw.output)["holds"]] == [later, first]


def test_status_says_a_hold_that_ended_was_found_available_and_when(world: World, settings_lambda: SettingsLambda) -> None:
    probed = world.now
    holding(world)
    assert release("training", "--yes").exit_code == 0

    shown = alertx("status")

    assert shown.exit_code == 0, shown.output
    assert f"    1. training/g4dn.xlarge@us-east-1: available at {probed.isoformat()}\n" in shown.output
    assert f", last Probe {probed.isoformat()}\n" in shown.output


def test_status_of_a_probe_saved_before_its_time_was_says_time_unknown(world: World, settings_lambda: SettingsLambda) -> None:
    assert alertx("request", "add", "--name", "inference", "--candidate", "g5.xlarge:1:us-east-1").exit_code == 0
    world.run_cycle()
    boto3.client("dynamodb").update_item(  # as an earlier version saved it: the outcome alone
        TableName=world.table_name, Key={"pk": {"S": "request#inference~1/g5.xlarge@us-east-1"}},
        UpdateExpression="REMOVE probed_at, last_probe",
    )

    shown = alertx("status")

    assert shown.exit_code == 0, shown.output
    assert "    1. inference/g5.xlarge@us-east-1: available (time unknown)\n" in shown.output
    assert ", last Probe time unknown\n" in shown.output


def test_status_of_a_probe_whose_result_was_not_kept_says_result_unknown(world: World, settings_lambda: SettingsLambda) -> None:
    probed = world.now
    holding(world)
    assert release("training", "--yes").exit_code == 0
    boto3.client("dynamodb").update_item(  # as an earlier version left a Hold that ended: its time alone
        TableName=world.table_name, Key={"pk": {"S": "request#training~1/g4dn.xlarge@us-east-1"}},
        UpdateExpression="REMOVE last_probe",
    )

    shown = alertx("status")

    assert shown.exit_code == 0, shown.output
    assert f"    1. training/g4dn.xlarge@us-east-1: last Probe at {probed.isoformat()}: result unknown\n" in shown.output


def test_an_unreadable_document_is_said_and_no_request_is_called_removed(world: World, settings_lambda: SettingsLambda) -> None:
    reservation = holding(world)
    world.config_version = 1
    world.write_document({"requests": []}, schema=99)

    shown = alertx("status")
    previewed = release("training", answer="no\n")

    assert shown.exit_code == 0, shown.output
    assert "Requests document unavailable: whether each Request is current or removed is unknown.\n" in shown.output
    assert "  training (Request id 1; current or removed: unknown): unknown: Requests document unavailable\n" in shown.output
    assert f"{reservation}  training (Request id 1; current or removed: unknown): " in shown.output
    assert "removed)" not in shown.output and "Add one with" not in shown.output
    assert previewed.output.startswith(
        "Requests document unavailable: whether each Request is current or removed is unknown.\n"
        "Request:      training (Request id 1; current or removed: unknown)\n"
    ), previewed.output
    assert states(world) == {reservation: "active"}


UNREAD = "Requests document unavailable: whether each Request is current or removed is unknown.\n"


def test_a_lost_document_read_is_said_before_no_hold_or_several(world: World, settings_lambda: SettingsLambda) -> None:
    holding(world)
    assert alertx("request", "rm", "training", "--yes").exit_code == 0
    holding_again(world)
    config_table = world.config_table_name
    world.faults.reply_lost("GetItem", cycles=[RELEASE_CYCLE], when=lambda p: p["TableName"] == config_table)
    settings_lambda.answer = in_release_cycle(world)

    none = release("inference", answer="no\n")
    several = release("training", answer="no\n")

    def said(result: Result) -> str:  # without the in-process Lambda's log lines
        return "".join(line for line in result.output.splitlines(keepends=True) if not line.startswith("{"))

    assert said(none).startswith(UNREAD + "Nothing to release: no Request named inference"), none.output
    assert said(several).startswith(UNREAD + "Error: Refused:\n  More than one Hold matches 'training':\n"), several.output


def test_ls_shows_what_each_request_is_doing_now(world: World, settings_lambda: SettingsLambda) -> None:
    reservation = holding(world)
    assert alertx("request", "add", "--name", "inference", "--candidate", "g5.xlarge:1:us-east-1").exit_code == 0

    listed = alertx("request", "ls")

    assert listed.exit_code == 0, listed.output
    [training, inference] = listed.output.splitlines()
    assert training.endswith(f"  now: holding {reservation} open-ended")
    assert inference.endswith("  now: searching")


def test_status_gives_a_pending_join_its_command_and_a_released_holds_none(world: World, settings_lambda: SettingsLambda) -> None:
    from harness import capacity_group
    from test_hold_groups import answer_join

    capacity_group("pool")
    added = alertx("request", "add", "--name", "training", "--mode", "hold", "--candidate", "g4dn.xlarge:1:us-east-1",
                   "--group", "pool", "--yes")
    assert added.exit_code == 0, added.output
    answer_join(world, "Pending", cycles=[0])
    world.faults.cycle = 0
    world.run_cycle()
    world.faults.cycle = None
    [reservation] = states(world)

    pending = alertx("status").output
    world.faults.no_op("CancelCapacityReservation", cycles=[99])
    world.faults.cycle = 99
    try:
        assert release("training", "--yes").exit_code == 0
    finally:
        world.faults.cycle = None
    releasing = alertx("status").output

    assert "group pool: not joined yet; to join it now: aws resource-groups group-resources" in pending
    assert "being released" in releasing, releasing
    assert "group pool: not joined, and never will be: the Hold is ending" in releasing
    assert "to join it now" not in releasing and reservation in releasing


def test_status_says_a_finished_hold_requests_open_ended_hold_bills_until_released(
    world: World, settings_lambda: SettingsLambda
) -> None:
    reservation = holding(world)

    shown = alertx("status")

    assert shown.exit_code == 0, shown.output
    assert (f"  training (hold, Request id 1): finished, Hold {reservation} active: open-ended; AWS bills until it "
            "ends the reservation. To end it: alertx release training\n") in shown.output


def test_status_says_a_finished_hold_requests_hold_with_an_end_bills_until_then_in_utc(
    world: World, settings_lambda: SettingsLambda
) -> None:
    added = alertx("request", "add", "--name", "training", "--mode", "hold", "--ends", "8h",
                   "--candidate", "g4dn.xlarge:1:us-east-1")
    assert added.exit_code == 0, added.output
    world.run_cycle()
    [reservation] = states(world)
    end = json.loads(alertx("status", "--json").output)["holds"][0]["end"]

    shown = alertx("status")

    assert shown.exit_code == 0, shown.output
    assert end.endswith("+00:00"), end
    assert (f"  training (hold, Request id 1): finished, Hold {reservation} active: scheduled to end {end}; "
            "AWS bills until it ends the reservation\n") in shown.output


def test_status_says_a_finished_hold_requests_hold_ended_once_released(
    world: World, settings_lambda: SettingsLambda
) -> None:
    holding(world)
    assert release("training", "--yes").exit_code == 0

    shown = alertx("status")
    raw = json.loads(alertx("status", "--json").output)

    assert shown.exit_code == 0, shown.output
    assert "  training (hold, Request id 1): finished, Hold ended\n" in shown.output
    assert raw["requests"][0]["activity"] == "finished" and raw["requests"][0]["finished"] is True


def test_status_says_a_hold_it_could_not_read_may_still_bill(world: World, settings_lambda: SettingsLambda) -> None:
    reservation = holding(world)
    settings_lambda.answer = in_release_cycle(world)
    world.faults.error("DescribeCapacityReservations", "RequestLimitExceeded", cycles=[RELEASE_CYCLE])

    shown = alertx("status")

    assert shown.exit_code == 0, shown.output
    assert (f"  training (hold, Request id 1): finished, Hold {reservation} may still bill (AWS state not read). "
            "To end it: alertx release training\n") in shown.output


def test_status_says_a_hold_whose_release_started_may_still_bill(world: World, settings_lambda: SettingsLambda) -> None:
    reservation = holding(world)
    world.faults.no_op("CancelCapacityReservation", cycles=[RELEASE_CYCLE])
    settings_lambda.answer = in_release_cycle(world)
    assert release("training", "--yes").output.endswith("Release started; the next Cycle verifies it and emails you.\n")

    shown = alertx("status")

    assert shown.exit_code == 0, shown.output
    assert (f"  training (hold, Request id 1): finished, Hold {reservation} release started: "
            "may still bill until AWS ends it\n") in shown.output


def test_status_names_the_stack_in_the_release_command_beside_another_stack(
    world: World, settings_lambda: SettingsLambda
) -> None:
    reservation = holding(world)
    [key] = stacks.records()
    stacks.save(dict(stacks.records()[key]) | {"name": "other"})  # beside it

    shown = alertx("status", "--stack", "alertx")

    assert shown.exit_code == 0, shown.output
    assert (f"  training (hold, Request id 1): finished, Hold {reservation} active: open-ended; AWS bills until it "
            "ends the reservation. To end it: alertx release --stack alertx training\n") in shown.output


def test_status_says_a_partial_hold_may_grow(world: World, settings_lambda: SettingsLambda) -> None:
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", count=4, cycles=[world.cycle])
    added = alertx("request", "add", "--name", "training", "--mode", "hold",
                   "--candidate", "g4dn.xlarge:4:us-east-1:use1-az1:partial")
    assert added.exit_code == 0, added.output
    world.run_cycle()
    [reservation] = states(world)

    shown = alertx("status")

    assert shown.exit_code == 0, shown.output
    assert (f"  training (hold, Request id 1): finished, Hold {reservation} active (2 of 4 instances, may grow): "
            "open-ended; AWS bills until it ends the reservation. To end it: alertx release training\n") in shown.output
    assert json.loads(alertx("status", "--json").output)["holds"][0]["full_count"] == 4


@pytest.mark.parametrize(("edit", "said", "full"), [
    (("--candidate", "g4dn.xlarge:2:us-east-1:use1-az1:partial"), "", None),
    (("--candidate", "g4dn.xlarge:3:us-east-1:use1-az1:partial"), " (2 of 3 instances, may grow)", 3),
    (("--candidate", "g4dn.xlarge:4:us-east-1:use1-az1:full"), "", None),
    (("--candidate", "g4dn.xlarge:4:us-east-1:use1-az2:partial"), "", None),
], ids=["target-2", "target-3", "not-partial", "other-az"])
def test_status_says_a_partial_hold_may_grow_only_as_the_cycle_would_grow_it_now(
    world: World, settings_lambda: SettingsLambda, edit: tuple[str, ...], said: str, full: int | None
) -> None:
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", count=4, cycles=[world.cycle])
    added = alertx("request", "add", "--name", "training", "--mode", "hold",
                   "--candidate", "g4dn.xlarge:4:us-east-1:use1-az1:partial")
    assert added.exit_code == 0, added.output
    world.run_cycle()
    [reservation] = states(world)
    edited = alertx("request", "edit", "training", *edit, "--yes")
    assert edited.exit_code == 0, edited.output

    shown = alertx("status")

    assert shown.exit_code == 0, shown.output
    assert f"Hold {reservation} active{said}: open-ended;" in shown.output, shown.output
    assert json.loads(alertx("status", "--json").output)["holds"][0]["full_count"] == full


def test_status_warns_that_an_unsettled_hold_probe_may_already_bill(world: World, settings_lambda: SettingsLambda) -> None:
    world.faults.reply_lost("CreateCapacityReservation", cycles=[world.cycle])
    added = alertx("request", "add", "--name", "training", "--mode", "hold", "--candidate", "g4dn.xlarge:1:us-east-1")
    assert added.exit_code == 0, added.output
    world.run_cycle()
    assert [r["State"] for r in world.reservations()] == ["active"]  # EC2 bills it; the state has no Hold yet

    shown = alertx("status")

    assert shown.exit_code == 0, shown.output
    assert ("No Holds.\nA hold Probe is not settled yet: AWS may already bill a reservation for training. "
            "Run alertx status again after the next Cycle.\n") in shown.output


def test_status_warns_of_an_unsettled_hold_probe_whose_request_was_removed(
    world: World, settings_lambda: SettingsLambda
) -> None:
    world.faults.reply_lost("CreateCapacityReservation", cycles=[world.cycle])
    added = alertx("request", "add", "--name", "training", "--mode", "hold", "--candidate", "g4dn.xlarge:1:us-east-1")
    assert added.exit_code == 0, added.output
    world.run_cycle()
    assert alertx("request", "rm", "training", "--yes").exit_code == 0  # before the next Cycle
    assert [r["State"] for r in world.reservations()] == ["active"]

    shown = alertx("status")
    raw = json.loads(alertx("status", "--json").output)

    assert shown.exit_code == 0, shown.output
    assert ("No Holds.\nA hold Probe is not settled yet: AWS may already bill a reservation for training. "
            "Run alertx status again after the next Cycle.\n") in shown.output
    assert [w["mode"] for w in raw["pending"] if w["kind"] == "probe_intent"] == ["hold"]


def test_status_warns_of_an_unsettled_probe_from_a_lambda_that_does_not_say_its_mode(
    world: World, settings_lambda: SettingsLambda
) -> None:
    world.faults.reply_lost("CreateCapacityReservation", cycles=[world.cycle])
    added = alertx("request", "add", "--name", "training", "--mode", "hold", "--candidate", "g4dn.xlarge:1:us-east-1")
    assert added.exit_code == 0, added.output
    world.run_cycle()
    assert alertx("request", "rm", "training", "--yes").exit_code == 0

    def without_mode(event: dict[str, Any], context: Any) -> dict[str, Any]:
        answer = settings.handler(event, context, now=world.now)
        for work in answer.get("pending", []):
            work.pop("mode", None)
        return answer

    settings_lambda.answer = without_mode
    shown = alertx("status")

    assert shown.exit_code == 0, shown.output
    assert "A hold Probe is not settled yet: AWS may already bill a reservation for training." in shown.output


UNCONFIRMED = ("Alert email: not confirmed. AWS does not deliver Alerts to this address until you click Confirm subscription "
               "in the email from AWS Notifications. To send it again: alertx deploy\n")


def test_status_warns_near_the_top_that_the_alert_email_is_not_confirmed(
    world: World, cli_faults: FaultLayer
) -> None:
    boto3.client("sns").subscribe(TopicArn=world.topic_arn, Protocol="email", Endpoint="ops@example.org")

    shown = alertx("status")

    assert shown.exit_code == 0, shown.output
    assert shown.output.splitlines(keepends=True)[1] == UNCONFIRMED, shown.output


@pytest.fixture
def cli_faults(settings_lambda: SettingsLambda, monkeypatch: pytest.MonkeyPatch) -> FaultLayer:
    """The fault layer on the CLI's own sessions: its rules apply with ``cycles=[0]``; and the
    saved settings as deploy writes them, which name the alert email ops@example.org."""
    [record] = stacks.records().values()
    boto3.client("s3").put_object(Bucket=record["bucket"], Key="alertx/terraform.tfvars.json",
                                  Body=json.dumps({"name": "alertx", "alert_email": "ops@example.org"}).encode())
    layer, made = FaultLayer(), boto3.Session
    layer.cycle = 0

    def session(*args: Any, **kwargs: Any) -> Any:
        new = made(*args, **kwargs)
        layer.install(new)
        return new

    monkeypatch.setattr(boto3, "Session", session)
    return layer


def confirming(topic: str, endpoint: str) -> Any:
    """A listing edit that shows ``endpoint`` confirmed: the emulator cannot click the link, its
    token is in the mail."""

    def confirmed(page: dict[str, Any]) -> None:
        for s in page["Subscriptions"]:
            if s["Endpoint"] == endpoint:
                s["SubscriptionArn"] = f"{topic}:0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"

    return confirmed


def test_status_says_nothing_of_a_confirmed_alert_email(world: World, cli_faults: FaultLayer) -> None:
    boto3.client("sns").subscribe(TopicArn=world.topic_arn, Protocol="email", Endpoint="ops@example.org")
    cli_faults.edit_response("ListSubscriptionsByTopic", confirming(world.topic_arn, "ops@example.org"), cycles=[0])

    shown = alertx("status")

    assert shown.exit_code == 0, shown.output
    assert "Alert email" not in shown.output


def test_status_reports_the_configured_address_confirmed_beside_an_old_pending_one(
    world: World, cli_faults: FaultLayer
) -> None:
    for endpoint in ("old@example.org", "ops@example.org"):
        boto3.client("sns").subscribe(TopicArn=world.topic_arn, Protocol="email", Endpoint=endpoint)
    cli_faults.edit_response("ListSubscriptionsByTopic", confirming(world.topic_arn, "ops@example.org"), cycles=[0])

    shown = alertx("status")
    raw = json.loads(alertx("status", "--json").output)["alert_email"]

    assert shown.exit_code == 0, shown.output
    assert "Alert email" not in shown.output
    assert "Other subscriptions on the topic: 2\n" in shown.output  # old@ and the World's queue
    assert (raw["state"], raw["email"], raw["pending"]) == ("confirmed", "ops@example.org", [])


def test_status_reports_the_configured_address_missing_beside_an_unrelated_confirmed_one(
    world: World, cli_faults: FaultLayer
) -> None:
    boto3.client("sns").subscribe(TopicArn=world.topic_arn, Protocol="email", Endpoint="someone@example.org")
    cli_faults.edit_response("ListSubscriptionsByTopic", confirming(world.topic_arn, "someone@example.org"),
                             cycles=[0])

    shown = alertx("status")

    assert shown.exit_code == 0, shown.output
    assert shown.output.splitlines()[1] == (
        "Alert email: ops@example.org is not subscribed to the alert topic, so no Alert reaches it. "
        "To subscribe it again: alertx deploy")
    assert json.loads(alertx("status", "--json").output)["alert_email"]["state"] == "missing"


def saved_settings(world: World, body: bytes | None) -> None:
    """The saved settings ``<name>/terraform.tfvars.json`` as a deploy left them; None: none."""
    [record] = stacks.records().values()
    s3 = boto3.client("s3")
    if body is None:
        s3.delete_object(Bucket=record["bucket"], Key="alertx/terraform.tfvars.json")
    else:
        s3.put_object(Bucket=record["bucket"], Key="alertx/terraform.tfvars.json", Body=body)


@pytest.mark.parametrize("email", [None, ""], ids=["null", "empty"])
def test_status_says_nothing_of_the_topic_when_no_alert_email_is_configured(
    world: World, cli_faults: FaultLayer, email: str | None
) -> None:
    saved_settings(world, json.dumps({"alert_email": email}).encode())
    boto3.client("sns").subscribe(TopicArn=world.topic_arn, Protocol="email", Endpoint="someone@example.org")

    shown = alertx("status")

    assert shown.exit_code == 0, shown.output
    assert "Alert email" not in shown.output and "Other subscriptions" not in shown.output
    assert json.loads(alertx("status", "--json").output)["alert_email"]["state"] == "none"


def test_status_checks_the_saved_address_after_an_older_cli_deployed_another(
    world: World, cli_faults: FaultLayer
) -> None:
    # Deploy A (old@) with this CLI, then B (ops@) with 2.1.0: it rewrites the record, keeps
    # the fields it does not know, and saves the settings. Only the settings name the address.
    [key] = stacks.records()
    stacks.save(dict(stacks.records()[key]) | {
        "alert_email": "old@example.org", "alert_email_deploy": "2026-12-01T11:00:00+00:00",
        "last_deploy": "2026-12-01T11:00:00+00:00", "alertx_version": "2.1.0"})
    saved_settings(world, json.dumps({"alert_email": "ops@example.org"}).encode())
    for endpoint in ("old@example.org", "ops@example.org"):
        boto3.client("sns").subscribe(TopicArn=world.topic_arn, Protocol="email", Endpoint=endpoint)
    cli_faults.edit_response("ListSubscriptionsByTopic", confirming(world.topic_arn, "old@example.org"), cycles=[0])

    shown = alertx("status")
    raw = json.loads(alertx("status", "--json").output)["alert_email"]

    assert shown.exit_code == 0, shown.output
    assert shown.output.splitlines()[1].startswith("Alert email: not confirmed."), shown.output
    assert (raw["state"], raw["email"]) == ("pending", "ops@example.org")


def test_status_never_takes_the_address_from_the_stack_record(
    world: World, settings_lambda: SettingsLambda
) -> None:
    # A record naming an address, with matching timestamps, proves nothing across interrupted writes.
    [key] = stacks.records()
    stacks.save(dict(stacks.records()[key]) | {
        "alert_email": "old@example.org", "alert_email_deploy": "2026-12-01T10:00:00+00:00",
        "last_deploy": "2026-12-01T10:00:00+00:00"})
    boto3.client("sns").subscribe(TopicArn=world.topic_arn, Protocol="email", Endpoint="old@example.org")
    settings_lambda.denied.add("GetObject")

    shown = alertx("status")
    raw = json.loads(alertx("status", "--json").output)["alert_email"]

    assert shown.exit_code == 0, shown.output
    assert shown.output.splitlines()[1] == "Alert email: unknown (this login cannot read the saved settings)"
    assert (raw["state"], raw["email"]) == ("unknown", None)


SAVED = "the saved settings s3://alertx-tfstate-{account}/alertx/terraform.tfvars.json"


@pytest.mark.parametrize(("body", "why"), [
    (None, SAVED + " are missing; run alertx deploy"),
    (b"null", SAVED + " are not a JSON object; run alertx deploy"),
    (b"[]", SAVED + " are not a JSON object; run alertx deploy"),
    (b'[["alert_email", "ops@example.org"]]', SAVED + " are not a JSON object; run alertx deploy"),
    (b"{not json", SAVED + " are not JSON; run alertx deploy"),
    (b"{}", SAVED + " have no alert_email; run alertx deploy"),
    (b'{"alert_email": 7}', SAVED + " are invalid: alert_email is not a string; run alertx deploy"),
    ("denied", "this login cannot read the saved settings"),
], ids=["missing", "null", "list", "pairs", "malformed", "no-key", "not-a-string", "denied"])
def test_status_says_unknown_of_unusable_saved_settings_and_still_shows_the_holds(
    world: World, settings_lambda: SettingsLambda, body: bytes | str | None, why: str
) -> None:
    reservation = holding(world)
    boto3.client("sns").subscribe(TopicArn=world.topic_arn, Protocol="email", Endpoint="ops@example.org")
    if body == "denied":  # the operator policy of docs/safety.md
        settings_lambda.denied.add("GetObject")
    else:
        saved_settings(world, body if isinstance(body, bytes) else None)
    account = boto3.client("sts").get_caller_identity()["Account"]

    shown = alertx("status")
    raw = json.loads(alertx("status", "--json").output)["alert_email"]

    assert shown.exit_code == 0, shown.output
    assert shown.output.splitlines()[1] == f"Alert email: unknown ({why.format(account=account)})", shown.output
    assert f"{reservation}  training" in shown.output
    assert raw["state"] == "unknown"


def test_status_says_nothing_of_a_saved_setting_with_no_alert_email(
    world: World, cli_faults: FaultLayer
) -> None:
    saved_settings(world, json.dumps({"alert_email": None}).encode())
    boto3.client("sns").subscribe(TopicArn=world.topic_arn, Protocol="email", Endpoint="ops@example.org")

    shown = alertx("status")

    assert shown.exit_code == 0, shown.output
    assert "Alert email" not in shown.output
    assert json.loads(alertx("status", "--json").output)["alert_email"]["state"] == "none"


def test_status_says_unknown_and_goes_on_when_the_subscriptions_cannot_be_read(
    world: World, cli_faults: FaultLayer
) -> None:
    cli_faults.error("ListSubscriptionsByTopic", "AuthorizationError", cycles=[0])

    shown = alertx("status")
    raw = alertx("status", "--json")

    assert shown.exit_code == 0, shown.output
    assert shown.output.splitlines()[1] == "Alert email: unknown (AuthorizationError: Scripted by the fault layer.)"
    assert "No Holds.\n" in shown.output
    assert json.loads(raw.output)["alert_email"]["state"] == "unknown"


def test_a_failed_identity_read_after_the_settings_lambda_answered_still_shows_the_holds(
    world: World, cli_faults: FaultLayer, settings_lambda: SettingsLambda
) -> None:
    reservation = holding(world)
    before = len(settings_lambda.calls)
    cli_faults.error("GetCallerIdentity", "ExpiredToken", cycles=[0],
                     when=lambda _: len(settings_lambda.calls) > before)

    shown = alertx("status")

    assert shown.exit_code == 0, shown.output
    assert f"Hold {reservation} active: open-ended;" in shown.output and f"{reservation}  training" in shown.output


def test_an_unreadable_stack_registry_gives_the_bare_release_command(
    world: World, settings_lambda: SettingsLambda, monkeypatch: pytest.MonkeyPatch
) -> None:
    reservation = holding(world)
    real, before = stacks.records, len(settings_lambda.calls)

    def records() -> dict[str, Any]:  # readable to find the stack, then not
        if len(settings_lambda.calls) > before:
            raise OSError("stacks.json is gone")
        return real()

    monkeypatch.setattr(stacks, "records", records)
    shown = alertx("status")

    assert shown.exit_code == 0, shown.output
    assert f"Hold {reservation} active: open-ended; AWS bills until it ends the reservation. To end it: " \
           "alertx release training\n" in shown.output


def operator_policy() -> list[dict[str, Any]]:
    """The operator policy docs/safety.md gives, under "An operator policy"."""
    from pathlib import Path

    page = (Path(__file__).parent.parent / "docs" / "safety.md").read_text()
    section = page.split("### An operator policy", 1)[1]
    return list(json.loads(section.split("```json\n", 1)[1].split("```", 1)[0])["Statement"])


def test_the_documented_operator_policy_allows_every_call_status_makes(
    world: World, settings_lambda: SettingsLambda, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_request_cli import remote_record

    remote_record(world)
    (stacks.directory("config") / "stacks.json").unlink()  # a second machine: it asks S3 for the region
    calls: set[str] = set()
    made = boto3.Session

    def session(*args: Any, **kwargs: Any) -> Any:
        new = made(*args, **kwargs)
        new.events.register("provide-client-params", lambda model, **_: calls.add(
            f"{model.service_model.signing_name}:{model.name}"))
        return new

    monkeypatch.setattr(boto3, "Session", session)
    boto3.client("sns").subscribe(TopicArn=world.topic_arn, Protocol="email", Endpoint="ops@example.org")
    bucket = f"alertx-tfstate-{boto3.client('sts').get_caller_identity()['Account']}"
    # The saved settings, with the s3:GetObject on them that safety.md says to add for the address.
    made().client("s3").put_object(Bucket=bucket, Key="alertx/terraform.tfvars.json",
                                   Body=json.dumps({"alert_email": "ops@example.org"}).encode())

    shown = alertx("status")
    allowed = {action.replace("lambda:InvokeFunction", "lambda:Invoke")
               for s in operator_policy() for action in ([s["Action"]] if isinstance(s["Action"], str) else s["Action"])}

    assert shown.exit_code == 0 and "Alert email: not confirmed" in shown.output, shown.output
    assert calls - {"sts:GetCallerIdentity"} == allowed  # GetCallerIdentity needs no permission
    [read] = [s for s in operator_policy() if s["Sid"] == "ReadTheAlertEmail"]
    # Exactly the stack's topic, as terraform/main.tf names it, in the example's account and region.
    assert read == {"Sid": "ReadTheAlertEmail", "Effect": "Allow", "Action": "sns:ListSubscriptionsByTopic",
                    "Resource": "arn:aws:sns:us-east-1:123456789012:alertx-alerts"}
