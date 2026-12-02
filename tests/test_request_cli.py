"""``alertx request add`` and ``alertx request ls``, end to end on the emulator: the CLI
resolves the stack with the admin's login and invokes the settings Lambda's live alias.

The emulator's Lambda runs a RustPython stub (docs/research/aws-emulator.md), so the CLI's
``lambda.Invoke`` is answered in-process by the real ``alertx.settings.handler``, on the same
emulator tables the Cycle reads; every other call goes to the emulator.
"""

from __future__ import annotations

import io
import json
import re
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore.awsrequest import AWSResponse
from botocore.exceptions import ClientError
from botocore.response import StreamingBody
from click.testing import CliRunner, Result
from harness import World

from alertx import settings
from alertx.cli import main, stacks

ALIAS = "arn:aws:lambda:us-east-1:{account}:function:alertx-settings:live"


class SettingsLambda:
    """Answers the CLI's Invoke calls with the real handler and records what they targeted."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.s3_calls: list[str] = []
        """The S3 operations the CLI called."""
        self.denied: set[str] = set()
        """S3 operations answered AccessDenied, as to an operator without the right."""
        self.answer: Any = settings.handler
        self.function_error: str | None = None

    def record(self, params: dict[str, Any], **_: Any) -> None:
        self.calls.append(dict(params))

    def s3(self, model: Any, **_: Any) -> None:
        self.s3_calls.append(model.name)
        if model.name in self.denied:
            raise ClientError(
                {"Error": {"Code": "AccessDenied", "Message": "Access Denied"},
                 "ResponseMetadata": {"HTTPStatusCode": 403}},
                model.name,
            )

    def invoke(self, **_: Any) -> tuple[Any, dict[str, Any]]:
        event = json.loads(self.calls[-1]["Payload"])
        body = json.dumps(self.answer(event, None)).encode()
        response = {"StatusCode": 200, "Payload": StreamingBody(io.BytesIO(body), len(body))}
        if self.function_error:
            response["FunctionError"] = self.function_error
        return AWSResponse("", 200, {}, None), response


@pytest.fixture
def settings_lambda(world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SettingsLambda:
    """A deployed stack ``alertx`` in the emulator's account: its state bucket and the stack
    record with the outputs ``alertx deploy`` saves, on the World's tables and topic."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("ALERTX_STACK", world.name)
    monkeypatch.setenv("ALERTX_CONFIG_TABLE", world.config_table_name)
    monkeypatch.setenv("ALERTX_STATE_TABLE", world.table_name)
    monkeypatch.setenv("ALERTX_PROBE_FREQUENCY_MINUTES", "5")
    monkeypatch.setenv("ALERTX_NOTIFY_COOLDOWN_MINUTES", "30")
    world.set_settings()
    account = boto3.client("sts").get_caller_identity()["Account"]
    bucket = f"alertx-tfstate-{account}"
    boto3.client("s3").create_bucket(Bucket=bucket)
    stacks.save(dict(
        name="alertx", account=account, region="us-east-1", bucket=bucket, bucket_created=True,
        outputs=dict(
            config_table_name=world.config_table_name,
            alert_topic_arn=world.topic_arn,
            settings_function_name="alertx-settings",
            settings_alias_arn=ALIAS.format(account=account),
        ),
    ))
    routed = SettingsLambda()
    plain = boto3.Session

    def session(*args: Any, **kwargs: Any) -> Any:
        made = plain(*args, **kwargs)
        made.events.register("provide-client-params.lambda.Invoke", routed.record)
        made.events.register("before-call.lambda.Invoke", routed.invoke)
        made.events.register("before-call.s3", routed.s3)
        return made

    monkeypatch.setattr(boto3, "Session", session)
    return routed


def alertx(*args: str) -> Result:
    return CliRunner().invoke(main, list(args))


def test_a_one_line_notify_request_is_listed_and_probed_by_the_next_cycle(
    world: World, settings_lambda: SettingsLambda
) -> None:
    added = alertx(
        "request", "add", "--name", "training", "--mode", "notify",
        "--candidate", "g4dn.xlarge:1:us-east-1",
    )
    assert added.exit_code == 0, added.output
    assert added.output.endswith(
        "Added Request training (Requests version 1). It's searched from the next Cycle, within its schedule.\n"
    )

    listed = alertx("request", "ls")
    assert listed.exit_code == 0, listed.output
    assert listed.output == "training  notify  1. g4dn.xlarge × 1 us-east-1, any AZ  now: searching\n"

    account = boto3.client("sts").get_caller_identity()["Account"]
    assert [(c["FunctionName"], c.get("InvocationType")) for c in settings_lambda.calls] == [
        (ALIAS.format(account=account), "RequestResponse")
    ] * 4  # lookup, add, ls, status
    assert "requests_changed" in [a.kind for a in world.alerts()]

    report = world.run_cycle()
    assert [p["outcome"] for p in report["probes"]] == ["available"]
    assert [(a.kind, a.request) for a in world.alerts()] == [("available", "training/g4dn.xlarge@us-east-1")]


def test_an_invalid_request_is_refused_by_the_lambda_with_the_validators_message(
    world: World, settings_lambda: SettingsLambda, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("alertx.cli.requests.validate_request", lambda raw: raw)  # no pre-check

    result = alertx("request", "add", "--name", "mac", "--candidate", "mac2.metal:1:us-east-1",
                    "--op-id", "93dbe5da-2593-4935-acb8-d33b09bd6b24")

    assert result.exit_code == 2, result.output
    assert [json.loads(c["Payload"])["op"] for c in settings_lambda.calls][-1:] == ["add"]
    assert "Refused:\n  Request 'mac' candidates[0].instance_type cannot be a Mac instance\n" in result.output
    assert alertx("request", "ls").output == "No Requests. Add one with: alertx request add\n"


@pytest.mark.parametrize("key", ["aws:createdBy", "alertx:stack", "ManagedBy"])
def test_a_reserved_hold_tag_key_is_refused_by_the_lambda(
    world: World, settings_lambda: SettingsLambda, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    monkeypatch.setattr("alertx.cli.requests.validate_request", lambda raw: raw)  # no pre-check

    result = alertx("request", "add", "--name", "tagged", "--mode", "hold", "--candidate", "g5.xlarge:1:us-east-1",
                    "--tag", f"{key}=x", "--op-id", "93dbe5da-2593-4935-acb8-d33b09bd6b24")

    assert result.exit_code == 2, result.output
    assert f"Refused:\n  Request 'tagged' tags: key {key!r} is reserved" in result.output
    assert alertx("request", "ls").output == "No Requests. Add one with: alertx request add\n"


def test_the_cli_checks_a_request_before_invoking(world: World, settings_lambda: SettingsLambda) -> None:
    result = alertx("request", "add", "--name", "mac", "--candidate", "mac2.metal:1:us-east-1")

    assert result.exit_code == 2
    assert settings_lambda.calls == []
    assert "Request 'mac' candidates[0].instance_type cannot be a Mac instance" in result.output


def test_a_duplicate_name_is_refused(world: World, settings_lambda: SettingsLambda) -> None:
    alertx("request", "add", "--name", "training", "--candidate", "g4dn.xlarge:1:us-east-1")

    again = alertx("request", "add", "--name", "training", "--candidate", "g5.xlarge:1:us-east-1")

    assert again.exit_code == 2
    assert "Request 'training' already exists: pick another name" in again.output
    assert "g4dn.xlarge" in alertx("request", "ls").output


def test_a_stack_of_another_account_is_refused(world: World, settings_lambda: SettingsLambda) -> None:
    stacks.save(dict(name="team", account="111111111111", region="us-east-1", bucket="team-bucket",
                     bucket_created=True))

    result = alertx("request", "ls", "--stack", "team")

    assert result.exit_code == 1
    assert "Stack team belongs to account 111111111111. Current account is " in result.output
    assert settings_lambda.calls == []


def test_a_record_from_before_the_settings_lambda_asks_for_a_deploy(
    world: World, settings_lambda: SettingsLambda
) -> None:
    [record] = stacks.records().values()
    del record["outputs"]["settings_alias_arn"]
    stacks.save(record)

    result = alertx("request", "ls")

    assert result.exit_code == 1
    assert "The record of stack alertx has no settings Lambda: re-run `alertx deploy`." in result.output


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ({"errorMessage": "boom"}, "failed (Unhandled)"),
        ({"api": 2, "ok": True}, "answered outside api 1: upgrade alertx or re-run `alertx deploy`."),
        ({"api": 1, "ok": False, "error": "the Requests document changed 3 times"}, "failed: the Requests document changed 3 times"),
    ],
)
def test_a_lambda_failure_or_another_api_exits_1(
    world: World, settings_lambda: SettingsLambda, answer: dict[str, Any], message: str
) -> None:
    settings_lambda.answer = lambda event, context: answer
    if "errorMessage" in answer:
        settings_lambda.function_error = "Unhandled"

    result = alertx("request", "ls")

    assert result.exit_code == 1
    assert message in result.output


def test_every_flag_maps_to_the_document_and_ls_shows_it(world: World, settings_lambda: SettingsLambda) -> None:
    added = alertx(
        "request", "add", "--name", "training", "--mode", "hold", "--ends", "8h",
        "--matching", "targeted", "--partial", "--schedule", "MON-WED,FRI 09:00-12:00,14:00-18:00 Europe/Madrid",
        "--candidate", "g6e.12xlarge:1:us-east-2", "--candidate", "g5.12xlarge:2:us-east-2:use2-az1,use2-az2",
    )
    assert added.exit_code == 0, added.output

    listed = alertx("request", "ls", "--json")
    assert json.loads(listed.output) == [{
        "id": 1,
        "name": "training",
        "mode": "hold",
        "hold_end": {"kind": "duration", "hours": 8},
        "instance_match_criteria": "targeted",
        "search_schedule": {
            "timezone": "Europe/Madrid", "days": ["MON", "TUE", "WED", "FRI"], "slots": ["09:00-12:00", "14:00-18:00"],
        },
        "candidates": [
            {"instance_type": "g6e.12xlarge", "instance_count": 1, "region": "us-east-2", "partial": True},
            {"instance_type": "g5.12xlarge", "instance_count": 2, "region": "us-east-2", "partial": True,
             "availability_zone_ids": ["use2-az1", "use2-az2"]},
        ],
    }]
    line = (
        "training  hold  holds 8h  targeted matching  searches MON,TUE,WED,FRI 09:00-12:00,14:00-18:00 "
        "Europe/Madrid  1. g6e.12xlarge × 1 us-east-2, any AZ, partial; "
        "2. g5.12xlarge × 2 us-east-2, use2-az1,use2-az2, partial"
    )
    # What it's doing now depends on the real time in Madrid.
    assert alertx("request", "ls").output in {f"{line}  now: searching\n", f"{line}  now: outside schedule\n"}


@pytest.mark.parametrize(
    ("ends", "hold_end"),
    [
        ("open", {"kind": "open"}),
        ("90m", {"kind": "duration", "hours": 1.5}),
        ("2d", {"kind": "duration", "hours": 48}),
        ("8H", {"kind": "duration", "hours": 8}),
        ("OPEN", {"kind": "open"}),
        ("2027-01-31T18:00:00Z", {"kind": "deadline", "deadline": "2027-01-31T18:00:00Z"}),
    ],
)
def test_ends_takes_open_a_duration_or_a_deadline(
    world: World, settings_lambda: SettingsLambda, ends: str, hold_end: dict[str, Any]
) -> None:
    alertx("request", "add", "--name", "h", "--mode", "hold", "--ends", ends, "--candidate", "g5.xlarge:1:us-east-1")

    assert json.loads(alertx("request", "ls", "--json").output)[0]["hold_end"] == hold_end


@pytest.mark.parametrize(
    ("flag", "value", "message"),
    [
        ("--candidate", "g5.xlarge:one:us-east-1", "use type:count:region or type:count:region:azid,azid"),
        ("--candidate", "g5.xlarge:²:us-east-1", "use type:count:region or type:count:region:azid,azid"),
        ("--candidate", f"g5.xlarge:{'9' * 5000}:us-east-1", "the count must be 1 to 999999999"),
        ("--candidate", "g5.xlarge:1000000000:us-east-1", "the count must be 1 to 999999999"),
        ("--candidate", "g5.xlarge:0:us-east-1", "the count must be 1 to 999999999"),
        ("--candidate", "g5.xlarge:000:us-east-1", "the count must be 1 to 999999999"),
        ("--candidate", "g5.xlarge:1:us-east-1:", "an AZ ID is empty"),
        ("--candidate", "g5.xlarge:1:us-east-1:use1-az1,", "an AZ ID is empty"),
        ("--ends", "0.0001m", "a Hold lasts at least 1 minute"),
        ("--ends", "soon", "use open, a duration such as 8h"),
        ("--schedule", "MON 09:00-10:00", "use DAYS SLOTS TIMEZONE"),
    ],
)
def test_a_malformed_flag_is_a_usage_error(
    world: World, settings_lambda: SettingsLambda, flag: str, value: str, message: str
) -> None:
    args = ["request", "add", "--name", "h", "--mode", "hold", "--candidate", "g5.xlarge:1:us-east-1", flag, value]

    result = alertx(*args)

    assert result.exit_code == 2 and message in result.output
    assert settings_lambda.calls == []


def test_a_count_with_leading_zeros_is_its_value(world: World, settings_lambda: SettingsLambda) -> None:
    result = alertx("request", "add", "--name", "h", "--candidate", "g5.xlarge:0000000001:us-east-1")

    assert result.exit_code == 0, result.output
    [listed] = json.loads(alertx("request", "ls", "--json").output)
    assert listed["candidates"][0]["instance_count"] == 1


def test_a_failed_change_email_is_reported_but_the_request_is_added(
    world: World, settings_lambda: SettingsLambda
) -> None:
    world.faults.error("Publish", "InternalErrorException", cycles=[0])
    world.faults.cycle = 0

    result = alertx("request", "add", "--name", "training", "--candidate", "g4dn.xlarge:1:us-east-1")

    assert result.exit_code == 0
    assert "Added Request training" in result.output
    assert "WARNING: the change email wasn't sent: " in result.output
    op_id = json.loads(settings_lambda.calls[-1]["Payload"])["op_id"]
    assert f"Run the same command again with `--op-id {op_id}` to send it." in result.output


def test_a_change_email_whose_reply_was_lost_may_have_gone_out_and_the_request_is_added(
    world: World, settings_lambda: SettingsLambda
) -> None:
    world.faults.reply_lost("Publish", cycles=[0])
    world.faults.cycle = 0

    result = alertx("request", "add", "--name", "training", "--candidate", "g4dn.xlarge:1:us-east-1")

    assert result.exit_code == 0
    assert "WARNING: the change email may not have gone out: whether the change email went out is unknown" in result.output
    op_id = json.loads(settings_lambda.calls[-1]["Payload"])["op_id"]
    assert f"Run the same command again with `--op-id {op_id}` to send it." in result.output
    assert "wasn't sent: " not in result.output
    assert [(a.kind, a.request) for a in world.alerts()] == [("requests_changed", "training")]


def test_a_change_email_whose_delivery_is_unknown_is_reported_but_the_request_is_added(
    world: World, settings_lambda: SettingsLambda
) -> None:
    world.faults.error("GetItem", "InternalServerError", cycles=[0],
                       when=lambda params: params["Key"]["pk"]["S"].startswith("emailed#"))
    world.faults.cycle = 0

    result = alertx("request", "add", "--name", "training", "--candidate", "g4dn.xlarge:1:us-east-1")

    assert result.exit_code == 0
    assert "Added Request training" in result.output
    assert "WARNING: the change email may not have gone out: whether the change email went out couldn't be read" in result.output
    assert "wasn't sent: " not in result.output


def test_an_add_whose_outcome_is_unknown_names_its_op_id_and_a_resend_with_it_settles_it(
    world: World, settings_lambda: SettingsLambda
) -> None:
    written = False

    def mark(_: dict[str, Any]) -> bool:
        nonlocal written
        written = True
        return True

    world.faults.reply_lost("TransactWriteItems", cycles=[0], when=mark)
    world.faults.reply_lost("GetItem", cycles=[0], when=lambda _: written)  # the Lambda's recovery reads
    world.faults.cycle = 0
    add = ["request", "add", "--name", "training", "--candidate", "g4dn.xlarge:1:us-east-1"]

    unknown = alertx(*add)

    op_id = json.loads(settings_lambda.calls[-1]["Payload"])["op_id"]
    assert unknown.exit_code == 1
    assert "Whether the Request was saved is unknown (" in unknown.output
    assert f"Run the same command again with `--op-id {op_id}` to settle it." in unknown.output
    assert world.alerts() == []
    world.faults.cycle = None

    settled = alertx(*add, "--op-id", op_id)

    assert settled.exit_code == 0, settled.output
    assert json.loads(settings_lambda.calls[-1]["Payload"])["op_id"] == op_id
    assert settled.output.startswith("Added Request training (Requests version 1).")
    assert [(a.kind, a.request) for a in world.alerts()] == [("requests_changed", "training")]


def test_an_op_id_that_is_not_a_uuid_is_a_usage_error(world: World, settings_lambda: SettingsLambda) -> None:
    result = alertx("request", "add", "--name", "h", "--candidate", "g5.xlarge:1:us-east-1", "--op-id", "x")

    assert result.exit_code == 2 and "'x' is not a valid UUID" in result.output
    assert settings_lambda.calls == []


def test_a_day_range_may_run_past_sunday(world: World, settings_lambda: SettingsLambda) -> None:
    result = alertx("request", "add", "--name", "h", "--candidate", "g5.xlarge:1:us-east-1",
                    "--schedule", "FRI-MON 09:00-10:00 UTC")

    assert result.exit_code == 0, result.output
    [listed] = json.loads(alertx("request", "ls", "--json").output)
    assert listed["search_schedule"]["days"] == ["FRI", "SAT", "SUN", "MON"]


def test_the_cli_refuses_a_time_zone_it_cant_resolve(world: World, settings_lambda: SettingsLambda) -> None:
    result = alertx("request", "add", "--name", "h", "--candidate", "g5.xlarge:1:us-east-1",
                    "--schedule", "MON 09:00-10:00 Europe/Madird")

    assert result.exit_code == 2
    assert "Request 'h' search_schedule.timezone 'Europe/Madird' is not in the time zone database" in result.output
    assert settings_lambda.calls == []


def test_without_a_local_time_zone_database_the_lambda_checks_the_zone(
    world: World, settings_lambda: SettingsLambda, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("alertx.cli.requests.available_timezones", set)

    result = alertx("request", "add", "--name", "h", "--candidate", "g5.xlarge:1:us-east-1",
                    "--schedule", "MON 09:00-10:00 Europe/Madird")

    assert result.exit_code == 2
    assert "Request 'h' search_schedule.timezone 'Europe/Madird' is not in the time zone database" in result.output
    assert [json.loads(call["Payload"])["op"] for call in settings_lambda.calls] == ["lookup", "add"]


@pytest.mark.parametrize("ends", ["open", "90m", "2027-01-31T18:00:00+01:00"])
def test_every_flag_lands_in_a_request_the_next_cycle_runs(
    world: World, settings_lambda: SettingsLambda, ends: str
) -> None:
    added = alertx(
        "request", "add", "--name", "training", "--mode", "hold", "--ends", ends,
        "--matching", "targeted", "--partial", "--schedule", "MON-FRI 22:00-06:00 Europe/Madrid",
        "--candidate", "g6e.12xlarge:1:us-east-2", "--candidate", "g5.12xlarge:2:us-east-2:use2-az1,use2-az2",
    )
    assert added.exit_code == 0, added.output

    config = world.config()
    assert config.skipped_requests == ()
    assert [r.name for r in config.requests] == [
        "training~1/g6e.12xlarge@us-east-2", "training~1/g5.12xlarge@us-east-2",
    ]


def remote_record(world: World) -> dict[str, Any]:
    """The stack record ``alertx deploy`` keeps in the state bucket, from the local one."""
    [record] = stacks.records().values()
    boto3.client("s3").put_object(Bucket=record["bucket"], Key="alertx/stack.json", Body=json.dumps(record).encode())
    return dict(record)


def test_request_commands_read_only_the_recorded_stack_record(world: World, settings_lambda: SettingsLambda) -> None:
    remote_record(world)

    assert alertx("request", "ls").exit_code == 0

    assert settings_lambda.s3_calls == ["GetObject"]


def test_a_second_machine_finds_the_region_and_the_record_without_listing_the_bucket(
    world: World, settings_lambda: SettingsLambda
) -> None:
    remote_record(world)
    (stacks.directory("config") / "stacks.json").unlink()

    result = alertx("request", "ls")

    assert result.exit_code == 0, result.output
    assert settings_lambda.s3_calls == ["GetBucketLocation", "GetObject"]
    assert [json.loads(call["Payload"])["op"] for call in settings_lambda.calls] == ["ls", "status"]
    assert {call["FunctionName"] for call in settings_lambda.calls} == {ALIAS.format(account=boto3.client("sts").get_caller_identity()["Account"])}


def test_a_current_account_record_resolves_though_another_account_has_the_name(
    world: World, settings_lambda: SettingsLambda
) -> None:
    stacks.save(dict(name="alertx", account="111111111111", region="us-east-1", bucket="theirs", bucket_created=True))

    result = alertx("request", "ls")

    assert result.exit_code == 0, result.output


def test_the_current_accounts_record_wins_over_another_accounts_legacy_local_record(
    world: World, settings_lambda: SettingsLambda
) -> None:
    remote_record(world)
    foreign = dict(name="alertx", account="111111111111", region="us-east-1", bucket="theirs", bucket_created=True)
    (stacks.directory("config") / "stacks.json").write_text(json.dumps({"alertx": foreign}))  # before account keys

    result = alertx("request", "ls")

    assert result.exit_code == 0, result.output
    assert [json.loads(call["Payload"])["op"] for call in settings_lambda.calls] == ["ls", "status"]
    assert {call["FunctionName"] for call in settings_lambda.calls} == {ALIAS.format(account=boto3.client("sts").get_caller_identity()["Account"])}


def test_another_accounts_legacy_local_record_names_its_account_when_nothing_else_resolves(
    world: World, settings_lambda: SettingsLambda
) -> None:
    foreign = dict(name="alertx", account="111111111111", region="us-east-1", bucket="theirs", bucket_created=True)
    (stacks.directory("config") / "stacks.json").write_text(json.dumps({"alertx": foreign}))

    result = alertx("request", "ls")

    assert result.exit_code == 1
    assert "Stack alertx belongs to account 111111111111. Current account is " in result.output
    assert settings_lambda.calls == []


def test_a_stack_with_no_record_names_the_way_out(world: World, settings_lambda: SettingsLambda) -> None:
    (stacks.directory("config") / "stacks.json").unlink()
    account = boto3.client("sts").get_caller_identity()["Account"]

    result = alertx("request", "ls")

    assert result.exit_code == 1
    assert (
        f"No stack alertx in account {account}: its state bucket alertx-tfstate-{account} is there, without a "
        "stack record (a deploy or teardown that stopped leaves it so). Deploy it with `alertx deploy`"
        in result.output
    )


def test_a_record_the_login_may_not_read_is_named(world: World, settings_lambda: SettingsLambda) -> None:
    (stacks.directory("config") / "stacks.json").unlink()
    account = boto3.client("sts").get_caller_identity()["Account"]
    settings_lambda.denied.add("GetObject")

    result = alertx("request", "ls")

    assert result.exit_code == 1
    assert (
        f"Can't read the record of stack alertx, s3://alertx-tfstate-{account}/alertx/stack.json: it is "
        "missing, or this login may not read it (s3:GetObject on that key)." in result.output
    )


def test_a_bucket_whose_region_the_login_may_not_read_is_named(world: World, settings_lambda: SettingsLambda) -> None:
    (stacks.directory("config") / "stacks.json").unlink()
    account = boto3.client("sts").get_caller_identity()["Account"]
    settings_lambda.denied.add("GetBucketLocation")

    result = alertx("request", "ls")

    assert result.exit_code == 1
    assert (
        f"Can't find the region of stack alertx's state bucket alertx-tfstate-{account}: it is missing, or "
        "this login may not read it (s3:GetBucketLocation). Use the machine that deployed it." in result.output
    )


def test_ls_shows_an_entry_the_cycle_skips_as_a_diagnostic_and_lists_the_rest(
    world: World, settings_lambda: SettingsLambda
) -> None:
    good = {"name": "training", "mode": "notify",
            "candidates": [{"instance_type": "g4dn.xlarge", "instance_count": 1, "region": "us-east-1", "partial": False}]}
    legacy = {**good, "name": "legacy", "search_schedule": {"timezone": "UTC", "days": 5, "slots": ["09:00-10:00"]}}
    world.write_document({"requests": [legacy, good, 7]})

    listed = alertx("request", "ls")

    assert listed.exit_code == 0, listed.output
    assert listed.output == (
        "legacy  skipped by the Cycle: Request 'legacy' search_schedule.days must list distinct weekdays MON through SUN\n"
        "training  notify  1. g4dn.xlarge × 1 us-east-1, any AZ  now: searching\n"
        "<requests[2]>  skipped by the Cycle: Request <unnamed>: expected a Request object\n"
    )


def test_candidate_edit_flags_take_effect_from_next_cycle(settings_lambda: SettingsLambda) -> None:
    assert alertx("request", "add", "--name", "train", "--candidate", "g5.xlarge:1:us-east-1").exit_code == 0
    for flags in [
        ["--add-candidate", "g4dn.xlarge:2:us-east-1", "--at", "1"],
        ["--move-candidate", "g5.xlarge@us-east-1:1"],
        ["--remove-candidate", "g4dn.xlarge@us-east-1"],
    ]:
        result = alertx("request", "edit", "train", "--yes", *flags)
        assert result.exit_code == 0, result.output
        assert "from the next Cycle" in result.output
        assert "retained work" not in result.output
        assert "keeps its own terms" not in result.output
        entries = json.loads(alertx("request", "ls", "--json").output)
        types = [c["instance_type"] for c in entries[0]["candidates"]]
        assert types == {"--add-candidate": ["g4dn.xlarge", "g5.xlarge"],
                         "--move-candidate": ["g5.xlarge", "g4dn.xlarge"],
                         "--remove-candidate": ["g5.xlarge"]}[flags[0]]


def test_rm_without_a_hold_keeps_the_usual_confirmation(settings_lambda: SettingsLambda) -> None:
    assert alertx("request", "add", "--name", "train", "--candidate", "g5.xlarge:1:us-east-1").exit_code == 0
    result = CliRunner().invoke(main, ["request", "rm", "train"], input="no\n")
    assert result.output == "Remove train  notify  1. g5.xlarge × 1 us-east-1, any AZ? [y/N]: no\nAborted!\n"


def test_rm_warns_before_confirmation_and_defaults_to_keeping_the_request(world: World, settings_lambda: SettingsLambda) -> None:
    assert alertx("request", "add", "--name", "train", "--mode", "hold", "--ends", "1h",
                  "--candidate", "g5.xlarge:1:us-east-1").exit_code == 0
    world.run_cycle()
    [hold] = json.loads(alertx("status", "--json").output)["holds"]
    result = CliRunner().invoke(main, ["request", "rm", "train"], input="\n")
    warning, prompt, _ = result.output.partition("Remove the Request and keep the Hold? [y/N]")
    assert prompt, result.output
    for detail in (hold["reservation"], "g5.xlarge × 1", "us-east-1", hold["end"],
                   "AWS bills it until it ends. Removing the Request does not end it", "alertx release train"):
        assert detail in warning
    assert result.exit_code != 0
    assert [r["name"] for r in json.loads(alertx("request", "ls", "--json").output)] == ["train"]


def test_rm_keeps_live_hold_and_add_warns_before_a_second_hold(world: World, settings_lambda: SettingsLambda) -> None:
    args = ("request", "add", "--name", "train", "--mode", "hold", "--ends", "1h",
            "--candidate", "g5.xlarge:1:us-east-1")
    assert alertx(*args).exit_code == 0
    world.run_cycle()
    [reservation] = world.reservations()
    reservation_id = reservation["CapacityReservationId"]
    removed = alertx("request", "rm", "train", "--yes")
    removal_warning, removed_line, _ = removed.output.partition("Removed train")
    assert removed.exit_code == 0 and removed_line, removed.output
    assert removed.output.count(reservation_id) == 1
    assert reservation_id in removal_warning and "alertx release train" in removal_warning
    assert "AWS bills it until it ends. Removing the Request does not end it" in removal_warning
    assert "[y/N]" not in removal_warning
    assert reservation_id in alertx("request", "ls").output
    assert world.reservations()[0]["State"] == "active"
    declined = alertx(*args)
    assert "may make a second Hold" in declined.output and declined.exit_code != 0
    assert "pending work" not in declined.output.lower()
    assert "pending work" not in removed.output.lower()
    confirmed = alertx(*args, "--yes")
    assert confirmed.exit_code == 0 and reservation_id in confirmed.output
    world.run_cycle()
    assert len(world.ec2_calls_of("CreateCapacityReservation")) == 2

    multiple = alertx("request", "rm", "train", "--yes")
    assert multiple.exit_code == 0 and "earlier train (removed, Request id 1)" in multiple.output
    for held in world.reservations():
        assert f"alertx release --reservation {held['CapacityReservationId']}" in multiple.output
        assert multiple.output.count(held["CapacityReservationId"]) == 1
    warning = alertx(*args)
    assert warning.exit_code != 0
    for held in world.reservations():
        assert held["CapacityReservationId"] in warning.output


def test_losing_edit_is_stale_and_cli_asks_to_read_again(settings_lambda: SettingsLambda) -> None:
    assert alertx("request", "add", "--name", "train", "--candidate", "g5.xlarge:1:us-east-1").exit_code == 0
    raced = False

    def edit_first(**_: Any) -> None:
        nonlocal raced
        if not raced:
            raced = True
            other = alertx("request", "edit", "train", "--mode", "hold", "--yes")
            assert other.exit_code == 0, other.output

    events = boto3.DEFAULT_SESSION.events
    events.register("before-call.dynamodb.TransactWriteItems", edit_first, unique_id="edit-first")
    try:
        losing = alertx("request", "edit", "train", "--partial", "--yes")
    finally:
        events.unregister("before-call.dynamodb.TransactWriteItems", unique_id="edit-first")
    assert losing.exit_code == 2 and "now v2" in losing.output
    assert "Run the command again to apply your change to the current Requests." in losing.output
    [entry] = json.loads(alertx("request", "ls", "--json").output)
    assert entry["mode"] == "hold" and not entry["candidates"][0]["partial"]


@pytest.mark.parametrize("op", ["rm", "edit"])
def test_resending_an_uncertain_cli_change_reuses_its_read_version(settings_lambda: SettingsLambda, op: str) -> None:
    assert alertx("request", "add", "--name", "train", "--candidate", "g5.xlarge:1:us-east-1").exit_code == 0
    token = "93dbe5da-2593-4935-acb8-d33b09bd6b24"
    args = ["request", op, "train", "--op-id", token, "--yes"]
    if op == "edit":
        args.extend(["--add-candidate", "g6.xlarge:1:us-east-1"])

    def lost(event: dict[str, Any], context: Any) -> dict[str, Any]:
        response = settings.handler(event, context)
        if event["op"] == op:
            assert response["ok"]
            return {"api": 1, "ok": False, "unknown": True, "op_id": token, "error": "lost reply"}
        return response

    settings_lambda.answer = lost
    uncertain = alertx(*args)
    assert uncertain.exit_code == 1 and f"--op-id {token} --based-on 1" in uncertain.output
    settings_lambda.answer = settings.handler
    again = alertx(*args, "--based-on", "1")
    assert again.exit_code == 0 and "v2" in again.output


def test_edit_reports_when_a_hold_has_finished_the_request(world: World, settings_lambda: SettingsLambda) -> None:
    assert alertx("request", "add", "--name", "train", "--mode", "hold", "--candidate", "g5.xlarge:1:us-east-1").exit_code == 0
    world.run_cycle()
    [hold] = world.reservations()
    result = alertx("request", "edit", "train", "--yes", "--candidate", "g4dn.xlarge:1:us-east-1")
    assert result.exit_code == 0, result.output
    assert f"finished by its Hold {hold['CapacityReservationId']} (until " in result.output
    assert "this edit changes nothing the Cycle does" in result.output
    assert "from the next Cycle" not in result.output


def test_replacement_candidates_inherit_partial(settings_lambda: SettingsLambda) -> None:
    assert alertx("request", "add", "--name", "train", "--partial", "--candidate", "g5.xlarge:2:us-east-1").exit_code == 0
    edited = alertx("request", "edit", "train", "--yes", "--candidate", "g4dn.xlarge:2:us-east-1",
                    "--candidate", "g5.2xlarge:3:us-east-1")
    assert edited.exit_code == 0, edited.output
    [entry] = json.loads(alertx("request", "ls", "--json").output)
    assert [(c["instance_type"], c["partial"]) for c in entry["candidates"]] == [
        ("g4dn.xlarge", True), ("g5.2xlarge", True)]


def test_listing_then_manually_writing_a_finished_request_keeps_its_hold(world: World, settings_lambda: SettingsLambda) -> None:
    added = alertx("request", "add", "--name", "train", "--mode", "hold", "--candidate", "g5.xlarge:1:us-east-1")
    assert added.exit_code == 0, added.output
    world.run_cycle()
    listed = alertx("request", "ls", "--json")
    assert listed.exit_code == 0, listed.output
    writer = subprocess.run([sys.executable, "-m", "alertx.config_store", world.config_table_name, "1"],
                            input=listed.output, text=True, capture_output=True, check=True)
    boto3.client("dynamodb").transact_write_items(**json.loads(writer.stdout))
    world.run_cycle()
    assert len(world.ec2_calls_of("CreateCapacityReservation")) == 1
    [entry] = json.loads(listed.output)
    assert type(entry["id"]) is int and entry["id"] == 1
    assert world.stored_request_candidates("train~1")["finished"]


def test_removing_a_request_remembers_work_from_an_earlier_edit(world: World, settings_lambda: SettingsLambda) -> None:
    args = ("request", "add", "--name", "train", "--candidate", "g5.xlarge:1:us-east-1")
    assert alertx(*args).exit_code == 0
    world.faults.error("Publish", "AccessDenied", cycles=[0])
    world.run_cycle()
    edited = alertx("request", "edit", "train", "--yes", "--candidate", "g4dn.xlarge:1:us-east-1")
    assert "The removed Candidate finishes its retained work first" in edited.output
    removed = alertx("request", "rm", "train", "--yes")
    assert "Pending work still completes" in removed.output
    warning = alertx(*args)
    assert warning.exit_code != 0 and "pending work" in warning.output


def test_interactive_add_shows_quota_and_saves_on_yes(settings_lambda: SettingsLambda, monkeypatch: pytest.MonkeyPatch) -> None:
    from alertx.cli import questions

    monkeypatch.setattr(questions, "interactive", lambda: True, raising=False)
    result = CliRunner().invoke(main, ["request", "add"], input="training\n\n\n\n\n\n\n\n\nyes\n\n")
    assert result.exit_code == 0, result.output
    for phrase in ("Instance count", "Quota", "Request totals", "Cost formula", "Add another Request?"):
        assert phrase in result.output
    assert "training" in alertx("request", "ls").output


def groups_denied(monkeypatch: pytest.MonkeyPatch, *only: str) -> None:
    """The admin's login may not read Resource Groups (only the groups ``only``, if given)."""
    plain = boto3.Session

    def session(*args: Any, **kwargs: Any) -> Any:
        made = plain(*args, **kwargs)

        def deny(params: dict[str, Any], model: Any, **_: Any) -> None:
            if only and params.get("Group") not in only:
                return
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "not authorized"},
                               "ResponseMetadata": {"HTTPStatusCode": 403}}, model.name)

        made.events.register("provide-client-params.resource-groups", deny)
        return made

    monkeypatch.setattr(boto3, "Session", session)


HOLD_ARGS = ("--mode", "hold", "--candidate", "g5.xlarge:1:us-east-1", "--candidate", "g6.xlarge:1:us-west-2")


def test_group_flags_map_to_the_document_after_each_candidates_region_finds_them(
    world: World, settings_lambda: SettingsLambda
) -> None:
    from harness import capacity_group

    capacity_group("pool", "us-east-1")
    capacity_group("pool", "us-west-2")
    pinned = capacity_group("east-only", "us-east-1")
    one_region = ("--mode", "hold", "--candidate", "g5.xlarge:1:us-east-1")

    added = alertx("request", "add", "--name", "train", *HOLD_ARGS, "--group", "pool")
    assert added.exit_code == 0, added.output
    assert alertx("request", "add", "--name", "east", *one_region, "--group", pinned).exit_code == 0

    listed = json.loads(alertx("request", "ls", "--json").output)
    assert [r.get("groups") for r in listed] == [["pool"], [pinned]]
    assert "groups pool" in alertx("request", "ls").output


@pytest.mark.parametrize(("make", "group", "message"), [
    ("east only", "pool", "groups: no group 'pool' in us-west-2"),
    ("tag query", "pool", "groups: 'pool' in us-east-1 is not a Capacity Reservation group"),
    ("none", "arn:aws:resource-groups:us-east-1:123456789012:group/pool",
     "groups: 'arn:aws:resource-groups:us-east-1:123456789012:group/pool' is in account 123456789012"),
])
def test_an_add_whose_group_cant_be_joined_is_refused_and_saves_nothing(
    world: World, settings_lambda: SettingsLambda, make: str, group: str, message: str
) -> None:
    from harness import capacity_group

    if make == "east only":
        capacity_group("pool", "us-east-1")
    elif make == "tag query":
        capacity_group("pool", "us-east-1", configuration=[
            {"Type": "AWS::ResourceGroups::Generic",
             "Parameters": [{"Name": "allowed-resource-types", "Values": ["AWS::EC2::Instance"]}]}])
        capacity_group("pool", "us-west-2")

    args = HOLD_ARGS if make != "none" else HOLD_ARGS[:4]  # an ARN pins one region
    result = alertx("request", "add", "--name", "train", *args, "--group", group)

    assert result.exit_code == 2, result.output
    assert message in result.output
    assert json.loads(alertx("request", "ls", "--json").output) == []


def test_an_edit_checks_the_groups_in_each_candidates_region_again(world: World, settings_lambda: SettingsLambda) -> None:
    from harness import capacity_group

    capacity_group("pool", "us-east-1")
    assert alertx("request", "add", "--name", "train", "--mode", "hold", "--candidate", "g5.xlarge:1:us-east-1",
                  "--group", "pool").exit_code == 0

    moved = alertx("request", "edit", "train", "--add-candidate", "g6.xlarge:1:us-west-2", "--yes")

    assert moved.exit_code == 2, moved.output
    assert "groups: no group 'pool' in us-west-2" in moved.output


def test_edit_group_flags_change_only_the_named_groups(world: World, settings_lambda: SettingsLambda) -> None:
    from harness import capacity_group

    for name in ("a", "b", "c"):
        capacity_group(name)
    one_region = ("--mode", "hold", "--candidate", "g5.xlarge:1:us-east-1")
    assert alertx("request", "add", "--name", "train", *one_region, "--group", "a", "--group", "b").exit_code == 0

    def groups_after(*flags: str) -> Any:
        result = alertx("request", "edit", "train", *flags, "--yes")
        assert result.exit_code == 0, result.output
        return json.loads(alertx("request", "ls", "--json").output)[0].get("groups")

    assert groups_after("--group", "c") == ["a", "b", "c"]
    assert groups_after("--ungroup", "a") == ["b", "c"]
    assert groups_after("--clear-groups", "--group", "a") == ["a"]
    assert groups_after("--clear-groups") is None
    missing = alertx("request", "edit", "train", "--ungroup", "z", "--yes")
    assert missing.exit_code == 2 and "No group 'z' to remove." in missing.output
    assert alertx("request", "edit", "train", "--group", "a", "--mode", "notify", "--yes").exit_code == 2


def test_switching_a_grouped_hold_to_notify_drops_its_groups(world: World, settings_lambda: SettingsLambda) -> None:
    from harness import capacity_group

    capacity_group("pool")
    assert alertx("request", "add", "--name", "train", "--mode", "hold", "--candidate", "g5.xlarge:1:us-east-1",
                  "--group", "pool").exit_code == 0
    assert alertx("request", "edit", "train", "--mode", "notify", "--yes").exit_code == 0
    assert "groups" not in json.loads(alertx("request", "ls", "--json").output)[0]


def test_a_notify_add_with_a_group_is_refused(world: World, settings_lambda: SettingsLambda) -> None:
    result = alertx("request", "add", "--name", "train", "--candidate", "g5.xlarge:1:us-east-1", "--group", "pool")
    assert result.exit_code == 2
    assert "Capacity Reservation groups apply to hold Requests only" in result.output


def test_a_login_that_may_not_read_groups_saves_the_flags_unchecked_and_says_so(
    world: World, settings_lambda: SettingsLambda, monkeypatch: pytest.MonkeyPatch
) -> None:
    groups_denied(monkeypatch)

    added = alertx("request", "add", "--name", "train", *HOLD_ARGS, "--group", "pool")

    assert added.exit_code == 0, added.output
    assert "Groups not checked: 'pool' in us-east-1:" in added.output
    assert "AccessDeniedException" in added.output
    assert json.loads(alertx("request", "ls", "--json").output)[0]["groups"] == ["pool"]


def test_a_definite_group_failure_refuses_even_when_another_groups_read_is_denied(
    world: World, settings_lambda: SettingsLambda, monkeypatch: pytest.MonkeyPatch
) -> None:
    groups_denied(monkeypatch, "locked")
    foreign = "arn:aws:resource-groups:us-east-1:123456789012:group/theirs"
    one_region = ("--mode", "hold", "--candidate", "g5.xlarge:1:us-east-1")

    added = alertx("request", "add", "--name", "train", *one_region,
                   "--group", "gone", "--group", "locked", "--group", foreign)

    assert added.exit_code != 0, added.output
    assert "groups: no group 'gone' in us-east-1" in added.output
    assert f"groups: {foreign!r} is in account 123456789012" in added.output
    assert "not checked" not in added.output
    assert json.loads(alertx("request", "ls", "--json").output) == []


def test_only_the_groups_whose_read_is_denied_go_unchecked(
    world: World, settings_lambda: SettingsLambda, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness import capacity_group

    capacity_group("pool")
    groups_denied(monkeypatch, "locked")

    added = alertx("request", "add", "--name", "train", "--mode", "hold", "--candidate", "g5.xlarge:1:us-east-1",
                   "--group", "pool", "--group", "locked")

    assert added.exit_code == 0, added.output
    assert "Groups not checked: 'locked' in us-east-1" in added.output
    assert "'pool'" not in added.output.split("Groups not checked")[1]


def test_request_ls_shows_each_holds_join_state(world: World, settings_lambda: SettingsLambda) -> None:
    from harness import capacity_group

    capacity_group("pool")
    capacity_group("spare")
    assert alertx("request", "add", "--name", "train", "--mode", "hold", "--candidate", "g5.xlarge:1:us-east-1",
                  "--group", "pool").exit_code == 0
    world.run_cycle()

    assert "now: holding cr-" in (line := alertx("request", "ls").output)
    assert "groups pool: joined" in line
    edited = alertx("request", "edit", "train", "--clear-groups", "--group", "spare", "--yes")
    assert edited.exit_code == 0, edited.output

    line = alertx("request", "ls").output
    assert "groups spare" in line  # the Request now
    assert "groups pool: joined" in line.split("now:")[1]  # its Hold: the groups it was made with
    assert "spare" not in line.split("now:")[1]
    [document] = json.loads(alertx("request", "ls", "--json").output)
    assert document["groups"] == ["spare"] and "joined" not in json.dumps(document)


def test_guided_add_asks_for_groups_one_per_prompt_checks_them_and_saves(
    world: World, settings_lambda: SettingsLambda, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness import capacity_group

    from alertx.cli import questions

    monkeypatch.setattr(questions, "interactive", lambda: True)
    capacity_group("pool")
    answers = ["train", "hold", "8h", "", "",  # name, mode, end, matching, no tags
               "aws-pool", "pool", "pool", "",  # groups: refused, kept, twice, done
               "", "", "yes", ""]  # schedule, no quota filing, save, no other Request
    result = CliRunner().invoke(main, ["request", "add", "--candidate", "g5.xlarge:1:us-east-1"],
                                input="\n".join(answers) + "\n")

    assert result.exit_code == 0, result.output
    assert "'pool' is given twice" in result.output
    assert "groups pool" in result.output
    assert json.loads(alertx("request", "ls", "--json").output)[0]["groups"] == ["pool"]


def test_guided_add_with_a_group_no_candidate_region_has_is_refused(
    world: World, settings_lambda: SettingsLambda, monkeypatch: pytest.MonkeyPatch
) -> None:
    from alertx.cli import questions

    monkeypatch.setattr(questions, "interactive", lambda: True)
    answers = ["train", "hold", "8h", "", "", "pool", "", "", "", "yes", ""]
    result = CliRunner().invoke(main, ["request", "add", "--candidate", "g5.xlarge:1:us-east-1"],
                                input="\n".join(answers) + "\n")

    assert result.exit_code == 2, result.output
    assert "groups: no group 'pool' in us-east-1" in result.output
    assert json.loads(alertx("request", "ls", "--json").output) == []


def test_an_edit_that_keeps_the_groups_still_checks_them(world: World, settings_lambda: SettingsLambda) -> None:
    import boto3
    from harness import _GROUP_SETUP, capacity_group

    capacity_group("pool")
    assert alertx("request", "add", "--name", "train", "--mode", "hold", "--candidate", "g5.xlarge:1:us-east-1",
                  "--group", "pool").exit_code == 0
    _GROUP_SETUP["on"] = True
    try:
        boto3.client("resource-groups", region_name="us-east-1").delete_group(Group="pool")
    finally:
        _GROUP_SETUP["on"] = False

    edited = alertx("request", "edit", "train", "--candidate", "g5.xlarge:2:us-east-1", "--yes")

    assert edited.exit_code != 0, edited.output
    assert "groups: no group 'pool' in us-east-1" in edited.output
    [entry] = json.loads(alertx("request", "ls", "--json").output)
    assert entry["candidates"][0]["instance_count"] == 1


def test_a_fresh_op_id_is_a_fresh_add_and_its_groups_are_checked(world: World, settings_lambda: SettingsLambda) -> None:
    added = alertx("request", "add", "--name", "train", "--mode", "hold", "--candidate", "g5.xlarge:1:us-east-1",
                   "--group", "gone", "--op-id", "93dbe5da-2593-4935-acb8-d33b09bd6b24")

    assert added.exit_code != 0, added.output
    assert "groups: no group 'gone' in us-east-1" in added.output
    assert json.loads(alertx("request", "ls", "--json").output) == []


def test_a_resend_of_a_committed_add_is_answered_without_reading_the_groups_again(
    world: World, settings_lambda: SettingsLambda, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness import capacity_group

    capacity_group("pool")
    add = ["request", "add", "--name", "train", "--mode", "hold", "--candidate", "g5.xlarge:1:us-east-1",
           "--group", "pool", "--op-id", "93dbe5da-2593-4935-acb8-d33b09bd6b24"]
    assert alertx(*add).exit_code == 0
    groups_denied(monkeypatch, "pool")  # the resend's login may no longer read it: the receipt settles it

    again = alertx(*add)

    assert again.exit_code == 0, again.output
    assert "Added Request train (Requests version 1)." in again.output
    assert "not checked" not in again.output


def test_a_group_listed_by_name_and_by_its_arn_is_refused_as_listed_twice(world: World, settings_lambda: SettingsLambda) -> None:
    from harness import capacity_group

    pool = capacity_group("pool")

    added = alertx("request", "add", "--name", "train", "--mode", "hold", "--candidate", "g5.xlarge:1:us-east-1",
                   "--group", "pool", "--group", pool, "--yes")

    assert added.exit_code == 2, added.output
    assert f"groups: {pool!r} is 'pool' again, listed twice" in added.output
    assert json.loads(alertx("request", "ls", "--json").output) == []


def test_a_guided_add_whose_login_may_not_read_its_groups_is_refused_with_the_way_to_save_unchecked(
    world: World, settings_lambda: SettingsLambda, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness import capacity_group

    from alertx.cli import questions

    monkeypatch.setattr(questions, "interactive", lambda: True)
    capacity_group("pool")
    groups_denied(monkeypatch)
    answers = ["train", "hold", "8h", "", "", "", "", "", "yes", ""]  # groups kept from --group
    result = CliRunner().invoke(main, ["request", "add", "--candidate", "g5.xlarge:1:us-east-1", "--group", "pool"],
                                input="\n".join(answers) + "\n")

    assert result.exit_code == 2, result.output
    assert "Groups not checked: 'pool' in us-east-1" in result.output
    assert "save them unchecked with --yes" in result.output
    assert "give the groups as --group flags" not in result.output
    assert json.loads(alertx("request", "ls", "--json").output) == []


def test_a_guided_edit_that_keeps_the_groups_keeps_and_checks_them(
    world: World, settings_lambda: SettingsLambda, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness import capacity_group

    from alertx.cli import questions

    capacity_group("pool")
    assert alertx("request", "add", "--name", "train", "--mode", "hold", "--candidate", "g5.xlarge:1:us-east-1",
                  "--group", "pool").exit_code == 0
    monkeypatch.setattr(questions, "interactive", lambda: True)
    result = CliRunner().invoke(main, ["request", "edit", "train"], input="\n" * 40 + "yes\n")

    assert "Keep these Capacity Reservation groups?" in result.output, result.output
    assert "After:  train  hold" in result.output and "groups pool" in result.output.split("After:")[1]


def test_a_resend_whose_receipt_a_manual_replacement_cleared_is_refused_and_never_recreates_the_request(
    world: World, settings_lambda: SettingsLambda
) -> None:
    op_id = "93dbe5da-2593-4935-acb8-d33b09bd6b24"
    add = ["request", "add", "--name", "train", "--mode", "hold", "--candidate", "g5.xlarge:1:us-east-1",
           "--op-id", op_id]
    assert alertx(*add).exit_code == 0
    world.config_version = 1
    answer = settings_lambda.answer

    def replaced_after_the_receipt_read(event: dict[str, Any], context: Any) -> Any:
        answered = answer(event, context)
        if event["op"] == "receipt":
            world.write_document({"requests": []})  # the operator replaces the document, receipts and all
        return answered

    settings_lambda.answer = replaced_after_the_receipt_read

    again = alertx(*add)

    assert again.exit_code != 0, again.output
    assert json.loads(settings_lambda.calls[-1]["Payload"])["expect_committed"] is True
    assert "The earlier write is no longer on record (the document was replaced); " \
           "re-run without `--op-id` to add it again." in again.output
    assert json.loads(alertx("request", "ls", "--json").output) == []


def test_a_group_by_name_and_arn_is_refused_even_when_its_configuration_read_is_denied(
    world: World, settings_lambda: SettingsLambda, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness import capacity_group

    pool = capacity_group("pool")
    plain = boto3.Session

    def session(*args: Any, **kwargs: Any) -> Any:
        made = plain(*args, **kwargs)

        def deny(model: Any, **_: Any) -> None:  # GetGroup reads; its configuration is denied
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "not authorized"},
                               "ResponseMetadata": {"HTTPStatusCode": 403}}, model.name)

        made.events.register("provide-client-params.resource-groups.GetGroupConfiguration", deny)
        return made

    monkeypatch.setattr(boto3, "Session", session)

    added = alertx("request", "add", "--name", "train", "--mode", "hold", "--candidate", "g5.xlarge:1:us-east-1",
                   "--group", "pool", "--group", pool, "--yes")

    assert added.exit_code == 2, added.output
    assert f"groups: {pool!r} is 'pool' again, listed twice" in added.output
    assert json.loads(alertx("request", "ls", "--json").output) == []


def test_a_group_by_name_and_arn_is_refused_when_no_group_can_be_read(
    world: World, settings_lambda: SettingsLambda, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness import capacity_group

    pool = capacity_group("pool")
    groups_denied(monkeypatch)

    added = alertx("request", "add", "--name", "train", "--mode", "hold", "--candidate", "g5.xlarge:1:us-east-1",
                   "--group", "pool", "--group", pool, "--yes")

    assert added.exit_code == 2, added.output
    assert f"groups: {pool!r} is 'pool' again, listed twice" in added.output


def test_a_fresh_op_id_edit_replaces_candidates_exactly_and_warns_of_a_dropped_reference(
    world: World, settings_lambda: SettingsLambda
) -> None:
    ref = "cr-0123456789abcdef0"
    world.write_document({"requests": [{"name": "train", "mode": "notify", "candidates": [
        {"instance_type": "g5.xlarge", "instance_count": 1, "region": "us-east-1", "partial": False,
         "like": ref, "tenancy": "dedicated"}]}]})

    edited = alertx("request", "edit", "train", "--candidate", "g6.xlarge:1:us-east-1", "--yes",
                    "--op-id", "4d0b6f0e-1c64-4a39-9b44-6c4b1a1f2e01")  # never sent before: a fresh edit

    assert edited.exit_code == 0, edited.output
    [entry] = json.loads(alertx("request", "ls", "--json").output)
    assert entry["candidates"] == [{"instance_type": "g6.xlarge", "instance_count": 1, "region": "us-east-1",
                                    "partial": False}]
    assert f"Candidate 1 no longer copies {ref}" in edited.output


def test_a_guided_add_with_a_quota_shortfall_and_a_missing_group_files_nothing(
    world: World, settings_lambda: SettingsLambda, monkeypatch: pytest.MonkeyPatch
) -> None:
    from alertx.cli import questions

    monkeypatch.setattr(questions, "interactive", lambda: True)
    filed: list[dict[str, Any]] = []
    plain = boto3.Session

    def session(*args: Any, **kwargs: Any) -> Any:
        made = plain(*args, **kwargs)
        made.events.register("provide-client-params.service-quotas.RequestServiceQuotaIncrease",
                             lambda params, **_: filed.append(params))
        return made

    monkeypatch.setattr(boto3, "Session", session)
    answers = ["train", "hold", "8h", "", "", "pool", "", "", "yes", "yes", ""]  # ...file: yes, save: yes
    result = CliRunner().invoke(main, ["request", "add", "--candidate", "g5.xlarge:1:us-east-1"],
                                input="\n".join(answers) + "\n")

    assert result.exit_code == 2, result.output
    assert "Short by 4 vCPUs" in result.output
    assert "groups: no group 'pool' in us-east-1" in result.output
    assert filed == [] and "Filed quota increase" not in result.output
    assert json.loads(alertx("request", "ls", "--json").output) == []


def test_request_ls_lists_a_skipped_requests_stored_hold_with_its_id_and_groups(
    world: World, settings_lambda: SettingsLambda
) -> None:
    from harness import capacity_group

    capacity_group("pool")
    request = {"name": "train", "mode": "hold", "groups": ["pool"],
               "candidates": [{"instance_type": "g5.xlarge", "instance_count": 1, "region": "us-east-1", "partial": False}]}
    world.write_document({"requests": [request]})
    world.run_cycle()
    [reservation] = [r["CapacityReservationId"] for r in world.reservations()]
    world.write_document({"requests": [request | {"instance_match_criteria": "bogus"}]})  # the Cycle skips it now

    listing = alertx("request", "ls").output

    assert "train  skipped by the Cycle" in listing
    assert f"holding {reservation} open-ended, groups pool: joined" in listing
    assert json.loads(alertx("request", "ls", "--json").output) == [request | {"instance_match_criteria": "bogus"}]


def test_committed_replacement_replays_original_edit_payload(world: World, settings_lambda: SettingsLambda) -> None:
    world.write_document({"requests": [{"name": "train", "mode": "notify", "candidates": [
        {"instance_type": "g5.xlarge", "instance_count": 1, "region": "us-east-1", "partial": False, "tenancy": "dedicated"}]}]})
    args = ("request", "edit", "train", "--candidate", "g6.xlarge:1:us-east-1", "--yes",
            "--op-id", "4d0b6f0e-1c64-4a39-9b44-6c4b1a1f2e01")
    first = alertx(*args)
    assert first.exit_code == 0, first.output
    original = json.loads(settings_lambda.calls[-1]["Payload"])
    replay = alertx(*args, "--based-on", "1")
    assert replay.exit_code == 0, replay.output
    assert json.loads(settings_lambda.calls[-1]["Payload"]) == original | {"expect_committed": True}
    replay = alertx(*args)  # the receipt also identifies the original version
    assert replay.exit_code == 0, replay.output
    assert json.loads(settings_lambda.calls[-1]["Payload"]) == original | {"expect_committed": True}


@pytest.mark.parametrize("later_edit", [False, True])
def test_committed_edit_refuses_different_flags(world: World, settings_lambda: SettingsLambda, later_edit: bool) -> None:
    world.write_document({"requests": [{"name": "train", "mode": "notify", "candidates": [
        {"instance_type": "g5.xlarge", "instance_count": 1, "region": "us-east-1", "partial": False}]}]})
    edit = ("request", "edit", "train", "--yes")
    receipt: tuple[str, ...] = ("--op-id", "4d0b6f0e-1c64-4a39-9b44-6c4b1a1f2e01")
    original = ("--candidate", "g6.xlarge:1:us-east-1")
    assert alertx(*edit, *original, *receipt).exit_code == 0
    if later_edit:
        assert alertx(*edit, "--candidate", "g6.xlarge:2:us-east-1").exit_code == 0
        receipt += ("--based-on", "1")
        assert alertx(*edit, *original, *receipt).exit_code == 0
    result = alertx(*edit, "--candidate", "g6.xlarge:4:us-east-1", "--mode", "hold", *receipt)
    assert result.exit_code == 2, result.output
    assert "op_id reused for a different request" in result.output
    [entry] = json.loads(alertx("request", "ls", "--json").output)
    assert entry["candidates"][0]["instance_count"] == (2 if later_edit else 1)


@pytest.mark.parametrize("mode", ["notify", "hold", "mixed"])
def test_quick_readd_explains_the_removed_mode_risk(settings_lambda: SettingsLambda, mode: str) -> None:
    args = ("request", "add", "--name", "train", "--candidate", "g5.xlarge:1:us-east-1")
    flags = ("--mode", "hold", "--ends", "open") if mode == "hold" else ()
    assert alertx(*args, *flags).exit_code == 0
    if mode == "mixed":
        assert alertx("request", "rm", "train", "--yes").exit_code == 0
        assert alertx(*args, "--mode", "hold", "--ends", "open", "--yes").exit_code == 0
    removed = alertx("request", "rm", "train", "--yes")
    assert removed.exit_code == 0 and "Cycle" not in removed.output
    declined = alertx(*args, *flags)
    assert "pending work" not in declined.output.lower()
    assert "Request 'train' was removed less than 123 seconds ago." in declined.output
    if mode == "hold":
        assert "A Cycle that started before removal may still make a Hold." in declined.output
        assert "A separate search may make a second Hold." in declined.output
        notify = alertx(*args)
        assert "may still make a Hold" in notify.output and "second Hold" not in notify.output
    elif mode == "mixed":
        assert "A Cycle that started before removal may still send an Alert or make a Hold." in declined.output
    else:
        assert "A Cycle that started before removal may still probe it and send an Alert." in declined.output
        assert "Hold" not in declined.output
    assert declined.exit_code != 0 and "Supply --yes" in declined.output
    assert alertx(*args, "--yes").exit_code == 0


@pytest.mark.parametrize("lost_reply", [False, True])
def test_add_reports_activity_after_removal_window(world: World, settings_lambda: SettingsLambda, lost_reply: bool) -> None:
    now = world.now
    settings_lambda.answer = lambda event, context: settings.handler(event, context, now=now)
    args = ("request", "add", "--name", "train", "--mode", "hold", "--ends", "open",
            "--candidate", "g5.xlarge:1:us-east-1")
    assert alertx(*args).exit_code == 0
    if lost_reply:
        world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    world.run_cycle()
    assert alertx("request", "rm", "train", "--yes").exit_code == 0
    now += timedelta(minutes=5)
    prompt = alertx(*args)
    assert prompt.exit_code == 2 and "Supply --yes" in prompt.output
    reason = "still has pending work" if lost_reply else world.reservations()[0]["CapacityReservationId"]
    assert reason in prompt.output and "was removed less than" not in prompt.output


def test_a_guided_add_shows_a_settings_lambda_refusal_as_its_message_only(
    world: World, settings_lambda: SettingsLambda, monkeypatch: pytest.MonkeyPatch
) -> None:
    from alertx.cli import questions

    monkeypatch.setattr(questions, "interactive", lambda: True)
    answers = ["train", "", "", "zz9.xlarge", "", ""]  # name, notify, schedule; a type with no offering
    result = CliRunner().invoke(main, ["request", "add"], input="\n".join(answers) + "\n")

    assert "\nzz9.xlarge has no offering in us-east-1. Choose another type or region.\n" in result.output
    assert "failed" not in result.output and "arn:aws:lambda" not in result.output
    assert result.output.count(questions.Question.TYPE.label) == 2  # asked again


def test_a_lookup_refusal_exits_2_with_its_message_only(world: World, settings_lambda: SettingsLambda) -> None:
    managed = boto3.client("ec2").create_capacity_reservation(  # AleRTX's own: not a reference
        InstanceType="g5.xlarge", InstancePlatform="Linux/UNIX", AvailabilityZoneId="use1-az1", InstanceCount=1,
        TagSpecifications=[{"ResourceType": "capacity-reservation", "Tags": [{"Key": "ManagedBy", "Value": "AleRTX"}]}],
    )["CapacityReservation"]["CapacityReservationId"]
    args = ["--name", "train", "--candidate", "g5.xlarge:1:us-east-1", "--like", managed, "--yes"]
    result = CliRunner().invoke(main, ["request", "add", *args])

    assert result.exit_code == 2, result.output
    assert result.output == "Error: Reference must be an active or pending reservation you own, created outside AleRTX\n"


@pytest.mark.parametrize(("failure", "error", "message"), [
    ({"errorMessage": "boom"}, "Unhandled", "failed (Unhandled): "),
    ({"api": 1, "ok": False, "error": "boom"}, None, "failed: boom"),
])
def test_a_guided_add_keeps_the_arn_and_failed_for_a_settings_lambda_failure(
    world: World, settings_lambda: SettingsLambda, monkeypatch: pytest.MonkeyPatch,
    failure: dict[str, Any], error: str | None, message: str,
) -> None:
    from alertx.cli import questions

    def answer(event: dict[str, Any], context: Any) -> Any:
        lookup = event["op"] == "lookup"
        settings_lambda.function_error = error if lookup else None
        return failure if lookup else settings.handler(event, context)

    monkeypatch.setattr(questions, "interactive", lambda: True)
    settings_lambda.answer = answer
    result = CliRunner().invoke(main, ["request", "add"], input="train\n\n\ng5.xlarge\n\n\n")

    assert re.search(r"The settings Lambda arn:aws:lambda:\S+ " + re.escape(message), result.output), result.output


@pytest.mark.parametrize("lost_reply", [True, False], ids=["lost-create", "failed-state-check"])
def test_rm_warns_when_a_hold_probe_may_already_bill(
    world: World, settings_lambda: SettingsLambda, lost_reply: bool,
) -> None:
    assert alertx("request", "add", "--name", "train", "--mode", "hold", "--ends", "1h",
                  "--candidate", "g5.xlarge:1:us-east-1").exit_code == 0
    if lost_reply:
        world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    else:
        world.faults.report_state("CreateCapacityReservation", ["pending"], cycles=[0])
        world.faults.error("DescribeReservationState", "InternalError", cycles=[0])
    world.run_cycle()
    result = CliRunner().invoke(main, ["request", "rm", "train"], input="\n")
    assert "AWS may already bill" in result.output
    assert "alertx status" in result.output and "Remove the Request and keep the Hold? [y/N]" in result.output
    assert result.exit_code != 0
    assert [r["name"] for r in json.loads(alertx("request", "ls", "--json").output)] == ["train"]
    removed = alertx("request", "rm", "train", "--yes")
    warning, confirmation, _ = removed.output.partition("Removed train")
    assert removed.exit_code == 0 and confirmation
    assert "AWS may already bill" in warning and "alertx status" in warning and "[y/N]" not in warning


@pytest.mark.parametrize("confirmed", ["interactive", "flag"])
@pytest.mark.parametrize("failure", ["refused", "FunctionError"])
def test_rm_allows_confirmation_when_the_hold_lookup_fails(
    world: World, settings_lambda: SettingsLambda, confirmed: str, failure: str,
) -> None:
    assert alertx("request", "add", "--name", "train", "--mode", "hold", "--ends", "1h",
                  "--candidate", "g5.xlarge:1:us-east-1").exit_code == 0
    world.run_cycle()
    [hold] = json.loads(alertx("status", "--json").output)["holds"]

    def unavailable(event: dict[str, Any], context: Any) -> dict[str, Any]:
        settings_lambda.function_error = None
        if event["op"] == "release" and event["preview"]:
            if failure == "FunctionError":
                settings_lambda.function_error = "Unhandled"
                return {"errorMessage": "lookup timed out"}
            return {"api": 1, "ok": False, "errors": ["Release not started: lookup timed out"]}
        return settings.handler(event, context)

    settings_lambda.answer = unavailable
    args = ["request", "rm", "train"]
    warning = "Could not check for Holds: AWS may still bill a Hold of train. Check with `alertx status`."
    declined = CliRunner().invoke(main, args, input="\n")
    assert warning in declined.output and "Remove the Request and keep the Hold? [y/N]" in declined.output
    assert declined.exit_code != 0 and "Release not started" not in declined.output
    result = CliRunner().invoke(main, args + (["--yes"] if confirmed == "flag" else []), input="yes\n")
    assert result.exit_code == 0 and warning in result.output.partition("Removed train")[0]
    assert "Removed train" in result.output and "Release not started" not in result.output
    assert f"A Hold keeps running. To end it: alertx release --reservation {hold['reservation']}" in result.output.split("Removed train")[1]
    assert ("[y/N]" in result.output) == (confirmed == "interactive")


@pytest.mark.parametrize("has_hold", [False, True], ids=["notify", "with-hold"])
def test_rm_with_an_older_settings_lambda(world: World, settings_lambda: SettingsLambda, has_hold: bool) -> None:
    flags = ("--mode", "hold", "--ends", "1h") if has_hold else ()
    assert alertx("request", "add", "--name", "train", "--candidate", "g5.xlarge:1:us-east-1", *flags).exit_code == 0
    if has_hold:
        world.run_cycle()

    def older(event: dict[str, Any], context: Any) -> dict[str, Any]:
        answer = settings.handler(event, context)
        if event["op"] == "release" and event["preview"]:
            answer.pop("pending_hold_probes")
        return answer

    settings_lambda.answer = older
    result = CliRunner().invoke(main, ["request", "rm", "train"], input="no\n")
    notice = "This stack runs an older version: run `alertx deploy` to also check Probes that may still make a Hold."
    assert result.exit_code == 1
    if has_hold:
        before, prompt, _ = result.output.partition("Remove the Request and keep the Hold? [y/N]")
        assert prompt and before.splitlines().count(notice) == 1
        assert world.reservations()[0]["CapacityReservationId"] in before and "Could not check" not in before
    else:
        assert result.output == notice + "\nRemove train  notify  1. g5.xlarge × 1 us-east-1, any AZ? [y/N]: no\nAborted!\n"
