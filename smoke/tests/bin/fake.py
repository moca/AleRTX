#!/usr/bin/env python3
"""Stateful command boundary for the smoke. Unrecognised operations fail closed."""

import fcntl
import fnmatch
import json
import os
import re
import signal
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

path = Path(os.environ["FAKE_STATE"])
lock = path.with_suffix(".lock").open("w")
fcntl.flock(lock, fcntl.LOCK_EX)
w = json.loads(path.read_text()) if path.exists() else {"rows": {}, "requests": []}
tool = Path(sys.argv[0]).name
a = sys.argv[1:]
key = " ".join(a[:2])
# The sandbox inputs, as smoke/live.py reads them (the test sets the placeholders).
account = os.environ["SMOKE_ACCOUNT_ID"]
project_role = os.environ["SMOKE_PROJECT_ROLE_ARN"].rsplit("/", 1)[-1]
iam_path = os.environ["SMOKE_IAM_PATH"]
project_tag = os.environ["SMOKE_PROJECT_TAG"]
stack = w.get("name", "")
home = os.getenv("AWS_REGION", "us-east-2")
multi = home == "eu-west-1"
region = a[a.index("--region") + 1] if "--region" in a else home
prefixes = {
    "us-east-1": "use1",
    "ap-northeast-1": "apne1",
    "us-west-2": "usw2",
    "eu-west-1": "euw1",
    "us-east-2": "use2",
}
az = prefixes.get(region, "unused") + "-az2"
group = f"arn:aws:resource-groups:{'us-west-2' if multi else home}:{account}:group/{stack}"
topic = f"arn:aws:sns:{home}:{account}:{stack}-alerts"
scenario = os.getenv("SCENARIO", "")
# https://docs.aws.amazon.com/scheduler/latest/APIReference/API_UpdateSchedule.html
UPDATE_SCHEDULE_FIELDS = {
    "ActionAfterCompletion", "ClientToken", "Description", "EndDate", "FlexibleTimeWindow", "GroupName",
    "KmsKeyArn", "Name", "ScheduleExpression", "ScheduleExpressionTimezone", "StartDate", "State", "Target",
}


def save() -> None:
    pending = path.with_suffix(".new")
    pending.write_text(json.dumps(w))
    pending.replace(path)


def arg(k: str) -> str:
    return a[a.index(k) + 1]


def fail(point: str) -> None:
    if scenario == point and not w.get("failed"):
        w["failed"] = point
        save()
        if os.getenv("KILL_PHASE"):
            os.killpg(os.getpgid(os.getppid()), signal.SIGKILL)
        sys.exit(17)


def reservation(name: str, tags: dict[str, str], count: int = 1, at: str | None = None) -> None:
    start = datetime.now(UTC) - timedelta(hours=20 if scenario == "cost" else 0)
    if scenario == "regional-cost" and name in ("reference", "fallback"):
        start -= timedelta(hours=5 if name == "reference" else 8)
    w["rows"]["cr-" + name] = dict(
        CapacityReservationId="cr-" + name,
        OwnerId=account,
        InstanceType="g4dn.xlarge",
        InstancePlatform="Linux/UNIX",
        AvailabilityZone=(at + "b") if at else w.get("zone", "us-east-2a"),
        EndDateType="limited",
        AvailabilityZoneId=prefixes[at or ("ap-northeast-1" if multi else home)] + "-az2",
        Tenancy="default",
        StartDate=start.isoformat(),
        TotalInstanceCount=count,
        State="active",
        Tags=[{"Key": k, "Value": v} for k, v in tags.items()],
    )


def change(rid: str) -> None:
    """Before changing reservation ``rid``: EC2 is eventually consistent, so for STALE_SECONDS
    its describes still show the row as it was."""
    if seconds := float(os.getenv("STALE_SECONDS", "0")):
        until = (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat()
        w.setdefault("stale", {})[rid] = dict(row=json.loads(json.dumps(w["rows"][rid])), until=until)


def described(rid: str) -> dict:
    stale = w.get("stale", {}).get(rid)
    if stale and datetime.now(UTC) < datetime.fromisoformat(stale["until"]):
        w["stale_served"] = True
        return stale["row"]
    return w["rows"][rid]


def delete_bucket() -> None:
    """S3 lists a deleted bucket for a while; HeadBucket already answers 404.
    https://docs.aws.amazon.com/AmazonS3/latest/userguide/Welcome.html#ConsistencyModel"""
    w.update(stack=False, deleted_bucket=True, listed_after_delete=2, head_404_seen=False)


def listed(value: str | list[str]) -> list[str]:
    return [value] if isinstance(value, str) else value


def allowed(action: str, resource: str) -> bool:
    """Whether the admin's policies allow ``action`` on ``resource``, by IAM's wildcards (actions
    case-insensitive). A statement with a condition is never taken as met."""
    return any(
        s["Effect"] == "Allow" and "Condition" not in s
        and any(fnmatch.fnmatchcase(action.lower(), x.lower()) for x in listed(s["Action"]))
        and any(fnmatch.fnmatchcase(resource, r) for r in listed(s["Resource"]))
        for policy in w["admin_policies"] for s in policy["Statement"]
    )


def unreadable_roles() -> list[str]:
    """What teardown can't see gone after the destroy. IAM no longer knows a deleted role's path:
    it checks a read of the role by name on the path-less ARN (v2 live smoke, run 2)."""
    policies = {"cycle": "cycle", "scheduler": "invoke-cycle", "settings": "settings"}
    arn = f"arn:aws:iam::{account}:role/{stack}-"
    return [f"IAM role {stack}-{r}" for r in policies if not allowed("iam:GetRole", arn + r)] + [
        f"IAM policy {stack}-{r}/{p}" for r, p in policies.items() if not allowed("iam:GetRolePolicy", arn + r)
    ]


def matches(pattern: str, message: str) -> bool:
    """CloudWatch Logs' `{ $.selector = string }`, the one form the smoke uses. A selector that
    points to an array or object matches nothing; at most one `*` or `[*]` selector.
    https://docs.aws.amazon.com/AmazonCloudWatch/latest/logs/FilterAndPatternSyntax.html"""
    if pattern == '"cycle"':
        return "cycle" in message
    found = re.fullmatch(r"\{\s*\$((?:\.[\w-]+|\.\*|\[\d+\]|\[\*\])+)\s*=\s*(\"[^\"]*\"|[\w*]+)\s*\}", pattern)
    if not found:
        raise ValueError(f"filter pattern not modelled: {pattern}")
    steps = re.findall(r"\.([\w-]+|\*)|\[(\d+|\*)\]", found[1])
    if sum("*" in step for step in steps) > 1:
        sys.exit("InvalidParameterException: only one wildcard selector is allowed")
    try:
        nodes = [json.loads(message)]
    except ValueError:
        return False
    for field, index in steps:
        step = field or index
        nodes = [
            child
            for node in nodes
            for child in (
                (node.values() if isinstance(node, dict) else node if isinstance(node, list) else [])
                if step == "*"
                else [node[int(step)]] if index and isinstance(node, list) and int(step) < len(node)
                else [node[step]] if field and isinstance(node, dict) and step in node
                else []
            )
        ]
    wanted = found[2].strip('"')
    return any(isinstance(n, str) and fnmatch.fnmatchcase(n, wanted) for n in nodes)


if w.get("experiment") == "running" and datetime.now(UTC).timestamp() - w["started_at"] > 600:
    w["experiment"] = "completed"

out = {}
assert "AWS_PROFILE" not in os.environ
if tool == "aws":
    assert os.environ["AWS_ACCESS_KEY_ID"] == "fixture"
    if key == "sts get-caller-identity":
        fail("preflight")
        # The credentials' account; FAKE_CALLER_ACCOUNT stands for credentials of another sandbox.
        caller = os.getenv("FAKE_CALLER_ACCOUNT", account)
        out = dict(Account=caller, Arn=f"arn:aws:sts::{caller}:assumed-role/{project_role}/smoke")
    elif key == "scheduler get-schedule":
        output_only = dict(
            Arn=f"arn:aws:scheduler:{home}:{account}:schedule/{stack}/{stack}-cycle",
            CreationDate="2026-11-29T08:35:00+00:00",
            LastModificationDate=w.get("schedule_modified", "2026-11-29T08:35:00+00:00"),
        )
        out = output_only | (w.get("schedule") or dict(
            GroupName=stack,
            Name=stack + "-cycle",
            ScheduleExpression="rate(1 minute)",
            ScheduleExpressionTimezone="UTC",
            State="ENABLED",
            ActionAfterCompletion="NONE",
            FlexibleTimeWindow={"Mode": "OFF"},
            Target={
                "Arn": f"arn:aws:lambda:{home}:{account}:function:{stack}-cycle",
                "RoleArn": f"arn:aws:iam::{account}:role{iam_path}{stack}-scheduler",
                "RetryPolicy": {"MaximumEventAgeInSeconds": 86400, "MaximumRetryAttempts": 0},
            },
        ))
    elif key == "lambda get-function-configuration":
        out = {"FunctionArn": f"arn:aws:lambda:{region}:{account}:function:{arg('--function-name')}"}
    elif key == "dynamodb describe-table":
        out = {"Table": {"TableArn": f"arn:aws:dynamodb:{region}:{account}:table/{arg('--table-name')}"}}
    elif key == "sns get-topic-attributes":
        out = {"Attributes": {"TopicArn": topic}}
    elif key == "s3api get-bucket-location":
        if os.getenv("HOME_READ_LAG") and not w.get("home_read_delayed"):
            w["home_read_delayed"] = True
            save()
            sys.exit("NoSuchBucket")
        fail("home stack")
        out = {"LocationConstraint": home}
    elif key == "fis list-experiments":
        assert region == "us-east-1"
        labels = {"Project": project_tag, "SmokeRun": stack}
        if not w.get("listed"):
            w["first_listed_at"] = datetime.now(UTC).timestamp()
        w["last_listed_at"] = datetime.now(UTC).timestamp()
        experiments = [
            dict(id="other-run", experimentTemplateId="template-id", tags={}),
            dict(id="other-template", experimentTemplateId="other", tags=labels),
        ]
        if "experiment" in w and w.get("listed", 0) >= int(os.getenv("FIS_LIST_LAG", "0")):
            experiments.append(
                dict(
                    id="experiment-id",
                    experimentTemplateId="template-id",
                    tags=labels,
                    state={"status": w["experiment"]},
                )
            )
        if os.getenv("FIS_RETAINED") and w.get("experiment") == "stopped":
            experiments.append(
                dict(
                    id="retained",
                    experimentTemplateId="template-id",
                    tags=labels,
                    state={"status": "completed"},
                )
            )
        w["listed"] = w.get("listed", 0) + 1
        out = {"experiments": experiments}
    elif key.startswith("fis "):
        assert region == "us-east-1"
        if key == "fis start-experiment":
            assert arg("--client-token") == stack and arg("--experiment-template-id") == "template-id"
            fail("before inject")
            w["starts"] = w.get("starts", 0) + 1
            w["experiment"] = "running"
            w["started_at"] = datetime.now(UTC).timestamp()
            fail("inject")
        elif key == "fis get-experiment":
            assert arg("--id") == "experiment-id"
            if scenario == "action-failure":
                w["experiment"] = "failed"
            if os.getenv("FIS_READ_DELAY") and not w.get("fis_read_delayed"):
                w["fis_read_delayed"] = True
                save()
                sys.exit("An error occurred (ResourceNotFoundException) when calling GetExperiment")
        elif key == "fis stop-experiment":
            assert arg("--id") == "experiment-id" and w["experiment"] == "running"
            w["experiment"] = "stopped"
            fail("stop injection")
        out = {
            "experiment": {
                "id": "experiment-id",
                "state": {"status": w["experiment"]},
                "actions": {"inject": {"state": {"status": w["experiment"]}}},
            }
        }
        if w["experiment"] == "failed":
            out["experiment"]["actions"]["inject"]["state"]["reason"] = "injection denied"
    elif key == "scheduler update-schedule":
        # UpdateSchedule replaces the whole schedule; the CLI refuses fields it doesn't take.
        schedule = json.loads(arg("--cli-input-json"))
        if unknown := set(schedule) - UPDATE_SCHEDULE_FIELDS:
            sys.exit(f"Unknown parameter in input: {sorted(unknown)}")
        if missing := {"Name", "ScheduleExpression", "Target", "FlexibleTimeWindow"} - set(schedule):
            sys.exit(f"Missing required parameter in input: {sorted(missing)}")
        w.update(schedule=schedule, schedule_end=schedule.get("EndDate"),
                 schedule_modified=datetime.now(UTC).isoformat())
    elif key == "sqs list-queues":
        out = {
            "QueueUrls": (
                ["https://sqs.fake/" + arg("--queue-name-prefix")]
                if scenario == "existing-queue" or w.get("fixture")
                else []
            )
        }
    elif key == "resource-groups list-groups":
        out = {
            "GroupIdentifiers": (
                [{"GroupArn": f"arn:aws:resource-groups:{region}:{account}:group/{stack}"}]
                if w.get("fixture") and region in (("us-east-1", "us-west-2") if multi else (home,))
                else []
            )
        }
    elif key == "logs filter-log-events":
        assert arg("--log-group-name") == f"/aws/lambda/{stack}-cycle"
        # One Cycle per Request, logged when its Probe ran; --start-time keeps the later ones.
        prefix = "cr-restored-" if "restored" in w else "cr-"
        start = int(arg("--start-time")) if "--start-time" in a else 0
        events = []
        for i, r in enumerate(w["requests"], 1):
            probe = dict(
                request=("other" if scenario == "wrong-request" else r["name"]) + "/candidate",
                request_id=i,
                reservation_id=prefix + r["name"],
                outcome="available",
            )
            if multi:
                probe["availability_zone_id"] = w["rows"][probe["reservation_id"]]["AvailabilityZoneId"]
                winner_region = w["rows"][probe["reservation_id"]]["AvailabilityZone"][:-1]
                probe["request"] = probe["request"].split("/")[0] + "/g4dn.xlarge@" + winner_region
            timestamp = w.get("probed_at", {}).get(r["name"], 0)
            cycles = [[probe]]
            if r["name"] == "notify" and prefix == "cr-" and "cr-notify-east" in w["rows"]:
                east = dict(probe, request="notify/g4dn.xlarge@us-east-1", reservation_id="cr-notify-east",
                            availability_zone_id="use1-az2")
                if scenario == "notify-east-first":
                    miss = dict(probe, reservation_id=None, outcome="no_capacity")
                    cycles.insert(0, [miss, east])
                else:
                    # Tokyo won first. Its Cooldown lets the eastern Candidate win the next Cycle.
                    cycles.append([east])
            for probes in cycles:
                for line in ("START RequestId: fake Version: $LATEST", json.dumps({"cycle": {"probes": probes}}),
                             "END RequestId: fake"):
                    events.append({"timestamp": timestamp, "message": line})
        if multi and w.get("experiment") in ("stopped", "completed") and "restored" not in w:
            events.append(
                {
                    "timestamp": int(datetime.now(UTC).timestamp() * 1000),
                    "message": json.dumps({"cycle": {"probes": []}}),
                }
            )
        pattern = arg("--filter-pattern")
        matches(pattern, "")  # an invalid pattern fails even with no events
        out = {"events": [e for e in events if e["timestamp"] >= start and matches(pattern, e["message"])]}
    elif key == "logs describe-log-groups":
        w["prefix"] = arg("--log-group-name-prefix").split("/")[-1]
        out = {
            "logGroups": (
                [{"logGroupName": arg("--log-group-name-prefix") + "-cycle"}]
                if scenario == "existing-logs"
                else []
            )
        }
    elif key == "scheduler list-schedules":
        name = arg("--name-prefix")
        out = {
            "Schedules": (
                [{"Name": name + "-cycle", "GroupName": name, "Arn": "schedule"}]
                if scenario == "existing-schedule"
                else []
            )
        }
    elif key == "iam list-roles":
        name = (
            os.path.basename(
                next(p for p in Path(os.environ["SMOKE_LEDGER_DIR"]).glob("alertx-smoke-*") if p.is_dir())
            )
            if scenario == "existing-roles"
            else stack
        )
        out = {
            "Roles": (
                [{"Arn": "role", "RoleName": name + "-cycle"}]
                if scenario == "existing-roles"
                else ([{"Arn": "role", "RoleName": stack + "-fis"}] if multi and w.get("fixture") else [])
            )
        }
    elif key == "sts assume-role":
        assert arg("--duration-seconds") == "3600"
        fail("iam-propagation")
        assert (
            arg("--role-arn") == f"arn:aws:iam::{account}:role{iam_path}smoke-admin-{stack}" and w["fixture"]
        )
        out = {
            "Credentials": dict(
                AccessKeyId="admin", SecretAccessKey="admin-secret", SessionToken="admin-token"
            )
        }
    elif key == "s3api list-objects-v2":
        out = {"Contents": [{"Key": arg("--prefix")}] if scenario in ("own-lock", "foreign-lock") else []}
    elif key == "s3api get-object":
        Path(a[a.index("--key") + 2]).write_text(json.dumps(w["lock"]))
    elif key == "s3api list-object-versions":
        out = {"Versions": [{"Key": stack + "/terraform.tfstate", "VersionId": "1"}]}
    elif key == "s3api delete-object":
        assert arg("--key") == stack + "/terraform.tfstate"
    elif key == "s3api delete-bucket":
        assert arg("--bucket") == stack + "-tfstate-" + account and w["fallback_destroyed"]
        delete_bucket()
    elif key == "s3api list-buckets":
        listed = w.get("stack") or w.get("listed_after_delete", 0) > 0
        if not w.get("stack") and listed:
            w["listed_after_delete"] -= 1
        out = {"Buckets": [{"Name": stack + "-tfstate-" + account}] if listed else []}
    elif key == "s3api head-bucket":
        assert arg("--bucket") == stack + "-tfstate-" + account and arg("--expected-bucket-owner") == account
        if not w.get("stack"):
            w["head_404_seen"] = True
            save()
            print("An error occurred (404) when calling the HeadBucket operation: Not Found", file=sys.stderr)
            sys.exit(254)
    elif key == "resourcegroupstaggingapi get-resources":
        if scenario == "scan-denied" and region in ("eu-central-1", "ap-south-1"):
            sys.exit("AccessDenied")
        tag = arg("--tag-filters").split(",")[0].removeprefix("Key=")
        out = {
            "ResourceTagMappingList": [
                {"ResourceARN": f"arn:aws:ec2:{region}:{account}:capacity-reservation/{rid}"}
                for rid, row in w["rows"].items()
                if (multi or scenario == "retained-tags")
                and row["AvailabilityZone"][:-1] == region
                and {"Key": tag, "Value": stack} in row["Tags"]
            ]
        }

        if region == "us-east-1" and tag == "SmokeRun" and "experiment" in w:
            out["ResourceTagMappingList"].append(
                {"ResourceARN": f"arn:aws:fis:{region}:{account}:experiment/experiment-id"}
            )

            if os.getenv("FIS_RETAINED") and w.get("experiment") == "stopped":
                out["ResourceTagMappingList"].append(
                    {"ResourceARN": f"arn:aws:fis:{region}:{account}:experiment/retained"}
                )

    elif key == "service-quotas get-service-quota":
        out = {"Quota": {"Value": 16 if scenario in ("quota-16", "short-" + arg("--region")) else 20}}
    elif key == "ec2 describe-instance-type-offerings":
        assert arg("--location-type") == "availability-zone-id"
        out = {"InstanceTypeOfferings": [{"Location": az}, {"Location": az[:-1] + "1"}]}
        if scenario == "no-offerings-" + region:
            out["InstanceTypeOfferings"] = []
    elif key == "ec2 describe-availability-zones":
        assert arg("--zone-ids") == az
        out = {
            "AvailabilityZones": [
                {
                    "ZoneId": az,
                    "ZoneName": "us-east-2a" if scenario == "reordered-az-names" else region + "b",
                }
            ]
        }
    elif key == "pricing get-products":
        price_region = next(v.split("Value=")[1] for v in a if "Field=regionCode," in v)
        rate = "1.2" if price_region == "ap-northeast-1" else "0.6"
        out = {
            "PriceList": (
                [
                    json.dumps(
                        {
                            "terms": {
                                "OnDemand": {
                                    "term": {
                                        "priceDimensions": {
                                            "d": {"unit": "Hrs", "pricePerUnit": {"USD": rate}}
                                        }
                                    }
                                }
                            }
                        }
                    )
                ]
                if multi and not (scenario == "missing-price" and price_region == "ap-northeast-1")
                else []
            )
        }
    elif key == "ec2 describe-capacity-reservations" and "--capacity-reservation-ids" in a:
        rid = arg("--capacity-reservation-ids")
        if rid not in w["rows"] or w["rows"][rid]["AvailabilityZone"][:-1] != region:
            sys.exit(f"An error occurred (InvalidCapacityReservationId.NotFound): {rid}")
        out = {"CapacityReservations": [described(rid)]}
    elif key == "ec2 describe-capacity-reservations":
        tag, value = arg("--filters").removeprefix("Name=tag:").split(",Values=")
        out = {
            "CapacityReservations": [
                r for r in map(described, list(w["rows"])) if r["AvailabilityZone"][:-1] == region and {"Key": tag, "Value": value} in r["Tags"]
            ]
        }
    elif key == "ec2 cancel-capacity-reservation":
        change(arg("--capacity-reservation-id"))
        assert w["rows"][arg("--capacity-reservation-id")]["AvailabilityZone"][:-1] == region
        w["rows"][arg("--capacity-reservation-id")]["State"] = "cancelled"
    elif key == "sns subscribe":
        w["subscription"] = topic + ":observer"
        out = {"SubscriptionArn": w["subscription"]}
        fail("lost-subscribe")
    elif key == "sns list-subscriptions":
        out = {"Subscriptions": [{"TopicArn": topic, "Protocol": "sqs"}] if w.get("subscription") else []}
    elif key == "sns list-subscriptions-by-topic":
        if scenario == "cost-in-wait":
            if "cr-extra" not in w["rows"]:
                reservation("extra", {"alertx:stack": stack})
                w["rows"]["cr-extra"]["StartDate"] = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
        out = {
            "Subscriptions": [
                dict(
                    Protocol="email",
                    Endpoint=os.environ["EMAIL"],
                    SubscriptionArn="PendingConfirmation" if scenario in ("timeout", "cost-in-wait") else topic + ":owner",
                )
            ]
        }
        if w.get("subscription"):
            out["Subscriptions"].append(
                dict(
                    Protocol="sqs",
                    Endpoint=f"arn:aws:sqs:{home}:{account}:{stack}",
                    SubscriptionArn=w["subscription"],
                )
            )
    elif key == "sns unsubscribe":
        if scenario == "unsubscribe-failure":
            sys.exit(21)
        assert arg("--subscription-arn") == w["subscription"]
        w["subscription"] = None
    elif key == "sqs receive-message":
        # A received message stays hidden until deleted: the smoke deletes each one it receives,
        # so the visibility timeout never ends here.
        visible = [m for m in w.get("queue", []) if not m.get("received")]
        if scenario == "notify-east-first" and len(visible) == 2:
            visible = visible[:1]
        visible = visible[: int(arg("--max-number-of-messages"))]
        for message in visible:
            message["received"] = True
        out = {"Messages": [{k: v for k, v in m.items() if k != "received"} for m in visible]} if visible else {}
    elif key == "sqs delete-message":
        w["queue"] = [m for m in w.get("queue", []) if m["ReceiptHandle"] != arg("--receipt-handle")]
    elif key == "ec2 get-groups-for-capacity-reservation":
        # Only a reservation the CLI grouped is a member, and EC2 shows it after MEMBERSHIP_DELAY reads.
        rid = arg("--capacity-reservation-id")
        if rid not in w["rows"] or w["rows"][rid]["AvailabilityZone"][:-1] != region:
            sys.exit(f"An error occurred (InvalidCapacityReservationId.NotFound): {rid}")
        member = w.get("members", {}).get(rid)
        if member is not None:
            member["reads"] += 1
        visible = member is not None and member["reads"] > member["delay"] and scenario != "absent-member"
        out = {"CapacityReservationGroups": [{"GroupArn": member["group"]}] if visible else []}
    elif key == "resource-groups list-group-resources":
        fail("leak scan")
        assert arg("--group") in (stack, group)
        w.setdefault("groups_scanned", []).append(region)
        out = {
            "Resources": [
                {"Identifier": {"ResourceArn": f"arn:aws:ec2:{region}:{account}:capacity-reservation/{rid}"}}
                for rid in w.get("members", {})
                if w["rows"][rid]["State"] == "active" and w["rows"][rid]["AvailabilityZone"][:-1] == region
            ]
        }
    else:
        raise ValueError(a)
elif tool == "terraform":
    assert os.environ["AWS_ACCESS_KEY_ID"] == "fixture"
    if a[0] == "init":
        pass
    elif a[0] == "apply":
        tfvars = json.loads(Path("terraform.tfvars.json").read_text())
        w["name"], w["zone"] = tfvars["stack"], tfvars["zone"]
        # The fixture receives the sandbox inputs, not values of its own.
        assert (tfvars["account"], tfvars["iam_path"], tfvars["project_tag"]) == (account, iam_path, project_tag)
        assert tfvars["project_role_arn"] == os.environ["SMOKE_PROJECT_ROLE_ARN"]
        assert tfvars["permissions_boundary_arn"] == os.environ["SMOKE_PERMISSIONS_BOUNDARY_ARN"]
        w["admin_policies"] = [json.loads(p) for p in tfvars["admin_policies"].values()]
        if scenario == "without-reads-by-name":  # the policies as rendered before run 2 of the v2 live smoke
            for policy in w["admin_policies"]:
                policy["Statement"] = [s for s in policy["Statement"] if s["Sid"] != "ReadStackRolesByName"]
            assert sum(len(p["Statement"]) for p in w["admin_policies"]) < sum(
                len(json.loads(p)["Statement"]) for p in tfvars["admin_policies"].values())
        assert w["zone"] == (
            "ap-northeast-1b" if multi else "us-east-2a" if scenario == "reordered-az-names" else "us-east-2b"
        )
        w["fixture"] = True
        if target := next((arg for arg in a if arg.startswith("-target=")), None):
            (ledger,) = (
                Path(os.getenv("SMOKE_LEDGER_DIR", os.environ["TMPDIR"])).rglob(stack + ".json")
                if stack
                else [None]
            )
            if ledger:
                assert json.loads(ledger.read_text())["fixture_resources"] == w["created"]
            w.setdefault("created", []).append(target.removeprefix("-target="))
        else:
            reservation("reference", {"SmokeRun": w["name"], "Sample": "reference", "Winner": "reference"})
            fail("fixture")
    elif a[0] == "output":
        out = {"reference": "cr-reference", "queue": "fixture-queue", "template": "template-id"}[a[-1]]
    elif a[0] == "force-unlock":
        assert a[2] == w["lock"]["ID"]
        w["unlocked"] = True
    elif a[0] == "destroy" and Path.cwd().name == "default":
        w["fallback_destroyed"] = True
    elif a[0] == "destroy":
        w["fixture"] = False
        fail("destroy-reply")
    elif key == "state list":
        out = "role" if w["fixture"] and Path.cwd().name != "default" else ""
    else:
        raise ValueError(a)
elif tool == "alertx":
    assert (
        os.environ["AWS_ACCESS_KEY_ID"] == "admin"
        and arg("--name" if a[0] == "deploy" else "--stack") == stack
    )
    if a[0] == "deploy":
        assert arg("--home-region") == home
        w["notify_cooldown"] = (
            int(arg("--notify-cooldown-minutes")) if "--notify-cooldown-minutes" in a else 30
        )
        if w.get("deleted_bucket"):
            # The same name right after its teardown: S3 answers OperationAborted to CreateBucket
            # until it releases the name, and the CLI retries (src/alertx/cli/bucket.py).
            w["redeploy"] = dict(
                state_bucket=arg("--state-bucket") if "--state-bucket" in a else None,
                conflicts=2,
                head_404_first=w["head_404_seen"],
            )
            print(f"S3 is still releasing the name of the recently deleted state bucket {stack}-tfstate-{account};"
                  " retrying (up to 15 min).", file=sys.stderr)
            w["deleted_bucket"] = False
        w["stack"] = True
        if scenario in ("own-lock", "foreign-lock"):
            state_path = stack + "-tfstate-" + account + "/" + stack + "/terraform.tfstate"
            w["lock"] = {"ID": "af57368b-20fb-4666-997e-1fab2cb9deba", "Path": state_path}
            Path(os.environ["TF_LOG_PATH"]).write_text(
                f"Locked remote state (S3 Native only): tf_backend.lock.path={state_path} tf_backend.lock.id={w['lock']['ID']}\n"
            )
            if scenario == "foreign-lock":
                w["lock"]["ID"] = "fe11b417-bfde-4828-b7dc-be5376062128"
            fail(scenario)
        fail("deploy")
        fail("fallback")
    elif key == "request add":
        name, mode = arg("--name"), arg("--mode")
        tags = {"alertx:stack": stack, "ManagedBy": "AleRTX", "alertx:client-token": uuid.uuid4().hex}
        r = dict(
            name=name,
            mode=mode,
            candidates=[
                dict(
                    instance_type="g4dn.xlarge",
                    region="us-east-2",
                    instance_count=int(arg("--candidate").split(":")[1]),
                )
            ],
        )
        if multi:
            if name == "wrong-group":
                fail("wrong group")
                sys.exit(f"groups: {arg('--group')!r} is in us-west-2, not in every Candidate's region")
            r["candidates"] = [
                dict(
                    instance_type=v.split(":")[0],
                    instance_count=int(v.split(":")[1]),
                    region=v.split(":")[2],
                    availability_zone_ids=v.split(":")[3:],
                )
                for i, v in enumerate(a)
                if i and a[i - 1] == "--candidate"
            ]
            if name == "notify":
                assert w.get("experiment") != "running"
                assert [c["region"] for c in r["candidates"]] == ["ap-northeast-1", "us-east-1"]
            if name == "fallback":
                assert w["experiment"] == "running" and r["candidates"][0]["region"] == "us-east-1"
        days, slot, tz = arg("--schedule").split()
        r["search_schedule"] = dict(days=[days], slots=[slot], timezone=tz)
        if mode == "hold":
            if not multi or name == "fallback":
                assert arg("--group") == (stack if multi else group)
            r.update(
                tags=dict(v.split("=", 1) for i, v in enumerate(a) if i and a[i - 1] == "--tag"),
                groups=[group] if "--group" in a else [],
                hold_end={"kind": "deadline", "deadline": arg("--ends")},
            )
            tags.update(r["tags"])
        if name == "like":
            assert arg("--like") == "cr-reference"
            r["candidates"][0].update(
                like="cr-reference",
                availability_zone_ids=[
                    "use2-az1" if scenario == "like-zone" else ("apne1-az2" if multi else "use2-az2")
                ],
                platform="Linux/UNIX",
                tenancy="default",
                tags={"Winner": "reference", "Sample": "reference"},
            )
            tags["Sample"] = "reference"
        if name == "partial":
            r["candidates"][0]["partial"] = "--partial" in a
        winner = r["candidates"][-1 if name == "fallback" else 0]
        reservation(name, tags, winner["instance_count"], winner["region"] if multi else None)
        w.setdefault("probed_at", {})[name] = int(datetime.now(UTC).timestamp() * 1000)
        if mode == "hold" and "--group" in a:
            delay = int(os.getenv("MEMBERSHIP_DELAY", "0"))
            w.setdefault("members", {})["cr-" + name] = dict(group=group, delay=delay, reads=0)
        if name == "partial":
            w["rows"]["cr-partial"]["TotalInstanceCount"] = 1
        if name == "notify":
            w["rows"]["cr-notify"]["State"] = "cancelled"
            # The Cycle publishes the Alert once its Probe finds capacity.
            alert = {
                "TopicArn": topic,
                "Subject": "AleRTX: notify available",
                "Message": f"Region: {winner['region']}\nAZ ID: {w['rows']['cr-notify']['AvailabilityZoneId']} ({w['rows']['cr-notify']['AvailabilityZone']} in your account)",
                "MessageAttributes": {
                    "alert_kind": {"Type": "String", "Value": "available"},
                    "request": {
                        "Type": "String",
                        "Value": "notify/g4dn.xlarge@" + winner["region"],
                    },
                },
            }
            w.setdefault("queue", []).append({"ReceiptHandle": uuid.uuid4().hex, "Body": json.dumps(alert)})
            if scenario in ("notify-east-first", "notify-reordered"):
                reservation("notify-east", tags | {"alertx:client-token": uuid.uuid4().hex}, at="us-east-1")
                w["rows"]["cr-notify-east"]["State"] = "cancelled"
                east_alert = alert | {
                    "Subject": "AleRTX: eastern notify available",
                    "Message": "Region: us-east-1\nAZ ID: use1-az2 (us-east-1b in your account)",
                    "MessageAttributes": alert["MessageAttributes"] | {
                        "request": {"Type": "String", "Value": "notify/g4dn.xlarge@us-east-1"},
                    },
                }
                w["queue"].insert(0, {"ReceiptHandle": uuid.uuid4().hex, "Body": json.dumps(east_alert)})
        w["requests"].append(r)
        if name == "partial" and os.getenv("SIGNAL_PHASE"):
            save()
            os.kill(os.getppid(), getattr(signal, os.environ["SIGNAL_PHASE"]))
        if name == "notify":
            fail("unsubscribe-failure")
        if name == "fallback" and scenario == "fis-overrun":
            w["started_at"] -= 601
        if name == "fallback" and scenario == "three-regions":
            reservation("pending", {"alertx:stack": stack}, at="us-east-1")
            fail("three-regions")
        fail(name)
    elif a[0] == "status":
        out = {
            "requests": [
                {
                    "name": r["name"],
                    "candidates": [
                        {
                            "candidate": r["name"] + "/g4dn.xlarge@" + c["region"],
                            "last_probe": (
                                "no_capacity"
                                if r["name"] == "fallback" and "restored" not in w and i == 0
                                else "available"
                            ),
                        }
                        for i, c in enumerate(r["candidates"])
                    ],
                }
                for r in w["requests"]
            ],
            "holds": [
                dict(request=n, reservation="cr-" + n, groups=(
                    [{"group": group, "joined": True}] if "cr-" + n in w.get("members", {}) else []
                ))
                for n in ("partial", "like", "fallback")
                if "cr-" + n in w["rows"]
                and (
                    w["rows"]["cr-" + n]["State"] == "active"
                    or scenario == "restore-hold"
                    and "restored" in w
                )
            ],
        }
    elif a[0] == "release":
        fail("release")
        change(arg("--reservation"))
        w["rows"][arg("--reservation")]["TotalInstanceCount"] = 2
        w["rows"][arg("--reservation")]["State"] = "cancelled"
    elif a[0] == "export":
        w["exported"] = w["requests"]
        fail("export")
        Path(a[1]).write_text(yaml.safe_dump({"requests": w["requests"]}))
    elif a[0] == "teardown":
        w["cli_teardown"] = True
        if w.get("schedule_end") and datetime.fromisoformat(w["schedule_end"]) < datetime.now(UTC):
            sys.exit("fence rejected the past EndDate")
        if scenario in ("fallback", "own-lock", "foreign-lock"):
            sys.exit(18)
        if "--keep" in a:
            change(arg("--keep"))
            if multi:
                out = "cr-fallback us-west-2: delete\ncr-like ap-northeast-1: leave alive"
                w["rows"]["cr-fallback"]["State"] = "cancelled"
            row = w["rows"][arg("--keep")]
            row["Tags"] = [
                t for t in row["Tags"] if t["Key"] not in ("ManagedBy", "alertx:stack", "alertx:client-token")
            ]
            fail("handover")
        elif "restored" in w:
            fail("teardown")
        for rid, row in w["rows"].items():
            if {"Key": "alertx:stack", "Value": stack} in row["Tags"] and row["State"] == "active":
                change(rid)
                row["State"] = "cancelled"
        if left := unreadable_roles():
            sys.exit(f"Error: {', '.join(f'{label} (unreadable: AccessDenied)' for label in left)} still exist: "
                     "the bucket is kept. Re-run `alertx teardown` to finish.")
        delete_bucket()
        w.update(requests=[], subscription=None)
    elif a[0] == "restore":
        fail("restore")
        if scenario == "restore-reservation":
            reservation("unexpected", {"SmokeRun": stack})
        w["requests"] = yaml.safe_load(Path(a[1]).read_text())["requests"]
        for r in w["requests"]:
            w.setdefault("probed_at", {})[r["name"]] = int(datetime.now(UTC).timestamp() * 1000)
            name = "restored-" + r["name"]
            reservation(
                name,
                {"alertx:stack": stack, "alertx:client-token": uuid.uuid4().hex},
                at=r["candidates"][0]["region"] if multi else None,
            )
            if scenario == "invalid-restored-token":
                w["rows"]["cr-" + name]["Tags"][-1]["Value"] = "not-a-probe"
            w["rows"]["cr-" + name]["State"] = "cancelled"
        w["restored"] = [r["mode"] for r in w["requests"]]
    elif key == "request ls":
        out = [dict(r, id=i + 1) for i, r in enumerate(w["requests"])]
    else:
        raise ValueError(a)
else:
    raise ValueError(tool)
save()
print(out if isinstance(out, str) else json.dumps(out))
