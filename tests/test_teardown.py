"""``alertx teardown``, end to end on the emulator: the admin's own login pauses and fences the
stack, decides every reservation, exports the Requests, runs ``terraform destroy`` (a fake
``terraform`` on PATH) and removes the state bucket or only this stack's objects.

The stack is the ``settings_lambda`` fixture's (tests/test_request_cli.py), with what a deploy
leaves besides: every other resource of the module (its schedule and group, both Lambdas and the
alias, the roles and policies, the topic's email subscription, the log groups, the alarm), and a
versioned state bucket holding the stack record and the tfvars. Its Holds are made by the World's
Cycles.
"""

from __future__ import annotations

import io
import json
import os
import re
import shlex
import sys
import time
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import boto3
import click
import pytest
from click.testing import CliRunner, Result
from harness import World, capacity_group, group_members, user_setup
from test_release_cli import holding
from test_request_cli import SettingsLambda, settings_lambda  # noqa: F401  (the fixture)

from alertx.cli import backup, bucket, main, stacks
from alertx.cli.teardown import TeardownDeps, TeardownReads, Unobserved

TRUST = json.dumps({"Version": "2012-10-17", "Statement": [{
    "Effect": "Allow", "Principal": {"Service": ["lambda.amazonaws.com", "scheduler.amazonaws.com"]},
    "Action": "sts:AssumeRole"}]})
POLICY = json.dumps({"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sts:GetCallerIdentity",
                                                             "Resource": "*"}]})
ROLES = {"alertx-cycle": "cycle", "alertx-scheduler": "invoke-cycle", "alertx-settings": "settings"}
"""The module's IAM roles of stack alertx, and each one's inline policy."""
EVERYTHING = {"tables": ["alertx-state", "alertx-config"], "functions": ["alertx-cycle", "alertx-settings"],
              "schedules": ["alertx/alertx-cycle"], "schedule_groups": ["alertx"], "roles": list(ROLES),
              "topics": ["alertx-alerts"], "log_groups": ["/aws/lambda/alertx-cycle", "/aws/lambda/alertx-settings"],
              "alarms": ["alertx-cycle-errors"]}
"""Every resource of the module of stack alertx, as FAKE_DESTROY names them."""


class Clock:
    """Teardown's clock: real time when the test starts, moved on only by its sleeps and polls."""

    REAL_POLL = 0.0
    """The real time a poll takes: none, as teardown's sessions read a table the emulator holds
    DELETING as gone (``deleting_done``)."""

    REAL_WAITS_POLL = 0.1
    """The real time a poll takes in a test marked ``real_waits``: the emulator's own transitions
    (a table in DELETING for 3 s) still need real time to pass, but not a whole fake second each.
    Teardown's 120 s table deadline is then at least 12 s of real time, so a loaded machine doesn't
    read a deleting table as stuck."""

    TICKS = 5000
    """Sleeps and polls a test may take: no teardown waits near that many, so a wait that never
    ends (a clock that doesn't move, a poll of 0 s) fails the test instead of hanging the run."""

    def __init__(self) -> None:
        self.at = datetime.now(UTC)
        self.slept: list[float] = []
        self.polled: list[float] = []

    def now(self) -> datetime:
        return self.at

    def monotonic(self) -> float:
        return self.at.timestamp()

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.ticked()
        self.at += timedelta(seconds=seconds)

    def poll(self, seconds: float) -> None:
        self.polled.append(seconds)
        self.ticked()
        self.at += timedelta(seconds=seconds)
        time.sleep(min(seconds, self.REAL_POLL))

    def ticked(self) -> None:
        if len(self.slept) + len(self.polled) > self.TICKS:
            pytest.fail(f"teardown slept or polled {self.TICKS} times: is its clock moving?", pytrace=False)


class Deployed:
    """What ``alertx deploy`` left in the emulator for the stack ``alertx``."""

    def __init__(self, world: World, log: Path, clock: Clock, hooks: list[tuple[str, Any]]) -> None:
        self.hooks = hooks
        """(event, handler): registered on each boto3 session teardown makes."""
        self.world = world
        self.log = log
        self.clock = clock
        self.account = boto3.client("sts").get_caller_identity()["Account"]
        self.bucket = f"alertx-tfstate-{self.account}"

    def on(self, event: str, handler: Any) -> None:
        """Register ``handler`` for the botocore ``event`` on teardown's sessions."""
        self.hooks.append((event, handler))

    def tags(self, reservation: str, region: str = "us-east-1") -> dict[str, str]:
        [found] = boto3.client("ec2", region_name=region).describe_capacity_reservations(
            CapacityReservationIds=[reservation])["CapacityReservations"]
        return {t["Key"]: t["Value"] for t in found.get("Tags", [])}

    def state(self, reservation: str, region: str = "us-east-1") -> str:
        [found] = boto3.client("ec2", region_name=region).describe_capacity_reservations(
            CapacityReservationIds=[reservation])["CapacityReservations"]
        return str(found["State"])

    def terraform_calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def schedule_state(self) -> str:
        return str(boto3.client("scheduler").get_schedule(GroupName="alertx", Name="alertx-cycle")["State"])

    def concurrency(self, function: str) -> int | None:
        found = boto3.client("lambda").get_function_concurrency(FunctionName=function)
        value = found.get("ReservedConcurrentExecutions")
        return None if value is None else int(value)

    def journal(self) -> dict[str, Any] | None:
        try:
            body = boto3.client("s3").get_object(Bucket=self.bucket, Key="alertx/teardown.json")["Body"].read()
        except boto3.client("s3").exceptions.NoSuchKey:
            return None
        return json.loads(body)  # type: ignore[no-any-return]

    def bucket_exists(self) -> bool:
        return any(b["Name"] == self.bucket for b in boto3.client("s3").list_buckets()["Buckets"])

    def keys(self) -> list[str]:
        return sorted(o["Key"] for o in boto3.client("s3").list_objects_v2(Bucket=self.bucket).get("Contents", []))


DESTROYED = ("module.alertx.aws_dynamodb_table.config", "module.alertx.aws_dynamodb_table.state",
             "module.alertx.aws_lambda_function.cycle")


NAMED = {"module.alertx.aws_dynamodb_table.config": {
             "name": "alertx-config", "arn": "arn:aws:dynamodb:us-east-1:000000000000:table/alertx-config"},
         "module.alertx.aws_dynamodb_table.state": {
             "name": "alertx-state", "arn": "arn:aws:dynamodb:us-east-1:000000000000:table/alertx-state"},
         "module.alertx.aws_lambda_function.cycle": {
             "function_name": "alertx-cycle", "arn": "arn:aws:lambda:us-east-1:000000000000:function:alertx-cycle"}}
"""What the state of stack alertx records of each resource of DESTROYED: its physical name and ARN."""


def destroy_plan(*addresses: str, actions: tuple[str, ...] = ("delete",),
                 before: dict[str, dict[str, Any]] | None = None) -> str:
    """``terraform show -json`` of a plan that deletes ``addresses``, each as the state of stack
    alertx records it (NAMED), or as ``before`` names it."""
    named = NAMED | (before or {})
    return json.dumps({"resource_changes": [
        {"address": a, "mode": "managed", "change": {"actions": list(actions), "before": named.get(a, {})}}
        for a in addresses]})


def deleting_done(http_response: Any, parsed: dict[str, Any], **_: Any) -> None:
    """The emulator holds a deleted table in DELETING for 3 s of real time, and has no setting for
    it: on teardown's sessions, a DescribeTable that reads DELETING answers as one once the delete
    is done (ResourceNotFoundException), so no test waits those seconds. The emulator's other
    answers about the table are its own (it still lists, and a delete or create of its name is
    refused until it is gone). A test marked ``real_waits`` sees the hold.

    The hook is on every DescribeTable of teardown's sessions, not only its table-identity read, so
    another reader of a table's status there sees ACTIVE or gone, never DELETING, unless marked.
    Waits that stay real without the marker are the arrangement's, not teardown's: a test's own
    ``table_not_exists``, ``table_exists`` and ``function_active_v2`` waiters (on boto3's default
    session, which has no such hook), and the fake destroy's deletes and schedule-group polls
    (tests/fake_terraform.py, a process of its own). The gate matrix's rows that delete a table
    and wait for its name are marked (``REAL_WAITS``, tests/test_teardown_gate_matrix.py)."""
    if parsed.get("Table", {}).get("TableStatus") == "DELETING":
        http_response.status_code = 400
        parsed.clear()
        parsed.update(Error={"Code": "ResourceNotFoundException", "Message": "Requested resource not found"},
                      ResponseMetadata={"HTTPStatusCode": 400})


@pytest.fixture
def deployed(world: World, settings_lambda: SettingsLambda, monkeypatch: pytest.MonkeyPatch,
             tmp_path: Path, request: pytest.FixtureRequest) -> Deployed:
    account = boto3.client("sts").get_caller_identity()["Account"]
    record = stacks.records()[f"{account}/alertx"]
    record["outputs"] |= dict(function_name="alertx-cycle", state_table_name=world.table_name)
    record["deployment_id"] = "d0"  # as deploy publishes it (a legacy record has none)
    stacks.save(record)
    s3 = boto3.client("s3")
    s3.put_bucket_versioning(Bucket=record["bucket"], VersioningConfiguration={"Status": "Enabled"})
    s3.put_object(Bucket=record["bucket"], Key="alertx/stack.json", Body=json.dumps(record).encode())
    s3.put_object(Bucket=record["bucket"], Key="alertx/terraform.tfvars.json",
                  Body=json.dumps({"name": "alertx", "home_region": "us-east-1"}).encode())
    s3.put_object(Bucket=record["bucket"], Key="alertx/terraform.tfstate", Body=b"{}")
    iam = boto3.client("iam")
    role = iam.create_role(RoleName="alertx", AssumeRolePolicyDocument=TRUST)["Role"]["Arn"]
    for name, policy in ROLES.items():
        iam.create_role(RoleName=name, AssumeRolePolicyDocument=TRUST)
        iam.put_role_policy(RoleName=name, PolicyName=policy, PolicyDocument=POLICY)
    code = io.BytesIO()
    with zipfile.ZipFile(code, "w") as archive:
        archive.writestr("h.py", "def h(event, context):\n    return None\n")
    functions = boto3.client("lambda")
    for function in ("alertx-cycle", "alertx-settings"):
        functions.create_function(FunctionName=function, Runtime="python3.13", Role=role, Handler="h.h",
                                  Code={"ZipFile": code.getvalue()})
        boto3.client("logs").create_log_group(logGroupName=f"/aws/lambda/{function}")
    functions.put_function_concurrency(FunctionName="alertx-cycle", ReservedConcurrentExecutions=1)
    functions.put_function_event_invoke_config(FunctionName="alertx-cycle", MaximumRetryAttempts=0)
    functions.create_alias(FunctionName="alertx-settings", Name="live",
                           FunctionVersion=functions.publish_version(FunctionName="alertx-settings")["Version"])
    boto3.client("cloudwatch").put_metric_alarm(
        AlarmName="alertx-cycle-errors", Namespace="AWS/Lambda", MetricName="Errors", Statistic="Sum", Period=300,
        EvaluationPeriods=1, Threshold=1, ComparisonOperator="GreaterThanOrEqualToThreshold")
    boto3.client("sns").subscribe(TopicArn=world.topic_arn, Protocol="email", Endpoint="admin@example.com")
    scheduler = boto3.client("scheduler")
    scheduler.create_schedule_group(Name="alertx")
    scheduler.create_schedule(
        Name="alertx-cycle", GroupName="alertx", ScheduleExpression="rate(5 minutes)",
        FlexibleTimeWindow={"Mode": "OFF"},
        Target={"Arn": f"arn:aws:lambda:us-east-1:{account}:function:alertx-cycle", "RoleArn": role, "Input": "{}"},
    )
    terraform = tmp_path / "bin" / "terraform"
    terraform.parent.mkdir()
    terraform.write_text(f"#!{sys.executable}\n" + Path(__file__).with_name("fake_terraform.py").read_text())
    terraform.chmod(0o755)
    log = tmp_path / "terraform-calls"
    monkeypatch.setenv("TF_LOGFILE", str(log))
    monkeypatch.setenv("FAKE_APPLY_ACCOUNT", account)
    monkeypatch.setenv("FAKE_PLAN", destroy_plan(*DESTROYED))
    monkeypatch.setenv("FAKE_DESTROY", json.dumps(EVERYTHING))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("PATH", f"{terraform.parent}:{os.environ['PATH']}")
    monkeypatch.chdir(tmp_path)
    real_waits = request.node.get_closest_marker("real_waits") is not None
    hooks: list[tuple[str, Any]] = [] if real_waits else [("after-call.dynamodb.DescribeTable", deleting_done)]
    made = boto3.Session

    def session(*args: Any, **kwargs: Any) -> Any:
        new = made(*args, **kwargs)
        for event, handler in hooks:
            new.events.register(event, handler)
        return new

    monkeypatch.setattr(boto3, "Session", session)
    clock = Clock()
    if real_waits:
        clock.REAL_POLL = Clock.REAL_WAITS_POLL
    monkeypatch.setitem(INJECTED, "obj", TeardownDeps(clock=clock))
    return Deployed(world, log, clock, hooks)


INJECTED: dict[str, TeardownDeps] = {}
"""What the ``deployed`` fixture injects into teardown through click's context: its clock."""


def teardown(*args: str, answers: str | None = None) -> Result:
    return CliRunner().invoke(main, ["teardown", *args], input=answers, obj=INJECTED.get("obj"))


def test_an_empty_stack_is_destroyed_and_its_bucket_and_record_removed(
    deployed: Deployed, settings_lambda: SettingsLambda
) -> None:
    result = teardown("--yes")

    assert result.exit_code == 0, (result.output, result.exception)
    assert f"Account {deployed.account}\n" in result.output
    assert "Region us-east-1\n" in result.output
    calls = deployed.terraform_calls()
    assert "plan -input=false -destroy -out=deploy.tfplan" in calls
    assert calls[-2:] == ["apply -input=false deploy.tfplan", "state list"]  # then what the state still holds
    assert not deployed.bucket_exists()
    assert stacks.records() == {}
    assert settings_lambda.calls == []  # the admin's own login, never the settings Lambda


def test_a_legacy_records_bucket_is_kept_and_named_with_its_delete_command(deployed: Deployed) -> None:
    record = {k: v for k, v in stacks.records()[f"{deployed.account}/alertx"].items() if k != "deployment_id"}
    stacks.save(record)  # deployed before deployment IDs: two that are absent prove no identity
    boto3.client("s3").put_object(Bucket=deployed.bucket, Key="alertx/stack.json", Body=json.dumps(record).encode())

    result = teardown("--yes")

    assert result.exit_code == 0, result.output
    assert "keep the bucket: its stack record is from before deployment IDs" in result.output
    assert deployed.bucket_exists() and versions(deployed.bucket) == []
    assert f"The state bucket {deployed.bucket} stays: its stack record is from before deployment IDs" in result.output
    assert f"aws s3api delete-bucket --bucket {deployed.bucket} --region us-east-1" in result.output
    assert stacks.records() == {}



@pytest.mark.parametrize("answers", ["y\nno\n", "y\n", "y\nApply\n"], ids=["no", "end-of-input", "not-exactly-apply"])
def test_declining_the_plan_restores_the_schedule_and_concurrency(deployed: Deployed, answers: str) -> None:
    result = teardown(answers=answers)

    assert result.exit_code == 1, result.output
    assert "\nNothing changed; the stack runs again.\nRead back: the schedule ENABLED; " in result.output, result.output
    assert deployed.schedule_state() == "ENABLED"
    assert (deployed.concurrency("alertx-cycle"), deployed.concurrency("alertx-settings")) == (1, None)
    assert not any(call.startswith("apply") for call in deployed.terraform_calls())
    assert "alertx/teardown.json" not in deployed.keys()
    assert "Paused" in result.output  # it was paused, then restored


LOCK = {"nonce": "0123456789abcdef", "host": "laptop", "identity": "arn:aws:iam::000000000000:user/other",
        "since": "2026-11-27T10:00:00+00:00"}


def test_a_second_teardown_is_refused_while_one_runs(deployed: Deployed) -> None:
    boto3.client("s3").put_object(Bucket=deployed.bucket, Key="alertx/teardown.lock", Body=json.dumps(LOCK).encode())

    result = teardown("--yes")

    assert result.exit_code == 1, result.output
    assert "A teardown is running (arn:aws:iam::000000000000:user/other, laptop, since 2026-11-27T10:00:00+00:00); " \
        "if it died, re-run with `--force-unlock 0123456789abcdef`." in result.output
    assert deployed.schedule_state() == "ENABLED" and deployed.concurrency("alertx-settings") is None


def test_force_unlock_takes_over_a_dead_teardown_with_its_nonce_only(deployed: Deployed) -> None:
    boto3.client("s3").put_object(Bucket=deployed.bucket, Key="alertx/teardown.lock", Body=json.dumps(LOCK).encode())

    wrong = teardown("--yes", "--force-unlock", "fedcba9876543210")

    assert wrong.exit_code == 1, wrong.output
    assert "--force-unlock fedcba9876543210 isn't the nonce of the teardown lock" in wrong.output
    assert deployed.schedule_state() == "ENABLED"

    right = teardown("--yes", "--force-unlock", "0123456789abcdef")

    assert right.exit_code == 0, right.output
    assert not deployed.bucket_exists()


def test_a_teardown_refuses_while_a_deploy_applies(deployed: Deployed) -> None:
    boto3.client("s3").put_object(Bucket=deployed.bucket, Key="alertx/deploy.lock", Body=b"{}")

    result = teardown("--yes")

    assert result.exit_code == 1, result.output
    assert "A deploy of stack alertx is applying" in result.output
    assert deployed.schedule_state() == "ENABLED"
    assert "alertx/teardown.lock" not in deployed.keys()


def test_a_decline_after_another_teardown_took_over_restores_nothing(deployed: Deployed) -> None:
    def taken_over(**_: Any) -> None:  # another terminal forced the lock while this one asked
        boto3.client("s3").put_object(Bucket=deployed.bucket, Key="alertx/teardown.lock",
                                      Body=json.dumps(LOCK).encode())

    deployed.on("before-call.s3.ListObjectsV2", taken_over)  # the plan reads the bucket's stacks

    result = teardown(answers="y\nno\n")

    assert result.exit_code == 1, result.output
    assert "Another teardown holds this stack's lock now: nothing restored." in result.output
    assert deployed.schedule_state() == "DISABLED"
    assert {"alertx/teardown.json", "alertx/teardown.lock"} <= set(deployed.keys())


def test_a_stopped_teardown_lets_go_of_its_lock(deployed: Deployed) -> None:
    deployed.on("before-call.ec2.DescribeRegions", answering({"Regions": []}))

    result = teardown("--yes")

    assert result.exit_code == 1, result.output
    assert "alertx/teardown.lock" not in deployed.keys()


def test_the_plan_lists_what_terraform_destroys_before_apply_is_asked(deployed: Deployed) -> None:
    result = teardown(answers="y\nno\n")

    assert result.exit_code == 1, result.output
    assert "Terraform: destroy 3 resources of stack alertx:\n  module.alertx.aws_dynamodb_table.config (alertx-config)\n" \
        "  module.alertx.aws_dynamodb_table.state (alertx-state)\n" \
        "  module.alertx.aws_lambda_function.cycle (alertx-cycle)\n" in result.output
    assert "show -json deploy.tfplan" in deployed.terraform_calls()
    assert not any(call.startswith("apply") for call in deployed.terraform_calls())


@pytest.mark.parametrize(("plan", "why"), [
    (destroy_plan("module.alertx.aws_lambda_function.cycle", actions=("update",)),
     "module.alertx.aws_lambda_function.cycle (update)"),
    (destroy_plan(*DESTROYED, "aws_s3_bucket.unrelated"), "aws_s3_bucket.unrelated (delete)"),
    (destroy_plan("module.alertx.aws_s3_bucket.not_ours"), "module.alertx.aws_s3_bucket.not_ours (delete)"),
], ids=["not a delete", "not the module", "not a resource the module has"])
def test_a_destroy_plan_that_does_more_than_delete_this_stack_is_refused(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch, plan: str, why: str
) -> None:
    monkeypatch.setenv("FAKE_PLAN", plan)

    result = teardown("--yes")

    stopped_before_destroy(deployed, result)
    assert f"The destroy plan does more than delete this stack's resources: {why}." in result.output


def test_a_destroy_plan_that_grew_since_it_was_shown_stops_the_destroy(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    grown = destroy_plan(*DESTROYED, "module.alertx.aws_sns_topic.alerts",
                         before={"module.alertx.aws_sns_topic.alerts": {
                             "name": "alertx-alerts", "arn": "arn:aws:sns:us-east-1:000000000000:alertx-alerts"}})
    on_record(monkeypatch, "exported", lambda: monkeypatch.setenv("FAKE_PLAN", grown))

    result = teardown("--yes")

    stopped_before_destroy(deployed, result)
    assert "The destroy plan changed since it was shown: module.alertx.aws_sns_topic.alerts (alertx-alerts) new in " \
        "it." in result.output


def partly_deployed(deployed: Deployed) -> None:
    """The stack record as ``alertx deploy`` publishes it before its first apply: no outputs, and
    no settings saved."""
    record = stacks.records()[f"{deployed.account}/alertx"] | {"outputs": {}}
    stacks.save(record)
    s3 = boto3.client("s3")
    s3.put_object(Bucket=deployed.bucket, Key="alertx/stack.json", Body=json.dumps(record).encode())
    s3.delete_object(Bucket=deployed.bucket, Key="alertx/terraform.tfvars.json")


def test_a_stack_whose_first_apply_was_declined_is_torn_down(deployed: Deployed, monkeypatch: pytest.MonkeyPatch) -> None:
    partly_deployed(deployed)
    removed(deployed)  # nothing of the module was made
    monkeypatch.setenv("FAKE_PLAN", destroy_plan())
    found = tagged("eu-west-3")  # nothing made it, but the scan still looks

    result = teardown("--delete-all", "--yes")

    assert result.exit_code == 0, result.output
    assert "Terraform: destroy 0 resources of stack alertx.\n" in result.output
    assert "apply -input=false deploy.tfplan" in deployed.terraform_calls()
    assert deployed.state(found, "eu-west-3") == "cancelled"
    assert not deployed.bucket_exists()


def test_a_stack_whose_first_apply_failed_halfway_is_torn_down(deployed: Deployed) -> None:
    reservation = holding(deployed.world)
    partly_deployed(deployed)

    result = teardown("--delete-all", "--yes")

    assert result.exit_code == 0, result.output
    assert f"  {reservation} us-east-1, Request training (Request id 1): " in result.output
    assert deployed.state(reservation) == "cancelled"
    assert "Export 1 Request to " in result.output


UNTAGGED = ("The saved extra_tags break the current rules; the destroy is planned without them "
            "(tags don't affect what is destroyed)")


def saved_extra_tags(deployed: Deployed, tags: dict[str, str]) -> None:
    """Save ``tags`` as the stack's ``extra_tags``, as a deploy before today's rules might have."""
    boto3.client("s3").put_object(Bucket=deployed.bucket, Key="alertx/terraform.tfvars.json", Body=json.dumps(
        {"name": "alertx", "home_region": "us-east-1", "extra_tags": tags}).encode())


@pytest.mark.parametrize("tags", [
    {"a=b": "gpu"}, {f"s{n}": "x" for n in range(48)}, {f"k{n:02}": "v" * 256 for n in range(8)},
    {k: "\ufa6c" * 255 for k in "ab"},  # 1545 bytes as typed, 2055 as Terraform normalises them
], ids=["entry", "keys", "bytes", "2055-bytes-after-nfc"])
def test_saved_extra_tags_terraform_would_refuse_are_left_out_of_the_destroy(
    deployed: Deployed, tags: dict[str, str]
) -> None:
    saved_extra_tags(deployed, tags)

    result = teardown("--yes")

    assert result.exit_code == 0, result.output
    assert " ".join(result.output.split()).count(UNTAGGED) == 1, result.output  # the plan shown and the one applied
    assert "apply -input=false deploy.tfplan" in deployed.terraform_calls()
    assert not deployed.bucket_exists() and stacks.records() == {}  # its journal gone with it


def test_a_teardown_an_earlier_run_left_paused_finishes_despite_saved_extra_tags_terraform_refuses(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    hold = holding(deployed.world)
    saved_extra_tags(deployed, {"a=b": "gpu"})
    monkeypatch.setenv("FAKE_PLAN_FAILURE", "1")  # as a build before this rule stopped: paused, its journal left
    assert teardown("--delete-all", "--yes").exit_code == 1
    assert deployed.journal() is not None and deployed.schedule_state() == "DISABLED"
    monkeypatch.delenv("FAKE_PLAN_FAILURE")

    result = teardown("--delete-all", "--yes")

    assert result.exit_code == 0, result.output
    assert "Resuming the teardown of alertx" in result.output
    assert " ".join(result.output.split()).count(UNTAGGED) == 1, result.output
    assert deployed.state(hold) == "cancelled"
    assert not deployed.bucket_exists() and stacks.records() == {}


def test_saved_extra_tags_the_cli_passes_but_terraform_refuses_are_left_out_of_the_destroy(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved_extra_tags(deployed, {"team": "gpu"})
    monkeypatch.setenv("FAKE_REFUSE_EXTRA_TAGS", "1")

    result = teardown("--yes")

    assert result.exit_code == 0, result.output
    assert " ".join(result.output.split()).count(UNTAGGED) == 1, result.output
    assert "apply -input=false deploy.tfplan" in deployed.terraform_calls()
    assert not deployed.bucket_exists() and stacks.records() == {}


def test_declining_the_identity_changes_nothing(deployed: Deployed) -> None:
    result = teardown(answers="n\n")

    assert result.exit_code == 1, result.output
    assert result.output.endswith("Nothing changed.\n"), result.output
    assert "Paused" not in result.output
    assert deployed.schedule_state() == "ENABLED"
    assert deployed.concurrency("alertx-cycle") == 1


def test_a_deleted_hold_is_cancelled_and_verified_before_the_destroy(deployed: Deployed) -> None:
    reservation = holding(deployed.world)
    order: list[str] = []
    deployed.on("before-call.ec2.CancelCapacityReservation", lambda **_: order.append("cancel"))

    result = teardown("--delete-all", "--yes")

    assert result.exit_code == 0, result.output
    assert deployed.state(reservation) == "cancelled"
    assert f"{reservation}: cancelled.\n" in result.output
    assert order == ["cancel"]
    assert f"  {reservation} us-east-1, Request training (Request id 1): g4dn.xlarge × 1, use1-az1, Linux/UNIX, " \
        "default tenancy, no placement group, active, Hold end open-ended, in use: 0 of 1\n" in result.output
    assert "Export 1 Request to " in result.output  # a deleted Hold's Request is exported


def test_the_inventory_shows_each_reservations_platform_tenancy_and_placement_group(deployed: Deployed) -> None:
    reservation = boto3.client("ec2").create_capacity_reservation(
        InstanceType="g5.xlarge", InstancePlatform="Red Hat Enterprise Linux", Tenancy="dedicated",
        AvailabilityZone="us-east-1a", InstanceCount=1,
        TagSpecifications=[{"ResourceType": "capacity-reservation",
                            "Tags": [{"Key": "ManagedBy", "Value": "AleRTX"}, {"Key": "alertx:stack", "Value": "alertx"}]}],
    )["CapacityReservation"]["CapacityReservationId"]
    group = f"arn:aws:ec2:us-east-1:{deployed.account}:placement-group/train"

    def in_group(parsed: dict[str, Any], **_: Any) -> None:  # the emulator refuses a PlacementGroupArn on Create
        for found in parsed.get("CapacityReservations", []):
            found["PlacementGroupArn"] = group

    deployed.on("after-call.ec2.DescribeCapacityReservations", in_group)

    result = teardown("--keep", reservation, answers="y\nno\n")

    assert result.exit_code == 1, result.output
    assert f"  {reservation} us-east-1, tag scan only: not in this stack's state: g5.xlarge × 1, use1-az1, " \
        f"Red Hat Enterprise Linux, dedicated tenancy, placement group {group}, active, " in result.output, result.output


def test_a_hold_left_alive_loses_only_alertx_tags_and_keeps_the_users_tags_and_groups(deployed: Deployed) -> None:
    reservation = holding(deployed.world)
    ec2 = boto3.client("ec2")
    ec2.create_tags(Resources=[reservation], Tags=[{"Key": "team", "Value": "gpu"}, {"Key": "alertxish", "Value": "mine"}])
    group = capacity_group("training")
    with user_setup():  # the user's own join, outside AleRTX
        boto3.client("resource-groups").group_resources(Group="training", ResourceArns=[
            f"arn:aws:ec2:us-east-1:{deployed.account}:capacity-reservation/{reservation}"])
    assert {"ManagedBy", "alertx:stack"} <= set(deployed.tags(reservation))

    result = teardown("--keep", reservation, "--yes")

    assert result.exit_code == 0, result.output
    assert deployed.state(reservation) == "active"
    assert deployed.tags(reservation) == {"team": "gpu", "alertxish": "mine"}
    assert [g["GroupArn"] for g in ec2.get_groups_for_capacity_reservation(
        CapacityReservationId=reservation)["CapacityReservationGroups"]] == [group]
    assert f"  {reservation} (us-east-1): handed over: it is yours now. To stop its charges: {cancel(reservation)}\n" \
        in result.output


def grouped_hold(deployed: Deployed, *groups: str) -> tuple[str, str]:
    """Add the hold Request ``training`` with ``groups`` and run the Cycle that holds it (and
    joins them): its reservation and ARN."""
    from test_request_cli import alertx

    added = alertx("request", "add", "--name", "training", "--mode", "hold", "--candidate", "g4dn.xlarge:1:us-east-1",
                   *[f"--group={g}" for g in groups])
    assert added.exit_code == 0, added.output
    deployed.world.run_cycle()
    [reservation] = deployed.world.reservations()
    return str(reservation["CapacityReservationId"]), str(reservation["CapacityReservationArn"])


def test_a_kept_hold_stays_in_the_groups_the_cycle_joined_and_its_baseline_saw_them(deployed: Deployed) -> None:
    pool = capacity_group("pool")
    reservation, arn = grouped_hold(deployed, "pool")
    assert group_members("pool") == [arn]
    sent: list[str] = []
    deployed.on("before-call.resource-groups", lambda event_name, **_: sent.append(event_name))
    baselines: list[Any] = []
    deployed.on("before-call.ec2.DeleteTags", lambda **_: baselines.append(deployed.journal()["baselines"]))  # type: ignore[index]

    result = teardown("--keep", reservation, "--yes")

    assert result.exit_code == 0, result.output
    assert [b[reservation]["groups"] for b in baselines] == [[pool]]  # saved before the first write
    assert f"{reservation}: handed over (AleRTX's tags removed; your tags and groups kept).\n" in result.output
    assert group_members("pool") == [arn]
    assert sent == []  # teardown reads memberships from EC2, and never calls Resource Groups


def test_a_deleted_hold_leaves_its_groups_by_its_cancel_alone(deployed: Deployed) -> None:
    capacity_group("pool")
    reservation, arn = grouped_hold(deployed, "pool")
    assert group_members("pool") == [arn]
    sent: list[str] = []
    deployed.on("before-call.resource-groups", lambda event_name, **_: sent.append(event_name))

    result = teardown("--delete-all", "--yes")

    assert result.exit_code == 0, result.output
    assert deployed.state(reservation) == "cancelled"
    assert group_members("pool") == []
    assert sent == []  # never UngroupResources: AWS drops a cancelled member


@pytest.mark.parametrize("outcome", ["Pending", "Failed"])
def test_a_kept_hold_whose_join_is_pending_or_failed_is_named_with_its_join_command(
    deployed: Deployed, outcome: str
) -> None:
    from test_hold_groups import answer_join

    capacity_group("pool")
    answer_join(deployed.world, outcome, cycles=[deployed.world.cycle])
    reservation, arn = grouped_hold(deployed, "pool")
    assert group_members("pool") == []

    result = teardown("--keep", reservation, "--yes")

    assert result.exit_code == 0, result.output
    command = f"aws resource-groups group-resources --group=pool --resource-arns {arn} --region us-east-1"
    assert (f"  {reservation} (us-east-1): not in Capacity Reservation group pool: the stack no longer tries to "
            f"join it. To join it yourself: {command}\n") in result.output, result.output
    assert group_members("pool") == []


def test_a_managed_by_tag_the_user_set_survives_the_handover(deployed: Deployed) -> None:
    reservation = holding(deployed.world)
    boto3.client("ec2").create_tags(Resources=[reservation], Tags=[{"Key": "ManagedBy", "Value": "Platform"}])

    result = teardown("--keep", reservation, "--yes")

    assert result.exit_code == 0, result.output
    assert deployed.tags(reservation) == {"ManagedBy": "Platform"}


def test_a_kept_hold_keeps_its_requests_hold_tags_and_its_candidates_copied_tags(deployed: Deployed) -> None:
    document(deployed, TRAINING.replace('"partial": false}', '"partial": false, "tags": {"cost-center": "42"}}')
             .replace('"mode": "hold"', '"mode": "hold", "tags": {"team": "gpu", "Name": "training"}'))
    deployed.world.run_cycle()
    [reservation] = [r["CapacityReservationId"] for r in deployed.world.reservations()]
    assert {"team", "Name", "cost-center", "ManagedBy", "alertx:stack"} <= set(deployed.tags(reservation))

    result = teardown("--keep", reservation, "--yes")

    assert result.exit_code == 0, result.output
    assert deployed.tags(reservation) == {"team": "gpu", "Name": "training", "cost-center": "42"}


def test_the_export_leaves_out_requests_whose_hold_is_kept_and_the_summary_names_them(deployed: Deployed) -> None:
    from test_request_cli import alertx

    reservation = holding(deployed.world)
    added = alertx("request", "add", "--name", "inference", "--candidate", "g5.xlarge:1:us-east-1")
    assert added.exit_code == 0, added.output

    result = teardown("--keep", reservation, "--yes")

    assert result.exit_code == 0, result.output
    [export] = Path.cwd().glob("alertx-requests-alertx-*.yaml")
    assert [r["name"] for r in backup.load(export.read_text())["requests"]] == ["inference"]
    advice = (f"Its reservation {reservation} is now yours. Re-add the Request with `alertx request add` after you "
              f"cancel {reservation} yourself (`{cancel(reservation)}`).")
    assert f"Export 1 Request to {export}: inference\n" in result.output
    assert f"  Left out: training. {advice}\n" in result.output  # the plan
    assert result.output.endswith(f"Left out of the export: training. {advice}\n"), result.output


def cancel(reservation: str, region: str = "us-east-1") -> str:
    return f"aws ec2 cancel-capacity-reservation --region {region} --capacity-reservation-id {reservation}"


def test_the_summary_names_every_live_reservation_left_billing_with_its_cancel_command(deployed: Deployed) -> None:
    untagged = holding(deployed.world)
    boto3.client("ec2").delete_tags(Resources=[untagged], Tags=[{"Key": "alertx:stack"}])
    kept = tagged("eu-west-3")

    result = teardown("--keep", kept, "--yes")

    assert result.exit_code == 0, result.output
    assert f"Still billing:\n  {kept} (eu-west-3): handed over: it is yours now. To stop its charges: " \
        f"{cancel(kept, 'eu-west-3')}\n  {untagged} (us-east-1): left untouched: it doesn't carry " \
        f"alertx:stack=alertx. If it is yours, to stop its charges: {cancel(untagged)}\n" in result.output


def test_a_stopped_teardown_names_each_reservations_status(deployed: Deployed) -> None:
    hold = holding(deployed.world)
    kept = tagged("eu-west-3")
    deployed.on("before-call.ec2.CancelCapacityReservation", ignored)

    result = teardown("--keep", kept, "--delete-all", "--yes")

    stopped_before_destroy(deployed, result)
    assert f"Reservations now:\n  {kept} (eu-west-3): handed over: it is yours now. To stop its charges: " \
        f"{cancel(kept, 'eu-west-3')}\n  {hold} (us-east-1): to delete, not verified cancelled yet: it may still " \
        f"bill. {cancel(hold)}\n" in result.output


def test_an_interrupt_after_apply_names_each_reservations_status(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    hold = holding(deployed.world)
    deployed.on("before-call.ec2.CancelCapacityReservation", ignored)

    def interrupted(seconds: float) -> None:
        if seconds == 3 and (deployed.journal() or {}).get("decisions"):
            raise KeyboardInterrupt
        Clock.sleep(deployed.clock, seconds)

    monkeypatch.setattr(deployed.clock, "sleep", interrupted)

    result = teardown("--delete-all", "--yes")

    assert result.exit_code == 1, result.output
    assert "Interrupted." in result.output
    assert f"  {hold} (us-east-1): to delete, not verified cancelled yet: it may still bill. {cancel(hold)}\n" \
        in result.output


def test_declining_a_stack_that_was_disabled_restores_it_as_it_was(deployed: Deployed) -> None:
    scheduler = boto3.client("scheduler")
    found = scheduler.get_schedule(GroupName="alertx", Name="alertx-cycle")
    scheduler.update_schedule(**{k: v for k, v in found.items() if k not in (
        "Arn", "CreationDate", "LastModificationDate", "ResponseMetadata")} | {"State": "DISABLED"})

    result = teardown(answers="y\nno\n")

    assert result.exit_code == 1, result.output
    assert "\nNothing changed; the stack is restored as it was.\nRead back: the schedule DISABLED; " in result.output, \
        result.output
    assert deployed.schedule_state() == "DISABLED"


def test_a_missing_current_document_exports_its_historys_latest_version_and_says_so(deployed: Deployed) -> None:
    from test_request_cli import alertx

    assert alertx("request", "add", "--name", "inference", "--candidate", "g5.xlarge:1:us-east-1").exit_code == 0
    assert alertx("request", "add", "--name", "training", "--candidate", "g5.xlarge:1:us-east-1").exit_code == 0
    deployed.world.delete_document()

    result = teardown("--yes")

    assert result.exit_code == 0, result.output
    assert "The current Requests document is missing: the export is its history's latest, version 2.\n" \
        in result.output
    [export] = Path.cwd().glob("alertx-requests-alertx-*.yaml")
    assert [r["name"] for r in backup.load(export.read_text())["requests"]] == ["inference", "training"]


def document(deployed: Deployed, *texts: str, version: int = 9) -> None:
    """The current Requests document, at ``version``, holding the Requests ``texts`` as written."""
    item = {"version": {"N": str(version)}, "schema": {"N": "2"},
            "doc": {"S": '{"requests": [' + ", ".join(texts) + "]}"}, "updated_at": {"S": "2026-11-27T00:00:00+00:00"}}
    for pk in ("config", f"config#v{version}"):
        boto3.client("dynamodb").put_item(TableName=deployed.world.config_table_name, Item={"pk": {"S": pk}, **item})


@pytest.mark.parametrize("latest", [10, 8], ids=["older than its history", "ahead of its history"])
def test_a_current_document_other_than_its_historys_latest_stops_before_anything_is_carried_out(
    deployed: Deployed, latest: int
) -> None:
    reservation = holding(deployed.world)
    document(deployed, TRAINING, version=9)
    dynamodb = boto3.client("dynamodb")
    if latest < 9:
        dynamodb.delete_item(TableName=deployed.world.config_table_name, Key={"pk": {"S": "config#v9"}})
    dynamodb.put_item(TableName=deployed.world.config_table_name, Item={
        "pk": {"S": f"config#v{latest}"}, "version": {"N": str(latest)}, "schema": {"N": "2"},
        "doc": {"S": '{"requests": [' + TRAINING + "]}"}, "updated_at": {"S": "2026-11-28T00:00:00+00:00"}})

    result = teardown("--delete-all", "--yes")

    stopped_before_destroy(deployed, result)
    assert f"The current Requests document is v9, its history's latest v{latest}: which is the Requests isn't " \
        "known." in result.output
    assert deployed.state(reservation) == "active"


TRAINING = '{"name": "training", "id": 1, "mode": "hold", "candidates": [{"instance_type": "g4dn.xlarge", ' \
    '"instance_count": 1, "region": "us-east-1", "partial": false}]}'


def test_entries_the_cycle_skips_are_shown_and_exported_under_skipped(deployed: Deployed) -> None:
    document(deployed, "7", TRAINING, '{"name": ["x"]}')

    result = teardown("--yes")

    assert result.exit_code == 0, result.output
    assert "Export 3 Requests to " in result.output
    assert "  Under `skipped:`, not restored: Request requests[0], Request requests[2]\n" in result.output
    [export] = Path.cwd().glob("alertx-requests-alertx-*.yaml")
    loaded = backup.load(export.read_text())
    assert [r["name"] for r in loaded["requests"]] == ["training"]
    assert [s["request"] for s in loaded["skipped"]] == [7, {"name": ["x"]}]


def test_the_export_carries_hold_tags_and_a_like_candidates_fields_through_unchanged(deployed: Deployed) -> None:
    candidate = {"instance_type": "g4dn.xlarge", "instance_count": 1, "region": "us-east-1", "partial": False,
                 "like": "cr-0123456789abcdef0", "platform": "Windows", "tenancy": "dedicated",
                 "placement_group_arn": "arn:aws:ec2:us-east-1:123456789012:placement-group/train",
                 "tags": {"cost-center": "42"}}
    request = {"name": "training", "mode": "hold", "tags": {"team": "gpu"}, "candidates": [candidate]}
    document(deployed, json.dumps({"name": "training", "id": 1} | request))

    result = teardown("--yes")

    assert result.exit_code == 0, result.output
    [export] = Path.cwd().glob("alertx-requests-alertx-*.yaml")
    assert backup.load(export.read_text())["requests"] == [request]
    assert [json.loads(t) for t in backup.restorable(export.read_text())[0]] == [request]


def test_a_kept_holds_request_is_left_out_by_its_id_not_its_name(deployed: Deployed) -> None:
    reservation = holding(deployed.world)
    later = TRAINING.replace('"id": 1', '"id": 7')  # the same name again: the Cycle skips it
    document(deployed, TRAINING, later)

    result = teardown("--keep", reservation, "--yes")

    assert result.exit_code == 0, result.output
    [export] = Path.cwd().glob("alertx-requests-alertx-*.yaml")
    loaded = backup.load(export.read_text())
    assert loaded["requests"] == []
    assert [s["request"]["id"] for s in loaded["skipped"]] == [7]


def interrupted_export_with_kept_hold(deployed: Deployed, monkeypatch: pytest.MonkeyPatch) -> str:
    kept = holding(deployed.world)
    db = boto3.client("dynamodb")
    table = deployed.world.table_name
    key = {"pk": {"S": "request#training~1/g4dn.xlarge@us-east-1"}}
    state = db.delete_item(TableName=table, Key=key, ReturnValues="ALL_OLD")["Attributes"]

    # The tagged reservation can be kept before its ownership record is visible.
    # Only the inventory for the export sees which Request owns it.
    with monkeypatch.context() as first_run:
        on_record(first_run, "decisions", lambda: db.put_item(TableName=table, Item=state))
        first_run.setenv("FAKE_APPLY_FAILURE", "1")
        first = teardown("--yes", "--keep", kept, "--export-to", "first.yaml")
    assert first.exit_code == 1 and "apply -input=false deploy.tfplan" in deployed.terraform_calls(), first.output
    assert backup.load(Path("first.yaml").read_text())["requests"] == []
    db.delete_table(TableName=table)  # resources remaining after the partial destroy
    db.get_waiter("table_not_exists").wait(TableName=table, WaiterConfig={"Delay": 1})
    return kept


def test_resume_carries_the_kept_holds_request_from_the_earlier_export(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = interrupted_export_with_kept_hold(deployed, monkeypatch)

    again = teardown("--yes", "--export-to", "resumed.yaml")

    assert "  Left out: training, as the last export left it out: the state table that names its reservation is gone." in again.output
    assert again.exit_code == 0 and not deployed.bucket_exists(), again.output
    assert backup.load(Path("resumed.yaml").read_text())["requests"] == []
    assert deployed.state(kept) == "active"


def tagged(region: str, stack: str = "alertx", **extra: str) -> str:
    """A reservation in ``region`` carrying ``alertx:stack=<stack>``, as a Create of that stack makes it."""
    tags = {"ManagedBy": "AleRTX", "alertx:stack": stack, **extra}
    return str(boto3.client("ec2", region_name=region).create_capacity_reservation(
        InstanceType="g5.xlarge", InstancePlatform="Linux/UNIX", AvailabilityZone=f"{region}a", InstanceCount=2,
        TagSpecifications=[{"ResourceType": "capacity-reservation",
                            "Tags": [{"Key": k, "Value": v} for k, v in tags.items()]}],
    )["CapacityReservation"]["CapacityReservationId"])


def appears_after_approval(deployed: Deployed, make: Any) -> list[str]:
    """``make()`` runs once, right after the journal records the approved plan: its IDs."""
    made: list[str] = []

    def made_now(params: dict[str, Any], **_: Any) -> None:
        if b'"decisions"' in params["Body"] and not made:
            made.append(make())

    deployed.on("provide-client-params.s3.PutObject", made_now)
    return made


def test_a_reservation_that_appears_after_the_plan_stops_the_destroy_until_it_is_decided(
    deployed: Deployed
) -> None:
    made = appears_after_approval(deployed, lambda: tagged("eu-west-3"))

    result = teardown("--delete-all", "--yes")

    [late] = made
    assert result.exit_code == 1, result.output
    assert f"Error: Live reservations not as this run left them: {late} (eu-west-3): new since the plan. Re-run " \
        f"`alertx teardown` to decide on {late}.\n" in result.output
    assert not any(call.startswith("apply") for call in deployed.terraform_calls())
    assert deployed.state(late, "eu-west-3") == "active"

    again = teardown("--delete-all", "--yes")

    assert again.exit_code == 0, again.output
    assert f"  {late} eu-west-3: delete\n" in again.output
    assert deployed.state(late, "eu-west-3") == "cancelled"


def test_the_rerun_asks_only_about_the_new_reservation_and_needs_a_new_apply(deployed: Deployed) -> None:
    kept = holding(deployed.world)
    made = appears_after_approval(deployed, lambda: tagged("eu-west-3"))
    assert teardown("--keep", kept, "--yes").exit_code == 1
    [late] = made

    again = teardown(answers="y\ndelete\napply\n")

    assert again.exit_code == 0, again.output
    assert again.output.count("delete (cancel it) or leave alive") == 1
    assert "Type apply to carry out this plan" in again.output
    assert f"  {kept} us-east-1: leave alive (an earlier run's decision)\n" in again.output
    assert (deployed.state(late, "eu-west-3"), deployed.state(kept)) == ("cancelled", "active")
    assert "ManagedBy" not in deployed.tags(kept)


def test_the_tag_scan_finds_this_stacks_reservations_in_every_enabled_region_and_only_those(deployed: Deployed) -> None:
    found = tagged("eu-west-3")
    other = tagged("eu-west-3", stack="other")
    ended = tagged("ap-south-1")
    boto3.client("ec2", region_name="ap-south-1").cancel_capacity_reservation(CapacityReservationId=ended)

    result = teardown("--delete-all", "--yes")

    assert result.exit_code == 0, result.output
    assert f"  {found} eu-west-3, tag scan only: not in this stack's state: g5.xlarge × 2, euw3-az1, " \
        "Linux/UNIX, default tenancy, no placement group, active, Hold end none, in use: 0 of 2\n" in result.output
    assert other not in result.output and ended not in result.output
    assert (deployed.state(found, "eu-west-3"), deployed.state(other, "eu-west-3")) == ("cancelled", "active")


def test_two_generations_of_one_name_are_two_reservations_decided_on_their_own(deployed: Deployed) -> None:
    from test_request_cli import alertx

    earlier = holding(deployed.world)
    assert alertx("request", "rm", "training", "--yes").exit_code == 0
    added = alertx("request", "add", "--name", "training", "--mode", "hold", "--candidate", "g4dn.xlarge:1:us-east-1",
                   "--yes")
    assert added.exit_code == 0, added.output
    deployed.world.run_cycle()
    [later] = {r["CapacityReservationId"] for r in deployed.world.reservations() if r["State"] == "active"} - {earlier}

    result = teardown("--keep", earlier, "--delete-all", "--yes")

    assert result.exit_code == 0, result.output
    assert f"  {earlier} us-east-1, Request training (Request id 1): " in result.output
    assert f"  {later} us-east-1, Request training (Request id 3): " in result.output
    assert (deployed.state(earlier), deployed.state(later)) == ("active", "cancelled")
    [export] = Path.cwd().glob("alertx-requests-alertx-*.yaml")
    # The kept Hold is the earlier Request's: the current training is exported.
    assert [r["name"] for r in backup.load(export.read_text())["requests"]] == ["training"]
    assert "Left out" not in result.output


def test_a_hold_found_in_the_state_and_by_the_tag_scan_is_one_reservation(deployed: Deployed) -> None:
    reservation = holding(deployed.world)

    result = teardown("--delete-all", "--yes")

    assert result.exit_code == 0, result.output
    assert result.output.count(f"  {reservation} us-east-1, ") == 1


def delete_versions(s3: Any, bucket_: str, prefix: str) -> None:
    """Every version and delete marker under ``prefix`` deleted, as another cleanup would."""
    for page in s3.get_paginator("list_object_versions").paginate(Bucket=bucket_, Prefix=prefix):
        if found := [{"Key": v["Key"], "VersionId": v["VersionId"]} for kind in ("Versions", "DeleteMarkers")
                     for v in page.get(kind, [])]:
            s3.delete_objects(Bucket=bucket_, Delete={"Objects": found, "Quiet": True})


def versions(bucket: str) -> list[str]:
    """Every version and delete marker in ``bucket``, by key."""
    found = boto3.client("s3").list_object_versions(Bucket=bucket)
    return sorted(v["Key"] for v in [*found.get("Versions", []), *found.get("DeleteMarkers", [])])


def inspect_line(bucket: str, key: str, version: str) -> str:
    """The line that names a version to inspect it, object or delete marker (a versioned HEAD of a marker is 405)."""
    return f"  aws s3api list-object-versions --bucket {bucket} --prefix {key} --query " \
        f"\"[Versions,DeleteMarkers][] | [?VersionId=='{version}']\"\n"


def kept_lines(bucket: str, key: str, version: str) -> str:
    """The lines that name a kept version: to inspect it, object or delete marker, then to delete it."""
    return inspect_line(bucket, key, version) + \
        f"  aws s3api delete-object --bucket {bucket} --key {key} --version-id {version}\n"


def adopted(deployed: Deployed) -> None:
    """The stack's record says the admin chose its bucket (``--state-bucket``)."""
    record = stacks.records()[f"{deployed.account}/alertx"] | {"bucket_created": False}
    stacks.save(record)
    boto3.client("s3").put_object(Bucket=deployed.bucket, Key="alertx/stack.json", Body=json.dumps(record).encode())


def test_in_a_bucket_the_admin_chose_only_this_stacks_objects_are_deleted(deployed: Deployed) -> None:
    adopted(deployed)
    s3 = boto3.client("s3")
    s3.put_object(Bucket=deployed.bucket, Key="mine.txt", Body=b"mine")
    s3.put_object(Bucket=deployed.bucket, Key="alertxish/notes", Body=b"mine too")
    s3.put_object(Bucket=deployed.bucket, Key="alertx/terraform.tfstate", Body=b"{}")  # a second version
    s3.delete_object(Bucket=deployed.bucket, Key="alertx/old")  # a delete marker

    result = teardown("--yes")

    assert result.exit_code == 0, result.output
    assert "State bucket: delete only s3://alertx-tfstate-000000000000/alertx/ (every version); keep the bucket: " \
        "you chose it.\n" in result.output
    assert versions(deployed.bucket) == ["alertxish/notes", "mine.txt"]
    assert stacks.records() == {}


@pytest.mark.parametrize("record", [b'{"name": "second"}', b"{}"], ids=["readable", "empty"])
def test_a_bucket_alertx_made_that_holds_another_stacks_record_is_kept(deployed: Deployed, record: bytes) -> None:
    s3 = boto3.client("s3")
    s3.put_object(Bucket=deployed.bucket, Key="second/stack.json", Body=record)
    s3.put_object(Bucket=deployed.bucket, Key="second/terraform.tfstate", Body=b"{}")

    result = teardown("--yes")

    assert result.exit_code == 0, result.output
    assert "keep the bucket: it holds stack second.\n" in result.output
    assert versions(deployed.bucket) == ["second/stack.json", "second/terraform.tfstate"]


def test_a_bucket_alertx_made_that_holds_anything_else_keeps_it(deployed: Deployed) -> None:
    s3 = boto3.client("s3")
    s3.put_object(Bucket=deployed.bucket, Key="mine.txt", Body=b"mine")

    result = teardown("--yes")

    assert result.exit_code == 0, result.output
    assert versions(deployed.bucket) == ["mine.txt"]
    assert f"Deleted the versions of s3://{deployed.bucket}/alertx/ this run listed; the bucket stays: it holds other " \
        f"objects. Inspect it (`aws s3api list-object-versions --bucket {deployed.bucket}`).\n" in result.output


@pytest.mark.parametrize("value", ["false", 0, None], ids=["string", "number", "null"])
def test_a_record_whose_bucket_provenance_isnt_a_boolean_is_refused_before_anything(
    deployed: Deployed, value: Any
) -> None:
    record = stacks.records()[f"{deployed.account}/alertx"] | {"bucket_created": value}
    stacks.save(record)
    s3 = boto3.client("s3")
    s3.put_object(Bucket=deployed.bucket, Key="alertx/stack.json", Body=json.dumps(record).encode())
    s3.put_object(Bucket=deployed.bucket, Key="mine.txt", Body=b"mine")

    result = teardown("--yes")

    assert result.exit_code == 1, result.output
    assert "bucket_created is not true or false" in result.output
    assert deployed.schedule_state() == "ENABLED" and deployed.concurrency("alertx-settings") is None
    assert "mine.txt" in deployed.keys()


def test_without_a_record_on_this_machine_the_bucket_record_says_who_made_the_bucket(deployed: Deployed) -> None:
    adopted(deployed)
    stacks.forget(deployed.account, "alertx")

    result = teardown("--yes")

    assert result.exit_code == 0, result.output
    assert deployed.bucket_exists() and deployed.keys() == []


def lease(deployed: Deployed, pk: str, until: datetime) -> None:
    boto3.client("dynamodb").update_item(
        TableName=deployed.world.table_name, Key={"pk": {"S": pk}},
        UpdateExpression="SET lease_until = :u", ExpressionAttributeValues={":u": {"S": until.isoformat()}})


def test_teardown_waits_out_a_live_lease_with_a_countdown(deployed: Deployed) -> None:
    holding(deployed.world)
    lease(deployed, "request#training~1/g4dn.xlarge@us-east-1", deployed.clock.now() + timedelta(seconds=90))

    result = teardown("--delete-all", "--yes")

    assert result.exit_code == 0, result.output
    assert "Waiting 90s for Leases of training to end...\n" in result.output
    assert sum(deployed.clock.slept) >= 90


def timeout(seconds: int) -> None:
    functions = boto3.client("lambda")
    functions.get_waiter("function_active_v2").wait(FunctionName="alertx-cycle", WaiterConfig={"Delay": 1})
    functions.update_function_configuration(FunctionName="alertx-cycle", Timeout=seconds)


@pytest.mark.parametrize("point", ["originals", "fencing", "decisions", "after Cancel", "exported"])
@pytest.mark.parametrize("lifted", [False, True], ids=["fence kept", "fence lifted"])
def test_every_rerun_waits_out_running_cycles_from_its_own_fence(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch, point: str, lifted: bool
) -> None:
    tagged("eu-west-3")
    timeout(300)
    crash_after(deployed, monkeypatch, point)
    with pytest.raises(Crash):
        teardown("--delete-all", "--yes")
    if lifted:  # a deploy, or someone, lifted it: Cycles ran meanwhile
        boto3.client("lambda").delete_function_concurrency(FunctionName="alertx-cycle")
    deployed.clock.at += timedelta(hours=1)
    deployed.clock.slept.clear()

    again = teardown(*died(deployed), "--delete-all", "--yes")

    assert again.exit_code == 0, again.output
    waited = "Waiting 330s for running Cycles to end...\n"  # the longest timeout, plus a margin
    assert waited in again.output
    assert again.output.index(waited) < again.output.index("Reservations:")
    assert deployed.clock.slept[0] == 330


def test_a_longer_timeout_since_the_last_run_lengthens_the_wait(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    crash_after(deployed, monkeypatch, "decisions")
    with pytest.raises(Crash):
        teardown("--yes")
    timeout(600)

    again = teardown(*died(deployed), "--yes")

    assert again.exit_code == 0, again.output
    assert "Waiting 630s for running Cycles to end...\n" in again.output


def test_a_fence_that_doesnt_read_back_stops_before_the_inventory(deployed: Deployed) -> None:
    holding(deployed.world)
    deployed.on("before-call.lambda.PutFunctionConcurrency", ignored)
    regions: list[bool] = []
    deployed.on("before-call.ec2.DescribeRegions", lambda **_: regions.append(True))

    result = teardown("--delete-all", "--yes")

    assert result.exit_code == 1, result.output
    assert "The fence isn't in place: alertx-cycle reads reserved concurrency 1, alertx-settings reads reserved " \
        "concurrency none" in result.output
    assert "it may be only partly paused" in result.output
    assert regions == []
    assert not any(call.startswith("apply") for call in deployed.terraform_calls())


def test_a_fence_lifted_before_the_destroy_stops_it(deployed: Deployed, monkeypatch: pytest.MonkeyPatch) -> None:
    on_record(monkeypatch, "exported", lambda: boto3.client("lambda").put_function_concurrency(
        FunctionName="alertx-cycle", ReservedConcurrentExecutions=1))

    result = teardown("--yes")

    assert result.exit_code == 1, result.output
    assert "The fence isn't in place: alertx-cycle reads reserved concurrency 1" in result.output
    assert "Teardown stopped with the stack not verified paused: it may be only partly paused." in result.output
    assert not any(call.startswith("apply") for call in deployed.terraform_calls())


def test_a_lease_that_outlives_the_longest_lease_stops_the_teardown_paused(deployed: Deployed) -> None:
    reservation = holding(deployed.world)
    lease(deployed, "candidates#training~1", deployed.clock.now() + timedelta(hours=1))

    result = teardown("--delete-all", "--yes")

    assert result.exit_code == 1, result.output
    assert "Error: Still leased after the longest Lease: Request training until " in result.output
    assert "The stack stays paused." in result.output
    assert f"Reservations now:\n  {reservation} (us-east-1): not described yet: it may bill. {cancel(reservation)}\n" \
        in result.output  # seen in the state the Leases are read from: paused, nothing ends it at its Hold end
    assert deployed.state(reservation) == "active"
    assert deployed.schedule_state() == "DISABLED" and deployed.concurrency("alertx-settings") == 0
    assert not any(call.startswith("apply") for call in deployed.terraform_calls())


def releasing(deployed: Deployed) -> str:
    """A Hold whose release started: the settings Lambda marked it released, then stopped."""
    reservation = holding(deployed.world)
    boto3.client("dynamodb").update_item(
        TableName=deployed.world.table_name, Key={"pk": {"S": "request#training~1/g4dn.xlarge@us-east-1"}},
        UpdateExpression="SET #hold.released_at = :at", ExpressionAttributeNames={"#hold": "hold"},
        ExpressionAttributeValues={":at": {"S": deployed.clock.now().isoformat()}})
    return reservation


def test_a_hold_being_released_is_shown_so_and_can_only_be_deleted(deployed: Deployed) -> None:
    reservation = releasing(deployed)

    kept = teardown("--keep", reservation, "--yes")

    assert kept.exit_code == 1, kept.output
    assert f"{reservation} is being released: it can only be deleted.\n" in kept.output
    assert "Nothing changed; the stack runs again.\n" in kept.output
    assert ", active, being released, " in kept.output

    asked = teardown(answers="y\napply\n")  # no question for it: delete is its only choice

    assert asked.exit_code == 0, asked.output
    assert "delete (cancel it) or leave alive" not in asked.output
    assert deployed.state(reservation) == "cancelled"


def test_a_saved_keep_of_a_hold_now_being_released_is_deleted(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    reservation = holding(deployed.world)
    crash_after(deployed, monkeypatch, "decisions")
    with pytest.raises(Crash):
        teardown("--keep", reservation, "--yes")
    boto3.client("dynamodb").update_item(  # a release started since: the fence was lifted meanwhile
        TableName=deployed.world.table_name, Key={"pk": {"S": "request#training~1/g4dn.xlarge@us-east-1"}},
        UpdateExpression="SET #hold.released_at = :at", ExpressionAttributeNames={"#hold": "hold"},
        ExpressionAttributeValues={":at": {"S": deployed.clock.now().isoformat()}})

    again = teardown(*died(deployed), "--delete-all", "--yes")

    assert again.exit_code == 0, again.output
    assert f"  {reservation} us-east-1: delete (an earlier run's leave alive no longer applies: it is being " \
        "released, so it can only be deleted)\n" in again.output
    assert deployed.state(reservation) == "cancelled"


def test_a_saved_keep_another_stack_took_since_stops_the_teardown(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    reservation = holding(deployed.world)
    crash_after(deployed, monkeypatch, "decisions")
    with pytest.raises(Crash):
        teardown("--keep", reservation, "--yes")
    boto3.client("ec2").create_tags(Resources=[reservation], Tags=[{"Key": "alertx:stack", "Value": "other"}])

    again = teardown(*died(deployed), "--yes")

    stopped_before_destroy(deployed, again)
    assert f"Error: {reservation} (us-east-1) was to be left alive, an earlier run's decision, but carries " \
        "alertx:stack=other now: not this stack's to hand over." in again.output
    assert f"  {reservation} (us-east-1): active, nothing done to it yet: it may bill. {cancel(reservation)}\n" \
        in again.output
    assert deployed.tags(reservation)["alertx:stack"] == "other"


def test_the_plan_says_which_decisions_are_an_earlier_runs(deployed: Deployed, monkeypatch: pytest.MonkeyPatch) -> None:
    reservation = holding(deployed.world)
    crash_after(deployed, monkeypatch, "decisions")
    with pytest.raises(Crash):
        teardown("--keep", reservation, "--yes")

    again = teardown(*died(deployed), "--delete-all", "--yes")

    assert again.exit_code == 0, again.output
    assert f"  {reservation} us-east-1: leave alive (an earlier run's decision)\n" in again.output
    assert deployed.state(reservation) == "active"


def test_a_release_aws_already_finished_needs_no_decision(deployed: Deployed) -> None:
    reservation = releasing(deployed)
    boto3.client("ec2").cancel_capacity_reservation(CapacityReservationId=reservation)

    result = teardown("--yes")

    assert result.exit_code == 0, result.output
    assert f"  {reservation} us-east-1: already cancelled, nothing to do\n" in result.output


class Crash(BaseException):
    """The CLI's process dies here: no handler runs."""


CRASH_POINTS = ["originals", "fencing", "decisions", "after Cancel", "baseline", "after DeleteTags", "exported",
                "destroy applied", "bucket deleted"]


def on_record(monkeypatch: pytest.MonkeyPatch, what: str, then: Any) -> None:
    """``then(what)`` runs right after the journal records ``what``: ``originals``,
    ``decisions``, ``baseline`` or ``exported``; ``then()`` if it takes no argument."""
    from alertx.cli import teardown as module

    real = getattr(module.Journal, f"record_{what}")

    def recording(journal: Any, *args: Any, **kwargs: Any) -> None:
        real(journal, *args, **kwargs)
        then(what) if then.__code__.co_argcount else then()

    monkeypatch.setattr(module.Journal, f"record_{what}", recording)


def crash_after(deployed: Deployed, monkeypatch: pytest.MonkeyPatch, point: str, then: Any = None) -> None:
    """The CLI dies once, right after ``point`` (after ``then()``): the journal recording the
    originals, the decisions, a baseline or the export; the first fencing write; a Cancel or
    DeleteTags; the destroy's apply (as cleanup starts); or the bucket's deletion."""
    crashed: list[str] = []

    def crash(at: str) -> None:
        if at == point and not crashed:
            crashed.append(at)
            if then is not None:
                then()
            raise Crash(at)

    for what in ("originals", "decisions", "baseline", "exported"):
        on_record(monkeypatch, what, crash)
    deployed.on("after-call.lambda.PutFunctionConcurrency", lambda **_: crash("fencing"))
    deployed.on("after-call.ec2.CancelCapacityReservation", lambda **_: crash("after Cancel"))
    deployed.on("after-call.ec2.DeleteTags", lambda **_: crash("after DeleteTags"))
    deployed.on("before-call.s3.DeleteObjects", lambda **_: crash("destroy applied") if
                "apply -input=false deploy.tfplan" in deployed.terraform_calls() else None)
    deployed.on("after-call.s3.DeleteBucket", lambda **_: crash("bucket deleted"))


@pytest.mark.parametrize("point", CRASH_POINTS)
def test_an_interrupted_teardown_converges_when_run_again(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    from test_request_cli import alertx

    kept = holding(deployed.world)
    boto3.client("ec2").create_tags(Resources=[kept], Tags=[{"Key": "team", "Value": "gpu"}])
    deleted = tagged("eu-west-3")
    assert alertx("request", "add", "--name", "inference", "--candidate", "g5.xlarge:1:us-east-1").exit_code == 0
    cancels: list[str] = []
    deployed.on("provide-client-params.ec2.CancelCapacityReservation",
                lambda params, **_: cancels.append(params["CapacityReservationId"]))
    handovers: list[str] = []
    deployed.on("provide-client-params.ec2.DeleteTags", lambda params, **_: handovers.extend(params["Resources"]))
    crash_after(deployed, monkeypatch, point)
    flags = ("--keep", kept, "--delete-all", "--yes")

    with pytest.raises(Crash):
        teardown(*flags)

    again = teardown(*died(deployed), *flags)

    assert again.exit_code == 0, again.output
    assert cancel(kept) in again.output
    assert (deployed.state(kept), deployed.state(deleted, "eu-west-3")) == ("active", "cancelled")
    assert deployed.tags(kept) == {"team": "gpu"}
    assert cancels == [deleted] and handovers == [kept]  # a re-run reads first: never twice
    exports = list(Path.cwd().glob("alertx-requests-alertx-*.yaml"))
    assert exports and all([r["name"] for r in backup.load(e.read_text())["requests"]] == ["inference"]
                           for e in exports)
    assert not deployed.bucket_exists()
    assert stacks.records() == {}
    assert not list((Path(os.environ["XDG_CONFIG_HOME"]) / "alertx").glob("teardown-*"))


def ignored(**_: Any) -> tuple[Any, dict[str, Any]]:
    """Answer success without sending the call: AWS never acts on it."""
    from botocore.awsrequest import AWSResponse

    return AWSResponse("", 200, {}, None), {"Return": True}


def throttled(**_: Any) -> None:
    from botocore.exceptions import ClientError

    raise ClientError({"Error": {"Code": "RequestLimitExceeded", "Message": "slow down"}}, "DescribeCapacityReservations")


def stopped_before_destroy(deployed: Deployed, result: Result) -> None:
    assert result.exit_code == 1, result.output
    assert "Teardown stopped before terraform destroy. The stack stays paused. " \
        "Fix what's reported, then re-run `alertx teardown` to finish.\n" in result.output
    assert deployed.schedule_state() == "DISABLED"
    assert (deployed.concurrency("alertx-cycle"), deployed.concurrency("alertx-settings")) == (0, 0)
    assert not any(call.startswith("apply") for call in deployed.terraform_calls())
    assert deployed.journal() is not None  # its originals: a re-run restores them on decline, if nothing was done


def test_a_cancel_aws_never_reports_done_stops_before_the_destroy(deployed: Deployed) -> None:
    reservation = holding(deployed.world)
    deployed.on("before-call.ec2.CancelCapacityReservation", ignored)

    result = teardown("--delete-all", "--yes")

    stopped_before_destroy(deployed, result)
    assert f"Error: {reservation} was cancelled but AWS still reports it active. Inspect it: aws ec2 " \
        f"describe-capacity-reservations --region us-east-1 --capacity-reservation-ids {reservation}\n" in result.output


def test_a_handover_whose_tags_stay_stops_before_the_destroy(deployed: Deployed) -> None:
    reservation = holding(deployed.world)
    deployed.on("before-call.ec2.DeleteTags", ignored)

    result = teardown("--keep", reservation, "--yes")

    stopped_before_destroy(deployed, result)
    assert f"Error: {reservation} still carries AleRTX's tags after DeleteTags. Inspect it: aws ec2 " \
        f"describe-capacity-reservations --region us-east-1 --capacity-reservation-ids {reservation}\n" in result.output


def test_a_reservation_that_lost_this_stacks_tag_is_not_cancelled(deployed: Deployed) -> None:
    reservation = holding(deployed.world)

    def retagged(**_: Any) -> None:  # someone moves it to another stack after the plan
        boto3.client("ec2").create_tags(Resources=[reservation], Tags=[{"Key": "alertx:stack", "Value": "other"}])

    deployed.on("provide-client-params.s3.PutObject",
                lambda params, **_: retagged() if b'"decisions"' in params["Body"] else None)

    result = teardown("--delete-all", "--yes")

    stopped_before_destroy(deployed, result)
    assert f"Error: {reservation} no longer carries alertx:stack=alertx: not cancelled." in result.output
    assert deployed.state(reservation) == "active"


def test_a_failed_export_stops_before_the_destroy_and_a_rerun_finishes(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    reservation = holding(deployed.world)

    full = [True]
    real = os.fsync

    def disk_full(fd: int) -> None:
        if full:
            raise OSError(28, "No space left on device")
        real(fd)

    monkeypatch.setattr("os.fsync", disk_full)
    result = teardown("--delete-all", "--yes")

    stopped_before_destroy(deployed, result)
    assert "No space left on device" in result.output
    assert deployed.state(reservation) == "cancelled"
    full.clear()

    again = teardown("--yes")

    assert again.exit_code == 0, again.output
    assert not deployed.bucket_exists()


def died(deployed: Deployed) -> tuple[str, ...]:
    """What a re-run after a teardown that died gives: ``--force-unlock`` with its lock's nonce."""
    from botocore.exceptions import ClientError

    try:
        body = boto3.client("s3").get_object(Bucket=deployed.bucket, Key="alertx/teardown.lock")["Body"].read()
    except ClientError:
        return ()
    return ("--force-unlock", json.loads(body)["nonce"])


def exported_to(directory: Path) -> Path:
    [export] = directory.glob("alertx-requests-alertx-*.yaml")
    return export


@pytest.mark.parametrize("where", ["default", "--export-to"])
def test_every_run_exports_afresh_never_over_a_file(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, where: str
) -> None:
    from test_request_cli import alertx

    assert alertx("request", "add", "--name", "inference", "--candidate", "g5.xlarge:1:us-east-1").exit_code == 0
    crash_after(deployed, monkeypatch, "exported")
    with pytest.raises(Crash):
        teardown("--yes")
    first = exported_to(Path.cwd())
    first.write_text("requests: []\n# someone else's now\n")
    other = tmp_path / "elsewhere" / "requests.yaml"
    other.parent.mkdir()

    again = teardown(*died(deployed), "--yes", *(["--export-to", str(other)] if where == "--export-to" else []))

    assert again.exit_code == 0, again.output
    export = other if where == "--export-to" else first.with_name(f"{first.stem}-2.yaml")
    assert [r["name"] for r in backup.load(export.read_text())["requests"]] == ["inference"]
    assert f"Exported 1 Request (Requests version 1) to {export}.\n" in again.output
    assert first.read_text() == "requests: []\n# someone else's now\n"


def test_a_dangling_symlink_at_the_export_path_is_never_replaced(deployed: Deployed) -> None:
    taken = backup.default_path("alertx").absolute()
    taken.symlink_to("/nowhere/at/all")

    result = teardown("--yes")

    assert result.exit_code == 0, result.output
    assert f"Exported 0 Requests (Requests version 0) to {taken.with_name(f'{taken.stem}-2.yaml')}.\n" in result.output
    assert taken.is_symlink() and os.readlink(taken) == "/nowhere/at/all"


def test_an_export_to_a_file_that_exists_is_refused(deployed: Deployed, tmp_path: Path) -> None:
    taken = tmp_path / "mine.yaml"
    taken.write_text("mine\n")

    before = teardown("--yes", "--export-to", str(taken))

    assert before.exit_code == 1, before.output
    assert f"{taken} already exists: choose another file with --export-to." in before.output
    assert "Nothing changed; the stack runs again.\n" in before.output, before.output
    assert taken.read_text() == "mine\n"


def test_a_file_that_appears_at_the_export_to_path_after_apply_is_never_replaced(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    taken = tmp_path / "requests.yaml"
    on_record(monkeypatch, "decisions", lambda: taken.write_text("mine\n"))

    result = teardown("--yes", "--export-to", str(taken))

    stopped_before_destroy(deployed, result)
    assert f"{taken} already exists: choose another file with --export-to." in result.output
    assert taken.read_text() == "mine\n"


def test_an_export_that_reads_back_other_bytes_stops_before_the_destroy(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_request_cli import alertx

    assert alertx("request", "add", "--name", "inference", "--candidate", "g5.xlarge:1:us-east-1").exit_code == 0
    real = os.fsync

    def swapped_on_disk(fd: int) -> None:  # the same length, still a valid export
        with open(f"/proc/self/fd/{fd}", "r+b") as disk:
            data = disk.read()
            disk.seek(0)
            disk.write(data.replace(b"name: inference", b"name: inferencf"))
        real(fd)

    monkeypatch.setattr("os.fsync", swapped_on_disk)

    result = teardown("--yes")

    stopped_before_destroy(deployed, result)
    assert "did not read back as the bytes written: nothing was exported" in result.output
    assert not list(Path.cwd().glob("alertx-requests-alertx-*.yaml"))


def test_the_export_is_rendered_from_the_requests_document_as_it_is_at_the_destroy(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_record(monkeypatch, "decisions", lambda: document(deployed, TRAINING, version=4))

    result = teardown("--yes")

    assert result.exit_code == 0, result.output
    assert "Export 0 Requests to " in result.output  # the plan's
    assert "Exported 1 Request (Requests version 4) to " in result.output
    assert [r["name"] for r in backup.load(exported_to(Path.cwd()).read_text())["requests"]] == ["training"]


def test_a_requests_document_changed_after_the_export_stops_the_destroy(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_record(monkeypatch, "exported", lambda: document(deployed, TRAINING, version=4))

    result = teardown("--yes")

    stopped_before_destroy(deployed, result)
    assert "The Requests document changed since the export (version 0, now 4): re-run `alertx teardown` to export it " \
        "again." in result.output
    assert deployed.bucket_exists() and deployed.world.config_table_name in boto3.client("dynamodb").list_tables()[
        "TableNames"]


def test_a_region_the_tag_scan_cannot_read_stops_the_teardown(deployed: Deployed) -> None:
    reservation = holding(deployed.world)

    def one_region(context: dict[str, Any], **_: Any) -> None:
        if context.get("client_region") == "eu-west-3":
            throttled()

    deployed.on("before-call.ec2.DescribeCapacityReservations", one_region)

    result = teardown("--delete-all", "--yes")

    stopped_before_destroy(deployed, result)
    assert "RequestLimitExceeded" in result.output
    assert deployed.state(reservation) == "active"


def test_a_scan_that_stops_partway_names_what_it_found_and_the_regions_it_didnt_scan(deployed: Deployed) -> None:
    hold = holding(deployed.world)
    found = tagged("ap-south-1")  # scanned before eu-west-3

    def one_region(context: dict[str, Any], **_: Any) -> None:
        if context.get("client_region") == "eu-west-3":
            throttled()

    deployed.on("before-call.ec2.DescribeCapacityReservations", one_region)

    result = teardown("--delete-all", "--yes")

    stopped_before_destroy(deployed, result)
    assert "The tag scan couldn't read eu-west-3 (" in result.output and "Not scanned: eu-west-3, " in result.output
    assert f"  {found} (ap-south-1): active, nothing done to it yet: it may bill. {cancel(found, 'ap-south-1')}\n" \
        in result.output
    assert f"  {hold} (us-east-1): not described yet: it may bill. {cancel(hold)}\n" in result.output


def test_a_scan_whose_second_page_is_lost_names_what_its_first_page_found(deployed: Deployed) -> None:
    from botocore.exceptions import EndpointConnectionError

    found = tagged("eu-west-3")

    def more(parsed: dict[str, Any], context: dict[str, Any], **_: Any) -> None:  # its first page says there is more
        if context.get("client_region") == "eu-west-3" and found in str(parsed):
            parsed["NextToken"] = "page-2"

    def lost(params: dict[str, Any], **_: Any) -> None:
        if params.get("NextToken") == "page-2":
            raise EndpointConnectionError(endpoint_url="https://ec2.eu-west-3.amazonaws.com")

    deployed.on("after-call.ec2.DescribeCapacityReservations", more)
    deployed.on("provide-client-params.ec2.DescribeCapacityReservations", lost)

    result = teardown("--delete-all", "--yes")

    stopped_before_destroy(deployed, result)
    assert "The tag scan couldn't read eu-west-3 (Could not connect to the endpoint URL" in result.output
    assert "Not scanned: eu-west-3, " in result.output
    assert f"  {found} (eu-west-3): active, nothing done to it yet: it may bill. {cancel(found, 'eu-west-3')}\n" \
        in result.output
    assert deployed.state(found, "eu-west-3") == "active"


def test_a_declined_plan_names_each_live_reservation_and_its_cancel_command(deployed: Deployed) -> None:
    hold = holding(deployed.world)

    result = teardown("--delete-all", answers="y\nno\n")

    assert result.exit_code == 1, result.output
    assert f"Reservations now:\n  {hold} (us-east-1): active, nothing done to it yet: it may bill. {cancel(hold)}\n" \
        in result.output


def answering(parsed: dict[str, Any]) -> Any:
    """A before-call handler: AWS answers ``parsed``, without the call being sent."""
    from botocore.awsrequest import AWSResponse

    return lambda **_: (AWSResponse("", 200, {}, None), parsed)


def test_no_enabled_region_stops_the_teardown(deployed: Deployed) -> None:
    deployed.on("before-call.ec2.DescribeRegions", answering({"Regions": []}))

    result = teardown("--delete-all", "--yes")

    stopped_before_destroy(deployed, result)
    assert "DescribeRegions listed no enabled region" in result.output


def absent_hold(deployed: Deployed, region: str, reservation: str = "cr-0123456789abcdef0") -> None:
    """A Hold in the state whose reservation AWS doesn't report."""
    request = {"name": {"S": "gone"}, "instance_type": {"S": "g5.xlarge"}, "instance_count": {"N": "1"},
               "region": {"S": region}, "request_candidates": {"S": "gone~1"}}
    boto3.client("dynamodb").put_item(TableName=deployed.world.table_name, Item={
        "pk": {"S": f"request#gone~1/g5.xlarge@{region}"}, "version": {"N": "1"}, "outstanding": {"S": "yes"},
        "hold": {"M": {"reservation_id": {"S": reservation}, "request": {"M": request},
                       "created_at": {"S": deployed.clock.now().isoformat()}}}})


def test_a_region_in_the_state_that_isnt_enabled_stops_the_teardown(deployed: Deployed) -> None:
    absent_hold(deployed, "ap-east-1")
    enabled = [{"RegionName": r} for r in ("us-east-1", "eu-west-3")]
    deployed.on("before-call.ec2.DescribeRegions", answering({"Regions": enabled}))

    result = teardown("--delete-all", "--yes")

    stopped_before_destroy(deployed, result)
    assert "This stack's state names reservations in ap-east-1, not an enabled region of this account" \
        in result.output


def test_a_reservation_in_a_state_the_scan_doesnt_know_is_live(deployed: Deployed) -> None:
    reservation = tagged("eu-west-3")
    asked: dict[str, Any] = {}
    deployed.on("provide-client-params.ec2.DescribeCapacityReservations",
                lambda params, **_: asked.update(filters=params.get("Filters", [])))

    def reported(parsed: dict[str, Any], **_: Any) -> None:  # as AWS would: in that state, filtered by it
        for found in parsed.get("CapacityReservations", []):
            if found["CapacityReservationId"] == reservation:
                found["State"] = "payment-pending"
        states = [f["Values"] for f in asked["filters"] if f["Name"] == "state"]
        parsed["CapacityReservations"] = [r for r in parsed.get("CapacityReservations", [])
                                          if not states or r["State"] in states[0]]

    deployed.on("after-call.ec2.DescribeCapacityReservations", reported)

    result = teardown("--keep", reservation, answers="y\nno\n")

    assert result.exit_code == 1, result.output
    assert f"  {reservation} eu-west-3, tag scan only: not in this stack's state: g5.xlarge × 2, euw3-az1, " \
        "Linux/UNIX, default tenancy, no placement group, payment-pending, " in result.output
    assert f"  {reservation} eu-west-3: leave alive\n" in result.output


def test_an_unreadable_requests_document_stops_before_anything_is_carried_out(deployed: Deployed) -> None:
    reservation = holding(deployed.world)
    for pk in ("config", "config#v9"):  # as the writer does, both in one transaction
        boto3.client("dynamodb").put_item(TableName=deployed.world.config_table_name, Item={
            "pk": {"S": pk}, "version": {"N": "9"}, "schema": {"N": "2"}, "doc": {"S": "not json"}})

    result = teardown("--delete-all", "--yes")

    stopped_before_destroy(deployed, result)
    assert "The Requests document can't be read (malformed JSON" in result.output
    assert deployed.state(reservation) == "active"


def test_a_destroy_that_failed_halfway_finishes_when_run_again(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_request_cli import alertx

    assert alertx("request", "add", "--name", "inference", "--candidate", "g5.xlarge:1:us-east-1").exit_code == 0
    monkeypatch.setenv("FAKE_APPLY_FAILURE", "1")

    failed = teardown("--yes")

    assert failed.exit_code == 1, failed.output
    assert "terraform destroy didn't finish. Re-run `alertx teardown` to finish.\n" in failed.output
    export = exported_to(Path.cwd())
    # What the failed destroy had removed already: its state holds the rest.
    boto3.client("scheduler").delete_schedule(GroupName="alertx", Name="alertx-cycle")
    boto3.client("lambda").delete_function(FunctionName="alertx-settings")
    dynamodb = boto3.client("dynamodb")
    dynamodb.delete_table(TableName=deployed.world.config_table_name)
    dynamodb.get_waiter("table_not_exists").wait(TableName=deployed.world.config_table_name, WaiterConfig={"Delay": 1})
    monkeypatch.setenv("FAKE_PLAN", destroy_plan(*DESTROYED[1:]))
    monkeypatch.delenv("FAKE_APPLY_FAILURE")

    again = teardown("--yes")

    assert again.exit_code == 0, again.output
    assert "Terraform: destroy 2 resources of stack alertx:\n  module.alertx.aws_dynamodb_table.state (alertx-state)\n" \
        "  module.alertx.aws_lambda_function.cycle (alertx-cycle)\n" in again.output
    assert f"The config table is gone: the export {export} (Requests version 1) written before stands, as written.\n" \
        in again.output
    assert not deployed.bucket_exists()


def intent(deployed: Deployed, key: str, token: str, region: str = "us-east-1") -> None:
    """A Probe intent on ``key``'s item: a Create sent whose answer was never saved."""
    request = {"name": {"S": "training"}, "instance_type": {"S": "g5.xlarge"}, "instance_count": {"N": "2"},
               "region": {"S": region}, "request_candidates": {"S": "training~1"}}
    boto3.client("dynamodb").put_item(TableName=deployed.world.table_name, Item={
        "pk": {"S": f"request#{key}"}, "version": {"N": "1"}, "outstanding": {"S": "yes"},
        "probe_intent": {"M": {"client_token": {"S": token}, "request": {"M": request}, "tags": {"M": {}}}}})


def test_a_probe_intents_reservation_is_found_by_its_client_token_and_named_by_its_request(deployed: Deployed) -> None:
    intent(deployed, "training~1/g5.xlarge@eu-west-3", "token-1", "eu-west-3")
    found = tagged("eu-west-3", **{"alertx:client-token": "token-1"})

    result = teardown("--delete-all", "--yes")

    assert result.exit_code == 0, result.output
    assert f"  {found} eu-west-3, Request training (Request id 1): g5.xlarge × 2" in result.output
    assert deployed.state(found, "eu-west-3") == "cancelled"


def test_a_probe_intent_with_no_reservation_is_looked_up_again_a_probe_frequency_later(deployed: Deployed) -> None:
    intent(deployed, "training~1/g5.xlarge@us-east-1", "token-2")

    result = teardown("--delete-all", "--yes")

    assert result.exit_code == 0, result.output
    assert 300 in deployed.clock.slept
    assert "Request training's interrupted Probe made no reservation (none tagged alertx:client-token=token-2 in " \
        "us-east-1).\n" in result.output


def every(minutes: int) -> None:
    """The schedule runs the Cycle every ``minutes``: the Probe frequency."""
    scheduler = boto3.client("scheduler")
    found = scheduler.get_schedule(GroupName="alertx", Name="alertx-cycle")
    scheduler.update_schedule(**{k: v for k, v in found.items() if k not in (
        "Arn", "CreationDate", "LastModificationDate", "ResponseMetadata")} | {
        "ScheduleExpression": f"rate({minutes} minutes)"})


def test_absence_is_looked_for_a_probe_frequency_apart_as_the_stack_runs_now(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    intent(deployed, "training~1/g5.xlarge@us-east-1", "token-7")
    crash_after(deployed, monkeypatch, "originals")  # saved at 5 minutes
    with pytest.raises(Crash):
        teardown("--yes")
    every(10)

    again = teardown(*died(deployed), "--delete-all", "--yes")

    assert again.exit_code == 0, again.output
    assert 600 in deployed.clock.slept and 300 not in deployed.clock.slept


def test_without_its_schedule_absence_is_looked_for_no_sooner_than_the_default(deployed: Deployed) -> None:
    intent(deployed, "training~1/g5.xlarge@us-east-1", "token-8")
    deployment(deployed, "d1")
    boto3.client("s3").put_object(Bucket=deployed.bucket, Key="alertx/teardown.json", Body=json.dumps({
        "version": 3, "deployment": {"id": "d1"}, "originals": {
            "schedule": "ENABLED", "concurrency": {"alertx-cycle": 1, "alertx-settings": None},
            "probe_seconds": 60}}).encode())
    boto3.client("scheduler").delete_schedule(GroupName="alertx", Name="alertx-cycle")

    result = teardown("--delete-all", "--yes")

    assert result.exit_code == 0, result.output
    assert 300 in deployed.clock.slept and 60 not in deployed.clock.slept


def test_a_reservation_with_a_probes_token_but_another_shape_is_not_its_creates(deployed: Deployed) -> None:
    intent(deployed, "training~1/g5.xlarge@eu-west-3", "token-3", "eu-west-3")
    other = str(boto3.client("ec2", region_name="eu-west-3").create_capacity_reservation(
        InstanceType="g5.xlarge", InstancePlatform="Linux/UNIX", AvailabilityZone="eu-west-3a", InstanceCount=1,
        TagSpecifications=[{"ResourceType": "capacity-reservation", "Tags": [
            {"Key": "alertx:stack", "Value": "alertx"}, {"Key": "alertx:client-token", "Value": "token-3"}]}],
    )["CapacityReservation"]["CapacityReservationId"])

    result = teardown("--delete-all", "--yes")

    assert result.exit_code == 0, result.output
    assert f"  {other} eu-west-3, tag scan only: not in this stack's state: g5.xlarge × 1" in result.output
    assert "Request training's interrupted Probe made no reservation" in result.output


def test_two_reservations_matching_one_probe_stop_the_teardown(deployed: Deployed) -> None:
    intent(deployed, "training~1/g5.xlarge@eu-west-3", "token-4", "eu-west-3")
    first = tagged("eu-west-3", **{"alertx:client-token": "token-4"})
    second = tagged("eu-west-3", **{"alertx:client-token": "token-4"})

    result = teardown("--delete-all", "--yes")

    stopped_before_destroy(deployed, result)
    assert "Several reservations match client token token-4: " in result.output
    assert first in result.output and second in result.output
    assert deployed.state(first, "eu-west-3") == deployed.state(second, "eu-west-3") == "active"


def test_a_client_token_alertx_didnt_make_is_never_a_filter(deployed: Deployed) -> None:
    intent(deployed, "training~1/g5.xlarge@us-east-1", "token-*")
    filters: list[Any] = []
    deployed.on("provide-client-params.ec2.DescribeCapacityReservations",
                lambda params, **_: filters.append(params.get("Filters")))

    result = teardown("--delete-all", "--yes")

    stopped_before_destroy(deployed, result)
    assert "Invalid client token 'token-*'" in result.output
    assert not any("token-*" in json.dumps(f) for f in filters)


def test_unmatched_probe_intents_share_one_wait_before_their_second_lookup(deployed: Deployed) -> None:
    for n in range(3):
        intent(deployed, f"training{n}~1/g5.xlarge@us-east-1", f"token-{n}")

    result = teardown("--delete-all", "--yes")

    assert result.exit_code == 0, result.output
    assert deployed.clock.slept.count(300) == 3  # one in each inventory: the plan's, the export's, and just before the apply
    assert result.output.count("interrupted Probe made no reservation") == 9


def test_a_pending_release_can_only_be_deleted(deployed: Deployed) -> None:
    found = tagged("us-east-1")
    request = {"name": {"S": "probe"}, "instance_type": {"S": "g5.xlarge"}, "instance_count": {"N": "2"},
               "region": {"S": "us-east-1"}, "request_candidates": {"S": "probe~1"}}
    boto3.client("dynamodb").put_item(TableName=deployed.world.table_name, Item={
        "pk": {"S": "request#probe~1/g5.xlarge@us-east-1"}, "version": {"N": "1"}, "outstanding": {"S": "yes"},
        "pending_release": {"M": {"reservation_id": {"S": found}, "request": {"M": request},
                                  "probed_at": {"S": deployed.clock.now().isoformat()}}}})

    result = teardown(answers="y\napply\n")

    assert result.exit_code == 0, result.output
    assert "delete (cancel it) or leave alive" not in result.output
    assert deployed.state(found) == "cancelled"


def test_each_reservation_is_asked_about_without_flags(deployed: Deployed) -> None:
    kept, deleted = tagged("us-east-1"), tagged("eu-west-3")

    result = teardown(answers="y\ndelete\nleave alive\napply\n")

    assert result.exit_code == 0, result.output
    assert result.output.count("delete (cancel it) or leave alive (it becomes yours)?") == 2
    assert (deployed.state(deleted, "eu-west-3"), deployed.state(kept)) == ("cancelled", "active")
    assert deployed.tags(kept) == {}


def test_terraform_is_checked_before_anything(deployed: Deployed, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "nowhere"))

    result = teardown("--yes")

    assert result.exit_code == 1 and "Terraform" in result.output, result.output
    assert deployed.schedule_state() == "ENABLED"


def test_a_stack_of_another_account_is_refused_before_anything_pauses(deployed: Deployed) -> None:
    record = stacks.records()[f"{deployed.account}/alertx"]
    stacks.forget(deployed.account, "alertx")
    stacks.save(record | {"account": "123456789012"})
    boto3.client("s3").put_object(Bucket=deployed.bucket, Key="alertx/stack.json",
                                  Body=json.dumps(record | {"account": "123456789012"}).encode())

    result = teardown("--yes")

    assert result.exit_code == 1, result.output
    assert "Stack alertx belongs to account 123456789012. Current account is 000000000000." in result.output
    assert deployed.schedule_state() == "ENABLED" and deployed.concurrency("alertx-settings") is None


def test_an_interrupt_before_apply_restores_the_stack(deployed: Deployed, monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupted(seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(deployed.clock, "sleep", interrupted)

    result = teardown("--yes")

    assert result.exit_code == 1, result.output
    assert "\nNothing changed; the stack runs again.\nRead back: the schedule ENABLED; " in result.output, result.output
    assert deployed.schedule_state() == "ENABLED" and deployed.concurrency("alertx-cycle") == 1


def test_a_reservation_aws_no_longer_reports_is_looked_up_twice_a_probe_frequency_apart(deployed: Deployed) -> None:
    request = {"name": {"S": "gone"}, "instance_type": {"S": "g5.xlarge"}, "instance_count": {"N": "1"},
               "region": {"S": "us-east-1"}, "request_candidates": {"S": "gone~1"}}
    boto3.client("dynamodb").put_item(TableName=deployed.world.table_name, Item={
        "pk": {"S": "request#gone~1/g5.xlarge@us-east-1"}, "version": {"N": "1"}, "outstanding": {"S": "yes"},
        "hold": {"M": {"reservation_id": {"S": "cr-0123456789abcdef0"}, "request": {"M": request},
                       "created_at": {"S": deployed.clock.now().isoformat()}}}})
    boto3.client("dynamodb").put_item(TableName=deployed.world.table_name, Item={  # a winner, not a reservation
        "pk": {"S": "candidates#history~1"}, "version": {"N": "1"}, "reservation_id": {"S": "cr-0fedcba9876543210"}})

    result = teardown("--yes")

    assert result.exit_code == 0, result.output
    assert "  cr-0123456789abcdef0 us-east-1: already absent, nothing to do\n" in result.output
    assert deployed.clock.slept.count(300) == 3  # one in each inventory: the plan's, the export's, and just before the apply
    assert "cr-0fedcba9876543210" not in result.output


def test_any_unexpected_error_stops_before_the_destroy_paused(deployed: Deployed) -> None:
    def broken(**_: Any) -> None:
        raise RuntimeError("something nobody expected")

    deployed.on("before-call.ec2.DescribeRegions", broken)

    result = teardown("--delete-all", "--yes")

    stopped_before_destroy(deployed, result)
    assert "Error: RuntimeError: something nobody expected\n" in result.output


def local_journal() -> Path:
    return Path(os.environ["XDG_CONFIG_HOME"]) / "alertx" / "teardown-000000000000-alertx.json"


def crash_on_delete(deployed: Deployed, key: str) -> None:
    """The CLI dies once, right after S3 deletes ``key`` (its last version, or itself)."""
    crashed: list[bool] = []

    def asked(params: dict[str, Any], context: dict[str, Any], **_: Any) -> None:
        keys = [o["Key"] for o in params.get("Delete", {}).get("Objects", [])] or [params.get("Key")]
        context["crash"] = key in keys and "apply -input=false deploy.tfplan" in deployed.terraform_calls()

    def deleted(context: dict[str, Any], **_: Any) -> None:
        if context.pop("crash", False) and not crashed:
            crashed.append(True)
            raise Crash(key)

    for call in ("DeleteObjects", "DeleteObject"):
        deployed.on(f"provide-client-params.s3.{call}", asked)
        deployed.on(f"after-call.s3.{call}", deleted)


def chosen_bucket(deployed: Deployed, name: str, *, versioned: bool = True) -> None:
    """The stack's state is in a bucket the admin chose (``--state-bucket name``), not the default;
    not ``versioned``: as a stack deployed before deploy required it."""
    s3 = boto3.client("s3")
    s3.create_bucket(Bucket=name)
    if versioned:
        s3.put_bucket_versioning(Bucket=name, VersioningConfiguration={"Status": "Enabled"})
    record = stacks.records()[f"{deployed.account}/alertx"] | {"bucket": name, "bucket_created": False}
    for key in ("terraform.tfvars.json", "terraform.tfstate"):
        s3.copy_object(Bucket=name, Key=f"alertx/{key}", CopySource={"Bucket": deployed.bucket, "Key": f"alertx/{key}"})
    s3.put_object(Bucket=name, Key="alertx/stack.json", Body=json.dumps(record).encode())
    stacks.save(record)
    delete_versions(s3, deployed.bucket, "alertx/")
    s3.delete_bucket(Bucket=deployed.bucket)
    deployed.bucket = name


@pytest.mark.parametrize("chosen", [False, True], ids=["the default bucket", "a bucket the admin chose"])
@pytest.mark.parametrize("key", ["alertx/terraform.tfstate", "alertx/teardown.lock", "alertx/teardown.json"],
                         ids=["the stack's other objects", "the lock", "the journal"])
def test_a_cleanup_cut_short_is_finished_from_another_machine(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str, chosen: bool
) -> None:
    if chosen:
        chosen_bucket(deployed, "my-alertx-state")
    crash_on_delete(deployed, key)
    with pytest.raises(Crash):
        teardown("--yes")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "another-laptop"))  # nothing of the stack on it

    again = teardown("--stack", "alertx", *(["--bucket", deployed.bucket] if chosen else []), *died(deployed), "--yes")

    assert again.exit_code == 0, again.output
    assert not deployed.bucket_exists() if not chosen else versions(deployed.bucket) == []


def test_a_cleanup_cut_short_after_the_stack_record_says_what_is_left(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    crash_on_delete(deployed, "alertx/stack.json")
    with pytest.raises(Crash):
        teardown("--yes")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "another-laptop"))

    again = teardown("--stack", "alertx", "--yes")

    assert again.exit_code == 1, again.output
    assert f"No stack alertx in account {deployed.account}: its state bucket {deployed.bucket} is there, without a " \
        "stack record (a deploy or teardown that stopped leaves it so)." in again.output
    assert f"aws s3api delete-bucket --bucket {deployed.bucket} --region us-east-1" in again.output
    assert versions(deployed.bucket) == []


@pytest.mark.parametrize("event", ["before-call.s3.ListObjectVersions", "before-send.s3.DeleteObjects"],
                         ids=["as it lists the stack's objects", "with its first delete in flight"])
def test_a_cleanup_that_stalls_while_another_teardown_finishes_and_a_deploy_follows_deletes_none_of_it(
    deployed: Deployed, event: str
) -> None:
    chosen_bucket(deployed, "chosen-state")
    s3 = boto3.client("s3")
    stalled: list[bool] = []

    def meanwhile(**_: Any) -> None:  # the first teardown stalls; the admin forces its lock, then deploys again
        if stalled or "apply -input=false deploy.tfplan" not in deployed.terraform_calls():
            return
        stalled.append(True)
        nonce = json.loads(s3.get_object(Bucket="chosen-state", Key="alertx/teardown.lock")["Body"].read())["nonce"]
        second = teardown("--force-unlock", nonce, "--yes")
        assert second.exit_code == 0, second.output
        again = CliRunner().invoke(main, ["deploy", "--name", "alertx", "--home-region", "us-east-1",
                                          "--state-bucket", "chosen-state", "--alert-email", "ops@example.org", "--yes"])
        assert again.exit_code == 0, (again.output, again.exception)
        s3.put_object(Bucket="chosen-state", Key="alertx/terraform.tfstate", Body=b"the new deployment's")

    deployed.on(event, meanwhile)

    first = teardown("--yes")

    assert stalled and first.exit_code == 1, first.output
    assert "Another teardown took over the lock s3://chosen-state/alertx/teardown.lock" in first.output
    assert {"alertx/stack.json", "alertx/terraform.tfstate", "alertx/terraform.tfvars.json"} <= set(deployed.keys())
    assert s3.get_object(Bucket="chosen-state", Key="alertx/terraform.tfstate")["Body"].read() == b"the new deployment's"


@pytest.mark.parametrize("chosen", [False, True], ids=["versioning suspended", "a chosen bucket never versioned"])
def test_a_bucket_without_versioning_enabled_keeps_the_stacks_objects_and_says_how_to_delete_each(
    deployed: Deployed, chosen: bool
) -> None:
    s3 = boto3.client("s3")
    if chosen:
        chosen_bucket(deployed, "legacy-state", versioned=False)
    else:
        s3.put_bucket_versioning(Bucket=deployed.bucket, VersioningConfiguration={"Status": "Suspended"})
        s3.put_object(Bucket=deployed.bucket, Key="alertx/terraform.tfstate", Body=b"{}")  # a null version
    left = [(v["Key"], v["VersionId"]) for v in s3.list_object_versions(Bucket=deployed.bucket)["Versions"]]

    result = teardown("--yes")

    assert result.exit_code == 0, result.output
    assert f"State bucket: delete only this run's lock and journal; keep s3://{deployed.bucket}/alertx/ and the " \
        "bucket: its versioning isn't enabled" in result.output
    assert f"The state bucket {deployed.bucket} doesn't have versioning enabled" in result.output
    for key, version in left:  # each to inspect, then to delete
        assert kept_lines(deployed.bucket, key, version) in result.output
    assert deployed.bucket_exists()
    assert sorted((v["Key"], v["VersionId"]) for v in s3.list_object_versions(Bucket=deployed.bucket)["Versions"]) \
        == sorted(left)  # the lock and the journal only are gone
    assert (f"aws s3api delete-bucket --bucket {deployed.bucket} --region us-east-1" in result.output) is not chosen
    assert stacks.records() == {}


def test_a_journal_written_once_the_lock_is_let_go_of_in_an_unversioned_bucket_is_kept(deployed: Deployed) -> None:
    chosen_bucket(deployed, "legacy-state", versioned=False)
    s3 = boto3.client("s3")
    theirs = json.dumps({"another": "teardown's"}).encode()

    def asked(params: dict[str, Any], context: dict[str, Any], **_: Any) -> None:
        context["lock"] = params["Key"] == "alertx/teardown.lock" and "state list" in deployed.terraform_calls()

    def next_teardown(context: dict[str, Any], **_: Any) -> None:  # takes the lock let go of, and journals
        if context.pop("lock", False):
            s3.put_object(Bucket="legacy-state", Key="alertx/teardown.json", Body=theirs)

    deployed.on("provide-client-params.s3.DeleteObject", asked)
    deployed.on("after-call.s3.DeleteObject", next_teardown)

    result = teardown("--yes")

    assert result.exit_code == 1, result.output
    assert "s3://legacy-state/alertx/teardown.json changed: another teardown of this stack is running" in result.output
    assert s3.get_object(Bucket="legacy-state", Key="alertx/teardown.json")["Body"].read() == theirs


def test_a_bucket_other_than_this_machines_record_names_is_refused_before_anything(deployed: Deployed) -> None:
    boto3.client("s3").create_bucket(Bucket="some-other-bucket")

    result = teardown("--bucket", "some-other-bucket", "--yes")

    assert result.exit_code == 1, result.output
    assert f"This machine records stack alertx in the state bucket {deployed.bucket}, not some-other-bucket." \
        in result.output
    assert deployed.schedule_state() == "ENABLED" and deployed.concurrency("alertx-cycle") == 1
    assert versions("some-other-bucket") == [] and "alertx/teardown.lock" not in deployed.keys()


def test_a_bucket_made_again_after_a_teardown_elsewhere_is_kept_by_the_old_machines_record(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    here = os.environ["XDG_CONFIG_HOME"]
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "another-laptop"))
    elsewhere = teardown("--stack", "alertx", "--yes")
    assert elsewhere.exit_code == 0 and not deployed.bucket_exists(), elsewhere.output
    monkeypatch.setenv("XDG_CONFIG_HOME", here)  # this machine's record still names the bucket it made
    assert stacks.records()[f"{deployed.account}/alertx"]["bucket_created"] is True
    s3 = boto3.client("s3")
    s3.create_bucket(Bucket=deployed.bucket)  # someone made it again, for something else
    s3.put_object(Bucket=deployed.bucket, Key="alertx/terraform.tfstate", Body=b"theirs")

    result = teardown("--stack", "alertx", "--yes")

    assert result.exit_code == 0, result.output
    assert deployed.bucket_exists()
    assert versions(deployed.bucket) == ["alertx/terraform.tfstate"]  # this run's lock and journal only are gone
    assert f"no stack record in it names stack alertx, so neither s3://{deployed.bucket}/alertx/ nor the bucket is " \
        "this run's to delete" in result.output
    # Each version this run knows it kept, with its commands: to inspect it, and to delete it only
    # once it is verified yours.
    assert kept_lines(deployed.bucket, "alertx/terraform.tfstate", "null") in result.output
    assert "after you verify it's yours" in result.output
    assert f"aws s3api delete-bucket --bucket {deployed.bucket} --region us-east-1" in result.output
    assert stacks.records() == {}


def test_a_kept_version_whose_key_has_a_space_is_named_by_a_command_the_shell_runs_as_is(deployed: Deployed) -> None:
    s3 = boto3.client("s3")
    s3.put_bucket_versioning(Bucket=deployed.bucket, VersioningConfiguration={"Status": "Suspended"})
    s3.put_object(Bucket=deployed.bucket, Key="alertx/my notes.txt", Body=b"mine")

    result = teardown("--yes")

    assert result.exit_code == 0, result.output
    lines = [line for line in result.output.splitlines() if "my notes" in line]
    assert lines == [f"  aws s3api list-object-versions --bucket {deployed.bucket} --prefix 'alertx/my notes.txt' "
                     "--query \"[Versions,DeleteMarkers][] | [?VersionId=='null']\"",
                     f"  aws s3api delete-object --bucket {deployed.bucket} --key 'alertx/my notes.txt' --version-id null"]
    assert shlex.split(lines[0])[5:7] == ["--prefix", "alertx/my notes.txt"]
    assert shlex.split(lines[1])[5:] == ["--key", "alertx/my notes.txt", "--version-id", "null"]


def created(bucket: str) -> datetime:
    [found] = [b["CreationDate"] for b in boto3.client("s3").list_buckets()["Buckets"] if b["Name"] == bucket]
    return found  # type: ignore[no-any-return]


@pytest.mark.real_waits  # a second of real time, for the emulator's clock to date the new bucket later
def test_a_bucket_made_again_after_the_lock_is_let_go_of_is_never_deleted(deployed: Deployed) -> None:
    s3 = boto3.client("s3")
    first = created(deployed.bucket)
    replaced: list[bool] = []

    def meanwhile(params: dict[str, Any], **_: Any) -> None:  # an overlapping cleanup removes the bucket; it is made again
        if params.get("MaxKeys") != 1 or replaced:  # the emptiness check, after the lock is let go of
            return
        replaced.append(True)
        delete_versions(s3, deployed.bucket, "alertx/")
        s3.delete_bucket(Bucket=deployed.bucket)
        time.sleep(1.1)  # S3 dates a bucket to the second
        s3.create_bucket(Bucket=deployed.bucket)

    deployed.on("provide-client-params.s3.ListObjectVersions", meanwhile)

    result = teardown("--yes")

    assert replaced and result.exit_code == 0, result.output
    assert deployed.bucket_exists() and created(deployed.bucket) > first
    assert f"The state bucket {deployed.bucket} stays: it isn't the one this run listed under its lock" in result.output
    assert f"aws s3api delete-bucket --bucket {deployed.bucket} --region us-east-1" in result.output
    assert "Deleted the state bucket" not in result.output


def test_a_bucket_whose_creation_date_cant_be_read_again_is_never_deleted(deployed: Deployed) -> None:
    calls: list[bool] = []

    def listing(**_: Any) -> None:  # the read under the lock answers; the one before DeleteBucket is denied
        calls.append(True)
        if len(calls) > 1:
            denied()

    deployed.on("before-call.s3.ListBuckets", listing)

    result = teardown("--yes")

    assert len(calls) == 2 and result.exit_code == 0, result.output
    assert deployed.bucket_exists() and deployed.keys() == []
    assert f"The state bucket {deployed.bucket} stays" in result.output
    assert f"aws s3api delete-bucket --bucket {deployed.bucket} --region us-east-1" in result.output


def test_a_stack_in_a_bucket_the_admin_chose_is_torn_down_from_another_machine_with_bucket(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    chosen_bucket(deployed, "my-alertx-state")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "another-laptop"))

    unfound = teardown("--stack", "alertx", "--yes")
    found = teardown("--stack", "alertx", "--bucket", "my-alertx-state", "--yes")

    assert unfound.exit_code == 1 and "No stack alertx" in unfound.output, unfound.output
    assert "--bucket" in unfound.output
    assert found.exit_code == 0, found.output
    assert versions("my-alertx-state") == []


def test_a_local_journal_whose_bucket_copy_is_gone_before_the_destroy_is_ignored(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = holding(deployed.world)
    crash_after(deployed, monkeypatch, "decisions")
    with pytest.raises(Crash):
        teardown("--keep", kept, "--yes")
    unlock = died(deployed)
    delete_versions(boto3.client("s3"), deployed.bucket, "alertx/teardown.json")  # finished elsewhere
    assert local_journal().exists()

    result = teardown(*unlock, answers="y\n")  # no answer to the reservation's question

    assert result.exit_code == 1, result.output
    assert "Resuming" not in result.output
    assert "delete (cancel it) or leave alive" in result.output  # the local copy's decision isn't a default
    # Its originals went with it: what it finds now, fenced, is all it can restore.
    assert "\nNothing changed; the stack is restored as it was.\nRead back: the schedule DISABLED; " in result.output, \
        result.output
    assert deployed.state(kept) == "active"
    assert not any(call.startswith("apply") for call in deployed.terraform_calls())


def deployment(deployed: Deployed, id_: str) -> None:
    """The stack record names the deployment ``id_``, as a deploy publishes it."""
    record = stacks.records()[f"{deployed.account}/alertx"] | {"deployment_id": id_}
    stacks.save(record)
    boto3.client("s3").put_object(Bucket=deployed.bucket, Key="alertx/stack.json", Body=json.dumps(record).encode())


def test_a_journal_of_an_earlier_deployment_keeps_only_its_originals(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = holding(deployed.world)
    deployment(deployed, "first")
    crash_after(deployed, monkeypatch, "decisions")
    with pytest.raises(Crash):
        teardown("--keep", kept, "--yes")
    deployment(deployed, "second")  # redeployed since (the deploy would have refused: someone removed the lock)

    again = teardown(*died(deployed), "--yes", answers="delete\n")

    assert again.exit_code == 0, again.output
    assert "The teardown journal is an earlier deployment's: its settings, decisions, baselines and export are " \
        "dropped.\n" \
        in again.output
    assert again.output.count("delete (cancel it) or leave alive") == 1
    assert deployed.state(kept) == "cancelled"


def test_a_decline_after_a_redeploy_restores_the_new_deployments_settings(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    deployment(deployed, "first")
    crash_after(deployed, monkeypatch, "originals")
    with pytest.raises(Crash):
        teardown("--yes")
    boto3.client("lambda").put_function_concurrency(FunctionName="alertx-cycle", ReservedConcurrentExecutions=5)
    deployment(deployed, "second")

    again = teardown(*died(deployed), answers="y\nno\n")

    assert again.exit_code == 1, again.output
    assert "The teardown journal is an earlier deployment's: its settings, decisions, baselines and export are " \
        "dropped.\n" in again.output
    assert "Nothing changed; the stack runs again.\nRead back: the schedule ENABLED; alertx-cycle reserved " \
        "concurrency 5; alertx-settings unreserved.\n" in again.output
    assert deployed.concurrency("alertx-cycle") == 5


def test_a_decline_restores_only_this_stacks_lambdas(deployed: Deployed) -> None:
    code = io.BytesIO()
    with zipfile.ZipFile(code, "w") as archive:
        archive.writestr("h.py", "def h(event, context):\n    return None\n")
    boto3.client("lambda").create_function(
        FunctionName="unrelated", Runtime="python3.13", Handler="h.h", Code={"ZipFile": code.getvalue()},
        Role=boto3.client("iam").get_role(RoleName="alertx")["Role"]["Arn"])
    deployment(deployed, "d1")  # the journal is this deployment's: its originals are what is restored
    boto3.client("s3").put_object(Bucket=deployed.bucket, Key="alertx/teardown.json", Body=json.dumps({
        "version": 3, "deployment": {"id": "d1"}, "originals": {
            "schedule": "ENABLED", "concurrency": {"alertx-cycle": 3, "alertx-settings": None, "unrelated": 7},
            "probe_seconds": 300}}).encode())
    writes: list[str] = []
    for call in ("PutFunctionConcurrency", "DeleteFunctionConcurrency"):
        deployed.on(f"provide-client-params.lambda.{call}", lambda params, **_: writes.append(params["FunctionName"]))

    result = teardown(answers="y\nno\n")

    assert result.exit_code == 1, result.output
    assert "earlier deployment's" not in result.output
    assert set(writes) == {"alertx-cycle", "alertx-settings"}
    assert "Nothing changed; the stack runs again.\nRead back: the schedule ENABLED; alertx-cycle reserved concurrency " \
        "3; alertx-settings unreserved.\n" in result.output
    assert deployed.concurrency("alertx-cycle") == 3


def test_a_decline_whose_read_back_fails_still_names_each_live_reservation(deployed: Deployed) -> None:
    hold = holding(deployed.world)
    restored: list[bool] = []
    deployed.on("after-call.lambda.DeleteFunctionConcurrency", lambda **_: restored.append(True))
    deployed.on("before-call.lambda.GetFunctionConcurrency", lambda **_: throttled() if restored else None)

    result = teardown(answers="y\ndelete\nno\n")

    assert restored and result.exit_code == 1, result.output
    assert "The stack's settings were set back, but couldn't be read back (" in result.output
    assert "whether it runs again is unverified. Re-run `alertx teardown`" in result.output
    assert f"Reservations now:\n  {hold} (us-east-1): active, nothing done to it yet: it may bill. {cancel(hold)}\n" \
        in result.output


def test_a_fence_that_doesnt_hold_on_a_rerun_names_the_reservations_decided_on(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    hold = holding(deployed.world)
    crash_after(deployed, monkeypatch, "decisions")
    with pytest.raises(Crash):
        teardown("--delete-all", "--yes")
    boto3.client("lambda").put_function_concurrency(FunctionName="alertx-cycle", ReservedConcurrentExecutions=1)
    deployed.on("before-call.lambda.PutFunctionConcurrency", ignored)  # the re-fence never takes

    result = teardown(*died(deployed), "--delete-all", "--yes")

    assert result.exit_code == 1, result.output
    assert "The fence isn't in place: alertx-cycle reads reserved concurrency 1." in result.output
    assert f"Reservations now:\n  {hold} (us-east-1): " in result.output and cancel(hold) in result.output


def test_a_decline_after_a_destroy_started_keeps_the_stack_paused_and_says_what_it_read(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    dynamodb = boto3.client("dynamodb")  # a first deploy that never made the config table: nothing to export
    dynamodb.delete_table(TableName=deployed.world.config_table_name)
    dynamodb.get_waiter("table_not_exists").wait(TableName=deployed.world.config_table_name, WaiterConfig={"Delay": 1})
    monkeypatch.setenv("FAKE_APPLY_FAILURE", "1")
    assert teardown("--yes").exit_code == 1  # approved, with no reservation and nothing exported
    monkeypatch.delenv("FAKE_APPLY_FAILURE")
    boto3.client("lambda").delete_function(FunctionName="alertx-settings")  # what the failed destroy removed

    again = teardown(answers="y\nno\n")

    assert again.exit_code == 1, again.output
    assert "The teardown already started: the stack stays paused. Read back: the schedule DISABLED; alertx-cycle " \
        "reserved concurrency 0; alertx-settings gone. Re-run `alertx teardown` to finish.\n" in again.output
    assert deployed.schedule_state() == "DISABLED" and deployed.concurrency("alertx-cycle") == 0


def test_a_first_plan_declined_on_a_stack_missing_a_resource_keeps_it_paused(deployed: Deployed) -> None:
    boto3.client("lambda").delete_function(FunctionName="alertx-settings")

    result = teardown(answers="y\nno\n")

    assert result.exit_code == 1, result.output
    assert "Not all of the stack is there (Lambda alertx-settings, Lambda alias alertx-settings:live): a destroy may " \
        "have started, so the stack stays paused. Read back: the schedule DISABLED; alertx-cycle reserved concurrency " \
        "0; alertx-settings gone." in result.output
    assert deployed.schedule_state() == "DISABLED"


def test_a_first_plan_declined_on_a_stack_missing_its_live_alias_keeps_it_paused(deployed: Deployed) -> None:
    boto3.client("lambda").delete_alias(FunctionName="alertx-settings", Name="live")

    result = teardown(answers="y\nno\n")

    assert result.exit_code == 1, result.output
    assert "Not all of the stack is there (Lambda alias alertx-settings:live): a destroy may have started, so the " \
        "stack stays paused." in result.output
    assert deployed.schedule_state() == "DISABLED" and deployed.concurrency("alertx-cycle") == 0


def test_a_first_plan_declined_on_a_stack_deployed_without_an_alert_email_restores_it(deployed: Deployed) -> None:
    sns = boto3.client("sns")  # its topic, without the email subscription (a pending one can't be unsubscribed)
    sns.delete_topic(TopicArn=deployed.world.topic_arn)
    sns.create_topic(Name="alertx-alerts")

    result = teardown(answers="y\nno\n")

    assert result.exit_code == 1, result.output
    assert "Nothing changed; the stack runs again." in result.output  # the module makes it only with an alert email
    assert deployed.schedule_state() == "ENABLED"


def test_a_first_plan_declined_on_a_stack_it_cant_wholly_read_keeps_it_paused(deployed: Deployed) -> None:
    deployed.on("before-call.iam.GetRolePolicy", lambda **_: denied())

    result = teardown(answers="y\nno\n")

    assert result.exit_code == 1, result.output
    assert "Not all of the stack is there (IAM policy alertx-cycle/cycle (unreadable: AccessDenied), " in result.output
    assert deployed.schedule_state() == "DISABLED" and deployed.concurrency("alertx-cycle") == 0


def test_a_local_journal_past_the_destroy_is_ignored_while_the_bucket_exists(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    crash_after(deployed, monkeypatch, "bucket deleted")
    with pytest.raises(Crash):
        teardown("--yes")
    assert local_journal().exists()
    s3 = boto3.client("s3")  # the same name deployed again, with new tables
    s3.create_bucket(Bucket=deployed.bucket)
    record = stacks.records()[f"{deployed.account}/alertx"]
    s3.put_object(Bucket=deployed.bucket, Key="alertx/stack.json", Body=json.dumps(record).encode())
    dynamodb = boto3.client("dynamodb")
    for table in (deployed.world.table_name, deployed.world.config_table_name):
        dynamodb.get_waiter("table_not_exists").wait(TableName=table, WaiterConfig={"Delay": 1})
        dynamodb.create_table(TableName=table, BillingMode="PAY_PER_REQUEST",
                              AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
                              KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}])
    (deployed.log.parent / "terraform-calls.destroyed").unlink()  # its state holds the new deployment

    result = teardown(answers="y\n")  # no apply

    assert result.exit_code == 1, result.output
    assert "Resuming" not in result.output
    # Its Lambdas and schedule are gone: never restored as if it were whole.
    assert "Not all of the stack is there (IAM role alertx-cycle, " in result.output
    assert "Lambda alertx-cycle, Lambda alertx-settings, invoke config of alertx-cycle, Lambda alias " \
        "alertx-settings:live, alarm alertx-cycle-errors, schedule group alertx, schedule alertx/alertx-cycle, " \
        "email subscription intent unknown: no readable saved settings)" \
        in result.output
    assert deployed.bucket_exists()


def test_a_rerun_hands_over_again_a_kept_reservation_that_carries_the_stacks_tag_again(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = holding(deployed.world)
    boto3.client("ec2").create_tags(Resources=[kept], Tags=[{"Key": "team", "Value": "gpu"}])
    crash_after(deployed, monkeypatch, "exported")
    with pytest.raises(Crash):
        teardown("--keep", kept, "--yes")
    boto3.client("ec2").create_tags(Resources=[kept], Tags=[{"Key": "alertx:stack", "Value": "alertx"},
                                                            {"Key": "team", "Value": "cpu"}])
    writes: list[str] = []
    deployed.on("before-call.ec2.DeleteTags", lambda **_: writes.append("DeleteTags"))

    again = teardown(*died(deployed), "--yes")

    stopped_before_destroy(deployed, again)  # checked against the first run's baseline, not this one's
    assert f"{kept}: your tags or groups aren't as they were before AleRTX's tags were removed" in again.output
    assert writes == ["DeleteTags"] and deployed.tags(kept) == {"team": "cpu"}


def not_found(deployed: Deployed, reservation: str, times: int, after: str) -> None:
    """Once the call ``after`` was made, the next ``times`` describes of ``reservation`` answer NotFound."""
    from botocore.exceptions import ClientError

    armed: list[int] = []
    deployed.on(f"after-call.ec2.{after}", lambda **_: armed.append(times))

    def asked(params: dict[str, Any], context: dict[str, Any], **_: Any) -> None:
        if armed and armed[-1] > 0 and params.get("CapacityReservationIds") == [reservation]:
            armed[-1] -= 1
            context["not found"] = True

    def answer(context: dict[str, Any], **_: Any) -> None:
        if context.get("not found"):
            raise ClientError({"Error": {"Code": "InvalidCapacityReservationId.NotFound", "Message": "gone"}},
                              "DescribeCapacityReservations")

    deployed.on("provide-client-params.ec2.DescribeCapacityReservations", asked)
    deployed.on("before-call.ec2.DescribeCapacityReservations", answer)


def test_one_not_found_after_a_cancel_is_not_cancelled(deployed: Deployed) -> None:
    reservation = holding(deployed.world)
    deployed.on("before-call.ec2.CancelCapacityReservation", ignored)
    not_found(deployed, reservation, 1, after="CancelCapacityReservation")

    result = teardown("--delete-all", "--yes")

    stopped_before_destroy(deployed, result)
    assert f"{reservation}: cancelled." not in result.output
    assert f"Error: {reservation} was cancelled but AWS still reports it active." in result.output


def test_a_reservation_that_expires_instead_is_reported_expired(deployed: Deployed) -> None:
    reservation = holding(deployed.world)
    deployed.on("before-call.ec2.CancelCapacityReservation", ignored)
    cancelled: list[bool] = []
    deployed.on("after-call.ec2.CancelCapacityReservation", lambda **_: cancelled.append(True))

    def expired(parsed: dict[str, Any], **_: Any) -> None:
        for found in parsed.get("CapacityReservations", []):
            if cancelled and found["CapacityReservationId"] == reservation:
                found["State"] = "expired"

    deployed.on("after-call.ec2.DescribeCapacityReservations", expired)

    result = teardown("--delete-all", "--yes")

    assert result.exit_code == 0, result.output
    assert f"{reservation}: expired: AWS ended it, not this cancel.\n" in result.output
    assert f"{reservation}: cancelled." not in result.output


def test_a_reservation_gone_after_a_cancel_is_gone_only_on_two_reads(deployed: Deployed) -> None:
    reservation = holding(deployed.world)
    deployed.on("before-call.ec2.CancelCapacityReservation", ignored)
    not_found(deployed, reservation, 100, after="CancelCapacityReservation")
    cancelled: list[bool] = []
    deployed.on("after-call.ec2.CancelCapacityReservation", lambda **_: cancelled.append(True))

    def unlisted(parsed: dict[str, Any], **_: Any) -> None:  # nor does the tag scan list it
        if cancelled:
            parsed["CapacityReservations"] = [r for r in parsed.get("CapacityReservations", [])
                                              if r["CapacityReservationId"] != reservation]

    deployed.on("after-call.ec2.DescribeCapacityReservations", unlisted)

    result = teardown("--delete-all", "--yes")

    assert result.exit_code == 0, result.output
    assert f"{reservation}: gone: AWS no longer reports it.\n" in result.output


def test_a_kept_reservation_another_stack_took_is_not_handed_over(deployed: Deployed) -> None:
    reservation = holding(deployed.world)

    def retagged(**_: Any) -> None:  # another stack's now, after the plan
        boto3.client("ec2").create_tags(Resources=[reservation], Tags=[{"Key": "alertx:stack", "Value": "other"}])

    deployed.on("provide-client-params.s3.PutObject",
                lambda params, **_: retagged() if b'"decisions"' in params["Body"] else None)

    result = teardown("--keep", reservation, "--yes")

    stopped_before_destroy(deployed, result)
    assert f"{reservation} no longer carries alertx:stack=alertx: not handed over." in result.output
    assert deployed.tags(reservation)["alertx:stack"] == "other"
    assert deployed.tags(reservation)["ManagedBy"] == "AleRTX"


def test_a_handover_checks_the_baseline_saved_before_it_wrote(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    reservation = holding(deployed.world)
    ec2 = boto3.client("ec2")
    ec2.create_tags(Resources=[reservation], Tags=[{"Key": "team", "Value": "gpu"}])
    crashed: list[bool] = []

    def crash(**_: Any) -> None:
        if not crashed:
            crashed.append(True)
            raise Crash("after DeleteTags")

    deployed.on("after-call.ec2.DeleteTags", crash)
    with pytest.raises(Crash):
        teardown("--keep", reservation, "--yes")
    ec2.delete_tags(Resources=[reservation], Tags=[{"Key": "team"}])  # lost before the handover was verified

    again = teardown(*died(deployed), "--yes")

    stopped_before_destroy(deployed, again)
    assert f"{reservation}: your tags or groups aren't as they were before AleRTX's tags were removed" in again.output


def test_a_handover_is_certified_only_by_a_live_describe(deployed: Deployed) -> None:
    reservation = holding(deployed.world)
    deployed.on("before-call.ec2.DeleteTags", ignored)
    not_found(deployed, reservation, 1, after="DeleteTags")

    result = teardown("--keep", reservation, "--yes")

    stopped_before_destroy(deployed, result)
    assert f"{reservation}: handed over" not in result.output


def test_the_docs_name_only_flags_the_commands_have() -> None:
    import re

    from alertx.cli import deploy
    from alertx.cli.teardown import teardown_command

    flags = {o for command in (teardown_command, deploy) for p in command.params for o in p.opts}
    root = Path(__file__).parents[1]
    docs = (root / "docs/teardown.md").read_text().split("## Teardown", 1)[1]
    docs += (root / "docs/history/v2-cli-commands.md").read_text().split("`alertx teardown`", 1)[1].split("\n## ", 1)[0]
    docs = re.sub(r"```.*?```|`aws [^`]*`", "", docs, flags=re.DOTALL)  # the AWS CLI's own flags
    assert set(re.findall(r"(?<![\w-])--[a-z][a-z-]*", docs)) - flags == set()


def test_a_cancelled_reservation_that_reads_live_again_stops_the_destroy(deployed: Deployed) -> None:
    reservation = holding(deployed.world)
    reads: list[bool] = []
    deployed.on("after-call.ec2.CancelCapacityReservation", lambda **_: reads.append(True))

    def live_again(parsed: dict[str, Any], **_: Any) -> None:  # after the cancel's two reads
        if reads:
            reads.append(True)
        for found in parsed.get("CapacityReservations", []):
            if len(reads) > 3 and found["CapacityReservationId"] == reservation:
                found["State"] = "active"

    deployed.on("after-call.ec2.DescribeCapacityReservations", live_again)

    result = teardown("--delete-all", "--yes")

    stopped_before_destroy(deployed, result)
    assert f"Live reservations not as this run left them: {reservation} (us-east-1): active again, after it read " \
        f"cancelled. Re-run `alertx teardown` to decide on {reservation}." in result.output
    assert f"  {reservation} (us-east-1): read cancelled, but reads active now: it may bill. {cancel(reservation)}\n" \
        in result.output  # the latest read wins


def test_an_untouched_reservation_that_takes_the_stacks_tag_stops_the_destroy(deployed: Deployed) -> None:
    untagged = holding(deployed.world)
    boto3.client("ec2").delete_tags(Resources=[untagged], Tags=[{"Key": "alertx:stack"}])

    def tagged_now(params: dict[str, Any], **_: Any) -> None:  # after the plan
        if b'"decisions"' in params["Body"]:
            boto3.client("ec2").create_tags(Resources=[untagged], Tags=[{"Key": "alertx:stack", "Value": "alertx"}])

    deployed.on("provide-client-params.s3.PutObject", tagged_now)

    result = teardown("--delete-all", "--yes")

    stopped_before_destroy(deployed, result)
    assert f"{untagged} (us-east-1): carries alertx:stack=alertx now. Re-run `alertx teardown` to decide on " \
        f"{untagged}." in result.output
    assert deployed.state(untagged) == "active"


def test_a_probe_intents_create_that_lost_the_stacks_tag_is_found_and_disclosed(deployed: Deployed) -> None:
    from test_request_cli import alertx

    intent(deployed, "training~1/g5.xlarge@eu-west-3", "token-5", "eu-west-3")
    found = tagged("eu-west-3", **{"alertx:client-token": "token-5"})
    boto3.client("ec2", region_name="eu-west-3").delete_tags(Resources=[found], Tags=[{"Key": "alertx:stack"}])
    added = alertx("request", "add", "--name", "training", "--candidate", "g5.xlarge:2:eu-west-3", "--yes")
    assert added.exit_code == 0, added.output

    result = teardown("--delete-all", "--yes")

    assert result.exit_code == 0, result.output
    assert f"  {found} eu-west-3, Request training (Request id 1): g5.xlarge × 2" in result.output
    assert f"  {found} eu-west-3: doesn't carry alertx:stack=alertx: not this stack's, left untouched" in result.output
    assert f"Still billing:\n  {found} (eu-west-3): left untouched: it doesn't carry alertx:stack=alertx. If it is " \
        f"yours, to stop its charges: {cancel(found, 'eu-west-3')}\n" in result.output
    assert deployed.state(found, "eu-west-3") == "active"
    assert backup.load(exported_to(Path.cwd()).read_text())["requests"] == []  # not exported to make it again


def test_a_destroy_of_another_stacks_resource_at_this_modules_address_is_refused(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_PLAN", destroy_plan(*DESTROYED, before={
        "module.alertx.aws_dynamodb_table.config": {"name": "alertx-dev-config"}}))

    result = teardown("--yes")

    stopped_before_destroy(deployed, result)
    assert "The destroy plan does more than delete this stack's resources: module.alertx.aws_dynamodb_table.config " \
        "(delete of {\"name\": \"alertx-dev-config\"}, not stack alertx's)." in result.output


SUBSCRIPTION = "module.alertx.aws_sns_topic_subscription.alert_email[0]"
INVOKE_CONFIG = "module.alertx.aws_lambda_function_event_invoke_config.cycle"
EMAIL = {"arn": "arn:aws:sns:us-east-1:000000000000:alertx-alerts:1111", "protocol": "email",
         "endpoint": "admin@example.com", "topic_arn": "arn:aws:sns:us-east-1:000000000000:alertx-alerts"}
INVOKE = {"function_name": "alertx-cycle", "qualifier": "", "region": "us-east-1"}


@pytest.mark.parametrize(("address", "before"), [
    ("module.alertx.aws_dynamodb_table.config",
     {"name": "alertx-config", "arn": "arn:aws:dynamodb:eu-west-3:000000000000:table/alertx-config"}),
    ("module.alertx.aws_dynamodb_table.config", {"name": "alertx-config"}),
    ("module.alertx.aws_dynamodb_table.config", NAMED["module.alertx.aws_dynamodb_table.config"] | {
        "region": "eu-west-3"}),
    (SUBSCRIPTION, EMAIL | {"protocol": "https", "endpoint": "https://example.com/hook"}),
    (SUBSCRIPTION, EMAIL | {"topic_arn": "arn:aws:sns:us-east-1:000000000000:other-alerts",
                            "arn": "arn:aws:sns:us-east-1:000000000000:other-alerts:2222"}),
    (INVOKE_CONFIG, INVOKE | {"qualifier": "live"}),
], ids=["a table of its name in another region", "no ARN", "another region by its region attribute",
        "another protocol on its topic", "an email subscription to another topic", "another qualifier"])
def test_a_destroy_of_a_resource_not_physically_this_stacks_is_refused(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch, address: str, before: dict[str, Any]
) -> None:
    alert_email(deployed)
    monkeypatch.setenv("FAKE_PLAN", destroy_plan(*DESTROYED, address, before={address: before}))

    result = teardown("--yes")

    stopped_before_destroy(deployed, result)
    assert f"The destroy plan does more than delete this stack's resources: {address} (delete of " in result.output


def alert_email(deployed: Deployed) -> None:
    """The settings a deploy saved: its alert email among them."""
    boto3.client("s3").put_object(Bucket=deployed.bucket, Key="alertx/terraform.tfvars.json", Body=json.dumps(
        {"name": "alertx", "home_region": "us-east-1", "alert_email": "admin@example.com"}).encode())


def test_the_subscription_and_invoke_config_this_stack_made_are_destroyed_by_their_identity(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    alert_email(deployed)
    monkeypatch.setenv("FAKE_PLAN", destroy_plan(*DESTROYED, SUBSCRIPTION, INVOKE_CONFIG,
                                                 before={SUBSCRIPTION: EMAIL, INVOKE_CONFIG: INVOKE}))

    result = teardown("--yes")

    assert result.exit_code == 0, result.output
    assert f"  {SUBSCRIPTION} (arn:aws:sns:us-east-1:000000000000:alertx-alerts:1111, email to admin@example.com)\n" \
        in result.output
    assert f"  {INVOKE_CONFIG} (alertx-cycle)\n" in result.output


@pytest.mark.parametrize("saved", [None, "admin@example.com"], ids=["a first deploy that failed", "a changed email"])
def test_the_email_subscription_a_failed_deploy_left_is_destroyed_whatever_its_address(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch, saved: str | None
) -> None:
    if saved is None:
        partly_deployed(deployed)  # its apply made the subscription, then failed: no settings were saved
    else:
        alert_email(deployed)  # the old address saved; the failed apply had replaced the subscription
    monkeypatch.setenv("FAKE_PLAN", destroy_plan(*DESTROYED, SUBSCRIPTION, before={
        SUBSCRIPTION: EMAIL | {"endpoint": "new@example.com"}}))

    result = teardown("--yes")

    assert result.exit_code == 0, result.output
    assert f"  {SUBSCRIPTION} (arn:aws:sns:us-east-1:000000000000:alertx-alerts:1111, email to new@example.com)\n" \
        in result.output
    assert not deployed.bucket_exists()


def test_a_region_only_a_candidates_state_names_must_be_enabled(deployed: Deployed) -> None:
    boto3.client("dynamodb").put_item(TableName=deployed.world.table_name, Item={
        "pk": {"S": "request#training~1/g5.xlarge@ap-east-1"}, "version": {"N": "1"}})
    enabled = [{"RegionName": r} for r in ("us-east-1", "eu-west-3")]
    deployed.on("before-call.ec2.DescribeRegions", answering({"Regions": enabled}))

    result = teardown("--delete-all", "--yes")

    stopped_before_destroy(deployed, result)
    assert "This stack's state names reservations in ap-east-1, not an enabled region of this account" in result.output


def test_a_stop_before_any_decision_names_each_live_reservation_and_its_cancel_command(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    hold = holding(deployed.world)
    monkeypatch.setenv("FAKE_PLAN_FAILURE", "1")

    result = teardown("--delete-all", "--yes")

    stopped_before_destroy(deployed, result)
    assert f"Reservations now:\n  {hold} (us-east-1): active, nothing done to it yet: it may bill. {cancel(hold)}\n" \
        in result.output


def test_two_recoveries_of_one_dead_teardown_cannot_both_take_its_lock(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    from alertx.cli import bucket
    from alertx.cli import teardown as module

    s3 = boto3.client("s3")
    s3.put_object(Bucket=deployed.bucket, Key="alertx/teardown.lock", Body=json.dumps(LOCK).encode())
    stack = stacks.resolve_stack(boto3.Session(), "alertx", None, None, deployed=True)
    reads = module.TeardownReads(boto3.Session(), stack.region)
    first, second = module.Lock(stack, module.SystemClock(), reads), module.Lock(stack, module.SystemClock(), reads)
    real = bucket.put_if
    seen: list[bool] = []

    def interleaved(s3_: Any, bucket_: str, key: str, body: bytes, etag: str | None) -> str:
        if etag is not None and not seen:  # second's takeover: both read the dead teardown's lock before either took it
            seen.append(True)
            first.acquire(LOCK["nonce"])
        return real(s3_, bucket_, key, body, etag)

    monkeypatch.setattr(bucket, "put_if", interleaved)
    with pytest.raises(click.ClickException, match="changed while it was taken over: another teardown holds it"):
        second.acquire(LOCK["nonce"])
    monkeypatch.setattr(bucket, "put_if", real)

    assert first.taken and first.held() and not second.taken
    assert json.loads(s3.get_object(Bucket=deployed.bucket, Key="alertx/teardown.lock")["Body"].read())["nonce"] \
        == first.nonce
    second.release()
    first.release()
    assert "alertx/teardown.lock" not in deployed.keys()


def taken_over_after(deployed: Deployed, event: str) -> list[str]:
    """Another teardown takes the lock over (``--force-unlock``) right after the first ``event``;
    each mutating call this run sends is listed."""
    sent: list[str] = []

    def took(**_: Any) -> None:
        if not any(e == event for e in sent[:-1]):
            boto3.client("s3").put_object(Bucket=deployed.bucket, Key="alertx/teardown.lock",
                                          Body=json.dumps(LOCK).encode())

    for call in ("ec2.CancelCapacityReservation", "ec2.DeleteTags", "lambda.PutFunctionConcurrency",
                 "lambda.DeleteFunctionConcurrency", "scheduler.UpdateSchedule"):
        deployed.on(f"before-call.{call}", lambda call=call, **_: sent.append(call))
    deployed.on(f"after-call.{event}", took)
    return sent


def test_a_teardown_whose_lock_was_taken_over_cancels_nothing_more(deployed: Deployed) -> None:
    first, second = tagged("eu-west-3"), tagged("eu-west-3")
    sent = taken_over_after(deployed, "ec2.CancelCapacityReservation")

    result = teardown("--delete-all", "--yes")

    assert result.exit_code == 1, result.output
    assert "Another teardown took over the lock" in result.output
    assert sent.count("ec2.CancelCapacityReservation") == 1
    assert sorted([deployed.state(first, "eu-west-3"), deployed.state(second, "eu-west-3")]) == ["active", "cancelled"]


def test_a_cancel_a_taken_over_teardown_never_sent_leaves_nothing_to_settle(deployed: Deployed) -> None:
    first, second = tagged("eu-west-3"), tagged("eu-west-3")
    taken_over_after(deployed, "ec2.CancelCapacityReservation")
    assert teardown("--delete-all", "--yes").exit_code == 1

    again = teardown("--force-unlock", LOCK["nonce"], "--delete-all", "--yes")

    assert again.exit_code == 0, again.output
    assert "An earlier teardown was cancelling" not in again.output
    assert [deployed.state(first, "eu-west-3"), deployed.state(second, "eu-west-3")] == ["cancelled", "cancelled"]


def test_a_cancel_in_flight_as_another_teardown_takes_over_is_settled_before_any_handover(deployed: Deployed) -> None:
    hold = holding(deployed.world)
    successor: list[Result] = []
    stalled: list[bool] = []

    def in_flight(**_: Any) -> None:  # the first teardown's Cancel is sent; meanwhile the admin forces its lock
        if stalled:
            return
        stalled.append(True)
        nonce = json.loads(boto3.client("s3").get_object(Bucket=deployed.bucket, Key="alertx/teardown.lock")["Body"]
                           .read())["nonce"]
        successor.append(teardown("--force-unlock", nonce, "--keep", hold, "--yes"))

    deployed.on("before-send.ec2.CancelCapacityReservation", in_flight)

    first = teardown("--delete-all", "--yes")

    [second] = successor
    assert second.exit_code == 1, second.output
    assert f"An earlier teardown was cancelling {hold} (us-east-1), and it still reads active: that Cancel may yet " \
        f"land, so {hold} can only be deleted, and isn't handed over." in second.output
    assert "handed over: it is yours now" not in second.output
    assert f"{cancel(hold)}" in second.output
    assert deployed.tags(hold)["alertx:stack"] == "alertx"  # nothing of a Handover was done
    assert deployed.state(hold) == "cancelled"
    assert first.exit_code == 1 and "Another teardown took over the lock" in first.output, first.output

    third = teardown(*died(deployed), "--yes")

    assert third.exit_code == 0, third.output
    assert not deployed.bucket_exists()


@pytest.mark.parametrize("held", [True, False], ids=["ownership kept", "ownership lost"])
@pytest.mark.parametrize("action", ["cancel", "delete tags"])
def test_a_pending_call_is_recorded_before_the_ownership_check_and_cleared_when_it_is_lost(
    action: str, held: bool
) -> None:
    from alertx.cli.gate import Doubt, Gate

    trace: list[str] = []

    class Reads:
        def reservation(self, region: str, id_: str, ec2: Any) -> dict[str, Any]:
            trace.append("tag read")
            return {"State": "active", "Tags": [{"Key": "alertx:stack", "Value": "alertx"}]}

    def lock_etag_now() -> str:
        trace.append("check_held")
        return "mine" if held else "another's"

    gate = Gate(Reads(), None, "alertx", "s3://b/alertx/teardown.lock", "mine", lock_etag_now,  # type: ignore[arg-type]
                lambda id_, region, action: trace.append(f"pending {action} {id_}"), lambda: trace.append("cleared"),
                None, None, None)  # type: ignore[arg-type]
    send = gate.before_cancel if action == "cancel" else gate.before_handover

    if held:
        send("cr-1", "us-east-1", None)
    else:
        with pytest.raises(Doubt):
            send("cr-1", "us-east-1", None)

    assert trace == [f"pending {action} cr-1", "check_held", *(["tag read"] if held else ["cleared"])]


def test_a_teardown_whose_lock_was_taken_over_hands_over_nothing_more(deployed: Deployed) -> None:
    first, second = tagged("eu-west-3"), tagged("eu-west-3")
    sent = taken_over_after(deployed, "ec2.DeleteTags")

    result = teardown("--keep", first, "--keep", second, "--yes")

    assert result.exit_code == 1, result.output
    assert "Another teardown took over the lock" in result.output
    assert sent.count("ec2.DeleteTags") == 1
    assert sorted("alertx:stack" in deployed.tags(r, "eu-west-3") for r in (first, second)) == [False, True]


def test_a_declined_teardown_whose_lock_was_taken_over_restores_nothing_more(deployed: Deployed) -> None:
    sent = taken_over_after(deployed, "lambda.DeleteFunctionConcurrency")  # the restore's first write but one

    result = teardown(answers="y\nno\n")

    assert result.exit_code == 1, result.output
    assert "The stack's settings couldn't all be set back (Another teardown took over the lock" in result.output
    assert sent.count("lambda.DeleteFunctionConcurrency") == 1
    assert sent.count("scheduler.UpdateSchedule") == 1  # the fence's: the schedule isn't set running again
    assert deployed.schedule_state() == "DISABLED"


def test_a_handed_over_reservation_that_ends_since_is_reported_not_called_yours(deployed: Deployed) -> None:
    kept = holding(deployed.world)
    listed: list[bool] = []

    def ended_meanwhile(**_: Any) -> None:  # a Cancel nobody waited for lands after the Handover
        listed.append(True)
        if len(listed) == 2:
            boto3.client("ec2").cancel_capacity_reservation(CapacityReservationId=kept)

    deployed.on("before-call.ec2.DescribeRegions", ended_meanwhile)

    result = teardown("--keep", kept, "--yes")

    stopped_before_destroy(deployed, result)
    assert f"{kept} (us-east-1): reads cancelled since it was handed over" in result.output
    assert f"  {kept} (us-east-1): handed over, but reads cancelled now: it ended, and no longer bills." \
        in result.output
    assert "it is yours now" not in result.output


def test_a_teardown_whose_lock_was_taken_over_fences_nothing_more(deployed: Deployed) -> None:
    sent = taken_over_after(deployed, "scheduler.UpdateSchedule")

    result = teardown("--yes")

    assert result.exit_code == 1, result.output
    assert "Another teardown took over the lock" in result.output
    assert sent == ["scheduler.UpdateSchedule"]


def test_a_release_leaves_a_lock_another_teardown_took_over(deployed: Deployed) -> None:
    from alertx.cli import teardown as module

    s3 = boto3.client("s3")
    stack = stacks.resolve_stack(boto3.Session(), "alertx", None, None, deployed=True)
    mine = module.Lock(stack, module.SystemClock(), module.TeardownReads(boto3.Session(), stack.region))
    mine.acquire(None)
    s3.put_object(Bucket=deployed.bucket, Key="alertx/teardown.lock", Body=json.dumps(LOCK).encode())  # forced

    mine.release()

    assert json.loads(s3.get_object(Bucket=deployed.bucket, Key="alertx/teardown.lock")["Body"].read()) == LOCK


def lost_answer(deployed: Deployed, key: str) -> list[bool]:
    """The first PutObject of ``key`` is made, but its answer is lost: the connection closes."""
    from botocore.exceptions import ConnectionClosedError

    lost: list[bool] = []

    def asked(params: dict[str, Any], context: dict[str, Any], **_: Any) -> None:
        if params["Key"] == key and not lost:
            context["lose"] = True

    def answered(context: dict[str, Any], **_: Any) -> None:
        if context.pop("lose", False):
            lost.append(True)
            raise ConnectionClosedError(endpoint_url="https://s3.amazonaws.com")

    deployed.on("provide-client-params.s3.PutObject", asked)
    deployed.on("after-call.s3.PutObject", answered)
    return lost


def test_a_lock_taken_whose_answer_was_lost_is_recognised_and_let_go_of(deployed: Deployed) -> None:
    lost = lost_answer(deployed, "alertx/teardown.lock")

    result = teardown("--yes")

    assert lost and result.exit_code == 0, result.output
    assert not deployed.bucket_exists()


def test_a_lock_whose_answer_was_lost_and_cant_be_read_back_is_named_with_its_nonce(deployed: Deployed) -> None:
    lost = lost_answer(deployed, "alertx/teardown.lock")
    deployed.on("before-call.s3.GetObject", lambda **_: throttled() if lost else None)

    result = teardown("--yes")

    assert result.exit_code == 1, result.output
    nonce = json.loads(boto3.client("s3").get_object(Bucket=deployed.bucket, Key="alertx/teardown.lock")["Body"]
                       .read())["nonce"]
    assert f"The teardown lock s3://{deployed.bucket}/alertx/teardown.lock may be this run's (nonce {nonce}): its " \
        "answer was lost, and it can't be read back (" in result.output
    assert f"re-run with `--force-unlock {nonce}`." in result.output
    assert deployed.schedule_state() == "ENABLED"


def retried_into_a_conflict(deployed: Deployed, key: str, nth: int) -> list[bool]:
    """The ``nth`` PutObject of ``key`` is made, and the SDK's retry of it meets its own write: a
    412 is what comes back."""
    from botocore.exceptions import ClientError

    puts: list[bool] = []
    retried: list[bool] = []

    def asked(params: dict[str, Any], context: dict[str, Any], **_: Any) -> None:
        if params["Key"] == key:
            puts.append(True)
            context["retried"] = len(puts) == nth

    def answered(context: dict[str, Any], **_: Any) -> None:
        if context.pop("retried", False):
            retried.append(True)
            raise ClientError({"Error": {"Code": "PreconditionFailed", "Message": "At least one of the pre-conditions "
                               "you specified did not hold"}, "ResponseMetadata": {"HTTPStatusCode": 412}}, "PutObject")

    deployed.on("provide-client-params.s3.PutObject", asked)
    deployed.on("after-call.s3.PutObject", answered)
    return retried


@pytest.mark.parametrize("taken_over", [False, True], ids=["a new lock", "a takeover"])
def test_a_lock_put_whose_retry_meets_its_own_write_is_this_runs(deployed: Deployed, taken_over: bool) -> None:
    if taken_over:
        boto3.client("s3").put_object(Bucket=deployed.bucket, Key="alertx/teardown.lock",
                                      Body=json.dumps(LOCK).encode())
    retried = retried_into_a_conflict(deployed, "alertx/teardown.lock", 2 if taken_over else 1)

    result = teardown("--yes", *(["--force-unlock", LOCK["nonce"]] if taken_over else []))

    assert retried and result.exit_code == 0, result.output
    assert not deployed.bucket_exists()


def test_a_failure_right_after_the_lock_is_taken_lets_go_of_it(deployed: Deployed) -> None:
    deployed.on("before-call.s3.HeadObject", throttled)  # the deploy lock's lookup

    result = teardown("--yes")

    assert result.exit_code == 1, result.output
    assert "alertx/teardown.lock" not in deployed.keys()
    assert deployed.schedule_state() == "ENABLED"


def test_one_read_of_an_ended_reservation_doesnt_spare_its_cancel(deployed: Deployed) -> None:
    reservation = holding(deployed.world)
    reads: list[bool] = []

    def expired_once(parsed: dict[str, Any], params: dict[str, Any] | None = None, **_: Any) -> None:
        if (deployed.journal() or {}).get("decisions") and not reads:
            for found in parsed.get("CapacityReservations", []):
                if found["CapacityReservationId"] == reservation:
                    reads.append(True)
                    found["State"] = "expired"

    deployed.on("after-call.ec2.DescribeCapacityReservations", expired_once)

    result = teardown("--delete-all", "--yes")

    assert result.exit_code == 0, result.output
    assert reads and f"{reservation}: cancelled.\n" in result.output
    assert deployed.state(reservation) == "cancelled"


def test_a_kept_reservation_that_ended_is_reported_so_not_handed_over(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = holding(deployed.world)
    on_record(monkeypatch, "decisions", lambda: boto3.client("ec2").cancel_capacity_reservation(
        CapacityReservationId=kept))

    result = teardown("--keep", kept, "--yes")

    assert result.exit_code == 0, result.output
    assert f"{kept}: already cancelled: nothing to hand over.\n" in result.output
    assert "handed over" not in result.output.split("nothing to hand over.")[1]
    assert "Still billing" not in result.output


def test_an_export_gone_before_the_destroy_applies_stops_it(deployed: Deployed, monkeypatch: pytest.MonkeyPatch) -> None:
    on_record(monkeypatch, "exported", lambda: exported_to(Path.cwd()).unlink())

    result = teardown("--yes")

    stopped_before_destroy(deployed, result)
    assert "isn't as it was exported (gone, or other bytes): re-run `alertx teardown` to export again." in result.output


@pytest.mark.parametrize("journal", [
    {"step": "destroyed"},
    {"version": 3, "deployment": {}, "decisions": {"cr-1": {"action": "delete"}}},
    {"version": 3, "deployment": {}, "export": {"path": "x.yaml"}},
    {"version": 3, "deployment": {}, "export": {"path": "x.yaml", "digest": "0", "version": 1}},
    {"version": 3, "deployment": {}, "originals": {"schedule": "ENABLED", "concurrency": {}, "probe_seconds": 0}},
], ids=["no version", "a decision without its region", "an export without its digest",
        "an export without what it left out", "no wait between Probes"])
def test_a_malformed_journal_is_refused_before_anything(deployed: Deployed, journal: dict[str, Any]) -> None:
    boto3.client("s3").put_object(Bucket=deployed.bucket, Key="alertx/teardown.json", Body=json.dumps(journal).encode())

    result = teardown("--yes")

    assert result.exit_code == 1, result.output
    assert "The teardown journal is malformed, or another AleRTX version's" in result.output
    assert "set the schedule's state and each Lambda's reserved concurrency back by hand, as its `originals` say, " \
        "before you remove it" in result.output.replace("\n", " ")
    assert deployed.schedule_state() == "ENABLED" and deployed.bucket_exists()
    assert "alertx/teardown.lock" not in deployed.keys()


@pytest.mark.parametrize(("other", "said"), [
    ("other", "belongs to stack other: untouched; its Request was left out because that reservation stays alive."),
    (None, "was left untouched: it doesn't carry alertx:stack=alertx, so whose it is isn't known; its Request was "
           "left out because that reservation stays alive. If it is yours, cancel it"),
], ids=["another stack's", "uncertain"])
def test_a_request_left_out_for_a_reservation_not_handed_over_says_why(
    deployed: Deployed, other: str | None, said: str
) -> None:
    hold = holding(deployed.world)
    ec2 = boto3.client("ec2")
    if other is None:
        ec2.delete_tags(Resources=[hold], Tags=[{"Key": "alertx:stack"}])
    else:
        ec2.create_tags(Resources=[hold], Tags=[{"Key": "alertx:stack", "Value": other}])
    exported: list[dict[str, Any] | None] = []
    deployed.on("after-call.ec2.DescribeRegions", lambda **_: exported.append((deployed.journal() or {}).get("export")))

    result = teardown("--delete-all", "--yes")

    assert result.exit_code == 0, result.output
    assert f"Left out of the export: training. Its reservation {hold} {said}" in result.output
    assert "is now yours" not in result.output
    assert deployed.state(hold) == "active"
    [left_out] = [e for e in exported if e is not None][-1]["left_out"]
    assert left_out["disposition"] == ("another stack's" if other else "uncertain")


def test_an_earlier_versions_journal_is_refused_its_exclusions_unknown(deployed: Deployed) -> None:
    untagged = holding(deployed.world)  # what its export left out, which that version didn't record
    boto3.client("ec2").delete_tags(Resources=[untagged], Tags=[{"Key": "alertx:stack"}])
    deployment(deployed, "d1")
    boto3.client("s3").put_object(Bucket=deployed.bucket, Key="alertx/teardown.json", Body=json.dumps({
        "version": 2, "deployment": {"id": "d1"}, "originals": {
            "schedule": "ENABLED", "concurrency": {"alertx-cycle": 1, "alertx-settings": None}, "probe_seconds": 300},
        "decisions": {}, "export": {"path": str(Path.cwd() / "first.yaml"), "digest": "0", "version": 1}}).encode())

    result = teardown("--yes")

    assert result.exit_code == 1, result.output
    assert f"The teardown journal s3://{deployed.bucket}/alertx/teardown.json is an earlier AleRTX version's " \
        "(journal version 2): what its export left out isn't known." in result.output
    assert "Finish this teardown with the AleRTX version that started it" in result.output
    assert not any(call.startswith("apply") for call in deployed.terraform_calls())
    assert not list(Path.cwd().glob("alertx-requests-alertx-*.yaml"))
    assert deployed.state(untagged) == "active"


def test_a_journal_says_nothing_of_what_is_done_the_stack_is_destroyed_first(deployed: Deployed) -> None:
    hold = holding(deployed.world)
    deployment(deployed, "d1")
    boto3.client("s3").put_object(Bucket=deployed.bucket, Key="alertx/teardown.json", Body=json.dumps({
        "version": 3, "deployment": {"id": "d1"}, "export": {"path": "/nowhere.yaml", "digest": "0", "version": 1,
                                                             "left_out": []},
        "decisions": {hold: {"region": "us-east-1", "action": "leave alive", "owners": []}}}).encode())

    result = teardown("--delete-all", "--yes")

    assert result.exit_code == 0, result.output
    assert f"  {hold} us-east-1: leave alive (an earlier run's decision)\n" in result.output  # a default
    assert "apply -input=false deploy.tfplan" in deployed.terraform_calls()
    assert deployed.state(hold) == "active" and "alertx:stack" not in deployed.tags(hold)
    assert not deployed.bucket_exists()


def test_a_kept_requests_exclusion_holds_across_runs_once_its_tags_are_gone(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_request_cli import alertx

    intent(deployed, "training~1/g5.xlarge@eu-west-3", "token-6", "eu-west-3")
    kept = tagged("eu-west-3", **{"alertx:client-token": "token-6"})
    added = alertx("request", "add", "--name", "training", "--candidate", "g5.xlarge:2:eu-west-3", "--yes")
    assert added.exit_code == 0, added.output
    made = appears_after_approval(deployed, lambda: tagged("us-east-1"))
    assert teardown("--keep", kept, "--yes").exit_code == 1  # the new one stops it, after the handover
    [late] = made

    again = teardown("--keep", kept, "--delete-all", "--yes")

    assert again.exit_code == 0, again.output
    assert deployed.state(late) == "cancelled" and deployed.state(kept, "eu-west-3") == "active"
    exports = sorted(Path.cwd().glob("alertx-requests-alertx-*.yaml"))
    assert exports and all(backup.load(e.read_text())["requests"] == [] for e in exports)
    assert f"Left out of the export: training. Its reservation {kept} is now yours." in again.output


def test_an_export_gone_once_a_destroy_removed_the_config_table_stops_until_export_lost(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_request_cli import alertx

    assert alertx("request", "add", "--name", "inference", "--candidate", "g5.xlarge:1:us-east-1").exit_code == 0
    monkeypatch.setenv("FAKE_APPLY_FAILURE", "1")
    assert teardown("--yes").exit_code == 1
    monkeypatch.delenv("FAKE_APPLY_FAILURE")
    dynamodb = boto3.client("dynamodb")  # the destroy got as far as the config table
    dynamodb.delete_table(TableName=deployed.world.config_table_name)
    dynamodb.get_waiter("table_not_exists").wait(TableName=deployed.world.config_table_name, WaiterConfig={"Delay": 1})
    export = exported_to(Path.cwd())
    digest = __import__("hashlib").sha256(export.read_bytes()).hexdigest()
    export.unlink()

    applied = deployed.terraform_calls().count("apply -input=false deploy.tfplan")

    stuck = teardown("--yes")

    assert stuck.exit_code == 1, stuck.output
    assert deployed.terraform_calls().count("apply -input=false deploy.tfplan") == applied
    assert f"The export {export} (SHA-256 {digest}) is gone and the config table was destroyed: its Requests can't " \
        "be exported again. Restore the file, or re-run with `--export-lost` to finish without it." in stuck.output

    declined = teardown("--yes", "--export-lost", answers="destroy\n")

    assert declined.exit_code == 1 and deployed.bucket_exists(), declined.output

    lost = teardown("--yes", "--export-lost", answers="destroy without export\n")

    assert lost.exit_code == 0, lost.output
    assert not deployed.bucket_exists()


def test_an_earlier_export_gone_during_the_final_plan_stops_the_destroy(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_request_cli import alertx

    assert alertx("request", "add", "--name", "inference", "--candidate", "g5.xlarge:1:us-east-1").exit_code == 0
    monkeypatch.setenv("FAKE_APPLY_FAILURE", "1")
    assert teardown("--yes").exit_code == 1
    monkeypatch.delenv("FAKE_APPLY_FAILURE")
    dynamodb = boto3.client("dynamodb")  # the destroy got as far as the config table
    dynamodb.delete_table(TableName=deployed.world.config_table_name)
    dynamodb.get_waiter("table_not_exists").wait(TableName=deployed.world.config_table_name, WaiterConfig={"Delay": 1})
    export = exported_to(Path.cwd())
    applied = deployed.terraform_calls().count("apply -input=false deploy.tfplan")
    during_the_final_plan(monkeypatch, export.unlink)

    result = teardown("--yes")

    stopped_before_destroy_again(deployed, result, applied)
    assert f"The export {export} isn't as it was exported (gone, or other bytes)" in result.output


def during_the_last_inventory(deployed: Deployed, then: Any) -> None:
    """``then()`` runs once, as the inventory just before the apply starts: a run's third."""
    listed: list[bool] = []

    def listing(**_: Any) -> None:
        listed.append(True)
        if len(listed) == 3:
            then()

    deployed.on("before-call.ec2.DescribeRegions", listing)


def test_an_export_gone_during_the_last_inventory_stops_the_destroy(deployed: Deployed) -> None:
    from test_request_cli import alertx

    assert alertx("request", "add", "--name", "inference", "--candidate", "g5.xlarge:1:us-east-1").exit_code == 0
    during_the_last_inventory(deployed, lambda: exported_to(Path.cwd()).unlink())

    result = teardown("--yes")

    stopped_before_destroy(deployed, result)
    assert "isn't as it was exported (gone, or other bytes): re-run `alertx teardown` to export again." in result.output


def during_the_last_history_read(deployed: Deployed, then: Any) -> None:
    """``then()`` runs once, as the Requests history is scanned the last time before the apply:
    the second Scan of it after the last inventory starts."""
    listed: list[bool] = []
    scans: list[bool] = []

    def listing(**_: Any) -> None:
        listed.append(True)

    def scanning(params: dict[str, Any], **_: Any) -> None:
        if len(listed) >= 3 and "FilterExpression" in params and params["TableName"] == deployed.world.config_table_name:
            scans.append(True)
            if len(scans) == 2:
                then()

    deployed.on("before-call.ec2.DescribeRegions", listing)
    deployed.on("provide-client-params.dynamodb.Scan", scanning)


def test_an_export_gone_during_the_last_history_read_stops_the_destroy(deployed: Deployed) -> None:
    from test_request_cli import alertx

    assert alertx("request", "add", "--name", "training", "--candidate", "g5.xlarge:1:us-east-1").exit_code == 0
    gone: list[str] = []

    def removed() -> None:
        export = exported_to(Path.cwd())
        gone.append(export.read_text())
        export.unlink()

    during_the_last_history_read(deployed, removed)

    result = teardown("--yes")

    assert gone and "training" in gone[0]
    stopped_before_destroy(deployed, result)
    assert "isn't as it was exported (gone, or other bytes): re-run `alertx teardown` to export again." in result.output
    assert deployed.world.config_table_name in boto3.client("dynamodb").list_tables()["TableNames"]


def test_an_earlier_export_gone_during_the_last_inventory_stops_the_destroy(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_request_cli import alertx

    assert alertx("request", "add", "--name", "inference", "--candidate", "g5.xlarge:1:us-east-1").exit_code == 0
    monkeypatch.setenv("FAKE_APPLY_FAILURE", "1")
    assert teardown("--yes").exit_code == 1
    monkeypatch.delenv("FAKE_APPLY_FAILURE")
    dynamodb = boto3.client("dynamodb")  # the destroy got as far as the config table
    dynamodb.delete_table(TableName=deployed.world.config_table_name)
    dynamodb.get_waiter("table_not_exists").wait(TableName=deployed.world.config_table_name, WaiterConfig={"Delay": 1})
    export = exported_to(Path.cwd())
    applied = deployed.terraform_calls().count("apply -input=false deploy.tfplan")
    during_the_last_inventory(deployed, export.unlink)

    result = teardown("--yes")

    stopped_before_destroy_again(deployed, result, applied)
    assert f"The export {export} isn't as it was exported (gone, or other bytes)" in result.output


def test_a_reservation_made_during_the_final_plan_stops_the_destroy(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[str] = []
    during_the_final_plan(monkeypatch, lambda: made.append(tagged("eu-west-3")))

    result = teardown("--delete-all", "--yes")

    [late] = made
    stopped_before_destroy(deployed, result)
    assert f"{late} (eu-west-3): new since the plan" in result.output
    assert f"{cancel(late, 'eu-west-3')}" in result.output
    assert deployed.state(late, "eu-west-3") == "active"


def test_a_hold_whose_state_goes_during_the_final_plan_stops_the_destroy(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    untagged = holding(deployed.world)
    boto3.client("ec2").delete_tags(Resources=[untagged], Tags=[{"Key": "alertx:stack"}])
    during_the_final_plan(monkeypatch, lambda: boto3.client("dynamodb").delete_item(
        TableName=deployed.world.table_name, Key={"pk": {"S": "request#training~1/g4dn.xlarge@us-east-1"}}))

    result = teardown("--delete-all", "--yes")

    stopped_before_destroy(deployed, result)
    assert "The Requests to leave out of the export changed since it was written (now none)" in result.output
    assert deployed.state(untagged) == "active"


def test_once_a_destroy_removed_the_state_table_the_export_leaves_out_what_the_last_one_did(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    untagged = holding(deployed.world)
    boto3.client("ec2").delete_tags(Resources=[untagged], Tags=[{"Key": "alertx:stack"}])
    monkeypatch.setenv("FAKE_APPLY_FAILURE", "1")
    first = teardown("--yes")
    assert first.exit_code == 1 and "  Left out: training." in first.output, first.output
    monkeypatch.delenv("FAKE_APPLY_FAILURE")
    dynamodb = boto3.client("dynamodb")  # the destroy got as far as the state table
    dynamodb.delete_table(TableName=deployed.world.table_name)
    dynamodb.get_waiter("table_not_exists").wait(TableName=deployed.world.table_name, WaiterConfig={"Delay": 1})
    for export in Path.cwd().glob("alertx-requests-alertx-*.yaml"):
        export.rename(export.with_suffix(".first"))

    again = teardown("--yes")

    assert again.exit_code == 0, again.output
    assert backup.load(exported_to(Path.cwd()).read_text())["requests"] == []
    assert "  Left out: training, as the last export left it out: the state table that names its reservation is " \
        "gone." in again.output
    assert deployed.state(untagged) == "active"


def test_a_reservation_only_the_last_export_names_is_still_looked_up_and_disclosed(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    untagged = holding(deployed.world)
    boto3.client("ec2").delete_tags(Resources=[untagged], Tags=[{"Key": "alertx:stack"}])
    monkeypatch.setenv("FAKE_APPLY_FAILURE", "1")
    assert teardown("--yes").exit_code == 1
    monkeypatch.delenv("FAKE_APPLY_FAILURE")
    dynamodb = boto3.client("dynamodb")  # the destroy got as far as both tables
    for table in (deployed.world.table_name, deployed.world.config_table_name):
        dynamodb.delete_table(TableName=table)
        dynamodb.get_waiter("table_not_exists").wait(TableName=table, WaiterConfig={"Delay": 1})
    lookups: list[str] = []
    deployed.on("provide-client-params.ec2.DescribeCapacityReservations",
                lambda params, **_: lookups.extend(params.get("CapacityReservationIds", [])))

    again = teardown("--yes")

    assert again.exit_code == 0, again.output
    assert untagged in lookups  # by its ID: it supplies a lookup, never a decision
    assert f"  {untagged} us-east-1: doesn't carry alertx:stack=alertx: not this stack's, left untouched" in again.output
    assert f"Still billing:\n  {untagged} (us-east-1): left untouched" in again.output
    assert deployed.state(untagged) == "active"


def stopped_before_destroy_again(deployed: Deployed, result: Result, applied: int) -> None:
    """As stopped_before_destroy, on a re-run after ``applied`` applies."""
    assert result.exit_code == 1, result.output
    assert "Teardown stopped before terraform destroy. The stack stays paused." in result.output
    assert deployed.terraform_calls().count("apply -input=false deploy.tfplan") == applied
    assert deployed.bucket_exists()


def test_every_resource_the_module_declares_is_bound_to_its_stack_by_name() -> None:
    import re

    from alertx.cli import terraform

    stack = stacks.Stack(name="alertx", account="000000000000", region="us-east-1", bucket="b", bucket_created=True)
    declared = {f"module.alertx.{kind}.{name}" for source in (Path(__file__).parents[1] / "terraform").glob("*.tf")
                for kind, name in re.findall(r'^resource\s+"([^"]+)"\s+"([^"]+)"', source.read_text(), re.MULTILINE)}

    assert len(declared) > 15
    assert {a for a in declared if terraform.physical(a, stack) is None} == set()


def before_the_lock(deployed: Deployed, then: Any) -> None:
    """``then()`` runs once, as teardown sends the PutObject that takes its lock."""
    done: list[bool] = []

    def taking(params: dict[str, Any], **_: Any) -> None:
        if params["Key"] == "alertx/teardown.lock" and not done:
            done.append(True)
            then()

    deployed.on("provide-client-params.s3.PutObject", taking)


def make_table(name: str) -> None:
    dynamodb = boto3.client("dynamodb")
    dynamodb.create_table(TableName=name, BillingMode="PAY_PER_REQUEST",
                          AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
                          KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}])
    dynamodb.get_waiter("table_exists").wait(TableName=name, WaiterConfig={"Delay": 1})


def test_tables_are_found_only_once_the_lock_is_taken(deployed: Deployed) -> None:
    dynamodb = boto3.client("dynamodb")
    dynamodb.delete_table(TableName=deployed.world.config_table_name)  # the first apply hadn't made it yet
    dynamodb.get_waiter("table_not_exists").wait(TableName=deployed.world.config_table_name, WaiterConfig={"Delay": 1})

    def made_meanwhile() -> None:  # an apply finished between the identity question and the lock
        make_table(deployed.world.config_table_name)
        document(deployed, TRAINING, version=1)

    before_the_lock(deployed, made_meanwhile)

    result = teardown("--yes")

    assert result.exit_code == 0, result.output
    assert "Exported 1 Request (Requests version 1) to " in result.output
    assert [r["name"] for r in backup.load(exported_to(Path.cwd()).read_text())["requests"]] == ["training"]


def under_the_lock(deployed: Deployed, then: Any) -> None:
    """``then()`` runs once, as teardown reads the stack record a second time: under its lock."""
    reads: list[bool] = []

    def reading(params: dict[str, Any], **_: Any) -> None:
        if params["Key"] == "alertx/stack.json":
            reads.append(True)
            if len(reads) == 2:
                then()

    deployed.on("provide-client-params.s3.GetObject", reading)


def denied() -> None:
    from botocore.exceptions import ClientError

    raise ClientError({"Error": {"Code": "AccessDenied", "Message": "Access Denied"},
                       "ResponseMetadata": {"HTTPStatusCode": 403}}, "GetObject")


def test_a_stack_record_denied_under_the_lock_stops_before_anything(deployed: Deployed) -> None:
    under_the_lock(deployed, denied)

    result = teardown("--yes")

    assert result.exit_code == 1, result.output
    assert f"The stack record s3://{deployed.bucket}/alertx/stack.json can't be read under the lock (access " \
        "denied)" in result.output
    assert deployed.schedule_state() == "ENABLED" and deployed.concurrency("alertx-cycle") == 1
    assert not any(call.startswith("apply") for call in deployed.terraform_calls())
    assert deployed.bucket_exists() and "alertx/teardown.lock" not in deployed.keys()


def test_a_stack_record_gone_under_the_lock_stops_before_anything(deployed: Deployed) -> None:
    under_the_lock(deployed, lambda: boto3.client("s3").delete_object(Bucket=deployed.bucket, Key="alertx/stack.json"))

    result = teardown("--yes")

    assert result.exit_code == 1, result.output
    assert f"The stack record s3://{deployed.bucket}/alertx/stack.json was there when this run started, and is gone " \
        "now" in result.output
    assert deployed.schedule_state() == "ENABLED" and deployed.concurrency("alertx-cycle") == 1
    assert not any(call.startswith("apply") for call in deployed.terraform_calls())


def test_a_stack_record_of_another_region_under_the_lock_stops_before_anything(deployed: Deployed) -> None:
    record = stacks.records()[f"{deployed.account}/alertx"] | {"region": "eu-west-3"}
    under_the_lock(deployed, lambda: boto3.client("s3").put_object(
        Bucket=deployed.bucket, Key="alertx/stack.json", Body=json.dumps(record).encode()))

    result = teardown("--yes")

    assert result.exit_code == 1, result.output
    assert "The stack record names the region eu-west-3 now, not us-east-1, which this run confirmed" in result.output
    assert deployed.schedule_state() == "ENABLED" and deployed.concurrency("alertx-cycle") == 1


def during_the_final_plan(monkeypatch: pytest.MonkeyPatch, then: Any) -> None:
    """``then()`` runs once, as teardown inspects the destroy plan it applies (its second)."""
    from alertx.cli import terraform

    real, seen = terraform.Staged.destroyed, []

    def inspected(staged: Any) -> list[str]:
        found = real(staged)
        seen.append(True)
        if len(seen) == 2:
            then()
        return found

    monkeypatch.setattr(terraform.Staged, "destroyed", inspected)


def test_a_table_made_after_the_plan_stops_the_destroy(deployed: Deployed, monkeypatch: pytest.MonkeyPatch) -> None:
    dynamodb = boto3.client("dynamodb")
    dynamodb.delete_table(TableName=deployed.world.config_table_name)
    dynamodb.get_waiter("table_not_exists").wait(TableName=deployed.world.config_table_name, WaiterConfig={"Delay": 1})

    def made_meanwhile() -> None:
        make_table(deployed.world.config_table_name)
        document(deployed, TRAINING, version=1)

    during_the_final_plan(monkeypatch, made_meanwhile)

    result = teardown("--yes")

    stopped_before_destroy(deployed, result)
    assert f"The table {deployed.world.config_table_name} isn't the one this run planned with (none then, one now): " \
        "re-run `alertx teardown`." in result.output


def table_stays_deleting(deployed: Deployed, monkeypatch: pytest.MonkeyPatch,
                         each_read: Callable[[], None] = lambda: None) -> list[bool]:
    """The destroy leaves the tables alone, and after its apply every read finds a table DELETING:
    the destroy started its delete, AWS never finishes. Returns the reads after the apply; past
    ``READS_AFTER_APPLY`` the test fails, whichever clock teardown is on."""
    monkeypatch.setenv("FAKE_DESTROY", json.dumps({"functions": ["alertx-cycle", "alertx-settings"],
                                                   "schedules": ["alertx/alertx-cycle"]}))
    reads: list[bool] = []

    def deleting(parsed: dict[str, Any], **_: Any) -> None:
        if "apply -input=false deploy.tfplan" in deployed.terraform_calls() and "Table" in parsed:
            parsed["Table"]["TableStatus"] = "DELETING"
            reads.append(True)
            if len(reads) > READS_AFTER_APPLY:
                pytest.fail(f"teardown read a deleting table {READS_AFTER_APPLY} times: is its clock moving?",
                            pytrace=False)
            each_read()

    deployed.on("after-call.dynamodb.DescribeTable", deleting)
    return reads


READS_AFTER_APPLY = 130
"""More reads than teardown's 120 s table deadline allows, at one poll a second at most."""


def deleted_table_identity(deployed: Deployed) -> dict[str, Any]:
    """The state table deleted, as the destroy deletes it, then teardown's read of its identity."""
    boto3.client("dynamodb").delete_table(TableName=deployed.world.table_name)
    reads = TeardownReads(boto3.Session(), "us-east-1", Unobserved())
    return reads.table_identities({"state_table_name": deployed.world.table_name}, deployed.clock)


def test_a_table_the_emulator_still_holds_deleting_reads_gone_to_teardown_at_once(deployed: Deployed) -> None:
    assert deleted_table_identity(deployed) == {"state_table_name": None}
    assert deployed.clock.polled == []  # the emulator's 3 s DELETING hold is 0 s for teardown's sessions


@pytest.mark.real_waits
def test_a_test_about_the_emulators_own_deleting_hold_waits_it_out(deployed: Deployed) -> None:
    began = time.monotonic()

    assert deleted_table_identity(deployed) == {"state_table_name": None}
    assert deployed.clock.polled and time.monotonic() - began >= 2.5  # its polls take real time


def test_a_table_still_deleting_is_not_gone(deployed: Deployed, monkeypatch: pytest.MonkeyPatch) -> None:
    table_stays_deleting(deployed, monkeypatch)
    # The table never really transitions (the hook makes it DELETING), so a poll needs no real time.
    monkeypatch.setattr(deployed.clock, "REAL_POLL", 0.0)
    began, start = time.monotonic(), deployed.clock.now()

    result = teardown("--yes")

    assert result.exit_code == 1, result.output
    assert f"The table {deployed.world.table_name} still reads DELETING" in result.output
    assert deployed.bucket_exists() and "alertx/stack.json" in deployed.keys() and stacks.records()
    assert deployed.clock.now() - start >= timedelta(seconds=120)  # the whole deadline, on the fake clock
    assert time.monotonic() - began < 60  # not 120 s of real time


def test_a_table_still_deleting_is_waited_for_no_longer_than_its_deadline(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    elapsed = [0.0]
    # Not the fixture's clock: this one also counts the 2 s each read takes DynamoDB.
    reads = table_stays_deleting(deployed, monkeypatch, lambda: elapsed.__setitem__(0, elapsed[0] + 2))
    monkeypatch.setattr(deployed.clock, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(deployed.clock, "poll", lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds))

    result = teardown("--yes")

    assert result.exit_code == 1, result.output
    assert f"The table {deployed.world.table_name} still reads DELETING" in result.output
    assert elapsed[0] <= 122 and len(reads) <= 41  # 120 seconds, the reads' time counted


def bucket_gone(deployed: Deployed) -> None:
    """The state bucket is deleted, every version with it: by hand, or by a teardown that died after."""
    s3 = boto3.client("s3")
    delete_versions(s3, deployed.bucket, "alertx/")
    s3.delete_bucket(Bucket=deployed.bucket)


def test_without_its_bucket_a_stack_that_still_exists_is_left_as_it_is(deployed: Deployed) -> None:
    hold = holding(deployed.world)
    bucket_gone(deployed)
    writes: list[str] = []
    for call in ("CancelCapacityReservation", "DeleteTags"):
        deployed.on(f"before-call.ec2.{call}", lambda event_name, **_: writes.append(event_name))
    deployed.on("before-call.lambda.PutFunctionConcurrency", lambda event_name, **_: writes.append(event_name))

    result = teardown("--delete-all", "--yes")

    assert result.exit_code == 1, result.output
    assert f"The state bucket {deployed.bucket} is gone, but IAM role alertx-cycle, " in result.output
    assert f"table {deployed.world.table_name}" in result.output.split("is gone, but")[1]
    assert "teardown can't take the stack's lock or run terraform destroy without it: nothing changed." \
        in result.output
    assert f"  {hold} (us-east-1): active, nothing done to it yet: it may bill. {cancel(hold)}\n" in result.output
    assert writes == [] and deployed.state(hold) == "active"
    assert deployed.schedule_state() == "ENABLED" and deployed.concurrency("alertx-cycle") == 1
    assert stacks.records()


def test_a_journal_the_bucket_cant_take_stops_before_anything_is_fenced(deployed: Deployed) -> None:
    gone: list[bool] = []

    def removed(**_: Any) -> None:  # the backend is deleted right after the locked discovery
        if not gone:
            gone.append(True)
            bucket_gone(deployed)

    deployed.on("before-call.lambda.GetFunctionConcurrency", removed)
    writes: list[str] = []
    deployed.on("before-call.lambda.PutFunctionConcurrency", lambda event_name, **_: writes.append(event_name))
    deployed.on("before-call.scheduler.UpdateSchedule", lambda event_name, **_: writes.append(event_name))

    result = teardown("--yes")

    assert gone and result.exit_code == 1, result.output
    assert f"The teardown journal can't be written to s3://{deployed.bucket}/alertx/teardown.json" in result.output
    assert writes == []
    assert deployed.schedule_state() == "ENABLED" and deployed.concurrency("alertx-cycle") == 1
    assert not local_journal().exists()


def removed(deployed: Deployed, *but: str) -> None:
    """The module's resources deleted, as a destroy would, but those of the kinds ``but``
    (EVERYTHING's keys)."""
    from fake_terraform import destroy

    destroy({kind: names for kind, names in EVERYTHING.items() if kind not in but})
    if "tables" not in but:
        for table in EVERYTHING["tables"]:
            boto3.client("dynamodb").get_waiter("table_not_exists").wait(TableName=table, WaiterConfig={"Delay": 1})


def test_without_its_bucket_a_stack_with_any_module_resource_left_is_left_as_it_is(deployed: Deployed) -> None:
    removed(deployed, "schedule_groups")  # all but the Scheduler group
    bucket_gone(deployed)

    result = teardown("--yes")

    assert result.exit_code == 1, result.output
    assert f"The state bucket {deployed.bucket} is gone, but schedule group alertx still exist" in result.output
    assert stacks.records()


def test_a_cleanup_that_cant_read_a_module_resource_keeps_the_bucket(deployed: Deployed) -> None:
    deployed.on("before-call.cloudwatch.DescribeAlarms", lambda **_: denied() if "apply -input=false deploy.tfplan"
                in deployed.terraform_calls() else None)

    result = teardown("--yes")

    assert result.exit_code == 1, result.output
    assert "alarm alertx-cycle-errors (unreadable: AccessDenied) still exist: the bucket is kept." in result.output
    assert deployed.bucket_exists() and "alertx/stack.json" in deployed.keys() and stacks.records()


def test_an_unreadable_module_resource_says_what_denied_it(deployed: Deployed) -> None:
    from botocore.exceptions import ClientError

    message = ("User: arn:aws:sts::123456789012:assumed-role/admin/AKIAIOSFODNN7EXAMPLE is not authorized to "
               "perform: iam:GetRole on resource: role alertx-cycle (token wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY) "
               "because no identity-based policy allows the iam:GetRole action. " + "Padding past the cap. " * 10)

    def refused(**_: Any) -> None:
        if "apply -input=false deploy.tfplan" in deployed.terraform_calls():
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": message},
                               "ResponseMetadata": {"HTTPStatusCode": 403}}, "GetRole")

    deployed.on("before-call.iam.GetRole", refused)

    result = teardown("--yes")

    assert result.exit_code == 1, result.output
    assert ("IAM role alertx-cycle (unreadable: AccessDenied: User: arn:aws:sts::123456789012:assumed-role/admin/"
            "<redacted> is not authorized to perform: iam:GetRole on resource: role alertx-cycle (token <redacted>) "
            "because no identity-based policy") in result.output
    assert "AKIA" not in result.output and "wJalr" not in result.output
    (reason,) = re.findall(r"IAM role alertx-cycle \((unreadable: [^\n]*?)\)(?:,| still exist)", result.output)
    assert len(reason) <= len("unreadable: AccessDenied: ") + 200 and reason.endswith("…")
    assert deployed.bucket_exists()


def test_a_bucket_made_again_while_a_teardown_finds_it_gone_is_never_removed(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    hold = holding(deployed.world)
    crash_after(deployed, monkeypatch, "bucket deleted")
    with pytest.raises(Crash):
        teardown("--yes", "--keep", hold)
    made: list[bool] = []

    def made_again(**_: Any) -> None:  # a deploy of the same name, while this run looks
        if not made:
            made.append(True)
            s3 = boto3.client("s3")
            s3.create_bucket(Bucket=deployed.bucket)
            s3.put_object(Bucket=deployed.bucket, Key="alertx/terraform.tfstate", Body=b'{"resources": [1]}')

    deployed.on("before-call.ec2.DescribeRegions", made_again)

    result = teardown("--yes")

    assert made and result.exit_code == 1, result.output
    assert f"The state bucket {deployed.bucket} exists again: re-run `alertx teardown`." in result.output
    assert cancel(hold) in result.output and deployed.state(hold) == "active"
    assert deployed.keys() == ["alertx/terraform.tfstate"]
    assert stacks.records()


def gone_but_its_state(deployed: Deployed) -> None:
    """The stack's tables, Lambdas and schedule no longer exist."""
    functions, dynamodb = boto3.client("lambda"), boto3.client("dynamodb")
    for function in ("alertx-cycle", "alertx-settings"):
        functions.delete_function(FunctionName=function)
    boto3.client("scheduler").delete_schedule(GroupName="alertx", Name="alertx-cycle")
    for table in (deployed.world.table_name, deployed.world.config_table_name):
        dynamodb.delete_table(TableName=table)
        dynamodb.get_waiter("table_not_exists").wait(TableName=table, WaiterConfig={"Delay": 1})


def test_a_bucket_that_reads_missing_under_the_lock_is_never_cleaned_up(deployed: Deployed) -> None:
    from botocore.exceptions import ClientError

    reads: list[bool] = []

    def missing_once(**_: Any) -> None:  # the plan's look at the bucket
        if not reads:
            reads.append(True)
            raise ClientError({"Error": {"Code": "404", "Message": "Not Found"},
                               "ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadBucket")

    deployed.on("before-call.s3.HeadBucket", missing_once)
    gone_but_its_state(deployed)  # Terraform's state still holds the rest: its roles, its topic

    result = teardown("--yes")

    assert reads and result.exit_code == 1, result.output
    assert f"The state bucket {deployed.bucket} reads missing, though this run holds its lock" in result.output
    assert deployed.bucket_exists() and "alertx/stack.json" in deployed.keys()
    assert not any(call.startswith("apply") for call in deployed.terraform_calls())


def test_the_state_is_removed_only_once_the_stacks_resources_are_gone(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_DESTROY", json.dumps({"functions": ["alertx-cycle", "alertx-settings"],
                                                   "schedules": ["alertx/alertx-cycle"]}))  # the tables stay

    result = teardown("--yes")

    assert result.exit_code == 1, result.output
    assert f"table {deployed.world.table_name}" in result.output and "still exist: the bucket is kept." in result.output
    assert deployed.bucket_exists() and "alertx/stack.json" in deployed.keys() and stacks.records()


@pytest.mark.parametrize("settings", [alert_email, partly_deployed])
def test_missing_subscription_with_configured_or_unknown_email_keeps_stack_paused(deployed: Deployed, settings: Any) -> None:
    settings(deployed)
    sns = boto3.client("sns")
    sns.delete_topic(TopicArn=deployed.world.topic_arn)
    sns.create_topic(Name="alertx-alerts")
    result = teardown(answers="y\nno\n")
    assert result.exit_code == 1, result.output
    assert deployed.schedule_state() == "DISABLED", result.output


def test_deleting_table_connect_and_read_share_one_deadline(deployed: Deployed, monkeypatch: pytest.MonkeyPatch) -> None:
    elapsed = [0.0]

    def deleting(context: dict[str, Any], parsed: dict[str, Any], **_: Any) -> None:
        config = context["client_config"]
        elapsed[0] += config.connect_timeout + config.read_timeout
        parsed["Table"]["TableStatus"] = "DELETING"

    deployed.on("after-call.dynamodb.DescribeTable", deleting)
    # Not the fixture's clock: this one counts each read's connect and read timeouts as spent.
    monkeypatch.setattr(deployed.clock, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(deployed.clock, "poll", lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds))
    result = teardown("--yes")
    assert "DELETING" in result.output
    assert elapsed[0] <= 120


def test_initial_drain_discloses_holds_from_scan_before_later_page_fails(deployed: Deployed) -> None:
    hold = holding(deployed.world)
    pages: list[bool] = []

    def paginate(parsed: dict[str, Any], **_: Any) -> None:
        if pages:
            denied()
        pages.append(True)
        parsed["LastEvaluatedKey"] = {"pk": parsed["Items"][-1]["pk"]}

    deployed.on("after-call.dynamodb.Scan", paginate)
    result = teardown("--yes")
    assert result.exit_code == 1 and "AccessDenied" in result.output
    assert cancel(hold) in result.output


@pytest.mark.parametrize("failure", ["discovery", "opening journal"])
def test_discovery_failure_discloses_previous_hold_without_acting(deployed: Deployed, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    hold = holding(deployed.world)
    crash_after(deployed, monkeypatch, "decisions")
    with pytest.raises(Crash):
        teardown("--yes", "--keep", hold)
    if failure == "discovery":
        deployed.on("before-call.dynamodb.DescribeTable", lambda **_: denied())
    else:
        deployed.on("provide-client-params.s3.GetObject", lambda params, **_: denied() if params["Key"].endswith("teardown.json") else None)
    result = teardown(*died(deployed), "--yes", "--delete-all")
    assert result.exit_code == 1 and cancel(hold) in result.output, result.output
    assert deployed.state(hold) == "active"


def test_decline_with_unknown_subscription_intent_keeps_stack_paused(deployed: Deployed) -> None:
    partly_deployed(deployed)
    result = teardown(answers="y\nno\n")
    assert result.exit_code == 1, result.output
    assert deployed.schedule_state() == "DISABLED", result.output


class Recorder:
    """A read observer that records each AWS call teardown's reader makes, as it is made, and
    runs ``then`` after one: what the gate's fault matrix does between two reads."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, str, dict[str, Any]]] = []
        self.outcomes: list[Any] = []
        self.then: Callable[[str, dict[str, Any], Any], None] = lambda operation, params, outcome: None

    def before(self, operation: str, params: dict[str, Any]) -> None:
        self.seen.append(("before", operation, params))

    def after(self, operation: str, params: dict[str, Any], outcome: Any) -> None:
        self.seen.append(("after", operation, params))
        self.outcomes.append(outcome)
        self.then(operation, params, outcome)


def test_the_reader_shows_each_page_of_the_history_scan_as_it_is_read(emulator: Any) -> None:
    from alertx.cli.teardown import TeardownReads

    dynamodb = boto3.client("dynamodb")
    dynamodb.create_table(TableName="alertx-config", KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
                          AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
                          BillingMode="PAY_PER_REQUEST")
    dynamodb.get_waiter("table_exists").wait(TableName="alertx-config", WaiterConfig={"Delay": 1})
    for version in (1, 2):
        dynamodb.put_item(TableName="alertx-config", Item={"pk": {"S": f"config#v{version}"}, "version": {"N": str(version)}})
    session = boto3.Session()
    session.events.register("provide-client-params.dynamodb.Scan",  # one item a page: two pages
                            lambda params, **_: params.update(Limit=1))
    observer = Recorder()

    def changed(operation: str, params: dict[str, Any], outcome: Any) -> None:
        if len(observer.outcomes) == 1:  # between page 1 and page 2: the version page 2 reads changes
            [first] = outcome["Items"]
            other = "config#v2" if first["pk"]["S"] == "config#v1" else "config#v1"
            dynamodb.put_item(TableName="alertx-config", Item={"pk": {"S": other}, "version": {"N": "99"}})

    observer.then = changed
    history = TeardownReads(session, "us-east-1", observer).requests_history("alertx-config")

    assert [(when, operation) for when, operation, _ in observer.seen] == [
        ("before", "dynamodb.Scan"), ("after", "dynamodb.Scan")] * len(observer.outcomes)
    assert len(observer.outcomes) >= 2
    assert "ExclusiveStartKey" not in observer.seen[0][2]
    assert observer.seen[2][2]["ExclusiveStartKey"] == observer.outcomes[0]["LastEvaluatedKey"]
    assert sorted(found["version"]["N"] for found in history) == sorted([observer.outcomes[0]["Items"][0]["version"]["N"], "99"])


def test_the_reader_shows_each_module_probe_as_it_is_made(emulator: Any) -> None:
    from alertx.cli.teardown import TeardownReads

    account = boto3.client("sts").get_caller_identity()["Account"]
    stack = stacks.Stack(name="alertx", account=account, region="us-east-1", bucket="b", bucket_created=True)
    observer = Recorder()

    def made(operation: str, params: dict[str, Any], outcome: Any) -> None:
        if params == {"RoleName": "alertx-cycle"}:  # between two probes: the next role is made
            boto3.client("iam").create_role(RoleName="alertx-scheduler", AssumeRolePolicyDocument=TRUST)

    observer.then = made
    found = TeardownReads(boto3.Session(), "us-east-1", observer).module_resources(stack, email_optional=False)

    probes = [(operation, params) for when, operation, params in observer.seen if when == "before"]
    assert probes[:3] == [("iam.GetRole", {"RoleName": "alertx-cycle"}),
                          ("iam.GetRole", {"RoleName": "alertx-scheduler"}),
                          ("iam.GetRole", {"RoleName": "alertx-settings"})]
    assert [when for when, _, _ in observer.seen] == ["before", "after"] * len(probes)
    assert {o.label: o.state for o in found.observed if o.label.startswith("IAM role")} == {
        "IAM role alertx-cycle": "absent", "IAM role alertx-scheduler": "present", "IAM role alertx-settings": "absent"}


def test_the_reader_shows_a_read_error_and_raises_it_as_before(emulator: Any) -> None:
    from botocore.exceptions import ClientError

    from alertx.cli.teardown import TeardownReads

    observer = Recorder()
    reads = TeardownReads(boto3.Session(), "us-east-1", observer)

    with pytest.raises(ClientError) as raised:
        reads.function_configuration("alertx-cycle")
    assert reads.schedule("alertx", "alertx-cycle") is None  # NotFound: none, as before

    assert raised.value.response["Error"]["Code"] == "ResourceNotFoundException"
    assert [(when, operation) for when, operation, _ in observer.seen] == [
        ("before", "lambda.GetFunctionConfiguration"), ("after", "lambda.GetFunctionConfiguration"),
        ("before", "scheduler.GetSchedule"), ("after", "scheduler.GetSchedule")]
    assert [type(o).__name__ for o in observer.outcomes] == ["ResourceNotFoundException"] * 2
    assert all(isinstance(o, ClientError) and o.response["Error"]["Code"] == "ResourceNotFoundException"
               for o in observer.outcomes)


def faulted(script: Callable[[Any], None]) -> Any:
    """A session with the fault layer installed, scripted by ``script``, in cycle 1."""
    from alertx.aws_faults import FaultLayer

    faults, session = FaultLayer(), boto3.Session()
    faults.cycle = 1
    script(faults)
    faults.install(session)
    return session


def test_the_reader_shows_a_call_the_fault_layer_fails_while_its_parameters_are_built(emulator: Any) -> None:
    from botocore.exceptions import ClientError

    from alertx.cli.teardown import TeardownReads

    observer = Recorder()
    session = faulted(lambda faults: faults.error("GetFunctionConfiguration", "AccessDeniedException", cycles=[1]))

    with pytest.raises(ClientError) as raised:
        TeardownReads(session, "us-east-1", observer).function_configuration("alertx-cycle")

    assert raised.value.response["Error"]["Code"] == "AccessDeniedException"
    assert [(when, operation) for when, operation, _ in observer.seen] == [
        ("before", "lambda.GetFunctionConfiguration"), ("after", "lambda.GetFunctionConfiguration")]
    assert observer.seen[0][2] == {"FunctionName": "alertx-cycle"}
    assert observer.outcomes == [raised.value]


def test_the_reader_shows_a_call_the_fault_layer_answers_without_sending(emulator: Any) -> None:
    from alertx.cli.teardown import TeardownReads

    observer = Recorder()
    session = faulted(lambda faults: faults.no_op("GetFunctionConfiguration", cycles=[1]))

    found = TeardownReads(session, "us-east-1", observer).function_configuration("alertx-cycle")

    assert found == {}
    assert [(when, operation) for when, operation, _ in observer.seen] == [
        ("before", "lambda.GetFunctionConfiguration"), ("after", "lambda.GetFunctionConfiguration")]
    assert observer.outcomes == [{}]


def test_the_reader_shows_a_call_whose_after_call_hook_raises(emulator: Any) -> None:
    from botocore.exceptions import ReadTimeoutError

    from alertx.cli.teardown import TeardownReads

    observer, session = Recorder(), boto3.Session()

    def lost(**_: Any) -> None:
        raise ReadTimeoutError(endpoint_url="the reply was lost")

    session.events.register("after-call.lambda.GetFunctionConfiguration", lost)

    with pytest.raises(ReadTimeoutError) as raised:
        TeardownReads(session, "us-east-1", observer).function_configuration("alertx-cycle")

    assert [(when, operation) for when, operation, _ in observer.seen] == [
        ("before", "lambda.GetFunctionConfiguration"), ("after", "lambda.GetFunctionConfiguration")]
    assert observer.outcomes == [raised.value]


def test_the_reader_shows_a_transport_error_once_across_the_sdks_retries(
    emulator: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import socket

    from botocore.exceptions import EndpointConnectionError

    from alertx.cli.teardown import TeardownReads

    with socket.socket() as closed:  # a local port nothing listens on
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
    monkeypatch.setenv("AWS_ENDPOINT_URL_LAMBDA", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "2")
    observer, session, attempts = Recorder(), boto3.Session(), []
    session.events.register("before-send.lambda.GetFunctionConfiguration", lambda **_: attempts.append(1))

    with pytest.raises(EndpointConnectionError) as raised:
        TeardownReads(session, "us-east-1", observer).function_configuration("alertx-cycle")

    assert len(attempts) == 2
    assert [(when, operation) for when, operation, _ in observer.seen] == [
        ("before", "lambda.GetFunctionConfiguration"), ("after", "lambda.GetFunctionConfiguration")]
    assert observer.outcomes == [raised.value]


def test_the_export_name_and_the_deploy_lock_take_their_time_from_teardowns_clock(deployed: Deployed) -> None:
    from test_request_cli import alertx

    added = alertx("request", "add", "--name", "inference", "--candidate", "g5.xlarge:1:us-east-1")
    assert added.exit_code == 0, added.output
    deployed.clock.at = datetime(2031, 3, 4, 12, tzinfo=UTC)
    locks: list[dict[str, Any]] = []
    deployed.on("provide-client-params.s3.PutObject", lambda params, **_: locks.append(json.loads(params["Body"]))
                if params["Key"] == "alertx/deploy.lock" else None)

    result = teardown("--yes")

    assert result.exit_code == 0, result.output
    assert [p.name for p in Path.cwd().glob("alertx-requests-alertx-*.yaml")] == ["alertx-requests-alertx-2031-03-04.yaml"]
    assert [datetime.fromisoformat(lock["started"]).date().isoformat() for lock in locks] == ["2031-03-04"]


def test_a_reader_injected_through_the_context_sees_every_call_after_the_stack_is_resolved(
    deployed: Deployed,
) -> None:
    from alertx.cli.teardown import TeardownReads

    holding(deployed.world)
    observer, made = Recorder(), []
    everything: list[str] = []  # every call of teardown's sessions, the stack's resolution too
    deployed.on("before-call", lambda event_name, **_: everything.append(event_name.split(".", 1)[1]))

    def reads(session: Any, region: str) -> TeardownReads:
        made.append(region)
        return TeardownReads(session, region, observer)

    result = CliRunner().invoke(main, ["teardown", "--yes", "--delete-all"],
                                obj=TeardownDeps(clock=deployed.clock, reads=reads))

    assert result.exit_code == 0, result.output
    seen = [operation for when, operation, _ in observer.seen if when == "before"]
    assert made == ["us-east-1"]
    assert {"s3.PutObject", "s3.GetObject", "dynamodb.DescribeTable", "dynamodb.Scan", "dynamodb.GetItem",
            "lambda.GetFunctionConcurrency", "scheduler.GetSchedule", "ec2.DescribeRegions",
            "ec2.DescribeCapacityReservations", "ec2.CancelCapacityReservation", "iam.GetRole",
            "s3.ListObjectVersions"} <= set(seen)
    resolution = everything[:len(everything) - len(seen)]
    assert everything[len(resolution):] == seen
    assert set(resolution) <= {"sts.GetCallerIdentity", "s3.GetBucketLocation", "s3.HeadBucket", "s3.GetObject"}
