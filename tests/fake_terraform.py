"""A Terraform executable for CLI tests, selected by placing a link on PATH."""

import json
import os
import sys
import time
import unicodedata
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any


def destroy(resources: dict[str, list[str]]) -> None:
    """What a destroy removes: ``FAKE_DESTROY`` names the tables, functions (their alias and
    invoke config with them), schedules (``group/name``), schedule groups, IAM roles (their
    inline policies with them), SNS topics (their subscriptions with them), log groups and
    alarms, in the emulator this test's AWS_* variables point at."""
    import boto3
    from botocore.exceptions import ClientError

    iam, sns = boto3.client("iam"), boto3.client("sns")
    topics = {arn.rsplit(":", 1)[1]: arn for arn in (t["TopicArn"] for t in sns.list_topics()["Topics"])}
    calls: list[Callable[[], Any]] = [
        partial(boto3.client("dynamodb").delete_table, TableName=t) for t in resources.get("tables", [])]
    calls += [partial(boto3.client("lambda").delete_function, FunctionName=f) for f in resources.get("functions", [])]
    calls += [partial(boto3.client("scheduler").delete_schedule, GroupName=g, Name=n)
              for g, n in (s.split("/") for s in resources.get("schedules", []))]
    calls += [partial(boto3.client("scheduler").delete_schedule_group, Name=g)
              for g in resources.get("schedule_groups", [])]
    roles = {r["RoleName"] for r in iam.list_roles()["Roles"]}
    for role in (r for r in resources.get("roles", []) if r in roles):
        calls += [partial(iam.delete_role_policy, RoleName=role, PolicyName=policy)
                  for policy in iam.list_role_policies(RoleName=role)["PolicyNames"]]
        calls.append(partial(iam.delete_role, RoleName=role))
    calls += [partial(sns.delete_topic, TopicArn=topics[t]) for t in resources.get("topics", []) if t in topics]
    calls += [partial(boto3.client("logs").delete_log_group, logGroupName=g) for g in resources.get("log_groups", [])]
    calls += [partial(boto3.client("cloudwatch").delete_alarms, AlarmNames=resources["alarms"])] \
        if resources.get("alarms") else []
    for call in calls:
        try:
            call()
        except ClientError as exc:  # a destroy that stopped halfway removed it already
            if exc.response["Error"]["Code"] not in ("ResourceNotFoundException", "NoSuchEntity"):
                raise
    for group in resources.get("schedule_groups", []):  # as the provider does, until it no longer reads DELETING
        # The emulator's DELETING lasts about 0.5 s. 600 short polls: 30 s of sleep, plus each call's time.
        for _ in range(600):
            try:
                boto3.client("scheduler").get_schedule_group(Name=group)
            except ClientError:
                break
            time.sleep(0.05)


def destroyed() -> Path:
    """Its marker: a destroy was applied, and the stack's state is empty since."""
    return Path(os.environ["TF_LOGFILE"] + ".destroyed")


def planned() -> list[dict[str, Any]]:
    """The resource changes of ``FAKE_PLAN``: none once a destroy was applied."""
    return [] if destroyed().exists() else list(json.loads(os.environ["FAKE_PLAN"])["resource_changes"])


def refused(tags: dict[str, str]) -> str | None:
    """Why terraform/variables.tf refuses ``tags``, of two of its rules: a key with ``=``, or
    more than 2048 bytes as JSON of strings normalised to NFC, as Terraform's are; or any, with
    ``FAKE_REFUSE_EXTRA_TAGS``."""
    if tags and os.environ.get("FAKE_REFUSE_EXTRA_TAGS"):  # a rule the CLI doesn't know
        return "extra_tags refused"
    if any("=" in key for key in tags):
        return "extra_tags keys may not contain ="
    normal = {unicodedata.normalize("NFC", k): unicodedata.normalize("NFC", v) for k, v in tags.items()}
    size = len(json.dumps(normal, ensure_ascii=False, separators=(",", ":")).encode())
    return f"extra_tags is too large ({size} bytes; at most 2048)" if size > 2048 else None


def main() -> None:
    command, *args = sys.argv[1:]
    with Path(os.environ["TF_LOGFILE"]).open("a") as calls:
        print(command, *args, file=calls)
    if command == "version":
        print(json.dumps({"terraform_version": "1.12.0"}))
    elif command == "init":
        assert 'backend "s3"' in Path("backend_override.tf").read_text()
        assert Path(os.environ["TF_PLUGIN_CACHE_DIR"]).is_dir()
    elif command == "plan" and os.environ.get("FAKE_PLAN_FAILURE"):
        sys.exit(4)
    elif command == "plan" and (why := refused(json.loads(Path("terraform.tfvars.json").read_text())
                                                .get("extra_tags", {}))):
        print(f"Error: Invalid value for variable: {why}", file=sys.stderr)
        sys.exit(1)
    elif command == "plan":
        Path("deploy.tfplan").write_text(json.dumps(args))
    elif command == "show":
        assert args == ["-json", "deploy.tfplan"]
        print(json.dumps({"resource_changes": planned()}))
    elif command == "state":
        assert args == ["list"]
        print("\n".join(c["address"] for c in planned() if c.get("mode", "managed") == "managed"))
    elif command == "apply" and os.environ.get("FAKE_APPLY_FAILURE"):
        sys.exit(1)
    elif command == "apply":
        settings = json.loads(Path("terraform.tfvars.json").read_text())
        assert settings["allowed_account_ids"] == [os.environ["FAKE_APPLY_ACCOUNT"]]
        if "-destroy" in json.loads(Path("deploy.tfplan").read_text()) and not destroyed().exists():
            if os.environ.get("FAKE_DESTROY"):
                destroy(json.loads(os.environ["FAKE_DESTROY"]))
            destroyed().touch()
    elif command == "output":
        assert args == ["-json"]
        values = dict(
            function_name="cycle",
            config_table_name="config",
            state_table_name="state",
            alert_topic_arn=os.environ.get("FAKE_TOPIC_ARN", "topic"),
            settings_function_name="settings",
            settings_alias_arn="arn:aws:lambda:us-east-1:000000000000:function:settings:live",
            secret="omit",
        )
        values.pop(os.environ.get("FAKE_MISSING_OUTPUT", ""), None)
        print(json.dumps({key: {"value": value} for key, value in values.items()}))


if __name__ == "__main__":
    main()
