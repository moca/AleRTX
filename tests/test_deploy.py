import json
import re
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import boto3
import click
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber
from click.testing import CliRunner
from emulator import Emulator

from alertx.aws_faults import FaultLayer
from alertx.cli import bucket as storage
from alertx.cli import main, questions
from alertx.cli import terraform
from alertx.cli.settings import EXTRA_TAGS_EXAMPLE, HELP, LABELS, collect, extra_tags_errors, validate_location
from alertx.cli.stacks import records


def local_record(name: str) -> dict[str, Any]:
    account = boto3.client("sts").get_caller_identity()["Account"]
    return dict(records()[f"{account}/{name}"])


def chosen_bucket(name: str, region: str = "us-east-1") -> None:
    """A bucket the admin made for ``--state-bucket``, versioned as deploy requires."""
    s3 = boto3.client("s3", region_name=region)
    s3.create_bucket(Bucket=name, **({} if region == "us-east-1" else {
        "CreateBucketConfiguration": {"LocationConstraint": region}}))
    s3.put_bucket_versioning(Bucket=name, VersioningConfiguration={"Status": "Enabled"})


def test_deploy_help() -> None:
    assert "--help" in subprocess.check_output(
        ["alertx", "deploy", "--help"], text=True
    )


def test_terraform_checked_before_questions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:

    monkeypatch.setenv("PATH", str(tmp_path))
    result = CliRunner().invoke(main, ["deploy"])
    assert result.exit_code and "Terraform" in result.output


@pytest.fixture
def log(emulator: Emulator, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv(
        "FAKE_APPLY_ACCOUNT", boto3.client("sts").get_caller_identity()["Account"]
    )
    monkeypatch.setenv("FAKE_PLAN", '{"resource_changes": []}')
    terraform = tmp_path / "terraform"
    fake = Path(__file__).with_name("fake_terraform.py")
    terraform.write_text(f"#!{sys.executable}\n" + fake.read_text())
    terraform.chmod(0o755)
    log = tmp_path / "calls"
    monkeypatch.setenv("TF_LOGFILE", str(log))
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    return log


def test_flags_deploy_without_questions(emulator: Emulator, log: Path) -> None:
    result = CliRunner().invoke(
        main,
        [
            "deploy",
            "--yes",
            "--name",
            "example",
            "--home-region",
            "us-east-1",
            "--alert-email",
            "admin@example.org",
            "--probe-frequency-minutes",
            "11",
            "--notify-cooldown-minutes",
            "0",
            "--unused-hold-grace-minutes",
            "3",
            "--unused-hold-repeat-hours",
            "0.25",
            "--extra-tags",
            '{"Owner":"ops"}',
            "--reserved-concurrency",
            "null",
            "--log-retention-days",
            "7",
            "--iam-role-path",
            "/ops/",
            "--permissions-boundary-arn",
            "arn:aws:iam::aws:policy/ReadOnlyAccess",
        ],
    )
    assert result.exit_code == 0, (result.output, result.exception)
    assert "run: alertx request add" in result.output
    # Opening the link isn't enough: the subscription stays PendingConfirmation until the page's
    # button is clicked (v2 live smoke, run 1).
    assert "then click Confirm subscription on the page" in result.output
    record = local_record("example")
    values = json.load(
        boto3.client("s3").get_object(
            Bucket=record["bucket"], Key="example/terraform.tfvars.json"
        )["Body"]
    )
    assert values["reserved_concurrency"] is None
    assert values["unused_hold_repeat_hours"] == 0.25
    assert values["iam_role_path"] == "/ops/"
    calls = log.read_text()
    for argument in [
        "-backend-config=key=example/terraform.tfstate",
        "-backend-config=encrypt=true",
        "-backend-config=use_lockfile=true",
        "plan -input=false -out=deploy.tfplan",
        "apply -input=false deploy.tfplan",
    ]:
        assert argument in calls


def test_managed_bucket_protections_and_saved_defaults(
    emulator: Emulator, log: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The emulator enables all four flags at creation, even if deploy omits the PUT.
    caplog.set_level("DEBUG", logger="botocore.endpoint")
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "deploy",
            "--yes",
            "--name",
            "team",
            "--alert-email",
            "admin@example.org",
            "--extra-tags",
            '{"team":"gpu"}',
        ],
    )
    assert result.exit_code == 0, result.output
    record = local_record("team")
    assert "OperationModel(name=PutPublicAccessBlock)" in caplog.text
    assert record["bucket_created"] and record["last_deploy"]
    s3 = boto3.client("s3")
    bucket = record["bucket"]
    assert s3.get_public_access_block(Bucket=bucket)[
        "PublicAccessBlockConfiguration"
    ] == dict.fromkeys(
        [
            "BlockPublicAcls",
            "IgnorePublicAcls",
            "BlockPublicPolicy",
            "RestrictPublicBuckets",
        ],
        True,
    )
    assert s3.get_bucket_versioning(Bucket=bucket)["Status"] == "Enabled"
    encryption = s3.get_bucket_encryption(Bucket=bucket)[
        "ServerSideEncryptionConfiguration"
    ]
    assert (
        encryption["Rules"][0]["ApplyServerSideEncryptionByDefault"]["SSEAlgorithm"]
        == "AES256"
    )
    assert s3.get_bucket_ownership_controls(Bucket=bucket)["OwnershipControls"][
        "Rules"
    ] == [{"ObjectOwnership": "BucketOwnerEnforced"}]
    assert {"Key": "team", "Value": "gpu"} in s3.get_bucket_tagging(Bucket=bucket)[
        "TagSet"
    ]
    assert (
        json.load(s3.get_object(Bucket=bucket, Key="team/stack.json")["Body"]) == record
    )
    key = "team/terraform.tfvars.json"
    values = json.load(s3.get_object(Bucket=bucket, Key=key)["Body"])
    values["alert_email"] = "edited@example.org"
    s3.put_object(Bucket=bucket, Key=key, Body=json.dumps(values))
    result = runner.invoke(main, ["deploy"], input="\n\ny\n" + "\n" * 6 + "y\n")
    assert result.exit_code == 0, result.output
    assert "[edited@example.org]" in result.output
    assert json.load(s3.get_object(Bucket=bucket, Key=key)["Body"]) == values


def test_refuses_different_account(
    emulator: Emulator, log: Path, tmp_path: Path
) -> None:
    path = tmp_path / "config/alertx/stacks.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {"team": {"name": "team", "region": "us-east-1", "account": "different"}}
        )
    )
    result = CliRunner().invoke(main, ["deploy", "--yes"])
    assert result.exit_code and "belongs to account different" in result.output
    assert "init" not in log.read_text()


def test_existing_bucket_stays_user_owned(emulator: Emulator, log: Path) -> None:
    chosen_bucket("my-existing-bucket")
    result = CliRunner().invoke(
        main,
        [
            "deploy",
            "--yes",
            "--state-bucket",
            "my-existing-bucket",
            "--alert-email",
            "user@example.org",
        ],
    )
    assert result.exit_code == 0, result.output
    assert local_record("alertx")["bucket_created"] is False


@pytest.mark.parametrize("suspended", [False, True], ids=["never versioned", "versioning suspended"])
def test_a_chosen_bucket_without_versioning_enabled_is_refused_and_left_as_it_is(
    emulator: Emulator, log: Path, suspended: bool
) -> None:
    s3 = boto3.client("s3")
    s3.create_bucket(Bucket="my-existing-bucket")
    if suspended:
        s3.put_bucket_versioning(Bucket="my-existing-bucket", VersioningConfiguration={"Status": "Suspended"})

    result = CliRunner().invoke(
        main, ["deploy", "--yes", "--state-bucket", "my-existing-bucket", "--alert-email", "user@example.org"])

    assert result.exit_code == 1, result.output
    assert "The state bucket my-existing-bucket must have versioning enabled (aws s3api put-bucket-versioning " \
        "--bucket my-existing-bucket --versioning-configuration Status=Enabled)" in result.output
    assert s3.get_bucket_versioning(Bucket="my-existing-bucket").get("Status") == ("Suspended" if suspended else None)
    assert s3.list_objects_v2(Bucket="my-existing-bucket").get("Contents", []) == []
    assert "init" not in (log.read_text() if log.exists() else "")


def test_cross_region_bucket_refused(emulator: Emulator, log: Path) -> None:
    boto3.client("s3").create_bucket(Bucket="my-existing-bucket")
    result = CliRunner().invoke(
        main,
        [
            "deploy",
            "--yes",
            "--home-region",
            "us-west-2",
            "--state-bucket",
            "my-existing-bucket",
        ],
    )
    assert result.exit_code and "is in us-east-1" in result.output


def test_staged_root_validates_with_locked_providers(tmp_path: Path) -> None:
    from alertx.cli.terraform import prepare

    root = prepare(tmp_path)
    assert (root / ".terraform.lock.hcl").is_file()
    subprocess.run(
        ["terraform", "init", "-backend=false", "-input=false", "-lockfile=readonly"],
        cwd=root,
        check=True,
    )
    subprocess.run(["terraform", "validate"], cwd=root, check=True)


def test_invalid_settings_stop_before_init(emulator: Emulator, log: Path) -> None:
    for option, value in [
        ("--probe-frequency-minutes", "61"),
        ("--extra-tags", '{"ManagedBy":"x"}'),
        ("--unused-hold-repeat-hours", "nan"),
        ("--log-retention-days", "9"),
        ("--iam-role-path", "bad"),
        ("--permissions-boundary-arn", "bad"),
        ("--reserved-concurrency", "0"),
    ]:
        result = CliRunner().invoke(
            main, ["deploy", "--yes", "--alert-email", "a@b.org", option, value]
        )
        assert result.exit_code and "Invalid" in result.output, (option, result.output)
    assert "init" not in log.read_text()


@pytest.mark.parametrize("region", ["us-gov-west-1", "cn-north-1"])
def test_a_region_outside_the_aws_partition_is_refused_before_anything(
    emulator: Emulator, log: Path, region: str
) -> None:
    result = CliRunner().invoke(main, ["deploy", "--yes", "--alert-email", "a@b.org", "--home-region", region])

    assert result.exit_code and "AleRTX supports the aws partition only" in result.output, result.output
    assert f"{region} is in " in result.output
    assert not log.exists() or "init" not in log.read_text()
    assert boto3.client("s3").list_buckets()["Buckets"] == []


MULTIBYTE = {"k0": "中" * 256, "k1": "中" * 256, "k2": "中" * 162 + "a"}
"""extra_tags whose jsonencode is exactly 2048 UTF-8 bytes (checked with terraform)."""
NORMALISED = {"a": "\ufa6c" * 255, "b": "\ufa6c" * 253 + "x"}
"""extra_tags of exactly 2048 bytes as Terraform encodes them (checked with terraform): it
normalises strings to NFC, and U+FA6C, three UTF-8 bytes, becomes U+242EE, four."""


@pytest.mark.parametrize(
    ("tags", "reason"),
    [
        ('{"a=b": "gpu"}', "extra_tags: a key may not contain ="),
        ('{"team": " gpu "}', "extra_tags: keys and values may not start or end with whitespace"),
        ('{"team": "\\ud800"}', "extra_tags: keys and values must be valid Unicode (no lone surrogates)"),
        ('{"Alertx:Stack": "x"}', "extra_tags: key 'Alertx:Stack' is reserved: "
                                  "aws:*, alertx:* and ManagedBy, in any case, belong to AWS and AleRTX"),
        (json.dumps({f"s{n}": "x" for n in range(48)}), "extra_tags: at most 47 keys"),
        (json.dumps({f"k{n:02}": "v" * 256 for n in range(8)}),
         "extra_tags is too large for the settings Lambda environment (2121 bytes; at most 2048)"),
        (json.dumps(MULTIBYTE | {"k2": MULTIBYTE["k2"] + "a"}),  # 3 bytes a character, as Terraform counts
         "extra_tags is too large for the settings Lambda environment (2049 bytes; at most 2048)"),
        (json.dumps(NORMALISED | {"b": "\ufa6c" * 254 + "x"}),  # 1535 bytes before NFC
         "extra_tags is too large for the settings Lambda environment (2052 bytes; at most 2048)"),
        (json.dumps({k: "\ufa6c" * 255 for k in "ab"}),
         "extra_tags is too large for the settings Lambda environment (2055 bytes; at most 2048)"),
    ],
)
def test_invalid_extra_tags_stop_before_init_with_the_reason(
    emulator: Emulator, log: Path, tags: str, reason: str
) -> None:
    result = CliRunner().invoke(
        main, ["deploy", "--yes", "--alert-email", "a@b.org", "--extra-tags", tags]
    )

    assert result.exit_code and reason in " ".join(result.output.split()), result.output
    assert not log.exists() or "init" not in log.read_text()


@pytest.mark.parametrize("tags", [{f"s{n}": "x" for n in range(46)} | {"selector": "a=b"}, MULTIBYTE, NORMALISED],
                         ids=["47-keys-and-equals", "2048-bytes", "2048-bytes-after-nfc"])
def test_extra_tags_at_their_limits_deploy(emulator: Emulator, log: Path, tags: dict[str, str]) -> None:
    result = CliRunner().invoke(
        main, ["deploy", "--yes", "--name", "eq", "--alert-email", "a@b.org", "--extra-tags", json.dumps(tags)]
    )

    assert result.exit_code == 0, result.output
    record = local_record("eq")
    values = json.load(
        boto3.client("s3").get_object(Bucket=record["bucket"], Key="eq/terraform.tfvars.json")["Body"]
    )
    assert values["extra_tags"] == tags


def test_concurrent_deploy_cannot_apply_while_settings_are_being_saved(
    emulator: Emulator, log: Path
) -> None:
    s3 = boto3.client("s3")
    chosen_bucket("my-existing-bucket")
    s3.put_object(
        Bucket="my-existing-bucket", Key="alertx/deploy.lock", Body="other deploy"
    )
    result = CliRunner().invoke(
        main,
        [
            "deploy",
            "--yes",
            "--state-bucket",
            "my-existing-bucket",
            "--alert-email",
            "user@example.org",
        ],
    )
    assert result.exit_code and "deploy.lock" in result.output
    assert "apply " not in log.read_text()


def test_provider_refuses_different_apply_account(
    emulator: Emulator, log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_APPLY_ACCOUNT", "999999999999")
    result = CliRunner().invoke(
        main, ["deploy", "--yes", "--alert-email", "ops@example.org"]
    )
    assert result.exit_code and "apply" in result.output


@pytest.mark.parametrize("allow", [False, True])
def test_destructive_plan_requires_opt_in(
    emulator: Emulator, log: Path, monkeypatch: pytest.MonkeyPatch, allow: bool
) -> None:
    changes = [
        {"address": name, "change": {"actions": actions}}
        for name, actions in [
            ("table.old", ["delete"]),
            ("table.new", ["create", "delete"]),
        ]
    ]
    monkeypatch.setenv("FAKE_PLAN", json.dumps({"resource_changes": changes}))
    args = ["deploy", "--yes", "--alert-email", "ops@example.org"]
    result = CliRunner().invoke(main, args + (["--allow-destroy"] if allow else []))
    assert "delete table.old" in result.output and "replace table.new" in result.output
    assert ("apply " in log.read_text()) == allow
    assert (result.exit_code == 0) == allow


def test_terraform_version_floor_matches_both_packaged_roots(tmp_path: Path) -> None:
    import re

    from alertx.cli.terraform import prepare

    root = prepare(tmp_path)
    for path in (root / "main.tf", tmp_path / "terraform/versions.tf"):
        assert re.search(r'required_version\s*=\s*">= 1\.10"', path.read_text())


def test_second_machine_discovers_region_and_settings(
    emulator: Emulator, log: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runner = CliRunner()
    args = ["deploy", "--name", "team", "--yes"]
    first = runner.invoke(
        main, args + ["--alert-email", "ops@example.org", "--home-region", "eu-west-1"]
    )
    assert first.exit_code == 0, first.output
    account = boto3.client("sts").get_caller_identity()["Account"]
    storage = f"team-tfstate-{account}"
    assert (
        boto3.client("s3").get_bucket_location(Bucket=storage)["LocationConstraint"]
        == "eu-west-1"
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "second"))
    second = runner.invoke(main, args)
    assert second.exit_code == 0, second.output
    assert "eu-west-1" in second.output and "ops@example.org" in second.output


def test_outputs_version_and_newer_record(emulator: Emulator, log: Path) -> None:
    from importlib.metadata import version

    runner = CliRunner()
    assert version("alertx") in runner.invoke(main, ["--version"]).output
    args = ["deploy", "--yes", "--alert-email", "ops@example.org"]
    assert runner.invoke(main, args).exit_code == 0
    record = local_record("alertx")
    assert record["alertx_version"] == version("alertx")
    assert record["outputs"] == dict(
        function_name="cycle",
        config_table_name="config",
        state_table_name="state",
        alert_topic_arn="topic",
        settings_function_name="settings",
        settings_alias_arn="arn:aws:lambda:us-east-1:000000000000:function:settings:live",
    )
    record["alertx_version"] = "999.0.0"
    boto3.client("s3").put_object(
        Bucket=record["bucket"], Key="alertx/stack.json", Body=json.dumps(record)
    )
    result = runner.invoke(main, args)
    assert result.exit_code and "999.0.0" in result.output
    assert log.read_text().count("apply ") == 1


def test_2_1_1_updates_a_0_1_0_stack_which_then_refuses_0_1_0(
    emulator: Emulator, log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    args = ["deploy", "--yes", "--alert-email", "ops@example.org"]
    assert runner.invoke(main, args).exit_code == 0
    record = local_record("alertx") | {"alertx_version": "0.1.0"}
    obj = dict(Bucket=record["bucket"], Key="alertx/stack.json")
    s3 = boto3.client("s3")
    s3.put_object(**obj, Body=json.dumps(record))

    updated = runner.invoke(main, args)
    assert updated.exit_code == 0, updated.output
    assert json.load(s3.get_object(**obj)["Body"])["alertx_version"] == "2.1.1"

    monkeypatch.setattr("alertx.cli.version", lambda _: "0.1.0")
    refused = runner.invoke(main, args)
    assert refused.exit_code
    assert "newer AleRTX 2.1.1; upgrade AleRTX 0.1.0" in refused.output
    assert log.read_text().count("apply ") == 2


def test_remote_only_record_rejects_other_account(
    emulator: Emulator, log: Path
) -> None:
    s3 = boto3.client("s3")
    s3.create_bucket(Bucket="existing-bucket")
    s3.put_object(
        Bucket="existing-bucket",
        Key="alertx/stack.json",
        Body=json.dumps(dict(account="other", name="alertx")),
    )
    result = CliRunner().invoke(
        main, ["deploy", "--yes", "--state-bucket", "existing-bucket"]
    )
    assert result.exit_code and "belongs to account other" in result.output


def test_head_bucket_checks_expected_owner(emulator: Emulator) -> None:
    import click
    from botocore.stub import Stubber

    from alertx.cli.bucket import location

    s3 = boto3.client("s3")
    with Stubber(s3) as stub:
        stub.add_client_error(
            "head_bucket",
            "AccessDenied",
            http_status_code=403,
            expected_params={"Bucket": "external", "ExpectedBucketOwner": "owner"},
        )
        with pytest.raises(
            click.ClickException, match="Cannot access bucket external as owner owner"
        ):
            location(s3, "external", "owner")


def test_repair_before_plan_and_first_write(
    emulator: Emulator, log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = ["deploy", "--yes", "--alert-email", "ops@example.org"]
    runner = CliRunner()
    assert runner.invoke(main, args).exit_code == 0
    s3 = boto3.client("s3")
    bucket = local_record("alertx")["bucket"]
    versions = s3.list_object_versions(Bucket=bucket, Prefix="alertx/stack.json")[
        "Versions"
    ]
    assert all(v["VersionId"] != "null" for v in versions)
    s3.delete_public_access_block(Bucket=bucket)
    s3.delete_bucket_ownership_controls(Bucket=bucket)
    s3.put_bucket_encryption(
        Bucket=bucket,
        ServerSideEncryptionConfiguration={
            "Rules": [
                {"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "aws:kms"}}
            ]
        },
    )
    monkeypatch.setenv("FAKE_PLAN_FAILURE", "1")
    result = runner.invoke(main, args)
    assert result.exit_code and "plan" in result.output
    assert (
        s3.get_bucket_encryption(Bucket=bucket)["ServerSideEncryptionConfiguration"][
            "Rules"
        ][0]["ApplyServerSideEncryptionByDefault"]["SSEAlgorithm"]
        == "AES256"
    )
    assert all(
        s3.get_public_access_block(Bucket=bucket)[
            "PublicAccessBlockConfiguration"
        ].values()
    )
    assert s3.get_bucket_ownership_controls(Bucket=bucket)["OwnershipControls"][
        "Rules"
    ] == [{"ObjectOwnership": "BucketOwnerEnforced"}]


def test_record_refuses_state_bucket_change(emulator: Emulator, log: Path) -> None:
    runner = CliRunner()
    args = ["deploy", "--yes", "--alert-email", "ops@example.org"]
    assert runner.invoke(main, args).exit_code == 0
    boto3.client("s3").create_bucket(Bucket="alternate-bucket")
    result = runner.invoke(main, args + ["--state-bucket", "alternate-bucket"])
    assert result.exit_code and "recorded stack uses a different" in result.output


def test_existing_bucket_gets_first_record_before_apply(
    emulator: Emulator, log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s3 = boto3.client("s3")
    chosen_bucket("existing-bucket")
    monkeypatch.setenv("FAKE_PLAN_FAILURE", "1")
    result = CliRunner().invoke(
        main,
        [
            "deploy",
            "--yes",
            "--alert-email",
            "ops@example.org",
            "--state-bucket",
            "existing-bucket",
        ],
    )
    assert result.exit_code and "plan" in result.output
    assert (
        json.load(
            s3.get_object(Bucket="existing-bucket", Key="alertx/stack.json")["Body"]
        )["bucket_created"]
        is False
    )


def test_the_first_published_record_names_a_deployment_later_deploys_keep(
    emulator: Emulator, log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s3 = boto3.client("s3")
    args = ["deploy", "--yes", "--alert-email", "ops@example.org"]
    monkeypatch.setenv("FAKE_PLAN_FAILURE", "1")
    assert CliRunner().invoke(main, args).exit_code  # published before the plan, which failed
    [name] = [b["Name"] for b in s3.list_buckets()["Buckets"] if b["Name"].startswith("alertx-tfstate-")]
    first = json.load(s3.get_object(Bucket=name, Key="alertx/stack.json")["Body"])["deployment_id"]
    monkeypatch.delenv("FAKE_PLAN_FAILURE")

    assert CliRunner().invoke(main, args).exit_code == 0
    assert CliRunner().invoke(main, args).exit_code == 0

    assert re.fullmatch(r"[0-9a-f]{32}", first)
    assert json.load(s3.get_object(Bucket=name, Key="alertx/stack.json")["Body"])["deployment_id"] == first
    assert local_record("alertx")["deployment_id"] == first


def test_of_two_first_deploys_the_record_published_first_names_the_deployment(
    emulator: Emulator, log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s3 = boto3.client("s3")
    chosen_bucket("existing-bucket")
    made, raced = boto3.Session, list[bool]()

    def first_publish(params: dict[str, Any], **_: Any) -> None:  # another deploy publishes first
        if params["Key"] == "alertx/stack.json" and not raced:
            raced.append(True)
            winner = json.loads(params["Body"]) | {"deployment_id": "winner"}
            s3.put_object(Bucket="existing-bucket", Key="alertx/stack.json", Body=json.dumps(winner).encode())

    def session(*args: Any, **kwargs: Any) -> Any:
        new = made(*args, **kwargs)
        new.events.register("provide-client-params.s3.PutObject", first_publish)
        return new

    monkeypatch.setattr(boto3, "Session", session)

    result = CliRunner().invoke(
        main, ["deploy", "--yes", "--alert-email", "ops@example.org", "--state-bucket", "existing-bucket"])

    assert raced and result.exit_code == 0, result.output
    assert json.load(s3.get_object(Bucket="existing-bucket", Key="alertx/stack.json")["Body"])["deployment_id"] \
        == "winner"
    assert local_record("alertx")["deployment_id"] == "winner"


def test_implicit_name_is_scoped_to_account(
    emulator: Emulator, log: Path, tmp_path: Path
) -> None:
    path = tmp_path / "config/alertx/stacks.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"other/prod": dict(name="prod", account="other")}))
    result = CliRunner().invoke(
        main, ["deploy", "--yes", "--alert-email", "ops@example.org"]
    )
    assert result.exit_code == 0 and '"name": "alertx"' in result.output


@pytest.mark.parametrize("response,applied", [("y", False), ("yes", True)])
def test_first_interactive_deploy_reviews_destructive_plan(
    emulator: Emulator,
    log: Path,
    monkeypatch: pytest.MonkeyPatch,
    response: str,
    applied: bool,
) -> None:
    monkeypatch.setenv(
        "FAKE_PLAN",
        json.dumps(
            {
                "resource_changes": [
                    {
                        "address": "table.old",
                        "change": {"actions": ["delete", "create"]},
                    }
                ]
            }
        ),
    )
    answers = ["", "", "yes", "owner@example.org", "6.0", "", "", "", "", response]
    result = CliRunner().invoke(main, ["deploy"], input="\n".join(answers) + "\n")
    for message in [
        "Stack name",
        "Deploy with this identity?",
        "Probe frequency (minutes)",
        "Unused-Hold reminder delay",
        "state bucket and stack record",
        "replace table.old",
        "Type yes",
    ]:
        assert message in result.output, result.output
    assert (result.exit_code == 0) == applied
    assert ("apply " in log.read_text()) == applied


def test_missing_email_reports_required_flag(emulator: Emulator, log: Path) -> None:
    result = CliRunner().invoke(main, ["deploy", "--yes"])
    assert result.exit_code and "Supply --alert-email" in result.output
    assert "init" not in log.read_text()


@pytest.mark.parametrize("fresh_config", [False, True])
def test_redeploy_preserves_unknown_record_field(
    log: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fresh_config: bool
) -> None:
    from importlib.metadata import version

    runner = CliRunner()
    args = ["deploy", "--yes", "--alert-email", "ops@example.org"]
    assert runner.invoke(main, args).exit_code == 0
    record = local_record("alertx")
    record["alertx_version"] = version("alertx").rsplit(".", 1)[0] + ".999"
    record["future_setting"] = {"enabled": True}
    obj = dict(Bucket=record["bucket"], Key="alertx/stack.json")
    s3 = boto3.client("s3")
    s3.put_object(**obj, Body=json.dumps(record))
    if fresh_config:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "fresh"))
    result = runner.invoke(main, args)
    assert result.exit_code == 0, result.exception
    saved = json.load(s3.get_object(**obj)["Body"])
    assert saved["future_setting"] == record["future_setting"]
    assert local_record("alertx") == saved


def test_newer_minor_refused_before_reading_record_fields(log: Path) -> None:
    from importlib.metadata import version

    major, minor, _ = version("alertx").split(".")
    newer = f"{major}.{int(minor) + 1}.0"
    s3 = boto3.client("s3")
    s3.create_bucket(Bucket="future-bucket")
    s3.put_object(
        Bucket="future-bucket",
        Key="alertx/stack.json",
        Body=json.dumps({"alertx_version": newer, "future_schema": 2}),
    )
    result = CliRunner().invoke(
        main, ["deploy", "--yes", "--state-bucket", "future-bucket"]
    )
    assert result.exit_code and f"newer AleRTX {newer}; upgrade AleRTX" in result.output
    assert "init" not in log.read_text()


def test_partial_outputs_saved_after_apply(
    log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_MISSING_OUTPUT", "function_name")
    result = CliRunner().invoke(
        main, ["deploy", "--yes", "--alert-email", "ops@example.org"]
    )
    assert result.exit_code == 0, result.exception
    record = local_record("alertx")
    assert record["outputs"] == dict(
        config_table_name="config",
        state_table_name="state",
        alert_topic_arn="topic",
        settings_function_name="settings",
        settings_alias_arn="arn:aws:lambda:us-east-1:000000000000:function:settings:live",
    )
    assert record["last_deploy"]
    obj = boto3.client("s3").get_object(
        Bucket=record["bucket"], Key="alertx/stack.json"
    )
    assert json.load(obj["Body"]) == record


def test_same_name_in_two_accounts_has_separate_records(log: Path) -> None:
    from alertx.cli.stacks import save

    other = dict(name="alertx", account="other", bucket="other-bucket")
    save(other)
    result = CliRunner().invoke(
        main, ["deploy", "--yes", "--alert-email", "ops@example.org"]
    )
    assert result.exit_code == 0, result.output
    assert records()["other/alertx"] == other
    assert local_record("alertx")["bucket"] != other["bucket"]


def test_adopted_bucket_location_supplies_record_region(log: Path) -> None:
    chosen_bucket("regional-bucket", "eu-west-1")
    result = CliRunner().invoke(
        main,
        [
            "deploy",
            "--yes",
            "--alert-email",
            "ops@example.org",
            "--state-bucket",
            "regional-bucket",
        ],
    )
    assert result.exit_code == 0, result.output
    assert local_record("alertx")["region"] == "eu-west-1"


def test_state_bucket_conflicts_with_remote_record(log: Path) -> None:
    account = boto3.client("sts").get_caller_identity()["Account"]
    s3 = boto3.client("s3")
    s3.create_bucket(Bucket="existing-bucket")
    record = dict(
        account=account, name="alertx", region="us-east-1", bucket="different-bucket"
    )
    s3.put_object(
        Bucket="existing-bucket", Key="alertx/stack.json", Body=json.dumps(record)
    )
    result = CliRunner().invoke(
        main, ["deploy", "--yes", "--state-bucket", "existing-bucket"]
    )
    assert (
        result.exit_code
        and "State bucket conflicts with its stack record" in result.output
    )
    assert "init" not in log.read_text()


def test_existing_default_bucket_without_record_requires_adoption(log: Path) -> None:
    account = boto3.client("sts").get_caller_identity()["Account"]
    bucket = f"alertx-tfstate-{account}"
    boto3.client("s3").create_bucket(Bucket=bucket)
    result = CliRunner().invoke(main, ["deploy", "--yes"])
    assert (
        result.exit_code
        and f"Existing bucket {bucket} has no stack record" in result.output
    )
    assert "init" not in log.read_text()


@pytest.mark.parametrize(
    ("constraint", "expected"), [("EU", "eu-west-1"), (None, "us-east-1"), ("eu-south-2", "eu-south-2")]
)
def test_both_bucket_region_lookups_name_s3s_legacy_locations_as_regions(
    constraint: str | None, expected: str
) -> None:
    s3 = boto3.client("s3", region_name="us-east-1")
    with Stubber(s3) as stub:
        stub.add_response("head_bucket", {}, {"Bucket": "b", "ExpectedBucketOwner": "123456789012"})
        for _ in range(2):
            stub.add_response(
                "get_bucket_location", {"LocationConstraint": constraint} if constraint else {},
                {"Bucket": "b", "ExpectedBucketOwner": "123456789012"},
            )
        session = SimpleNamespace(region_name="us-east-1", client=lambda *_, **__: s3)

        assert storage.location(s3, "b", "123456789012") == expected
        assert storage.region(session, "b", "123456789012") == expected


@pytest.mark.parametrize("key", ["teardown.lock", "teardown.json"])
def test_deploy_refuses_while_a_teardown_is_in_progress(emulator: Emulator, log: Path, key: str) -> None:
    flags = ["deploy", "--yes", "--name", "example", "--alert-email", "admin@example.org"]
    assert CliRunner().invoke(main, flags).exit_code == 0
    bucket = local_record("example")["bucket"]
    boto3.client("s3").put_object(Bucket=bucket, Key=f"example/{key}", Body=b"{}")
    planned = log.read_text().count("plan ")

    result = CliRunner().invoke(main, flags)

    assert result.exit_code == 1, result.output
    assert "A teardown of stack example is in progress; finish it with `alertx teardown`." in result.output
    assert log.read_text().count("plan ") == planned


def test_deploy_refuses_a_teardown_that_starts_while_it_plans(
    emulator: Emulator, log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flags = ["deploy", "--yes", "--name", "example", "--alert-email", "admin@example.org"]
    assert CliRunner().invoke(main, flags).exit_code == 0
    bucket = local_record("example")["bucket"]
    real = terraform.destructive_changes

    def teardown_started(root: Path) -> list[tuple[str, str]]:
        boto3.client("s3").put_object(Bucket=bucket, Key="example/teardown.lock", Body=b"{}")
        return real(root)

    monkeypatch.setattr(terraform, "destructive_changes", teardown_started)
    applied = log.read_text().count("apply ")

    result = CliRunner().invoke(main, flags)

    assert result.exit_code == 1, result.output
    assert "A teardown of stack example is in progress" in result.output
    assert log.read_text().count("apply ") == applied


class Clock:
    """A monotonic clock that only moves when deploy sleeps."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(storage, "sleep", clock.sleep, raising=False)
    monkeypatch.setattr(storage, "monotonic", clock.monotonic, raising=False)
    return clock


# https://docs.aws.amazon.com/AmazonS3/latest/API/ErrorResponses.html#ErrorCodeList
RELEASING = "A conflicting conditional operation is currently in progress against this resource. Try again."
CREATE = {"Bucket": "b", "ObjectOwnership": "BucketOwnerEnforced",
          "CreateBucketConfiguration": {"LocationConstraint": "us-east-2"}}
WAITING = (
    "S3 is still releasing the name of the recently deleted state bucket b; retrying (up to 15 min). "
    "To skip the wait, deploy with `--state-bucket <an existing versioned bucket>`"
)


def test_a_state_bucket_name_s3_is_still_releasing_is_created_once_released(
    clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    # S3 queues a deleted bucket's name for deletion; recreating it meanwhile is OperationAborted.
    # https://repost.aws/knowledge-center/s3-conflicting-conditional-operation
    s3 = boto3.client("s3", region_name="us-east-2")
    with Stubber(s3) as stub:
        for _ in range(3):
            stub.add_client_error("create_bucket", "OperationAborted", RELEASING, 409, expected_params=CREATE)
        stub.add_response("create_bucket", {"Location": "/b"}, CREATE)

        storage.create(s3, "b", "us-east-2")

        stub.assert_no_pending_responses()
    assert capsys.readouterr().err.count(WAITING) == 1
    assert len(clock.sleeps) == 3 and clock.sleeps == sorted(clock.sleeps) and clock.now < 900


def test_a_state_bucket_name_s3_does_not_release_within_15_minutes_is_refused_with_the_way_around(
    clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    import click

    s3 = boto3.client("s3", region_name="us-east-2")
    with Stubber(s3) as stub:
        for _ in range(40):
            stub.add_client_error("create_bucket", "OperationAborted", RELEASING, 409, expected_params=CREATE)

        with pytest.raises(click.ClickException) as refused:
            storage.create(s3, "b", "us-east-2")

    assert clock.now == 900  # the last attempt is at the 15-minute mark, none after
    assert refused.value.message == (
        "S3 is still releasing the name of the recently deleted state bucket b after 15 min. "
        "To skip the wait, deploy with `--state-bucket <an existing versioned bucket>`."
    )
    assert capsys.readouterr().err.count(WAITING) == 1


def test_a_bucket_of_that_name_owned_by_you_meanwhile_is_not_adopted(clock: Clock) -> None:
    # Only --state-bucket adopts an existing bucket; deploy never takes one as its own.
    s3 = boto3.client("s3", region_name="us-east-2")
    with Stubber(s3) as stub:
        stub.add_client_error("create_bucket", "OperationAborted", RELEASING, 409, expected_params=CREATE)
        stub.add_client_error("create_bucket", "BucketAlreadyOwnedByYou", http_status_code=409,
                              expected_params=CREATE)

        with pytest.raises(ClientError, match="BucketAlreadyOwnedByYou"):
            storage.create(s3, "b", "us-east-2")

        stub.assert_no_pending_responses()


def test_a_deploy_whose_bucket_name_s3_keeps_releasing_creates_nothing(
    emulator: Emulator, log: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def releasing(**_: Any) -> None:
        raise ClientError({"Error": {"Code": "OperationAborted", "Message": RELEASING},
                           "ResponseMetadata": {"HTTPStatusCode": 409}}, "CreateBucket")

    plain = boto3.Session

    def session(*args: Any, **kwargs: Any) -> Any:
        made = plain(*args, **kwargs)
        made.events.register("before-call.s3.CreateBucket", releasing)
        return made

    monkeypatch.setattr(boto3, "Session", session)

    result = CliRunner().invoke(main, ["deploy", "--yes", "--name", "example", "--alert-email", "a@example.org"])

    assert result.exit_code == 1, result.output
    assert "after 15 min. To skip the wait, deploy with `--state-bucket <an existing versioned bucket>`." in (
        result.output)
    monkeypatch.setattr(boto3, "Session", plain)
    assert not boto3.client("s3").list_buckets()["Buckets"]
    assert not log.exists() or "plan " not in log.read_text()
    assert not records()


@pytest.fixture
def no_default_region(emulator: Emulator, log: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A login with no default region: no AWS_REGION or AWS_DEFAULT_REGION, no region in the profile."""
    monkeypatch.delenv("AWS_REGION")
    monkeypatch.delenv("AWS_DEFAULT_REGION")
    config = tmp_path / "aws-config"
    config.write_text("".join(
        line for line in (emulator.config_dir / "config").read_text().splitlines(keepends=True)
        if not line.strip().startswith("region")))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    boto3.DEFAULT_SESSION = None
    assert boto3.Session().region_name is None
    plain = boto3.Session.client

    def client(self: Any, service: str, region_name: str | None = None, **kwargs: Any) -> Any:
        # Real AWS answers STS with no region at its global endpoint, signed for us-east-1; a
        # custom endpoint URL, as the emulator's, needs a region to sign.
        if service == "sts" and region_name is None and self.region_name is None:
            region_name = "us-east-1"
        return plain(self, service, region_name=region_name, **kwargs)

    monkeypatch.setattr(boto3.Session, "client", client)


def test_a_first_deploy_with_no_default_region_asks_for_the_home_region(
    log: Path, no_default_region: None
) -> None:
    answers = ["", "eu-west-1", "yes", "owner@example.org", "", "", "", "", "", "yes"]
    result = CliRunner().invoke(main, ["deploy"], input="\n".join(answers) + "\n")

    assert result.exit_code == 0, (result.output, result.exception)
    assert "Home region:" in result.output
    assert local_record("alertx")["region"] == "eu-west-1"
    assert "apply " in log.read_text()


def test_a_first_deploy_with_no_default_region_and_yes_names_the_flag(
    log: Path, no_default_region: None
) -> None:
    result = CliRunner().invoke(main, ["deploy", "--yes", "--alert-email", "ops@example.org"])

    assert result.exit_code, result.output
    # The pinned SDK reads AWS_DEFAULT_REGION for a session's region, not AWS_REGION.
    assert "--home-region" in result.output and "AWS_DEFAULT_REGION" in result.output
    assert "malformed" not in result.output
    assert not boto3.client("s3", region_name="us-east-1").list_buckets()["Buckets"]


def test_a_second_machine_with_no_default_region_finds_the_region_in_the_default_bucket(
    log: Path, no_default_region: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    args = ["deploy", "--yes", "--name", "team"]
    first = CliRunner().invoke(main, args + ["--alert-email", "ops@example.org", "--home-region", "eu-west-1"])
    assert first.exit_code == 0, first.output
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "second"))

    second = CliRunner().invoke(main, args)

    assert second.exit_code == 0, (second.output, second.exception)
    assert "Region eu-west-1" in second.output
    assert local_record("team")["region"] == "eu-west-1"


def test_a_second_machine_with_no_default_region_finds_the_region_in_the_chosen_bucket(
    log: Path, no_default_region: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    chosen_bucket("regional-bucket", "eu-west-1")
    args = ["deploy", "--yes", "--state-bucket", "regional-bucket"]
    first = CliRunner().invoke(main, args + ["--alert-email", "ops@example.org", "--home-region", "eu-west-1"])
    assert first.exit_code == 0, first.output
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "second"))

    second = CliRunner().invoke(main, args)

    assert second.exit_code == 0, (second.output, second.exception)
    assert "Region eu-west-1" in second.output
    assert local_record("alertx")["region"] == "eu-west-1"


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Standard input is a terminal, as CliRunner's never is."""
    monkeypatch.setattr(questions, "interactive", lambda: True)


def test_an_interactive_deploy_explains_each_question_once_just_above_it(
    emulator: Emulator, log: Path, terminal: None
) -> None:
    answers = ["", "", "yes", "owner@example.org", "", "", "", "", "", "yes"]
    result = CliRunner().invoke(main, ["deploy"], input="\n".join(answers) + "\n")

    assert result.exit_code == 0, result.output
    for key, label in LABELS.items():
        lines = HELP[key]
        assert lines and all(result.output.count(line) == 1 for line in lines), (key, result.output)
        assert "\n".join(lines) + "\n" + label in result.output, (key, result.output)


def test_yes_and_flag_given_values_print_no_help(emulator: Emulator, log: Path, terminal: None) -> None:
    result = CliRunner().invoke(main, ["deploy", "--yes", "--alert-email", "ops@example.org"])
    assert result.exit_code == 0, result.output
    assert not [line for lines in HELP.values() for line in lines if line in result.output]

    flags = ["--name", "alertx", "--home-region", "us-east-1", "--alert-email", "ops@example.org"]
    answers = ["yes", "", "", "", "", "", "yes"]
    result = CliRunner().invoke(main, ["deploy", *flags], input="\n".join(answers) + "\n")
    assert result.exit_code == 0, result.output
    for key in ("name", "home_region", "alert_email"):
        assert HELP[key][0] not in result.output
    assert HELP["probe_frequency_minutes"][0] in result.output


def test_piped_answers_get_the_same_questions_and_no_help(emulator: Emulator, log: Path) -> None:
    answers = ["", "", "yes", "owner@example.org", "", "", "", "", "", "yes"]
    result = CliRunner().invoke(main, ["deploy"], input="\n".join(answers) + "\n")

    assert result.exit_code == 0, result.output
    assert all(f"{label}" in result.output for label in LABELS.values()), result.output
    assert not [line for lines in HELP.values() for line in lines if line in result.output]


def test_the_extra_tags_example_in_the_help_is_tags_deploy_accepts() -> None:
    assert f"Example: {EXTRA_TAGS_EXAMPLE}." in HELP["extra_tags"][1]
    example = json.loads(EXTRA_TAGS_EXAMPLE)
    assert example and extra_tags_errors(example) == []


def test_the_region_and_email_examples_in_the_help_are_values_deploy_accepts() -> None:
    assert "for example us-east-1." in HELP["home_region"][0]
    validate_location("home_region", "us-east-1")
    assert "for example ops@example.com." in HELP["alert_email"][0]
    assert collect({"alert_email": "ops@example.com"}, {}, yes=True)["alert_email"] == "ops@example.com"


def test_the_deploy_page_quotes_the_questions_as_deploy_prints_them(
    emulator: Emulator, log: Path, terminal: None
) -> None:
    page = (Path(__file__).resolve().parents[1] / "docs/deploy.md").read_text()
    quoted = page.split("## What `alertx deploy` asks", 1)[1].split("```text\n", 1)[1].split("```", 1)[0]
    answers = ["", "", "y", "you@example.com", "", "", "", "", "", "yes"]  # as the page answers them
    result = CliRunner().invoke(main, ["deploy"], input="\n".join(answers) + "\n")
    assert result.exit_code == 0, result.output

    def transcript(text: str) -> list[str]:
        """The lines, without the identity lines, which name the account and its role."""
        return [line.rstrip() for line in text.splitlines() if not line.startswith(("Account ", "ARN "))]

    printed = transcript(result.output)
    last = next(i for i, line in enumerate(printed) if line.startswith(LABELS["extra_tags"]))
    assert transcript(quoted) == printed[: last + 1]


def pending_alert_email(
    monkeypatch: pytest.MonkeyPatch, *endpoints: str, faults: FaultLayer | None = None, terminal: bool = True
) -> list[dict[str, Any]]:
    """The stack's topic with unconfirmed email subscriptions (default: ops@example.org), as
    earlier applies left them, named by the fake apply's output; and the Subscribe calls the
    CLI makes from now on; ``faults``, if given, scripts the CLI's sessions at cycle 0;
    ``terminal``: whether stdin is a terminal."""
    sns = boto3.client("sns")
    topic = sns.create_topic(Name="alertx-alerts")["TopicArn"]
    for endpoint in endpoints or ("ops@example.org",):
        sns.subscribe(TopicArn=topic, Protocol="email", Endpoint=endpoint)
    monkeypatch.setenv("FAKE_TOPIC_ARN", topic)
    monkeypatch.setattr(questions, "interactive", lambda: terminal)
    subscribes: list[dict[str, Any]] = []
    made = boto3.Session
    if faults:
        faults.cycle = 0

    def session(*args: Any, **kwargs: Any) -> Any:
        new = made(*args, **kwargs)
        if faults:
            faults.install(new)
        new.events.register("provide-client-params.sns.Subscribe", lambda params, **_: subscribes.append(dict(params)))
        return new

    monkeypatch.setattr(boto3, "Session", session)
    return subscribes


def confirmed(response: dict[str, Any]) -> None:
    """The listing as SNS answers it once the link is clicked: the emulator cannot click it."""
    for s in response["Subscriptions"]:
        if s["SubscriptionArn"] == "PendingConfirmation":
            s["SubscriptionArn"] = f"{s['TopicArn']}:0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"


def applied(log: Path) -> bool:
    """Whether the fake terraform has applied yet."""
    return log.exists() and "apply " in log.read_text()


INTERACTIVE = "\n".join(["", "", "y", *[""] * 5, "y"]) + "\n"  # name, region, identity, settings, apply


UNCONFIRMED = ("Alert email: not confirmed. AWS does not deliver Alerts to this address until you click Confirm subscription "
               "in the email from AWS Notifications. To send it again: alertx deploy")
RESEND = "If ops@example.org is still not confirmed after the apply, send the confirmation email again? [Y/n]"


def test_yes_before_the_apply_sends_the_confirmation_again_if_still_pending_after_it(
    log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subscribes = pending_alert_email(monkeypatch)
    real, asked = click.confirm, []

    def before_the_apply(text: str, **kwargs: Any) -> bool:
        asked.append((text, applied(log)))
        return bool(real(text, **kwargs))

    monkeypatch.setattr(click, "confirm", before_the_apply)
    result = CliRunner().invoke(main, ["deploy", "--alert-email", "ops@example.org"], input=INTERACTIVE + "Y\n")

    assert result.exit_code == 0, result.output
    assert asked == [(RESEND.removesuffix(" [Y/n]"), False)]
    assert RESEND + ": Y\n" in result.output
    assert [(s["Protocol"], s["Endpoint"]) for s in subscribes] == [("email", "ops@example.org")]
    assert subscribes[0]["TopicArn"].endswith(":alertx-alerts")
    assert UNCONFIRMED + "\n" in result.output
    assert "Confirmation email sent again to ops@example.org.\n" in result.output


def test_the_resend_goes_to_the_address_this_deploy_applies_not_an_old_pending_one(
    log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pending_alert_email(monkeypatch, "old@example.org", "ops@example.org")
    assert CliRunner().invoke(main, ["deploy", "--yes", "--alert-email", "old@example.org"]).exit_code == 0
    subscribes = pending_alert_email(monkeypatch)  # the same topic, its subscriptions as they are

    result = CliRunner().invoke(main, ["deploy", "--alert-email", "ops@example.org"], input=INTERACTIVE + "Y\n")

    assert result.exit_code == 0, result.output
    assert [(s["Protocol"], s["Endpoint"]) for s in subscribes] == [("email", "ops@example.org")]


def test_yes_sends_nothing_if_the_address_was_confirmed_by_the_time_of_the_apply(
    log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subscribes = pending_alert_email(monkeypatch, faults=(faults := FaultLayer()))
    faults.edit_response("ListSubscriptionsByTopic", lambda r: confirmed(r) if applied(log) else None, cycles=[0])

    result = CliRunner().invoke(main, ["deploy", "--alert-email", "ops@example.org"], input=INTERACTIVE + "Y\n")

    assert result.exit_code == 0, result.output
    assert RESEND + ": Y\n" in result.output
    assert subscribes == []
    assert "Alert email: ops@example.org is confirmed now: the confirmation email was not sent again.\n" in result.output
    assert "Alert email: not confirmed" not in result.output


def test_a_failed_read_after_the_apply_sends_nothing_and_says_which_check_failed(
    log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subscribes = pending_alert_email(monkeypatch, faults=(faults := FaultLayer()))
    faults.error("ListSubscriptionsByTopic", "AuthorizationError", cycles=[0], when=lambda _: applied(log))

    result = CliRunner().invoke(main, ["deploy", "--alert-email", "ops@example.org"], input=INTERACTIVE + "Y\n")

    assert result.exit_code == 0, result.output
    assert subscribes == []
    assert "Alert email: unknown (AuthorizationError: Scripted by the fault layer.)\n" in result.output
    assert ("The confirmation email was not sent again: the subscriptions of the alert topic could not be read "
            "after the apply.\n") in result.output
    assert "run: alertx request add\n" in result.output


def test_deploy_with_yes_warns_of_an_unconfirmed_alert_email_and_sends_nothing(
    log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subscribes = pending_alert_email(monkeypatch)

    result = CliRunner().invoke(main, ["deploy", "--yes", "--alert-email", "ops@example.org"])

    assert result.exit_code == 0, result.output
    assert UNCONFIRMED + "\n" in result.output
    assert "send the confirmation email again?" not in result.output
    assert subscribes == []


def test_without_a_terminal_deploy_does_not_ask_and_sends_nothing(log: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    subscribes = pending_alert_email(monkeypatch, terminal=False)

    result = CliRunner().invoke(main, ["deploy", "--alert-email", "ops@example.org"], input=INTERACTIVE + "Y\n")

    assert result.exit_code == 0, result.output
    assert UNCONFIRMED + "\n" in result.output
    assert "send the confirmation email again?" not in result.output
    assert subscribes == []


def test_an_interactive_deploy_declined_sends_nothing(log: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    subscribes = pending_alert_email(monkeypatch)
    result = CliRunner().invoke(main, ["deploy", "--alert-email", "ops@example.org"], input=INTERACTIVE + "n\n")

    assert result.exit_code == 0, result.output
    assert RESEND + ": n\n" in result.output
    assert UNCONFIRMED + "\n" in result.output
    assert subscribes == []


def test_the_end_of_input_at_the_resend_question_declines_it(log: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    subscribes = pending_alert_email(monkeypatch)

    result = CliRunner().invoke(main, ["deploy", "--alert-email", "ops@example.org"], input=INTERACTIVE)

    assert result.exit_code == 0, result.output
    assert RESEND + ": \n" in result.output
    assert log.read_text().count("apply ") == 1  # the apply still goes ahead
    assert subscribes == []


def test_deploy_says_nothing_of_a_confirmed_alert_email(log: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    subscribes = pending_alert_email(monkeypatch, faults=(faults := FaultLayer()))
    faults.edit_response("ListSubscriptionsByTopic", confirmed, cycles=[0])

    result = CliRunner().invoke(main, ["deploy", "--alert-email", "ops@example.org"], input=INTERACTIVE)

    assert result.exit_code == 0, result.output
    assert "Alert email" not in result.output
    assert "send the confirmation email again?" not in result.output
    assert subscribes == []


def test_a_first_deploy_says_the_confirmation_email_was_sent_and_asks_nothing(
    log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subscribes = pending_alert_email(monkeypatch)  # as the apply leaves it
    monkeypatch.setenv("FAKE_PLAN", json.dumps({"resource_changes": [{
        "address": "module.alertx.aws_sns_topic_subscription.alert_email[0]", "change": {"actions": ["create"]}}]}))

    result = CliRunner().invoke(main, ["deploy", "--alert-email", "ops@example.org"], input=INTERACTIVE)

    assert result.exit_code == 0, result.output
    assert "Alert email: AWS sent the confirmation email to ops@example.org.\n" in result.output
    assert "send the confirmation email again?" not in result.output
    assert subscribes == []


def test_a_failed_resend_is_said_and_the_deploy_succeeds(log: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    subscribes = pending_alert_email(monkeypatch, faults=(faults := FaultLayer()))
    faults.error("Subscribe", "AuthorizationError", cycles=[0])

    result = CliRunner().invoke(main, ["deploy", "--alert-email", "ops@example.org"], input=INTERACTIVE + "Y\n")

    assert result.exit_code == 0, result.output
    assert ("The confirmation email was not sent again: An error occurred (AuthorizationError) when calling the "
            "Subscribe operation: Scripted by the fault layer.\n") in result.output
    assert subscribes != [] and "run: alertx request add\n" in result.output


def test_a_lock_release_failure_after_the_resend_says_it_was_sent_and_names_the_lock(
    log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subscribes = pending_alert_email(monkeypatch, faults=(faults := FaultLayer()))
    faults.error("DeleteObject", "AccessDenied", cycles=[0], when=lambda params: params["Key"] == "alertx/deploy.lock")

    result = CliRunner().invoke(main, ["deploy", "--alert-email", "ops@example.org"], input=INTERACTIVE + "Y\n")

    assert result.exit_code == 1, result.output
    assert [s["Endpoint"] for s in subscribes] == ["ops@example.org"]
    assert "Confirmation email sent again to ops@example.org.\n" in result.output
    assert "not sent again" not in result.output
    [record] = records().values()
    assert (f"Error: The deploy lock s3://{record['bucket']}/alertx/deploy.lock was not released (An error occurred "
            "(AccessDenied) when calling the DeleteObject operation: Scripted by the fault layer.). The apply "
            "succeeded. If no deploy is running, remove the lock.\n") in result.output


def test_a_lost_subscribe_reply_says_the_subscription_could_not_be_verified(
    log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subscribes = pending_alert_email(monkeypatch, "other@example.org", faults=(faults := FaultLayer()))
    faults.reply_lost("Subscribe", cycles=[0])  # SNS subscribes ops@, and its reply never arrives

    result = CliRunner().invoke(main, ["deploy", "--alert-email", "ops@example.org"], input=INTERACTIVE + "Y\n")

    assert result.exit_code == 0, result.output
    assert [s["Endpoint"] for s in subscribes] == ["ops@example.org"]
    assert ("The alert email subscription could not be verified (Read timeout on endpoint URL: \"scripted by the "
            "fault layer\"). Run alertx status to check it.\n") in result.output
    assert "was not subscribed" not in result.output and "not sent again" not in result.output
    assert "is not subscribed" not in result.output and "To subscribe it again" not in result.output  # stale


def test_a_lost_lock_delete_reply_says_the_lock_may_not_be_released(
    log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pending_alert_email(monkeypatch, faults=(faults := FaultLayer()))
    faults.reply_lost("DeleteObject", cycles=[0], when=lambda params: params["Key"] == "alertx/deploy.lock")

    result = CliRunner().invoke(main, ["deploy", "--alert-email", "ops@example.org"], input=INTERACTIVE + "Y\n")

    assert result.exit_code == 1, result.output
    assert "Confirmation email sent again to ops@example.org.\n" in result.output
    [record] = records().values()
    assert (f"Error: The deploy lock s3://{record['bucket']}/alertx/deploy.lock may not be released (Read timeout "
            "on endpoint URL: \"scripted by the fault layer\"). Check whether it still exists before you remove "
            "it.") in result.output
    assert "was not released" not in result.output and "remove the lock." not in result.output


def test_a_failed_publication_and_a_failed_lock_release_say_both(log: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pending_alert_email(monkeypatch, faults=(faults := FaultLayer()))
    faults.error("PutObject", "AccessDenied", cycles=[0],
                 when=lambda params: params["Key"] == "alertx/terraform.tfvars.json" and applied(log))
    faults.error("DeleteObject", "AccessDenied", cycles=[0], when=lambda params: params["Key"] == "alertx/deploy.lock")

    result = CliRunner().invoke(main, ["deploy", "--yes", "--alert-email", "ops@example.org"])

    assert result.exit_code == 1, result.output
    [bucket] = [b["Name"] for b in boto3.client("s3").list_buckets()["Buckets"]]
    assert (f"The deploy lock s3://{bucket}/alertx/deploy.lock was not released (An error occurred "
            "(AccessDenied) when calling the DeleteObject operation: Scripted by the fault layer.).\n") in result.output
    assert ("An error occurred (AccessDenied) when calling the PutObject operation: Scripted by the fault layer."
            in result.output.splitlines()[-1])


def test_a_teardown_started_while_the_question_is_open_stops_the_apply_and_sends_nothing(
    log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subscribes = pending_alert_email(monkeypatch)
    assert CliRunner().invoke(main, ["deploy", "--yes", "--alert-email", "ops@example.org"]).exit_code == 0
    real = click.confirm

    def teardown_meanwhile(text: str, **kwargs: Any) -> bool:
        [record] = records().values()
        boto3.client("s3").put_object(Bucket=record["bucket"], Key="alertx/teardown.lock", Body=b"{}")
        return bool(real(text, **kwargs))

    monkeypatch.setattr(click, "confirm", teardown_meanwhile)
    result = CliRunner().invoke(main, ["deploy", "--alert-email", "ops@example.org"], input=INTERACTIVE + "Y\n")

    assert result.exit_code == 1, result.output
    assert "A teardown of stack alertx is in progress" in result.output
    assert log.read_text().count("apply ") == 1  # only the first deploy's
    assert subscribes == []


def test_a_denied_read_during_deploy_says_unknown_asks_nothing_and_the_deploy_succeeds(
    log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subscribes = pending_alert_email(monkeypatch, faults=(faults := FaultLayer()))
    faults.error("ListSubscriptionsByTopic", "AuthorizationError", cycles=[0])

    result = CliRunner().invoke(main, ["deploy", "--alert-email", "ops@example.org"], input=INTERACTIVE)

    assert result.exit_code == 0, result.output
    assert "Alert email: unknown (AuthorizationError: Scripted by the fault layer.)\n" in result.output
    assert "send the confirmation email again?" not in result.output
    assert subscribes == []


def test_with_two_stacks_the_warning_names_the_stack_to_deploy(log: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert CliRunner().invoke(main, ["deploy", "--yes", "--name", "other", "--alert-email", "ops@example.org"]).exit_code == 0
    pending_alert_email(monkeypatch)

    result = CliRunner().invoke(main, ["deploy", "--yes", "--name", "alertx", "--alert-email", "ops@example.org"])

    assert result.exit_code == 0, result.output
    assert UNCONFIRMED.replace("alertx deploy", "alertx deploy --stack alertx") + "\n" in result.output


def test_a_failed_identity_read_after_the_apply_does_not_fail_the_deploy(
    log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pending_alert_email(monkeypatch, faults=(faults := FaultLayer()))
    faults.edit_response("ListSubscriptionsByTopic", confirmed, cycles=[0])
    faults.error("GetCallerIdentity", "ExpiredToken", cycles=[0], when=lambda _: applied(log))

    result = CliRunner().invoke(main, ["deploy", "--yes", "--alert-email", "ops@example.org"])

    assert result.exit_code == 0, result.output
    assert "run: alertx request add\n" in result.output


def test_a_failed_identity_read_after_the_apply_gives_the_bare_deploy_command(
    log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pending_alert_email(monkeypatch, faults=(faults := FaultLayer()))
    faults.error("GetCallerIdentity", "ExpiredToken", cycles=[0], when=lambda _: applied(log))

    result = CliRunner().invoke(main, ["deploy", "--yes", "--alert-email", "ops@example.org"])

    assert result.exit_code == 0, result.output
    assert UNCONFIRMED + "\n" in result.output


MISSING = ("Alert email: ops@example.org is not subscribed to the alert topic, so no Alert reaches it. "
           "To subscribe it again: alertx deploy")


def test_yes_before_the_apply_subscribes_a_missing_alert_email_once(
    log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subscribes = pending_alert_email(monkeypatch, "other@example.org")  # AWS deleted ops@ after 48 hours

    result = CliRunner().invoke(main, ["deploy", "--alert-email", "ops@example.org"], input=INTERACTIVE + "Y\n")

    assert result.exit_code == 0, result.output
    assert RESEND + ": Y\n" in result.output
    assert "is not subscribed" not in result.output and "To subscribe it again" not in result.output
    assert [(s["Protocol"], s["Endpoint"]) for s in subscribes] == [("email", "ops@example.org")]
    assert subscribes[0]["TopicArn"].endswith(":alertx-alerts")
    assert ("Subscribed ops@example.org to the alert topic: AWS sent the confirmation email.\n"
            "Click Confirm subscription in the email from AWS Notifications.\n") in result.output


def test_deploy_with_yes_warns_of_a_missing_alert_email_and_subscribes_nothing(
    log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subscribes = pending_alert_email(monkeypatch, "other@example.org")

    result = CliRunner().invoke(main, ["deploy", "--yes", "--alert-email", "ops@example.org"])

    assert result.exit_code == 0, result.output
    assert MISSING + "\n" in result.output
    assert "send the confirmation email again?" not in result.output
    assert subscribes == []


def test_an_interactive_deploy_declining_to_subscribe_a_missing_alert_email_subscribes_nothing(
    log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subscribes = pending_alert_email(monkeypatch, "other@example.org")

    result = CliRunner().invoke(main, ["deploy", "--alert-email", "ops@example.org"], input=INTERACTIVE + "n\n")

    assert result.exit_code == 0, result.output
    assert MISSING + "\n" in result.output
    assert RESEND + ": n\n" in result.output
    assert subscribes == []


def test_the_stack_record_does_not_name_the_alert_email(log: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The saved settings are the only source of the address: a record's copy could be stale.
    assert CliRunner().invoke(main, ["deploy", "--yes", "--alert-email", "ops@example.org"]).exit_code == 0
    record = local_record("alertx")
    remote = json.load(boto3.client("s3").get_object(Bucket=record["bucket"], Key="alertx/stack.json")["Body"])

    assert not {"alert_email", "alert_email_deploy"} & (set(record) | set(remote))


def test_a_record_with_the_earlier_alert_email_fields_still_deploys_and_keeps_them(
    log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = ["deploy", "--yes", "--alert-email", "ops@example.org"]
    assert CliRunner().invoke(main, args).exit_code == 0
    record = local_record("alertx") | {"alert_email": "old@example.org", "alert_email_deploy": "x"}
    obj = dict(Bucket=record["bucket"], Key="alertx/stack.json")
    boto3.client("s3").put_object(**obj, Body=json.dumps(record))

    again = CliRunner().invoke(main, args)

    assert again.exit_code == 0, again.output
    kept = json.load(boto3.client("s3").get_object(**obj)["Body"])
    assert (kept["alert_email"], kept["alert_email_deploy"]) == ("old@example.org", "x")  # as an older CLI keeps them


@pytest.mark.parametrize("body", [b"[]", b'[["alert_email", "old@example.org"]]'], ids=["list", "pairs"])
def test_deploy_repairs_saved_settings_that_are_not_a_json_object(
    log: Path, monkeypatch: pytest.MonkeyPatch, body: bytes
) -> None:
    args = ["deploy", "--yes", "--alert-email", "ops@example.org"]
    assert CliRunner().invoke(main, args).exit_code == 0
    obj = dict(Bucket=local_record("alertx")["bucket"], Key="alertx/terraform.tfvars.json")
    boto3.client("s3").put_object(**obj, Body=body)

    again = CliRunner().invoke(main, ["deploy", "--alert-email", "x@example.org", "--yes"])

    assert again.exit_code == 0, again.output
    saved = json.load(boto3.client("s3").get_object(**obj)["Body"])
    assert isinstance(saved, dict) and saved["alert_email"] == "x@example.org"
    assert log.read_text().count("apply ") == 2
