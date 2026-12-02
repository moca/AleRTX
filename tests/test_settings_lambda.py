"""The settings Lambda's invoke contract (``alertx.settings``), run in-process against the
emulator's config table and alert topic, as the CLI invokes it."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3
import pytest
from botocore.awsrequest import AWSResponse
from botocore.exceptions import (
    ConnectTimeoutError,
    EndpointConnectionError,
    NoCredentialsError,
    ParamValidationError,
    ReadTimeoutError,
)
from harness import World, request
from harness import invoke as invoke

from alertx import settings
from alertx.config_store import SCHEMA, ConfigUnavailable, requests_of, write_transaction
from alertx.engine import REQUEST_LEASE


@pytest.fixture
def stack(world: World, monkeypatch: pytest.MonkeyPatch) -> World:
    """The settings Lambda's environment, as terraform/main.tf sets it, on the World's tables."""
    monkeypatch.setenv("ALERTX_STACK", world.name)
    monkeypatch.setenv("ALERTX_CONFIG_TABLE", world.config_table_name)
    monkeypatch.setenv("ALERTX_STATE_TABLE", world.table_name)
    world.set_settings()
    return world


OP_ID = "4b0d6c1e-8f0a-4d3e-9a51-2f6c7d8e9f01"
TRAINING = request("training", candidates=[{"instance_type": "g4dn.xlarge", "instance_count": 1}])


def test_add_writes_the_request_as_the_first_version_and_ls_lists_it(stack: World) -> None:
    assert invoke("add", request=TRAINING)["ok"] is True

    assert stack.config().candidates[0].name == "training"
    assert invoke("ls") == {"api": 1, "ok": True, "version": 1, "requests": [TRAINING | {"id": 1}]}


def test_an_invalid_request_is_refused_with_the_validators_messages_and_nothing_is_written(stack: World) -> None:
    mac = request("training", candidates=[{"instance_type": "mac2.metal", "instance_count": 0}])

    assert invoke("add", request=mac) == {"api": 1, "ok": False, "errors": [
        "Request 'training' candidates[0].instance_type cannot be a Mac instance",
        "Request 'training' candidates[0].instance_count must be a positive integer",
    ]}
    assert invoke("ls")["version"] == 0


def test_a_grouped_request_with_a_malformed_region_is_refused_not_crashed(stack: World) -> None:
    grouped = request("training", "hold", [{"instance_type": "g4dn.xlarge", "instance_count": 1, "region": []}],
                      groups=["pool"])

    answer = invoke("add", request=grouped)

    assert answer["ok"] is False and any("candidates[0].region" in e for e in answer["errors"]), answer
    assert invoke("ls")["version"] == 0


def test_a_name_already_in_the_document_is_refused(stack: World) -> None:
    invoke("add", request=TRAINING)
    again = request("training", candidates=[{"instance_type": "g5.xlarge", "instance_count": 2}])

    assert invoke("add", request=again) == {"api": 1, "ok": False, "errors": [
        "Request 'training' already exists: pick another name",
    ]}
    assert invoke("ls")["requests"] == [TRAINING | {"id": 1}]


def named(name: str) -> dict[str, Any]:
    return request(name, candidates=[{"instance_type": "g4dn.xlarge", "instance_count": 1}])


def history(world: World) -> list[str]:
    """The document text of each history item, from version 1 on, until the first missing one."""
    dynamodb = boto3.client("dynamodb")
    versions: list[str] = []
    for version in range(1, 100):
        item = dynamodb.get_item(
            TableName=world.config_table_name, Key={"pk": {"S": f"config#v{version}"}}, ConsistentRead=True
        ).get("Item")
        if item is None:
            return versions
        versions.append(item["doc"]["S"])
    raise AssertionError("too many versions")


def test_an_add_that_loses_the_race_to_another_rereads_and_lands_after_it(stack: World) -> None:
    invoke("add", request=TRAINING)
    raced = False

    def other_add_first(**_: Any) -> None:
        nonlocal raced
        if not raced:
            raced = True
            assert invoke("add", request=named("second"))["version"] == 2

    events = boto3.DEFAULT_SESSION.events
    events.register("before-call.dynamodb.TransactWriteItems", other_add_first, unique_id="race")
    try:
        response = invoke("add", request=named("third"))
    finally:
        events.unregister("before-call.dynamodb.TransactWriteItems", unique_id="race")

    assert raced and response["ok"] and response["version"] == 3
    assert [[r["name"] for r in json.loads(doc)["requests"]] for doc in history(stack)] == [
        ["training"], ["training", "second"], ["training", "second", "third"],
    ]
    assert [r["name"] for r in invoke("ls")["requests"]] == ["training", "second", "third"]


@pytest.mark.parametrize("operation", ["GetItem", "BatchGetItem", "TransactWriteItems"])
def test_rm_retries_a_throttle_with_a_fresh_removal_window(stack: World, operation: str) -> None:
    assert invoke("add", request=TRAINING)["ok"]
    throttled_at: list[datetime] = []

    def throttle_once(_: dict[str, Any]) -> bool:
        if throttled_at:
            return False
        throttled_at.append(datetime.now(UTC))
        return True

    stack.faults.error(operation, "ThrottlingException", cycles=[0], when=throttle_once)
    stack.faults.cycle = 0
    reply = invoke("rm", based_on=1, name="training")
    assert reply["ok"], reply
    prompt = invoke("add", now=throttled_at[0] + timedelta(seconds=123), request=TRAINING)
    assert prompt.get("recently_removed") == ["training"], prompt


def test_rm_reports_exhausted_throttles(stack: World) -> None:
    assert invoke("add", request=TRAINING)["ok"]
    stack.faults.error("TransactWriteItems", "ThrottlingException", cycles=[0])
    stack.faults.cycle = 0
    reply = invoke("rm", based_on=1, name="training")
    assert "Nothing was written. Try again." in reply.get("errors", [])
    assert invoke("ls")["version"] == 1


def test_an_unreadable_document_is_never_written_over(stack: World) -> None:
    stack.write_document("{not json")

    response = invoke("add", request=TRAINING)

    assert response["ok"] is False
    assert response["errors"][0].startswith("The Requests document can't be read (malformed JSON: ")
    assert response["errors"][1:] == ["Nothing was written. Restore a good version from its history first."]
    assert len(history(stack)) == 1
    assert invoke("ls")["ok"] is False


def test_an_add_keeps_every_number_of_a_skipped_sibling_so_the_next_cycle_still_reads_the_rest(
    stack: World,
) -> None:
    odd = (
        '{"name": "odd", "mode": "notify", "candidates": [{"instance_type": "g5.xlarge", '
        '"instance_count": 1e400, "region": "us-east-1", "partial": false, '
        '"x": [-0.0, 1e-400, 123456789012345678901234567890]}]}'
    )
    stack.write_document(f'{{"requests": [{json.dumps(TRAINING)}, {odd}]}}')

    assert invoke("add", request=named("second"))["ok"] is True

    [*_, latest] = history(stack)
    assert odd in latest
    report = stack.run_cycle()
    assert sorted(p["request"] for p in report["probes"]) == [
        "second/g4dn.xlarge@us-east-1", "training/g4dn.xlarge@us-east-1",
    ]


def nested(depth: int) -> str:
    return '{"a": ' * depth + "1" + "}" * depth


def readable(doc: str) -> bool:
    try:
        requests_of({"schema": {"N": str(SCHEMA)}, "doc": {"S": doc}})
    except ConfigUnavailable:
        return False
    return True


def test_an_add_keeps_a_sibling_nested_as_deep_as_the_cycle_still_reads(stack: World) -> None:
    deepest = max(d for d in range(1, 5000, 50) if readable(f'{{"requests": [{nested(d)}]}}'))
    sibling = nested(deepest)
    stack.write_document(f'{{"requests": [{json.dumps(TRAINING)}, {sibling}]}}')

    assert invoke("add", request=named("second"))["ok"] is True

    [*_, latest] = history(stack)
    assert sibling in latest
    assert [r.get("name") for r in json.loads(latest)["requests"]] == ["training", None, "second"]


def test_an_add_keeps_the_requests_the_cycle_reads_of_a_document_with_a_repeated_key(stack: World) -> None:
    stack.write_document(f'{{ "requests" : {{"a": [1]}} , "requests":[ {json.dumps(TRAINING)} ] }}')

    assert invoke("add", request=named("second"))["ok"] is True

    assert [r["name"] for r in invoke("ls")["requests"]] == ["training", "second"]


def test_a_document_the_cycle_could_not_read_is_never_written(
    stack: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    invoke("add", request=TRAINING)
    monkeypatch.setattr(settings, "_appended", lambda item, added: '{"requests": [Infinity]}')  # an encoder bug

    response = invoke("add", request=named("second"))

    assert response["ok"] is False
    assert response["errors"][0].startswith(
        "The new Requests document would not be readable by the Cycle (malformed JSON: Infinity"
    )
    assert response["errors"][1:] == ["Nothing was written."]
    assert len(history(stack)) == 1


@pytest.mark.parametrize(
    ("event", "error"),
    [
        ({"api": 2, "op": "ls"}, "this settings Lambda speaks api 1, not 2: upgrade alertx or re-run `alertx deploy`"),
        ({"op": "ls"}, "this settings Lambda speaks api 1, not None: upgrade alertx or re-run `alertx deploy`"),
        ({"api": 1, "op": "other", "op_id": "x"}, "unknown op 'other'"),
        ({"api": True, "op": "ls", "op_id": OP_ID}, "this settings Lambda speaks api 1, not True: upgrade alertx or re-run `alertx deploy`"),
        ({"api": 1, "op": "add", "request": TRAINING}, "op_id must be a UUID, not None"),
        ({"api": 1, "op": "add", "op_id": "", "request": TRAINING}, "op_id must be a UUID, not ''"),
        ({"api": 1, "op": "ls", "op_id": "x"}, "op_id must be a UUID, not 'x'"),
    ],
)
def test_a_call_outside_the_contract_is_an_error_not_a_refusal(
    stack: World, event: dict[str, Any], error: str
) -> None:
    assert settings.handler(event, None) == {"api": 1, "ok": False, "error": error}


def test_an_aws_failure_is_returned_as_an_error_not_raised(stack: World) -> None:
    stack.faults.error("GetItem", "InternalServerError", cycles=[0])
    stack.faults.cycle = 0

    response = invoke("ls")

    assert response["ok"] is False and "InternalServerError" in response["error"]


def test_a_resent_add_returns_the_earlier_result_without_writing_again(stack: World) -> None:
    event = {"api": 1, "op": "add", "op_id": str(uuid.uuid4()), "request": TRAINING}
    first = settings.handler(event, None)

    assert settings.handler(dict(event), None) == first == {"api": 1, "ok": True, "version": 1, "emailed": True}
    assert len(history(stack)) == 1


def test_every_write_emails_the_change_to_the_alert_topic(stack: World) -> None:
    invoke("add", request=TRAINING)
    stack.alerts()
    invoke("add", request=named("second"))

    [email] = stack.alerts()
    assert (email.kind, email.request) == ("requests_changed", "second")
    assert email.subject == "AleRTX alertx: Requests changed (v2)"
    assert email.message.startswith(
        "Op: add\n"
        "Request: second\n"
        "Version: v1 → v2\n"
        "Requests: 1 → 2\n"
    )
    assert "training" not in email.message
    assert "If you didn't make this change" in email.message


def test_a_failed_email_still_counts_the_write_and_says_so(stack: World) -> None:
    stack.faults.error("Publish", "InternalErrorException", cycles=[0])
    stack.faults.cycle = 0

    response = invoke("add", request=TRAINING)

    assert response["ok"] is True and response["version"] == 1 and response["emailed"] is False
    assert "InternalErrorException" in response["email_error"]
    assert [r["name"] for r in invoke("ls")["requests"]] == ["training"]
    assert stack.alerts() == []


def test_an_email_whose_reply_was_lost_is_unknown_not_unsent(stack: World) -> None:
    stack.faults.reply_lost("Publish", cycles=[0])
    stack.faults.cycle = 0

    response = invoke("add", request=TRAINING)

    assert response == {"api": 1, "ok": True, "version": 1, "emailed": "unknown", "email_error": (
        'whether the change email went out is unknown (Read timeout on endpoint URL: "scripted by the fault '
        'layer"): a resend of this op sends it, perhaps again'
    )}
    assert [(a.kind, a.request) for a in stack.alerts()] == [("requests_changed", "training")]


class Body:
    def __init__(self, content: bytes) -> None:
        self.content = content

    def stream(self, **_: Any) -> Any:
        yield self.content


def test_an_email_refused_after_a_lost_reply_is_unknown_not_unsent(
    stack: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "2")

    def send(request: Any, **_: Any) -> Any:  # per HTTP attempt of one SDK call
        if "attempt=1;" in request.headers["amz-sdk-request"].decode():
            raise ReadTimeoutError(endpoint_url=request.url)  # SNS may have taken it
        error = b"<ErrorResponse><Error><Type>Sender</Type><Code>AuthorizationError</Code></Error></ErrorResponse>"
        return AWSResponse(request.url, 403, {}, Body(error))

    events = boto3.DEFAULT_SESSION.events
    events.register("before-send.sns.Publish", send, unique_id="send")
    try:
        response = invoke("add", request=TRAINING)
    finally:
        events.unregister("before-send.sns.Publish", unique_id="send")

    assert response["emailed"] == "unknown"
    assert "AuthorizationError" in response["email_error"]


def test_a_refused_or_resent_add_sends_no_email(stack: World) -> None:
    event = {"api": 1, "op": "add", "op_id": str(uuid.uuid4()), "request": TRAINING}
    settings.handler(event, None)
    stack.alerts()

    settings.handler(event, None)
    invoke("add", request=TRAINING)

    assert stack.alerts() == []


def test_a_resend_after_another_write_still_returns_its_earlier_result(stack: World) -> None:
    event = {"api": 1, "op": "add", "op_id": str(uuid.uuid4()), "request": TRAINING}
    settings.handler(event, None)
    invoke("add", request=named("second"))

    assert settings.handler(dict(event), None) == {"api": 1, "ok": True, "version": 1, "emailed": True}
    assert len(history(stack)) == 2


@pytest.mark.parametrize("event", [None, [], "add"])
def test_an_event_that_is_not_an_object_is_an_error(stack: World, event: Any) -> None:
    assert settings.handler(event, None) == {"api": 1, "ok": False, "error": "the event must be a JSON object"}


def test_an_op_id_reused_for_another_request_is_refused(stack: World) -> None:
    settings.handler({"api": 1, "op": "add", "op_id": OP_ID, "request": TRAINING}, None)

    assert settings.handler({"api": 1, "op": "add", "op_id": OP_ID, "request": named("second")}, None) == {
        "api": 1, "ok": False, "errors": ["op_id reused for a different request"],
    }
    assert [r["name"] for r in invoke("ls")["requests"]] == ["training"]


def test_a_resend_over_an_unreadable_document_is_refused_too(stack: World) -> None:
    event = {"api": 1, "op": "add", "op_id": OP_ID, "request": TRAINING}
    settings.handler(event, None)
    dynamodb = boto3.client("dynamodb")
    receipts = dynamodb.get_item(
        TableName=stack.config_table_name, Key={"pk": {"S": "config"}}, ConsistentRead=True
    )["Item"]["recent_ops"]
    dynamodb.transact_write_items(**write_transaction(
        stack.config_table_name, "{not json", current=1, at=stack.now, extra={"recent_ops": receipts}
    ))

    response = settings.handler(event, None)

    assert response["ok"] is False
    assert response["errors"][0].startswith("The Requests document can't be read (malformed JSON: ")


def test_a_write_whose_reply_was_lost_is_emailed_once_by_the_same_invocation(stack: World) -> None:
    committed = False

    def commit_then_lose_the_reply(params: dict[str, Any]) -> None:
        nonlocal committed
        if not committed:
            committed = True
            landed = {k: v for k, v in params.items() if k != "ClientRequestToken"}  # not idempotent with this call
            boto3.client("dynamodb").transact_write_items(**landed)  # it lands; this call is then cancelled

    stack.faults.before_call("TransactWriteItems", commit_then_lose_the_reply, cycles=[0])
    stack.faults.cycle = 0

    response = settings.handler({"api": 1, "op": "add", "op_id": OP_ID, "request": TRAINING}, None)

    assert response == {"api": 1, "ok": True, "version": 1, "emailed": True}
    assert len(history(stack)) == 1
    assert [(a.kind, a.request) for a in stack.alerts()] == [("requests_changed", "training")]


def test_a_write_whose_reply_timed_out_is_emailed_once_by_the_same_invocation(stack: World) -> None:
    stack.faults.reply_lost("TransactWriteItems", cycles=[0])
    stack.faults.cycle = 0

    response = settings.handler({"api": 1, "op": "add", "op_id": OP_ID, "request": TRAINING}, None)

    assert response == {"api": 1, "ok": True, "version": 1, "emailed": True}
    assert len(history(stack)) == 1
    assert [(a.kind, a.request) for a in stack.alerts()] == [("requests_changed", "training")]


def test_a_last_attempt_whose_reply_timed_out_is_found_committed_and_emailed(stack: World) -> None:
    races = iter(["first", "second"])
    attempts = 0

    def another_add_first(params: dict[str, Any], **_: Any) -> None:
        if b"third" in params["body"] and (other := next(races, None)) is not None:
            assert invoke("add", request=named(other))["ok"] is True

    def third_attempt(params: dict[str, Any]) -> bool:
        nonlocal attempts
        ours = "third" in json.dumps(params)
        attempts += ours
        return ours and attempts == 3

    stack.faults.reply_lost("TransactWriteItems", cycles=[0], when=third_attempt)
    stack.faults.cycle = 0
    events = boto3.DEFAULT_SESSION.events
    events.register("before-call.dynamodb.TransactWriteItems", another_add_first, unique_id="race")
    try:
        response = settings.handler({"api": 1, "op": "add", "op_id": OP_ID, "request": named("third")}, None)
    finally:
        events.unregister("before-call.dynamodb.TransactWriteItems", unique_id="race")

    assert attempts == 3
    assert response == {"api": 1, "ok": True, "version": 3, "emailed": True}
    [*_, latest] = history(stack)
    assert [r["name"] for r in json.loads(latest)["requests"]] == ["first", "second", "third"]
    assert [(a.kind, a.request) for a in stack.alerts()].count(("requests_changed", "third")) == 1


class LostReply:
    """A before_call script for TransactWriteItems: each attempt times out with no reply, after
    it lands (``lands``), or held to land later (``held``); then ``after`` runs, once."""

    def __init__(self, *, lands: bool, after: Any = None) -> None:
        self.lands, self.after = lands, after
        self.held: list[dict[str, Any]] = []
        self.attempts = 0
        self._inside = False

    def __call__(self, params: dict[str, Any]) -> None:
        if self._inside:  # the script's own writes
            return
        self.attempts += 1
        landed = {k: v for k, v in params.items() if k != "ClientRequestToken"}
        self._inside = True
        try:
            if self.lands:
                boto3.client("dynamodb").transact_write_items(**landed)
            else:
                self.held.append(landed)
            if self.after is not None:
                after, self.after = self.after, None
                after(landed)
        finally:
            self._inside = False
        raise ReadTimeoutError(endpoint_url="scripted by the test")


def rewrite_clearing_the_receipts(world: World) -> Any:
    """An ``after`` that writes the landed document again as docs/configuration.md does, which
    keeps its Requests but clears ``recent_ops``."""

    def rewrite(landed: dict[str, Any]) -> None:
        doc = landed["TransactItems"][0]["Put"]["Item"]["doc"]["S"]
        boto3.client("dynamodb").transact_write_items(
            **write_transaction(world.config_table_name, doc, current=1, at=world.now)
        )

    return rewrite


def test_a_lost_reply_whose_receipt_a_manual_write_cleared_is_found_in_the_history_and_emailed_once(
    stack: World,
) -> None:
    lost = LostReply(lands=True, after=rewrite_clearing_the_receipts(stack))
    stack.faults.before_call("TransactWriteItems", lost, cycles=[0])
    stack.faults.cycle = 0

    response = settings.handler({"api": 1, "op": "add", "op_id": OP_ID, "request": TRAINING}, None)

    assert response == {"api": 1, "ok": True, "version": 1, "emailed": True}
    assert lost.attempts == 1
    assert len(history(stack)) == 2
    assert [(a.kind, a.request) for a in stack.alerts()] == [("requests_changed", "training")]


def test_a_lost_reply_whose_recovery_reads_fail_is_unknown_with_its_op_id_and_a_resend_settles_it(
    stack: World,
) -> None:
    lost = LostReply(lands=True)
    stack.faults.before_call("TransactWriteItems", lost, cycles=[0])
    stack.faults.reply_lost("GetItem", cycles=[0], when=lambda _: lost.attempts > 0)
    stack.faults.cycle = 0
    event = {"api": 1, "op": "add", "op_id": OP_ID, "request": TRAINING}

    response = settings.handler(event, None)

    assert response["ok"] is False and response["unknown"] is True and response["op_id"] == OP_ID
    assert "Read timeout" in response["error"]
    assert set(response) == {"api", "ok", "unknown", "op_id", "error"}
    assert stack.alerts() == []
    stack.faults.cycle = None

    assert settings.handler(dict(event), None) == {"api": 1, "ok": True, "version": 1, "emailed": True}
    assert len(history(stack)) == 1
    assert [(a.kind, a.request) for a in stack.alerts()] == [("requests_changed", "training")]


def test_a_write_that_lands_after_the_last_read_is_unknown_not_a_race_and_a_resend_settles_it(stack: World) -> None:
    lost = LostReply(lands=False)
    stack.faults.before_call("TransactWriteItems", lost, cycles=[0])
    stack.faults.cycle = 0
    event = {"api": 1, "op": "add", "op_id": OP_ID, "request": TRAINING}

    response = settings.handler(event, None)
    stack.faults.cycle = None
    boto3.client("dynamodb").transact_write_items(**lost.held[0])  # DynamoDB applies it late

    assert response == {"api": 1, "ok": False, "unknown": True, "op_id": OP_ID, "error": (
        "a write's reply was lost, and whether it committed Requests version v1 is unknown"
    )}
    assert lost.attempts == settings.TRIES
    assert settings.handler(dict(event), None) == {"api": 1, "ok": True, "version": 1, "emailed": True}
    assert len(history(stack)) == 1
    assert [(a.kind, a.request) for a in stack.alerts()] == [("requests_changed", "training")]


class Killed(BaseException):
    """The Lambda timed out: nothing of the invocation runs on."""


def test_a_resend_emails_a_write_whose_invocation_died_before_its_email_and_only_once(stack: World) -> None:
    def die(_: dict[str, Any]) -> None:
        raise Killed()

    stack.faults.before_call("Publish", die, cycles=[0])
    stack.faults.cycle = 0
    event = {"api": 1, "op": "add", "op_id": OP_ID, "request": TRAINING}
    with pytest.raises(Killed):
        settings.handler(event, None)
    stack.faults.cycle = None

    assert settings.handler(dict(event), None) == {"api": 1, "ok": True, "version": 1, "emailed": True}
    assert settings.handler(dict(event), None) == {"api": 1, "ok": True, "version": 1, "emailed": True}
    assert [(a.kind, a.request) for a in stack.alerts()] == [("requests_changed", "training")]
    assert len(history(stack)) == 1


def test_a_resend_after_a_failed_email_sends_it_and_says_so(stack: World) -> None:
    stack.faults.error("Publish", "InternalErrorException", cycles=[0])
    stack.faults.cycle = 0
    event = {"api": 1, "op": "add", "op_id": OP_ID, "request": TRAINING}
    assert settings.handler(event, None)["emailed"] is False
    stack.faults.cycle = None

    assert settings.handler(dict(event), None) == {"api": 1, "ok": True, "version": 1, "emailed": True}
    assert [(a.kind, a.request) for a in stack.alerts()] == [("requests_changed", "training")]


def test_a_resend_that_commits_again_after_a_manual_write_is_emailed_again(stack: World) -> None:
    event = {"api": 1, "op": "add", "op_id": OP_ID, "request": TRAINING}
    settings.handler(event, None)
    boto3.client("dynamodb").transact_write_items(**write_transaction(  # docs/configuration.md: clears recent_ops
        stack.config_table_name, '{"requests": []}', current=1, at=stack.now
    ))
    stack.alerts()

    assert settings.handler(dict(event), None) == {"api": 1, "ok": True, "version": 3, "emailed": True}
    assert [(a.kind, a.request) for a in stack.alerts()] == [("requests_changed", "training")]


def marker_reads(times: int) -> Any:
    """A ``when`` that matches the first ``times`` reads of an ``emailed#`` item."""
    left = times

    def when(params: dict[str, Any]) -> bool:
        nonlocal left
        if not params["Key"]["pk"]["S"].startswith("emailed#") or not left:
            return False
        left -= 1
        return True

    return when


def test_a_resend_whose_delivery_record_read_times_out_once_reads_it_again_and_sends_no_second_email(
    stack: World,
) -> None:
    event = {"api": 1, "op": "add", "op_id": OP_ID, "request": TRAINING}
    settings.handler(event, None)
    stack.faults.reply_lost("GetItem", cycles=[0], when=marker_reads(1))
    stack.faults.cycle = 0

    assert settings.handler(dict(event), None) == {"api": 1, "ok": True, "version": 1, "emailed": True}
    assert [(a.kind, a.request) for a in stack.alerts()] == [("requests_changed", "training")]


def test_a_resend_that_cant_read_its_delivery_record_sends_no_email_and_says_whether_one_went_out_is_unknown(
    stack: World,
) -> None:
    event = {"api": 1, "op": "add", "op_id": OP_ID, "request": TRAINING}
    settings.handler(event, None)
    stack.alerts()
    stack.faults.reply_lost("GetItem", cycles=[0], when=marker_reads(2))
    stack.faults.cycle = 0

    response = settings.handler(dict(event), None)

    assert response == {"api": 1, "ok": True, "version": 1, "emailed": "unknown", "email_error": (
        "whether the change email went out couldn't be read (Read timeout on endpoint URL: "
        '"scripted by the fault layer"), so it wasn\'t sent again: a resend of this op settles it'
    )}
    assert stack.alerts() == []


class Cancelled:
    """A before_call script that cancels TransactWriteItems as DynamoDB does, with these
    reasons, and counts the attempts."""

    def __init__(self, *reasons: dict[str, str]) -> None:
        self.reasons = list(reasons)
        self.attempts = 0

    def __call__(self, _: dict[str, Any]) -> None:
        self.attempts += 1
        reasons = self.reasons
        dynamodb = boto3.client("dynamodb")
        codes = ", ".join(r["Code"] for r in reasons)
        raise dynamodb.exceptions.TransactionCanceledException({
            "Error": {
                "Code": "TransactionCanceledException",
                "Message": f"Transaction cancelled, please refer cancellation reasons for specific reasons [{codes}]",
            },
            "CancellationReasons": list(reasons),
            "ResponseMetadata": {"HTTPStatusCode": 400},
        }, "TransactWriteItems")


def test_a_document_over_the_item_size_limit_is_refused_without_retrying(stack: World) -> None:
    cancel = Cancelled(
        {"Code": "ValidationError", "Message": "Item size has exceeded the maximum allowed size"}, {"Code": "None"},
    )
    stack.faults.before_call("TransactWriteItems", cancel, cycles=[0])
    stack.faults.cycle = 0

    response = invoke("add", request=TRAINING)

    assert response == {"api": 1, "ok": False, "errors": [
        "the Requests document would exceed DynamoDB's 400 KB item limit",
    ]}
    assert cancel.attempts == 1


def test_the_emulators_item_size_error_is_refused_the_same_way(stack: World) -> None:
    filler = {"name": "filler", "mode": "notify", "candidates": [], "x": "x" * 409_300}  # skipped; 400 KiB is 409,600 bytes
    stack.write_document({"requests": [filler]})

    response = invoke("add", request=TRAINING)

    assert response == {"api": 1, "ok": False, "errors": [
        "the Requests document would exceed DynamoDB's 400 KB item limit",
    ]}
    assert len(history(stack)) == 1


def test_another_cancellation_is_an_error_not_a_race(stack: World) -> None:
    cancel = Cancelled({"Code": "ThrottlingError", "Message": "Throughput exceeds the current capacity"}, {"Code": "None"})
    stack.faults.before_call("TransactWriteItems", cancel, cycles=[0])
    stack.faults.cycle = 0

    response = invoke("add", request=TRAINING)

    assert response["ok"] is False
    assert response["error"] == "the write was cancelled (ThrottlingError, None): nothing was written; try again"
    assert cancel.attempts == 1


@pytest.mark.parametrize("error", [ParamValidationError(report="Invalid type for parameter"), NoCredentialsError()])
def test_an_sdk_failure_before_the_write_is_sent_is_an_error_not_a_lost_reply(stack: World, error: Exception) -> None:
    attempts = 0

    def fail(_: dict[str, Any]) -> None:
        nonlocal attempts
        attempts += 1
        raise error

    stack.faults.before_call("TransactWriteItems", fail, cycles=[0])
    stack.faults.cycle = 0

    response = invoke("add", request=TRAINING)

    assert response == {"api": 1, "ok": False, "error": str(error)}
    assert attempts == 1


@pytest.mark.parametrize("error", [
    ConnectTimeoutError(endpoint_url="https://dynamodb.us-east-1.amazonaws.com/"),
    EndpointConnectionError(endpoint_url="https://dynamodb.us-east-1.amazonaws.com/"),
])
def test_a_write_that_never_reaches_dynamodb_says_so_not_that_the_document_changed(
    stack: World, error: Exception
) -> None:
    attempts = 0

    def fail(_: dict[str, Any]) -> None:
        nonlocal attempts
        attempts += 1
        raise error

    stack.faults.before_call("TransactWriteItems", fail, cycles=[0])
    stack.faults.cycle = 0

    response = invoke("add", request=TRAINING)

    assert response == {"api": 1, "ok": False, "error": f"could not reach DynamoDB: {type(error).__name__} ({error})"}
    assert attempts == settings.TRIES
    assert history(stack) == []


def test_a_write_whose_sdk_retries_cant_connect_after_a_lost_reply_is_unknown(
    stack: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "2")
    held: list[dict[str, Any]] = []

    def send(request: Any, **_: Any) -> None:  # per HTTP attempt of one SDK call
        if "attempt=1;" in request.headers["amz-sdk-request"].decode():
            held.append({k: v for k, v in json.loads(request.body).items() if k != "ClientRequestToken"})
            raise ReadTimeoutError(endpoint_url=request.url)  # sent; it lands late
        raise ConnectTimeoutError(endpoint_url=request.url)

    events = boto3.DEFAULT_SESSION.events
    events.register("before-send.dynamodb.TransactWriteItems", send, unique_id="send")
    event = {"api": 1, "op": "add", "op_id": OP_ID, "request": TRAINING}
    try:
        response = settings.handler(event, None)
    finally:
        events.unregister("before-send.dynamodb.TransactWriteItems", unique_id="send")
    boto3.client("dynamodb").transact_write_items(**held[0])

    assert response["ok"] is False and response["unknown"] is True and response["op_id"] == OP_ID
    assert len(held) == settings.TRIES
    assert settings.handler(dict(event), None) == {"api": 1, "ok": True, "version": 1, "emailed": True}
    assert [(a.kind, a.request) for a in stack.alerts()] == [("requests_changed", "training")]


def test_a_cancellation_without_a_failed_condition_is_an_error_not_a_race(stack: World) -> None:
    cancel = Cancelled({"Code": "None"}, {"Code": "None"})
    stack.faults.before_call("TransactWriteItems", cancel, cycles=[0])
    stack.faults.cycle = 0

    response = invoke("add", request=TRAINING)

    assert response["ok"] is False
    assert response["error"] == "the write was cancelled (None, None): nothing was written; try again"
    assert cancel.attempts == 1


def test_a_missing_current_document_over_its_history_is_named_with_the_way_out(stack: World) -> None:
    invoke("add", request=TRAINING)
    stack.delete_document()

    response = invoke("add", request=named("second"))

    assert response == {"api": 1, "ok": False, "errors": [
        "The current Requests document is missing, but its history already has version 1.",
        "Nothing was written. Restore the latest version from the history first (docs/configuration.md).",
    ]}


def test_an_add_that_loses_the_race_to_the_same_name_is_refused_and_only_the_winner_is_emailed(stack: World) -> None:
    raced = False

    def same_name_first(**_: Any) -> None:
        nonlocal raced
        if not raced:
            raced = True
            assert invoke("add", request=TRAINING)["version"] == 1

    events = boto3.DEFAULT_SESSION.events
    events.register("before-call.dynamodb.TransactWriteItems", same_name_first, unique_id="race")
    try:
        response = invoke("add", request=named("training"))
    finally:
        events.unregister("before-call.dynamodb.TransactWriteItems", unique_id="race")

    assert raced
    assert response == {"api": 1, "ok": False, "errors": ["Request 'training' already exists: pick another name"]}
    assert len(history(stack)) == 1
    assert [(a.kind, a.request) for a in stack.alerts()] == [("requests_changed", "training")]


@pytest.mark.parametrize(("others", "answer"), [
    (49, {"ok": True, "version": 1, "emailed": True}),
    (50, {"ok": False, "errors": ["Request 'training' already exists: pick another name"]}),
])
def test_a_resend_is_remembered_for_the_49_writes_after_it(stack: World, others: int, answer: dict[str, Any]) -> None:
    event = {"api": 1, "op": "add", "op_id": OP_ID, "request": TRAINING}
    settings.handler(event, None)
    for n in range(others):
        invoke("add", request=named(f"other{n}"))
    stack.alerts()

    assert settings.handler(dict(event), None) == {"api": 1, **answer}
    assert len(history(stack)) == 1 + others
    assert stack.alerts() == []


def test_the_lambda_reads_the_document_consistently(stack: World) -> None:
    reads: list[dict[str, Any]] = []
    events = boto3.DEFAULT_SESSION.events
    events.register("provide-client-params.dynamodb.GetItem", lambda params, **_: reads.append(dict(params)),
                    unique_id="reads")
    try:
        invoke("add", request=TRAINING)
        invoke("ls")
    finally:
        events.unregister("provide-client-params.dynamodb.GetItem", unique_id="reads")

    assert reads and all(r.get("ConsistentRead") is True for r in reads)


def test_a_time_zone_the_runtime_cant_resolve_is_refused(stack: World) -> None:
    madird = {**TRAINING, "search_schedule": {"timezone": "Europe/Madird", "days": ["MON"], "slots": ["09:00-10:00"]}}

    assert invoke("add", request=madird) == {"api": 1, "ok": False, "errors": [
        "Request 'training' search_schedule.timezone 'Europe/Madird' is not in the time zone database",
    ]}


def test_stale_edit_leaves_the_current_request_intact(stack: World) -> None:
    invoke("add", request=TRAINING)
    result = invoke("edit", name="training", based_on=0, request=TRAINING)
    assert result == {"api": 1, "ok": False, "stale": True, "version": 1}
    assert len(history(stack)) == 1


def test_edit_and_rm_preserve_the_text_of_an_untouched_entry(stack: World) -> None:
    odd = '{"unsupported" : [1e400, -0.0]}'
    stack.write_document(f'{{"requests":[{odd},{json.dumps(TRAINING)}]}}')
    changed = TRAINING | {"mode": "hold"}
    assert invoke("edit", based_on=1, name="training", request=changed)["ok"]
    assert invoke("rm", based_on=2, name="training")["ok"]
    assert all(odd in doc for doc in history(stack))


@pytest.mark.parametrize("lost_reply", [False, True])
def test_reuse_after_the_window_reports_the_earlier_search(stack: World, lost_reply: bool) -> None:
    held = TRAINING | {"mode": "hold"}
    assert invoke("add", request=held)["ok"]
    if lost_reply:
        stack.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    stack.run_cycle()
    assert invoke("rm", now=stack.now, based_on=1, name="training")["ok"]
    prompt = invoke("add", now=stack.now + timedelta(minutes=5), request=held)
    assert prompt.get("confirm_version") == 2 and "recently_removed" not in prompt
    if lost_reply:
        assert prompt["pending_names"] == ["training"]
    else:
        [reservation] = stack.reservations()
        assert [h["reservation"] for h in prompt["holds"]] == [reservation["CapacityReservationId"]]


def test_readding_a_removed_request_after_its_create_settles(stack: World) -> None:
    assert invoke("add", request=TRAINING)["ok"]
    stack.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    stack.run_cycle()
    removed_at = stack.now
    assert invoke("rm", now=removed_at, based_on=1, name="training")["pending"]
    assert invoke("add", now=removed_at, request=TRAINING)["pending_names"] == ["training"]

    stack.run_cycle()
    assert stack.is_settled("training~1/g4dn.xlarge@us-east-1")
    assert "in_flight" in stack.stored_request_candidates("training~1")
    # After Recovery, only the recent-removal window (a re-add within the Lease after `rm`) still needs confirmation.
    prompt = invoke("add", now=removed_at + timedelta(seconds=1), request=TRAINING)
    assert prompt["confirm_version"] == 2 and prompt["recently_removed"] == ["training"]
    assert prompt["pending"] is False and prompt["pending_names"] == []
    added = invoke("add", now=removed_at + REQUEST_LEASE + timedelta(seconds=4), request=TRAINING)
    assert added["ok"], added


def reuse_at_candidate_write(
    stack: World, operation: str, candidate: str, op: str, **fields: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Remove training~1 and attempt reuse before its Candidate writes the claim or intent."""
    replies: list[dict[str, Any]] = []

    def reuse(params: dict[str, Any]) -> None:
        key = params.get("Key", params.get("Item", {}))
        if replies or key["pk"]["S"] != stack.pk(candidate):
            return
        shared = stack.stored_request_candidates("training~1")
        assert shared["in_flight"]["candidate"] == candidate
        assert datetime.fromisoformat(shared["lease_until"]) > stack.now
        assert "probe_intent" not in stack.stored_request(candidate)
        replies.append(invoke("rm", now=stack.now, based_on=1, name="training"))
        replies.append(invoke(op, now=stack.now, **fields))

    stack.faults.before_call(operation, reuse, cycles=[0])
    stack.run_cycle()
    removed, added = replies
    return removed, added


@pytest.mark.parametrize(("mode", "operation", "types"), [
    ("notify", "UpdateItem", ["g4dn.xlarge"]), ("hold", "UpdateItem", ["g4dn.xlarge"]),
    ("notify", "PutItem", ["g4dn.xlarge"]), ("hold", "PutItem", ["g4dn.xlarge"]),
    ("hold", "UpdateItem", ["g4dn.xlarge", "g5.xlarge", "g6.xlarge"]),
])
def test_reuse_before_candidate_write(stack: World, mode: str, operation: str, types: list[str]) -> None:
    raw = request("training", mode, [{"instance_type": t, "instance_count": 1} for t in types])
    assert invoke("add", request=raw)["ok"]
    for instance_type in types[:-1]:
        for zone in range(1, 7):
            stack.faults.no_capacity(instance_type, f"use1-az{zone}", cycles=[0])
    candidate = f"training~1/{types[-1]}@us-east-1"
    removed, added = reuse_at_candidate_write(stack, operation, candidate, "add", request=raw)
    assert removed["pending"]
    assert added.get("confirm_version") == 2 and added["pending_names"] == ["training"], added
    stack.run_cycle()
    reservations = stack.reservations()
    assert len(reservations) == 1
    assert reservations[0]["State"] == ("active" if mode == "hold" else "cancelled")


def test_reuse_before_the_list_records_its_candidate(stack: World) -> None:
    raw = TRAINING | {"mode": "hold"}
    assert invoke("add", request=raw)["ok"]
    replies: list[dict[str, Any]] = []

    def before_marker(params: dict[str, Any]) -> None:
        item = params["Item"]
        if replies or item["pk"]["S"] != "candidates#training~1" or "in_flight" not in item:
            return
        shared = stack.stored_request_candidates("training~1")
        assert "in_flight" not in shared
        assert datetime.fromisoformat(shared["lease_until"]) > stack.now
        replies.append(invoke("rm", now=stack.now, based_on=1, name="training"))
        replies.append(invoke("add", now=stack.now, request=raw))

    stack.faults.before_call("PutItem", before_marker, cycles=[0])
    stack.run_cycle()
    removed, added = replies
    stack.run_cycle()
    assert added.get("confirm_version") == 2 and added["pending_names"] == ["training"], added
    assert removed["pending"]
    assert [r["State"] for r in stack.reservations()] == ["active"]


def test_removed_marker_prompts_until_an_abandoned_list_lease_expires(stack: World) -> None:
    assert invoke("add", request=TRAINING)["ok"]
    stack.faults.error("PutItem", "AccessDeniedException", cycles=[0], when=lambda p: (
        p["Item"]["pk"]["S"] == "candidates#training~1" and "lease_until" not in p["Item"]
    ))
    stack.run_cycle()
    shared = stack.stored_request_candidates("training~1")
    candidate = shared["in_flight"]["candidate"]
    assert stack.is_settled(candidate)
    expires = datetime.fromisoformat(shared["lease_until"])
    before = expires - timedelta(microseconds=1)
    assert invoke("rm", now=before, based_on=1, name="training")["pending"]
    prompt = invoke("add", now=before, request=TRAINING)
    assert prompt.get("confirm_version") == 2 and prompt["pending_names"] == ["training"], prompt
    # At Lease expiry the recent-removal window is still open.
    prompt = invoke("add", now=expires, request=TRAINING)
    assert prompt["confirm_version"] == 2 and prompt["recently_removed"] == ["training"]
    assert prompt["pending"] is False and prompt["pending_names"] == []
    added = invoke("add", now=before + REQUEST_LEASE + timedelta(seconds=4), request=TRAINING)
    assert added["ok"], added


def test_rm_records_the_in_flight_generation_after_the_list_lease_expires(stack: World) -> None:
    assert invoke("add", request=TRAINING)["ok"]
    stack.faults.error("PutItem", "AccessDeniedException", cycles=[0], when=lambda p: (
        p["Item"]["pk"]["S"] == "candidates#training~1" and "lease_until" not in p["Item"]
    ))
    stack.run_cycle()
    shared = stack.stored_request_candidates("training~1")
    assert stack.is_settled(shared["in_flight"]["candidate"])
    after = datetime.fromisoformat(shared["lease_until"]) + timedelta(seconds=1)
    reply = invoke("rm", now=after, based_on=1, name="training")
    assert reply["pending"] is True
    removed, _ = owner_metadata(stack)
    assert removed["training"] == ["training~1"]


def test_confirmed_reuse_keeps_the_old_hold_while_the_new_create_is_unresolved(stack: World) -> None:
    raw = TRAINING | {"mode": "hold"}
    assert invoke("add", request=raw)["ok"]
    candidate = "training~1/g4dn.xlarge@us-east-1"
    _, added = reuse_at_candidate_write(stack, "PutItem", candidate, "add", request=raw, confirm_version=2)
    assert added["version"] == 3
    old_hold, = stack.reservations()
    stack.faults.reply_lost("CreateCapacityReservation", cycles=[1])
    stack.run_cycle()
    assert invoke("rm", based_on=3, name="training")["pending"]
    prompt = invoke("add", request=raw)
    assert prompt["confirm_version"] == 4
    assert prompt["pending_names"] == ["training"]
    assert [h["reservation"] for h in prompt["holds"]] == [old_hold["CapacityReservationId"]]

    stack.run_cycle()
    prompt = invoke("add", request=raw)
    assert prompt["confirm_version"] == 4
    assert prompt["pending"] is False
    assert {h["reservation"] for h in prompt["holds"]} == {r["CapacityReservationId"] for r in stack.reservations()}


def test_restore_waits_for_the_cycle_and_its_last_alert(stack: World) -> None:
    assert invoke("add", request=TRAINING)["ok"]
    candidate = "training~1/g4dn.xlarge@us-east-1"
    stack.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    restore: dict[str, Any] = {"based_on": 2, "requests": texts(TRAINING)}
    _, prompt = reuse_at_candidate_write(stack, "UpdateItem", candidate, "restore", **restore)
    assert prompt.get("confirm_version") == 2, prompt

    stack.faults.error("Publish", "AccessDenied", cycles=[1])
    stack.run_cycle()
    item = stack.stored_request(candidate)
    assert item["pending_alerts"]
    assert not {"probe_intent", "hold", "pending_release"}.intersection(item)
    prompt = invoke("restore", **restore)
    assert prompt["confirm_version"] == 2 and prompt["pending_names"] == ["training"]

    stack.run_cycle()
    assert stack.is_settled(candidate)
    assert "lease_until" not in stack.stored_request(candidate)
    assert [a.kind for a in stack.alerts()].count("available") == 1
    assert stack.stored_request_candidates("training~1")["in_flight"]["candidate"] == candidate
    answer = invoke("restore", now=stack.now, **restore)
    assert answer["ok"] and answer["version"] == 3, answer


def test_finished_list_lease_reports_only_the_winners_hold(stack: World) -> None:
    raw = TRAINING | {"mode": "hold"}
    assert invoke("add", request=raw)["ok"]
    stack.run_cycle()
    hold, = stack.reservations()
    replies: list[dict[str, Any]] = []

    def before_list_save(params: dict[str, Any]) -> None:
        if params["Item"]["pk"]["S"] == "candidates#training~1" and not replies:
            shared = stack.stored_request_candidates("training~1")
            assert datetime.fromisoformat(shared["lease_until"]) > stack.now
            replies.append(invoke("rm", now=stack.now, based_on=1, name="training"))
            replies.append(invoke("add", now=stack.now, request=raw))

    stack.faults.before_call("PutItem", before_list_save, cycles=[1])
    stack.run_cycle()
    removed, prompt = replies
    assert prompt["confirm_version"] == 2
    for reply in (removed, prompt):
        assert [h["reservation"] for h in reply["holds"]] == [hold["CapacityReservationId"]]
        assert reply["pending"] is False
    assert prompt["pending_names"] == []


def test_readding_a_finished_request_probes_under_its_new_id(stack: World) -> None:
    raw = TRAINING | {"mode": "hold"}
    assert invoke("add", request=raw)["ok"]
    stack.run_cycle()
    assert invoke("rm", based_on=1, name="training")["ok"]
    assert invoke("add", request=raw, confirm_version=2)["ok"]
    report = stack.run_cycle()
    assert report["recovered_request_ids"] == [1]
    assert len(stack.ec2_calls_of("CreateCapacityReservation")) == 2
    assert json.loads(history(stack)[-1])["requests"][0]["id"] == 3


@pytest.mark.parametrize("op", ["edit", "rm"])
def test_lost_mutation_reply_settles_from_immutable_history(stack: World, op: str) -> None:
    invoke("add", request=TRAINING)

    def clear_receipts(landed: dict[str, Any]) -> None:
        doc = landed["TransactItems"][0]["Put"]["Item"]["doc"]["S"]
        boto3.client("dynamodb").transact_write_items(**write_transaction(
            stack.config_table_name, doc, current=2, at=stack.now))

    lost = LostReply(lands=True, after=clear_receipts)
    stack.faults.before_call("TransactWriteItems", lost, cycles=[0])
    stack.faults.cycle = 0
    response = invoke(op, name="training", based_on=1, request=TRAINING | {"mode": "hold"})
    assert response["ok"] and response["version"] == 2 and response["emailed"]
    assert lost.attempts == 1


def test_same_name_search_after_hold_ended_retires_the_old_candidate(stack: World) -> None:
    raw = TRAINING | {"mode": "hold"}
    assert invoke("add", request=raw)["ok"]
    stack.run_cycle()
    [reservation] = stack.reservations()
    boto3.client("ec2").cancel_capacity_reservation(CapacityReservationId=reservation["CapacityReservationId"])
    assert invoke("rm", based_on=1, name="training")["ok"]
    assert invoke("add", request=raw, confirm_version=2)["ok"]
    stack.run_cycle()
    assert len(stack.ec2_calls_of("CreateCapacityReservation")) == 2
    assert stack.is_retired("training~1/g4dn.xlarge@us-east-1")
    assert stack.stored_request_candidates("training~3")["finished"]


def test_edit_type_settles_old_candidate_lookup_only_with_readable_alerts(stack: World) -> None:
    raw = TRAINING | {"mode": "hold"}
    assert invoke("add", request=raw)["ok"]
    stack.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    stack.run_cycle()
    changed = raw | {"candidates": [raw["candidates"][0] | {"instance_type": "g5.xlarge"}]}
    assert invoke("edit", request=changed, name="training", based_on=1)["ok"]
    for _ in range(3):
        stack.run_cycle()
    assert len(stack.ec2_calls_of("CreateCapacityReservation")) == 1
    [held] = [a for a in stack.alerts() if a.kind == "hold"]
    assert held.request is not None  # only a restore's change email names none
    assert "~" not in held.subject + held.message + held.request
    assert "training/g4dn.xlarge@us-east-1" in held.message
    assert stack.stored_request_candidates("training~1")["finished"]


def test_cycle_reads_manual_and_generated_keys_together(stack: World) -> None:
    stack.write_document(json.dumps({"requests": [named("manual")]}))
    assert invoke("add", request=TRAINING)["ok"]
    report = stack.run_cycle()
    assert {p["request"].partition("/")[0]: p.get("request_id") for p in report["probes"]} == {
        "manual": None, "training": 2,
    }
    assert stack.stored_request("manual/g4dn.xlarge@us-east-1")["last_outcome"] == "available"
    assert stack.stored_request("training~2/g4dn.xlarge@us-east-1")["last_outcome"] == "available"


def test_edit_cannot_assign_an_id_to_a_manual_request(stack: World) -> None:
    stack.write_document(json.dumps({"requests": [TRAINING]}))
    result = invoke("edit", based_on=1, name="training", request=TRAINING | {"id": 2})
    assert not result["ok"] and "identity" in str(result["errors"])
    assert len(history(stack)) == 1


def test_edit_validates_the_identity_retained_from_the_document(stack: World) -> None:
    stack.write_document(json.dumps({"requests": [TRAINING | {"id": False}]}))
    changed = invoke("edit", based_on=1, name="training", request=TRAINING | {"mode": "hold"})
    assert changed.get("errors") == ["Request 'training' id must be a positive integer"]
    assert len(history(stack)) == 1


def test_reusing_edit_id_with_another_based_on_is_refused(stack: World) -> None:
    assert invoke("add", request=TRAINING)["ok"]
    edit: dict[str, Any] = dict(name="training", request=TRAINING | {"mode": "hold"}, op_id=OP_ID)
    assert invoke("edit", based_on=1, **edit)["ok"]
    assert invoke("edit", based_on=2, **edit)["errors"] == ["op_id reused for a different request"]


def test_removal_refuses_when_the_batched_state_read_fails(stack: World) -> None:
    assert invoke("add", request=TRAINING)["ok"]
    stack.faults.error("BatchGetItem", "AccessDeniedException", cycles=[0])
    stack.faults.cycle = 0
    response = invoke("rm", name="training", based_on=1)
    [reason] = response["errors"]
    assert reason.startswith("Couldn't read Request training's state (")
    assert "AccessDeniedException" in reason and reason.endswith("nothing was removed. Try again.")
    assert invoke("ls")["version"] == 1


def test_unreadable_removed_metadata_allows_a_new_add(stack: World, caplog: pytest.LogCaptureFixture) -> None:
    assert invoke("add", request=TRAINING)["ok"]
    assert "settings_removed_unreadable" not in caplog.text
    caplog.clear()
    boto3.client("dynamodb").update_item(TableName=stack.config_table_name, Key={"pk": {"S": "config"}},
        UpdateExpression="SET #removed = :value", ExpressionAttributeNames={"#removed": "removed"},
        ExpressionAttributeValues={":value": {"S": "[]"}})
    assert invoke("add", request=named("second"))["ok"]
    assert "settings_removed_unreadable" in caplog.text


def test_edit_reports_removed_work_while_candidate_create_is_in_flight(stack: World) -> None:
    assert invoke("add", request=TRAINING)["ok"]
    key = "training~1/g4dn.xlarge@us-east-1"
    boto3.client("dynamodb").put_item(TableName=stack.table_name, Item={
        "pk": {"S": "candidates#training~1"}, "version": {"N": "1"},
        "in_flight": {"M": {"candidate": {"S": key}, "region": {"S": "us-east-1"},
                            "instance_type": {"S": "g4dn.xlarge"}}}})
    changed = TRAINING | {"candidates": [TRAINING["candidates"][0] | {"instance_type": "g5.xlarge"}]}
    answer = invoke("edit", based_on=1, name="training", request=changed)
    assert answer["pending"] and answer["removed_work"]


def test_removal_retries_unprocessed_candidate_keys_before_reporting_holds(stack: World) -> None:
    assert invoke("add", request=TRAINING | {"mode": "hold"})["ok"]
    stack.run_cycle()
    [held] = stack.reservations()
    batches = []

    def leave_candidate_unprocessed(reply: dict[str, Any]) -> None:
        rows = reply["Responses"][stack.table_name]
        batches.append([row["pk"]["S"] for row in rows])
        if len(batches) == 1:
            candidate = next(row for row in rows if row["pk"]["S"].startswith("request#"))
            rows.remove(candidate)
            reply["UnprocessedKeys"] = {stack.table_name: {"Keys": [{"pk": candidate["pk"]}], "ConsistentRead": True}}

    stack.faults.cycle = 0
    stack.faults.edit_response("BatchGetItem", leave_candidate_unprocessed, cycles=[0])
    answer = invoke("rm", name="training", based_on=1)
    assert [h["reservation"] for h in answer["holds"]] == [held["CapacityReservationId"]]
    assert list(map(len, batches)) == [2, 1]


def test_a_versioned_write_losing_its_final_attempt_still_reports_stale(stack: World) -> None:
    assert invoke("add", request=TRAINING)["ok"]
    attempts = 0

    def winner_on_final_attempt(params: dict[str, Any]) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise EndpointConnectionError(endpoint_url="emulator")
        stack.faults.cycle = None
        assert invoke("add", request=named("winner"))["ok"]

    stack.faults.before_call("TransactWriteItems", winner_on_final_attempt, cycles=[0])
    stack.faults.cycle = 0
    answer = invoke("rm", name="training", based_on=1)
    assert answer == {"api": 1, "ok": False, "stale": True, "version": 2}
    assert attempts == 3


def test_s2_resend_after_a_later_write_settles_from_history(stack: World) -> None:
    assert invoke("add", request=TRAINING)["version"] == 1
    lost = LostReply(lands=True)
    stack.faults.before_call("TransactWriteItems", lost, cycles=[0])
    stack.faults.reply_lost("GetItem", cycles=[0], when=lambda _: lost.attempts > 0)
    stack.faults.cycle = 0
    event = {"api": 1, "op": "edit", "op_id": OP_ID, "based_on": 1,
             "name": "training", "request": TRAINING | {"mode": "hold"}}
    first = settings.handler(event, None)
    assert first.get("unknown")
    stack.faults.cycle = None
    doc = history(stack)[-1]
    boto3.client("dynamodb").transact_write_items(**write_transaction(
        stack.config_table_name, doc, current=2, at=stack.now))  # manual v3 clears receipts
    again = settings.handler(event, None)
    assert again["ok"] and again["version"] == 2


def seed_owner_metadata(stack: World, removed: dict[str, list[str]], retained: dict[str, list[str]]) -> None:
    boto3.client("dynamodb").update_item(
        TableName=stack.config_table_name, Key={"pk": {"S": "config"}},
        UpdateExpression="SET #r = :r, removed_keys = :k", ExpressionAttributeNames={"#r": "removed"},
        ExpressionAttributeValues={":r": {"S": json.dumps(removed)}, ":k": {"S": json.dumps(retained)}},
    )


def owner_metadata(stack: World) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    item = boto3.client("dynamodb").get_item(TableName=stack.config_table_name,
        Key={"pk": {"S": "config"}}, ConsistentRead=True)["Item"]
    return json.loads(item["removed"]["S"]), json.loads(item["removed_keys"]["S"])


def test_only_the_last_50_removed_names_and_their_keys_are_retained(stack: World) -> None:
    assert invoke("add", request=TRAINING)["ok"]
    names = [f"old{i}" for i in range(51)]
    seed_owner_metadata(stack, {n: [n] for n in names}, {n: [f"{n}/g5.xlarge@us-east-1"] for n in names})
    assert invoke("add", request=named("second"))["ok"]
    removed, retained = owner_metadata(stack)
    assert list(removed) == list(retained) == names[1:]


@pytest.mark.parametrize("op", ["edit", "add"])
def test_unprocessed_state_refuses_changes(stack: World, op: str) -> None:
    held = TRAINING | {"mode": "hold"}
    assert invoke("add", request=held)["ok"]
    stack.run_cycle()
    fields: dict[str, Any] = {"based_on": 1, "name": "training", "request": TRAINING}
    if op == "add":
        assert invoke("rm", based_on=1, name="training")["ok"]
        fields = {"request": held}
    before = invoke("ls")
    batches = []

    def capture(params: dict[str, Any]) -> None:
        batches.append(params["RequestItems"])

    def throttle(reply: dict[str, Any]) -> None:
        reply.update(Responses={}, UnprocessedKeys=batches[-1])

    stack.faults.before_call("BatchGetItem", capture, cycles=[0])
    stack.faults.edit_response("BatchGetItem", throttle, cycles=[0])
    stack.faults.cycle = 0
    assert invoke(op, **fields)["errors"] == [
        "Couldn't read Request training's state (DynamoDB repeatedly left state keys unprocessed); "
        "nothing was changed. Try again."
    ]
    assert len(batches) == 5
    assert invoke("ls") == before


def test_metadata_budget_evicts_oldest_removed_names_with_their_keys(stack: World) -> None:
    assert invoke("add", request=TRAINING)["ok"]
    names = [f"removed{i}" for i in range(4)]
    keys = {n: [f"{n}/type{j}@us-east-1" for j in range(450)] for n in names}
    seed_owner_metadata(stack, {n: [n] for n in names}, keys)
    assert invoke("add", request=named("second"))["ok"]
    removed, retained = owner_metadata(stack)
    assert list(removed) == names[-2:]
    assert retained == {n: keys[n] for n in names[-2:]}


def texts(*requests: dict[str, Any]) -> list[str]:
    """Requests as a restore sends them: each its own JSON text."""
    return [json.dumps(r) for r in requests]


def test_restore_writes_every_request_in_one_version_with_fresh_ids(stack: World) -> None:
    second = request("second", "hold", candidates=[{"instance_type": "g5.xlarge", "instance_count": 2}],
                     hold_end={"kind": "open"})

    answer = invoke("restore", based_on=0, requests=texts(TRAINING, second))

    assert answer["ok"] is True and answer["version"] == 1, answer
    assert invoke("ls")["requests"] == [TRAINING | {"id": 1}, second | {"id": 1}]
    assert len(history(stack)) == 1
    assert [c.name for c in stack.config().candidates] == ["training", "second"]


def test_restore_onto_a_stack_with_requests_is_refused_and_nothing_is_written(stack: World) -> None:
    assert invoke("add", request=TRAINING)["ok"]

    answer = invoke("restore", based_on=1, requests=texts(named("second")))

    assert answer == {"api": 1, "ok": False, "errors": [
        "The stack already lists 1 Request(s): restore works only onto a stack with no Requests.",
        "Remove them with `alertx request rm` first, or restore into a fresh stack.",
    ]}
    assert len(history(stack)) == 1


def test_restore_onto_an_empty_list_counts_as_no_requests(stack: World) -> None:
    stack.write_document({"requests": []})

    answer = invoke("restore", based_on=1, requests=texts(TRAINING))

    assert answer["ok"] and answer["version"] == 2
    assert invoke("ls")["requests"] == [TRAINING | {"id": 2}]


def test_restore_refuses_the_whole_list_naming_the_bad_request(stack: World) -> None:
    mac = request("mac", candidates=[{"instance_type": "mac2.metal", "instance_count": 1}])

    answer = invoke("restore", based_on=0, requests=texts(TRAINING, mac))

    assert answer == {"api": 1, "ok": False, "errors": [
        "requests[1]: Request 'mac' candidates[0].instance_type cannot be a Mac instance",
    ]}
    assert invoke("ls")["version"] == 0


@pytest.mark.parametrize(
    ("mode", "tags", "error"),
    [
        ("hold", None, "Request 'tagged' tags: must map tag keys to string values"),
        ("notify", {}, "Request 'tagged' Hold tags apply to hold Requests only"),
        ("notify", None, "Request 'tagged' Hold tags apply to hold Requests only"),
    ],
)
def test_null_or_notify_tags_are_refused_by_add_edit_and_restore(stack: World, mode: str, tags: Any, error: str) -> None:
    tagged = request("tagged", mode, [{"instance_type": "g4dn.xlarge", "instance_count": 1}], tags=tags)

    assert invoke("add", request=tagged) == {"api": 1, "ok": False, "errors": [error]}
    assert invoke("restore", based_on=0, requests=texts(tagged)) == {"api": 1, "ok": False, "errors": [f"requests[0]: {error}"]}
    assert invoke("add", request=request("tagged", candidates=[{"instance_type": "g4dn.xlarge", "instance_count": 1}]))["ok"]
    assert invoke("edit", name="tagged", based_on=1, request=tagged) == {"api": 1, "ok": False, "errors": [error]}
    assert invoke("ls")["version"] == 1


EXTRA_TAGS = {f"cost{n}": "x" for n in range(10)}
"""The stack's extra_tags: with AleRTX's own 3, 13 of a reservation's 50 tags."""


def tagged(count: int, *also: str) -> dict[str, Any]:
    tags = {f"t{n}": "v" for n in range(count)} | dict.fromkeys(also, "mine")
    return request("tagged", "hold", [{"instance_type": "g4dn.xlarge", "instance_count": 1},
                                      {"instance_type": "g5.xlarge", "instance_count": 1}], tags=tags)


def test_a_save_over_50_tags_on_a_candidate_is_refused_by_add_edit_and_restore(
    stack: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALERTX_EXTRA_TAGS", json.dumps(EXTRA_TAGS))
    over = tagged(38)
    errors = [
        "Request 'tagged' Candidate g4dn.xlarge in us-east-1 would carry 51 tags; EC2 allows 50 "
        "(AleRTX's own 3, the stack's extra_tags and the Request's tags, each key once)",
        "Request 'tagged' Candidate g5.xlarge in us-east-1 would carry 51 tags; EC2 allows 50 "
        "(AleRTX's own 3, the stack's extra_tags and the Request's tags, each key once)",
    ]

    assert invoke("add", request=over) == {"api": 1, "ok": False, "errors": errors}
    assert invoke("restore", based_on=0, requests=texts(over)) == {
        "api": 1, "ok": False, "errors": [f"requests[0]: {e}" for e in errors]}
    assert invoke("add", request=tagged(37))["ok"]  # 50
    assert invoke("edit", name="tagged", based_on=1, request=over) == {"api": 1, "ok": False, "errors": errors}
    assert invoke("edit", name="tagged", based_on=1, request=tagged(37, "cost0", "cost1"))["ok"]  # overlap: 50
    assert invoke("ls")["version"] == 2


def test_a_save_over_50_tags_on_a_candidate_is_refused_by_add_edit_and_restore_with_copied_tags(
    stack: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALERTX_EXTRA_TAGS", json.dumps(EXTRA_TAGS))
    over = tagged(37)
    for c in over["candidates"]:
        c["tags"] = {"copied": "gpu"}
    errors = [
        "Request 'tagged' Candidate g4dn.xlarge in us-east-1 would carry 51 tags; EC2 allows 50 "
        "(AleRTX's own 3, the stack's extra_tags and the Candidate and Request tags, each key once)",
        "Request 'tagged' Candidate g5.xlarge in us-east-1 would carry 51 tags; EC2 allows 50 "
        "(AleRTX's own 3, the stack's extra_tags and the Candidate and Request tags, each key once)",
    ]

    assert invoke("add", request=over) == {"api": 1, "ok": False, "errors": errors}
    assert invoke("restore", based_on=0, requests=texts(over)) == {
        "api": 1, "ok": False, "errors": [f"requests[0]: {e}" for e in errors]}
    assert invoke("add", request=tagged(37))["ok"]  # 50
    assert invoke("edit", name="tagged", based_on=1, request=over) == {"api": 1, "ok": False, "errors": errors}
    assert invoke("edit", name="tagged", based_on=1, request=tagged(37, "cost0", "cost1"))["ok"]  # overlap: 50
    assert invoke("ls")["version"] == 2


@pytest.mark.parametrize(("stack_tags", "refused"), [(47, False), (48, True)])
def test_a_notify_save_is_bounded_by_the_stack_tags_alone(
    stack: World, monkeypatch: pytest.MonkeyPatch, stack_tags: int, refused: bool
) -> None:
    monkeypatch.setenv("ALERTX_EXTRA_TAGS", json.dumps({f"s{n}": "x" for n in range(stack_tags)}))
    watch = request("watch", "notify", [{"instance_type": "g4dn.xlarge", "instance_count": 1}])
    watch["candidates"][0]["tags"] = {"team": "copied"}
    error = ("Request 'watch' Candidate g4dn.xlarge in us-east-1 would carry 51 tags; EC2 allows 50 "
             "(AleRTX's own 3, the stack's extra_tags and the Request's tags, each key once)")

    if refused:
        assert invoke("add", request=watch) == {"api": 1, "ok": False, "errors": [error]}
        assert invoke("restore", based_on=0, requests=texts(watch)) == {
            "api": 1, "ok": False, "errors": [f"requests[0]: {error}"]}
        assert invoke("ls")["version"] == 0
    else:
        assert invoke("add", request=watch)["ok"]


def test_a_lone_surrogate_in_a_hold_tag_is_refused_by_add_edit_and_restore(stack: World) -> None:
    text = '{"name": "tagged", "mode": "hold", "candidates": [{"instance_type": "g4dn.xlarge", ' \
        '"instance_count": 1, "region": "us-east-1", "partial": false}], "tags": {"team": "\\ud800"}}'
    surrogate = json.loads(text)
    error = "Request 'tagged' tags: keys and values must be valid Unicode (no lone surrogates)"

    assert invoke("add", request=surrogate) == {"api": 1, "ok": False, "errors": [error]}
    assert invoke("restore", based_on=0, requests=[text]) == {"api": 1, "ok": False, "errors": [f"requests[0]: {error}"]}
    assert invoke("add", request=surrogate | {"tags": {"team": "🚀"}})["ok"]
    assert invoke("edit", name="tagged", based_on=1, request=surrogate) == {"api": 1, "ok": False, "errors": [error]}
    assert invoke("ls")["version"] == 1


def test_a_restore_field_the_lambda_doesnt_know_is_refused_and_nothing_is_written(stack: World) -> None:
    # A field a later CLI adds for safety is never ignored by an earlier settings Lambda.
    answer = invoke("restore", based_on=0, requests=texts(TRAINING), expected_names=["training"])

    assert answer == {"api": 1, "ok": False, "errors": [
        "unknown field 'expected_names' in restore; update the settings Lambda with `alertx deploy`",
    ]}
    assert invoke("ls")["version"] == 0
    assert history(stack) == []


def test_restore_refuses_a_name_twice(stack: World) -> None:
    answer = invoke("restore", based_on=0, requests=texts(TRAINING, TRAINING))

    assert answer == {"api": 1, "ok": False, "errors": [
        "requests[1]: Request 'training' already exists: pick another name",
    ]}
    assert invoke("ls")["version"] == 0


def test_restore_emails_the_op_and_the_request_count(stack: World) -> None:
    assert invoke("restore", based_on=0, requests=texts(TRAINING, named("second")))["emailed"] is True

    [email] = stack.alerts()
    assert (email.kind, email.request) == ("requests_changed", None)  # no one Request's name
    assert "Op: restore\n" in email.message
    assert "Requests restored: 2\n" in email.message
    assert "Request:" not in email.message
    assert "Requests: 0 → 2\n" in email.message


def test_restore_of_a_name_whose_removed_generation_still_holds_asks_to_confirm(stack: World) -> None:
    raw = TRAINING | {"mode": "hold"}
    assert invoke("add", request=raw)["ok"]
    stack.run_cycle()
    [held] = stack.reservations()
    assert invoke("rm", based_on=1, name="training")["ok"]

    prompt = invoke("restore", based_on=2, requests=texts(raw, named("other")))

    assert prompt["ok"] is False and prompt["confirm_version"] == 2
    assert [(h["name"], h["reservation"]) for h in prompt["holds"]] == [("training", held["CapacityReservationId"])]
    assert len(history(stack)) == 2
    confirmed = invoke("restore", based_on=2, requests=texts(raw, named("other")), confirm_version=2)
    assert confirmed["ok"] and confirmed["version"] == 3
    assert [r["id"] for r in invoke("ls")["requests"]] == [3, 3]


def test_a_restore_whose_reply_was_lost_settles_on_resend_without_a_second_write(stack: World) -> None:
    lost = LostReply(lands=True)
    stack.faults.before_call("TransactWriteItems", lost, cycles=[0])
    stack.faults.reply_lost("GetItem", cycles=[0], when=lambda _: lost.attempts > 0)
    stack.faults.cycle = 0
    event = {"api": 1, "op": "restore", "op_id": OP_ID, "based_on": 0, "requests": texts(TRAINING)}

    first = settings.handler(event, None)

    assert first.get("unknown") and first["op_id"] == OP_ID
    stack.faults.cycle = None
    again = settings.handler(event, None)
    assert again["ok"] and again["version"] == 1
    assert len(history(stack)) == 1
    other = settings.handler(event | {"requests": texts(named("other"))}, None)
    assert other["errors"] == ["op_id reused for a different request"]


def test_a_restore_over_the_item_size_limit_is_refused(stack: World) -> None:
    big = [request(f"r{i:03}", candidates=[{"instance_type": f"g{j}.xlarge", "instance_count": 1, "region": f"us-east-{j}"}
                                            for j in range(1, 21)]) for i in range(250)]
    answer = invoke("restore", based_on=0, requests=texts(*big))

    assert answer == {"api": 1, "ok": False, "errors": [settings.TOO_LARGE]}
    assert invoke("ls")["version"] == 0


def test_ls_raw_gives_each_request_as_written(stack: World) -> None:
    odd = '{"name": "odd", "extra" : [1e400, -0.0, 1.00000000000000000001]}'
    stack.write_document(f'{{"requests": [{odd}, {json.dumps(TRAINING)}]}}')

    assert invoke("ls", raw=True) == {"api": 1, "ok": True, "version": 1, "texts": [odd, json.dumps(TRAINING)]}


def test_restore_writes_each_request_as_its_own_text_with_the_new_id(stack: World) -> None:
    text = (
        '{"name": "exact", "mode": "hold", "hold_end": {"kind": "duration", "hours": 1.00000000000000000001},'
        ' "candidates": [{"instance_type": "g5.xlarge", "instance_count": 123456789012345678901234567890,'
        ' "region": "us-east-1", "partial": false}]}'
    )

    assert invoke("restore", based_on=0, requests=[text])["ok"]

    assert invoke("ls", raw=True)["texts"] == [text[:-1] + ', "id": 1}']


@pytest.mark.parametrize(("text", "error"), [
    ("[1, 2]", "requests[0]: Request <unnamed>: expected a Request object"),
    ('{"name": "x", "mode": "notify", "candidates": [Infinity]}', "requests[0]: not a JSON object: Infinity is not a JSON value"),
    ("{} {}", "requests[0]: not a JSON object: Extra data: line 1 column 4 (char 3)"),
    (json.dumps(TRAINING | {"id": 4}), "requests[0]: Request 'training' carries an id: a restore gives each Request a new one"),
])
def test_restore_refuses_a_text_that_is_not_one_request_object(stack: World, text: str, error: str) -> None:
    assert invoke("restore", based_on=0, requests=[text]) == {"api": 1, "ok": False, "errors": [error]}
    assert invoke("ls")["version"] == 0


def receipt_as_main_wrote_it(world: World, op_id: str, event: dict[str, Any]) -> None:
    """Rewrite ``op_id``'s receipt with the digest the Lambda before the restore receipt recorded: of
    the whole event but ``api`` and ``op_id``, ``confirm_version`` too."""
    dynamodb = boto3.client("dynamodb")
    item = dynamodb.get_item(TableName=world.config_table_name, Key={"pk": {"S": "config"}}, ConsistentRead=True)["Item"]
    recent = json.loads(item["recent_ops"]["S"])
    payload = {k: v for k, v in event.items() if k not in ("api", "op_id")}
    canonical = json.dumps({"op": event["op"], "request": payload}, sort_keys=True, separators=(",", ":"))
    recent[op_id]["digest"] = hashlib.sha256(canonical.encode()).hexdigest()
    dynamodb.update_item(TableName=world.config_table_name, Key={"pk": {"S": "config"}},
                         UpdateExpression="SET recent_ops = :r", ExpressionAttributeValues={":r": {"S": json.dumps(recent)}})


@pytest.mark.parametrize("op", ["edit", "rm"])
def test_an_edit_or_rm_committed_before_restore_existed_settles_when_resent_with_its_confirm_version(
    stack: World, op: str
) -> None:
    assert invoke("add", request=TRAINING)["ok"]
    fields: dict[str, Any] = {"name": "training"} | ({"request": TRAINING | {"mode": "hold"}} if op == "edit" else {})
    event = {"api": 1, "op": op, "op_id": OP_ID, "based_on": 1, "confirm_version": 4, **fields}
    first = settings.handler(event, None)
    assert first["ok"], first
    receipt_as_main_wrote_it(stack, OP_ID, event)

    again = settings.handler(event, None)

    assert again["ok"] and again["version"] == 2, again
    assert len(history(stack)) == 2


def held_then_removed(world: World) -> str:
    """The Request ``training`` as a Hold whose removed generation still holds: its text."""
    raw = TRAINING | {"mode": "hold"}
    assert invoke("add", request=raw)["ok"]
    world.run_cycle()
    assert invoke("rm", based_on=1, name="training")["ok"]
    return json.dumps(raw)


def test_a_confirmed_restore_whose_reply_was_lost_settles_on_a_resend_without_confirm_version(stack: World) -> None:
    event = {"api": 1, "op": "restore", "op_id": OP_ID, "based_on": 2, "requests": [held_then_removed(stack)]}
    assert settings.handler(event, None)["confirm_version"] == 2
    lost = LostReply(lands=True)
    stack.faults.before_call("TransactWriteItems", lost, cycles=[0])
    stack.faults.reply_lost("GetItem", cycles=[0], when=lambda _: lost.attempts > 0)
    stack.faults.cycle = 0
    assert settings.handler(event | {"confirm_version": 2}, None).get("unknown")
    stack.faults.cycle = None

    again = settings.handler(event, None)  # the CLI's resend: no confirm_version on its first send

    assert again["ok"] and again["version"] == 3, again
    assert len(history(stack)) == 3


@pytest.mark.parametrize("confirm", [None, 0, 99, "x"])
def test_a_restore_resent_with_another_confirm_version_returns_the_same_receipt_and_writes_once(
    stack: World, confirm: Any
) -> None:
    event = {"api": 1, "op": "restore", "op_id": OP_ID, "based_on": 2, "requests": [held_then_removed(stack)]}
    assert settings.handler(event | {"confirm_version": 2}, None)["version"] == 3

    again = settings.handler(event if confirm is None else event | {"confirm_version": confirm}, None)

    assert again["ok"] and again["version"] == 3, again
    assert len(history(stack)) == 3
    other = settings.handler(event | {"requests": texts(named("other")), "confirm_version": 2}, None)
    assert other["errors"] == ["op_id reused for a different request"]


def test_lookup_refuses_unknown_fields_before_reading_aws() -> None:
    from uuid import uuid4
    from alertx.settings import handler

    result = handler(dict(api=1, op="lookup", op_id=str(uuid4()), extra=True), None)
    assert result.get("errors") == ["unknown field 'extra' in lookup; update the settings Lambda with `alertx deploy`"]


@pytest.mark.parametrize("offered", [True, False])
def test_lookup_lists_only_offered_zones(monkeypatch: pytest.MonkeyPatch, offered: bool) -> None:
    from unittest.mock import Mock
    from alertx import holds

    aws = Mock()
    aws.zone_names.return_value = {"use1-az1": "us-east-1a", "use1-az2": "us-east-1b"}
    aws.offering_page.side_effect = [([], "next"), (["use1-az2"] if offered else [], None)]
    aws.instance_facts.return_value = {}
    monkeypatch.setattr(holds, "_aws", lambda: aws)
    monkeypatch.setenv("ALERTX_PROBE_FREQUENCY_MINUTES", "5")
    monkeypatch.setenv("ALERTX_NOTIFY_COOLDOWN_MINUTES", "7")
    answer = invoke("lookup", region="us-east-1", instance_type="g5.xlarge")
    if offered:
        assert answer.get("zones") == {"use1-az2": "us-east-1b"}, answer
    else:
        assert "Choose another type or region" in str(answer)


@pytest.mark.parametrize(
    ("override", "allowed"),
    [
        ({}, True),
        ({"OwnerId": "222"}, False),
        ({"State": "cancelled"}, False),
        ({"Tags": [{"Key": "alertx:stack", "Value": "old"}]}, False),
        ({"Tags": [{"Key": "ManagedBy", "Value": "AleRTX"}]}, False),
    ],
)
def test_lookup_only_copies_eligible_owned_reference(
    monkeypatch: pytest.MonkeyPatch, override: dict[str, Any], allowed: bool
) -> None:
    from unittest.mock import Mock
    from alertx import holds

    from alertx.aws import Boto3Aws

    ec2, sts = Mock(), Mock()
    aws = Boto3Aws(lambda region: ec2, sts=sts)
    ref = "cr-0123456789abcdef0"
    sts.get_caller_identity.return_value = {"Account": "111"}
    ec2.describe_capacity_reservations.return_value = {
        "CapacityReservations": [
            dict(
                CapacityReservationId=ref,
                OwnerId="111",
                State="pending",
                InstanceType="g5.xlarge",
                InstancePlatform="Windows",
                Tenancy="dedicated",
                AvailabilityZoneId="use1-az1",
                InstanceMatchCriteria="targeted",
                Tags=[{"Key": "project", "Value": "gpu"}],
            )
            | override
        ]
    }
    aws.prepare_region("us-east-1")
    assert aws.reference_reservations("us-east-1", ref, None)[0].reservation_id == ref
    monkeypatch.setattr(holds, "_aws", lambda: aws)
    answer = invoke("lookup", region="us-east-1", like=ref)
    assert answer["ok"] is allowed, answer
    if allowed:
        assert answer["reference"]["tags"] == {"project": "gpu"}
        assert answer["reference"]["platform"] == "Windows"


def test_receipt_tells_a_committed_op_id_from_a_fresh_one(stack: World) -> None:
    event = {"api": 1, "op": "add", "op_id": OP_ID, "request": TRAINING}
    assert settings.handler(event, None)["ok"]

    def receipt(op_id: str, **fields: Any) -> dict[str, Any]:
        return settings.handler({"api": 1, "op": "receipt", "op_id": op_id, **fields}, None)

    assert receipt(OP_ID) == {"api": 1, "ok": True, "committed": True}
    assert receipt(str(uuid.uuid4())) == {"api": 1, "ok": True, "committed": False}
    edit = str(uuid.uuid4())
    assert settings.handler({"api": 1, "op": "edit", "op_id": edit, "based_on": 1, "name": "training",
                             "request": TRAINING | {"candidates": [{**TRAINING["candidates"][0], "instance_count": 2}]}},
                            None)["ok"]
    assert receipt(edit, based_on=1)["committed"] is True
    assert receipt(OP_ID, unknown=1)["ok"] is False


@pytest.mark.parametrize("op", ["add", "restore"])
def test_reuse_before_list_claim_needs_confirmation_for_a_second_hold(stack: World, op: str) -> None:
    raw = TRAINING | {"mode": "hold"}
    assert invoke("add", request=raw)["ok"]
    fields = {"request": raw} if op == "add" else {"based_on": 2, "requests": texts(raw)}
    replies: list[dict[str, Any]] = []

    def before_claim(params: dict[str, Any]) -> None:
        if replies or params.get("Key", {}).get("pk", {}).get("S") != "candidates#training~1":
            return
        removed = invoke("rm", now=stack.now, based_on=1, name="training")
        assert removed["ok"] and not removed["pending"] and not removed["holds"]
        replies.append(invoke(op, now=stack.now, **fields))

        assert replies[0].get("confirm_version") == 2, replies
        assert invoke("ls")["requests"] == []
        assert invoke(op, now=stack.now, confirm_version=2, **fields)["ok"]

    stack.faults.before_call("UpdateItem", before_claim, cycles=[0])
    stack.run_cycle()
    assert replies[0]["recently_removed"] == ["training"]
    assert [r["State"] for r in stack.reservations()] == ["active"]
    stack.run_cycle()
    assert [r["State"] for r in stack.reservations()] == ["active", "active"]


def test_idle_removal_window_includes_the_settings_commit_allowance(stack: World) -> None:
    assert invoke("add", request=TRAINING)["ok"]
    assert invoke("rm", now=stack.now, based_on=1, name="training")["ok"]
    end = stack.now + timedelta(seconds=123)
    for now in (stack.now, end - timedelta(microseconds=1)):
        reply = invoke("add", now=now, request=TRAINING)
        assert reply.get("confirm_version") == 2, reply
        assert reply["pending_names"] == []
    assert invoke("add", now=end, request=TRAINING)["ok"]


@pytest.mark.parametrize("late_hold", [False, True])
def test_idle_removals_preserve_an_earlier_hold(stack: World, late_hold: bool) -> None:
    held = TRAINING | {"mode": "hold"}
    assert invoke("add", request=held)["ok"]
    def remove_before_claim(params: dict[str, Any]) -> None:
        if params.get("Key") == {"pk": {"S": "candidates#training~1"}}:
            result = invoke("rm", now=stack.now, based_on=1, name="training")
            assert result["ok"] and not result["holds"] and not result["pending"]

    if late_hold:
        stack.faults.before_call("UpdateItem", remove_before_claim, cycles=[0])
    stack.run_cycle()
    [reservation] = stack.reservations()
    if not late_hold:
        assert invoke("rm", now=stack.now, based_on=1, name="training")["holds"]
    for i in range(50):
        name = f"idle{i}"
        now = stack.now + timedelta(seconds=5 * i)
        assert invoke("add", now=now, request=named(name))["ok"]
        assert invoke("rm", now=now, based_on=3 + 2 * i, name=name)["ok"]
    prompt = invoke("add", now=stack.now + timedelta(hours=2), request=held)
    assert prompt.get("confirm_version") == 102
    assert [h["reservation"] for h in prompt["holds"]] == [reservation["CapacityReservationId"]]


def test_status_skips_expired_idle_removal_without_reading_its_state(stack: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALERTX_PROBE_FREQUENCY_MINUTES", "5")
    assert invoke("add", request=TRAINING)["ok"]
    assert invoke("rm", now=stack.now, based_on=1, name="training")["ok"]
    batches: list[dict[str, Any]] = []
    stack.faults.before_call("BatchGetItem", batches.append, cycles=[0])
    stack.faults.cycle = 0
    result = invoke("status", now=stack.now + timedelta(minutes=5))
    assert result["requests"] == []
    assert not batches


@pytest.mark.parametrize("value", ["not json", '{"training~1":"not an ISO timestamp"}'])
@pytest.mark.parametrize("op", ["add", "restore", "rm", "edit"])
def test_corrupt_removal_time_is_logged_and_ignored(stack: World, caplog: pytest.LogCaptureFixture,
                                                   value: str, op: str) -> None:
    assert invoke("add", request=TRAINING)["ok"]
    assert invoke("rm", based_on=1, name="training")["ok"]
    if op in ("edit", "rm"):
        assert invoke("add", request=named("other"))["ok"]
    boto3.client("dynamodb").update_item(
        TableName=stack.config_table_name, Key={"pk": {"S": "config"}}, UpdateExpression="SET removed_at = :value",
        ExpressionAttributeValues={":value": {"S": value}},
    )
    fields: dict[str, dict[str, Any]] = {
        "add": {"request": TRAINING}, "restore": {"requests": texts(TRAINING), "based_on": 2},
        "rm": {"based_on": 3, "name": "other"},
        "edit": {"based_on": 3, "name": "other", "request": named("other") | {"mode": "hold"}},
    }
    assert invoke(op, **fields[op])["ok"]
    assert "settings_removed_at_unreadable" in caplog.text


def test_settings_commit_uses_one_bounded_transport_attempt(stack: World) -> None:
    configs = []

    def record(context: dict[str, Any], **_: Any) -> None:
        configs.append(context["client_config"])

    event = "before-call.dynamodb.TransactWriteItems"
    events = boto3.DEFAULT_SESSION.events
    events.register(event, record, unique_id="commit-config")
    try:
        assert invoke("add", request=TRAINING)["ok"]
    finally:
        events.unregister(event, unique_id="commit-config")
    [config] = configs
    assert (config.connect_timeout, config.read_timeout) == (1, 2)
    assert config.retries["total_max_attempts"] == 1


def test_expired_idle_generation_does_not_evict_its_held_sibling(stack: World) -> None:
    held = TRAINING | {"mode": "hold"}
    assert invoke("add", request=held)["ok"]
    stack.run_cycle()
    assert invoke("rm", now=stack.now, based_on=1, name="training")["holds"]
    assert invoke("add", now=stack.now, request=held, confirm_version=2)["ok"]
    assert invoke("rm", now=stack.now, based_on=3, name="training")["holds"] == []
    removed, keys = owner_metadata(stack)
    keys["training~3"] = [f"training~3/type{i}@us-east-1" for i in range(1200)]
    seed_owner_metadata(stack, removed, keys)
    later = stack.now + timedelta(minutes=5)
    assert invoke("add", now=later, request=named("other"))["ok"]
    prompt = invoke("add", now=later, request=held)
    assert prompt.get("confirm_version") == 5
    assert [h["reservation"] for h in prompt["holds"]] == [stack.reservations()[0]["CapacityReservationId"]]
