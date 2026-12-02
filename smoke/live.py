"""Run the v2 CLI smoke with the sandbox project's environment credentials.

The sandbox inputs (account, project role, boundary, IAM path, Project tag) come from
``smoke/local.env`` or the environment: see ``smoke/inputs.py``."""

import argparse
import fcntl
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from types import FrameType
from typing import Any
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

if __package__:
    from .inputs import load
    from .policy import REGION, render
else:
    from inputs import load  # type: ignore[no-redef,import-not-found]
    from policy import REGION, render  # type: ignore[no-redef,import-not-found]

ROOT = Path(__file__).resolve().parents[1]
USED = ("eu-west-1", "us-east-1", "ap-northeast-1", "us-west-2")
SCAN = (*USED, "eu-central-1", "ap-south-1", "us-east-2")
FIS_TERMINAL = {"completed", "failed", "stopped", "cancelled"}
TYPE = "g4dn.xlarge"
TERMINAL = {"expired", "cancelled", "failed", "unsupported"}
# AWS EC2 On-Demand Linux price list, Ohio, g4dn.xlarge, USD per instance-hour.
PRICE_SOURCE = (
    "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEC2/current/us-east-2/index.json"
)


SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGALRM)


TEST_TIMINGS = "SMOKE_TEST_TIMINGS"
"""Set to 1 by the offline tests only (smoke/tests/test_flow.py). Without it a run ignores
SMOKE_POLL_SECONDS and SMOKE_FIS_QUIET_SECONDS, so a short value left exported in a shell can't
shorten a live run: a 2 s FIS window would count no experiment started before FIS lists it."""


def timing(name: str, live: float) -> float:
    return float(os.environ.get(name, live)) if os.environ.get(TEST_TIMINGS) == "1" else live


def poll_seconds() -> float:
    """How long a wait sleeps between checks: 5 s live; the offline tests set it short."""
    return timing("SMOKE_POLL_SECONDS", 5)


def fis_quiet_seconds() -> float:
    """How long FIS must list no experiment before cleanup counts none started: 120 s live; the
    offline tests set it short."""
    return timing("SMOKE_FIS_QUIET_SECONDS", 120)


def timings() -> str:
    return f"Timings: a check every {poll_seconds():g} s, a {fis_quiet_seconds():g} s FIS window"


class SmokeInterrupted(BaseException):
    """Stop even when a phase handles an AWS command failure."""


def command(
    *args: str,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    timeout: int = 3600,
    pass_fds: tuple[int, ...] = (),
    errors: bool = False,
) -> str:
    """Run ``args`` and answer its output. With ``errors``, its stderr is captured and a failure
    names it: AWS CLI error codes are only there."""
    with subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE if errors else None,
        text=True,
        start_new_session=True,
        env=env,
        cwd=cwd,
        pass_fds=pass_fds,
    ) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except BaseException:
            os.killpg(proc.pid, signal.SIGTERM)
            deadline = time.monotonic() + 120
            while proc.poll() is None:
                try:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        os.killpg(proc.pid, signal.SIGKILL)
                        break
                    proc.communicate(timeout=remaining)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    break
                except SmokeInterrupted:
                    continue
            raise
        if proc.returncode:
            raise RuntimeError(f"{args[:2]} exited {proc.returncode}" + (f": {stderr.strip()}" if stderr else ""))
        return stdout.strip()


def aws(service: str, operation: str, *args: str) -> dict[str, Any]:
    response: dict[str, Any] = json.loads(
        command("aws", service, operation, *args, "--output", "json", timeout=60, errors=True) or "{}"
    )
    return response


CREDENTIALS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")


def require(condition: object, message: str) -> None:
    if not condition:
        raise ValueError(message)


def tags(row: dict[str, Any]) -> dict[str, str]:
    return {tag["Key"]: tag["Value"] for tag in row.get("Tags", [])}


class Run:
    def __init__(self, recovery: Path | None = None) -> None:
        # First: a missing input stops the run before anything else happens.
        self.inputs = load()
        self.started = datetime.now(UTC)
        if not recovery:
            try:
                expiry = datetime.fromisoformat(os.environ["SMOKE_CREDENTIALS_EXPIRE_AT"])
                remaining = (expiry - self.started).total_seconds()
            except (ValueError, KeyError, TypeError) as exc:
                raise ValueError(
                    "SMOKE_CREDENTIALS_EXPIRE_AT requires a timezone-aware ISO-8601 expiry"
                ) from exc
            require(remaining >= 11700, "SMOKE_CREDENTIALS_EXPIRE_AT must be at least 3h15m away")
            # Two hours of phases, plus up to 15 minutes while restore's deploy waits for S3 to
            # release the deleted state bucket's name (src/alertx/cli/bucket.py).
            self.alarm_seconds = min(8100, int(remaining) - 2700)
        self.deadline = (self.started + timedelta(hours=2, minutes=30)).replace(second=0, microsecond=0)
        self.day = self.started.strftime("%a").upper()
        self.slot = f"{self.started:%H:%M}-{self.deadline:%H:%M}"
        saved = json.loads(recovery.read_text()) if recovery else {}
        self.mode = (
            saved.get("mode", "single-region") if recovery else os.getenv("SMOKE_MODE", "single-region")
        )
        require(self.mode in ("single-region", "multi-region"), "Unknown SMOKE_MODE")
        self.multi = self.mode == "multi-region"
        self.home = USED[0] if self.multi else REGION
        self.regions = USED if self.multi else (REGION,)
        os.environ.update(AWS_REGION=self.home, AWS_DEFAULT_REGION=self.home)
        self.zones: dict[str, dict[str, str]] = {}
        self.started_at = saved.get("started_at", self.started.isoformat())
        self.name = saved.get("name") or "alertx-smoke-" + secrets.token_hex(4)
        base = Path(os.environ["SMOKE_LEDGER_DIR"]).resolve()
        self.out = Path(saved["out"]) if recovery else base / self.name
        self.out.mkdir(mode=0o700, parents=True, exist_ok=bool(recovery))
        self.ledger = recovery or base / (self.name + ".json")
        self.fixture = self.out / "fixture"
        self.email = saved.get("email") or os.environ["EMAIL"]
        self.topic = f"arn:aws:sns:{self.home}:{self.inputs.account}:{self.name}-alerts"
        self.group_region = "us-west-2" if self.multi else self.home
        self.group = f"arn:aws:resource-groups:{self.group_region}:{self.inputs.account}:group/{self.name}"
        self.bucket = f"{self.name}-tfstate-{self.inputs.account}"
        self.admin = self.inputs.admin_role_arn(self.name)
        self.stack_started = self.fixture_started = False
        self.subscription: str | None = None
        self.kept: str | None = None
        self.subscribing = False
        self.price = 0.526
        self.result: dict[str, Any] = {
            "stack": self.name,
            "reservations": {},
            "price_source": PRICE_SOURCE,
            "phases": [],
        }
        report = self.out / "results.json"
        if recovery and report.exists():
            self.result = json.loads(report.read_text())
            self.price = self.result.get("hourly_usd", self.price)
        self.prices: dict[str, float] = self.result.get("hourly_usd_by_region", {})
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.guard_error: Exception | None = None

        self.fixture_regions: dict[str, str] = saved.get("fixture_regions", {})
        self.fixture_resources: list[str] = []
        self.partial: str | None = None
        self.reference: str | None = None
        self.fallback_id = saved.get("fallback_id")
        self.injecting = saved.get("injecting", False)
        self.experiment = saved.get("experiment")
        self.template = saved.get("template")
        self.lock_id: str | None = None
        self.cleanup_verified = False
        # The sandbox the run started in; --cleanup acts only in the same one.
        self.sandbox: dict[str, str] | None = saved.get("sandbox") if recovery else self.inputs.sandbox()
        if recovery:
            for field in self.persisted:
                setattr(self, field, saved[field])
        self.owner = (self.out / "runner.lock").open("a")
        try:
            fcntl.flock(self.owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(
                f"An earlier run or its child still holds {self.owner.name}. Please wait and retry."
            ) from None
        if not recovery:
            with (base / ".preflight.lock").open("a") as gate:
                fcntl.flock(gate, fcntl.LOCK_EX)
                for path in base.glob("alertx-smoke-*.json"):
                    require(
                        json.loads(path.read_text()).get("cleanup_verified"),
                        f"Run smoke/run.sh --cleanup {path}",
                    )
                self.checkpoint()

    persisted = (
        "name",
        "email",
        "fixture_started",
        "stack_started",
        "reference",
        "kept",
        "subscription",
        "subscribing",
        "cleanup_verified",
        "lock_id",
        "partial",
        "fixture_resources",
        "started_at",
    )

    def wait[T](self, description: str, check: Callable[[], T | None], seconds: int = 900) -> T:
        deadline = time.monotonic() + seconds
        while True:
            if self.guard_error:
                raise self.guard_error
            if time.monotonic() >= deadline:
                raise TimeoutError(description)
            if value := check():
                return value
            time.sleep(min(poll_seconds(), max(0, deadline - time.monotonic())))

    def checkpoint(self) -> None:
        data = {field: getattr(self, field) for field in self.persisted}
        data.update(
            fallback_id=self.fallback_id,
            fixture_regions=self.fixture_regions,
            injecting=self.injecting,
            experiment=self.experiment,
            template=self.template,
            mode=self.mode,
            regions=self.regions,
            out=str(self.out),
            run_id=self.name,
            sandbox=self.sandbox,
            fixture_state=str(self.fixture / "terraform.tfstate"),
        )
        temp = self.ledger.with_suffix(".new")
        with temp.open("w") as handle:
            json.dump(data, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        temp.replace(self.ledger)
        directory = os.open(self.ledger.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def cli(self, *args: str, errors: bool = False) -> str:
        def assume() -> dict[str, str] | None:
            try:
                credentials: dict[str, str] = aws(
                    "sts",
                    "assume-role",
                    "--role-arn",
                    self.admin,
                    "--role-session-name",
                    self.name,
                    "--duration-seconds",
                    "3600",
                )["Credentials"]
                return credentials
            except RuntimeError:
                return None

        creds = self.wait("Admin role assumption failed", assume, 90)
        env = os.environ | dict(
            AWS_ACCESS_KEY_ID=creds["AccessKeyId"],
            AWS_SECRET_ACCESS_KEY=creds["SecretAccessKey"],
            AWS_SESSION_TOKEN=creds["SessionToken"],
            XDG_CONFIG_HOME=str(self.out / "config"),
            XDG_CACHE_HOME=str(self.out / "cache"),
        )
        option = "--name" if args[0] == "deploy" else "--stack"
        if args[0] in ("deploy", "teardown"):
            env.update(TF_LOG_CORE="INFO", TF_LOG_PATH=str(self.out / "terraform-core.log"))
        output = command(
            "alertx",
            *args,
            option,
            self.name,
            env=env,
            cwd=self.out,
            errors=errors,
            pass_fds=(self.owner.fileno(),),
        )
        with (self.out / "cli.log").open("a") as log:
            print(*args, option, self.name, file=log)
            print(output, file=log)
        return output

    def tf(self, *args: str) -> str:
        return command("terraform", *args, cwd=self.fixture, pass_fds=(self.owner.fileno(),))

    def reservations(self, regions: tuple[str, ...] | None = None) -> dict[str, Any]:
        rows = {}
        for region in regions or self.regions:
            for key in ("alertx:stack", "SmokeRun"):
                for row in aws(
                    "ec2",
                    "describe-capacity-reservations",
                    "--filters",
                    f"Name=tag:{key},Values={self.name}",
                    "--region",
                    region,
                )["CapacityReservations"]:
                    require(
                        tags(row).get(key) == self.name and row["OwnerId"] == self.inputs.account,
                        "Reservation ownership mismatch",
                    )
                    rows[row["CapacityReservationId"]] = row | {"Region": region}
        return rows

    def observe(self) -> dict[str, Any]:
        with self.lock:
            rows = self.reservations()
            now = datetime.now(UTC)
            ledger = self.result["reservations"]
            for rid, row in rows.items():
                entry = ledger.setdefault(
                    rid,
                    dict(
                        region=row["Region"],
                        start=row["StartDate"],
                        count=row["TotalInstanceCount"],
                        cancel_observed=None,
                    ),
                )
                # Use the peak observed size for the whole interval when a partial Hold grows.
                entry["count"] = max(entry["count"], row["TotalInstanceCount"])
                if row["State"] in TERMINAL and not entry["cancel_observed"]:
                    entry["cancel_observed"] = now.isoformat()
                entry["state"] = row["State"]
            regional_cost: dict[str, float] = {}
            total = 0.0
            for entry in ledger.values():
                end = datetime.fromisoformat(entry["cancel_observed"]) if entry["cancel_observed"] else now
                seconds = max(60, (end - datetime.fromisoformat(entry["start"])).total_seconds())
                entry["estimated_usd"] = (
                    entry["count"]
                    * seconds
                    * self.prices.get(entry.get("region", self.home), self.price)
                    / 3600
                )
                region = entry.get("region", self.home)
                regional_cost[region] = regional_cost.get(region, 0.0) + entry["estimated_usd"]
                total += entry["estimated_usd"]
            self.result.update(estimated_usd=total, estimated_usd_by_region=regional_cost)
            if not self.multi:
                self.result["hourly_usd"] = self.price
            self.write()
            return rows

    def write(self) -> None:
        target = self.out / "results.json"
        temp = target.with_suffix(".new")
        temp.write_text(json.dumps(self.result, indent=2) + "\n")
        temp.replace(target)

    def monitor(self) -> None:
        signal.pthread_sigmask(signal.SIG_BLOCK, SIGNALS)
        try:
            while not self.stop.wait(10):
                try:
                    self.observe()
                except (RuntimeError, subprocess.TimeoutExpired):
                    self.observe()
                require(self.result["estimated_usd"] < 10, "$10 reservation cost limit reached")
        except Exception as error:
            self.guard_error = error
            self.stop.set()

    def resources(self, tag: str, regions: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
        resources: list[dict[str, Any]] = []
        for region in regions or self.regions:
            resources.extend(
                aws(
                    "resourcegroupstaggingapi",
                    "get-resources",
                    "--tag-filters",
                    f"Key={tag},Values={self.name}",
                    "--region",
                    region,
                )["ResourceTagMappingList"]
            )
        return resources

    def buckets(self) -> list[dict[str, Any]]:
        return [
            b
            for b in aws("s3api", "list-buckets", "--prefix", self.bucket)["Buckets"]
            if b["Name"] == self.bucket
        ]

    def bucket_gone(self) -> bool:
        """Whether HeadBucket answers 404 for the stack bucket. A listing can still show a deleted
        bucket: S3 bucket configurations are eventually consistent.
        https://docs.aws.amazon.com/AmazonS3/latest/userguide/Welcome.html#ConsistencyModel"""
        try:
            aws("s3api", "head-bucket", "--bucket", self.bucket, "--expected-bucket-owner", self.inputs.account)
        except RuntimeError as error:
            if "(404)" in str(error):
                return True
            raise
        return False

    def named_resources(self) -> list[str]:
        roles = aws("iam", "list-roles")["Roles"]
        role_names = {self.name + suffix for suffix in ("-cycle", "-scheduler", "-settings", "-fis")}
        prefix = "/aws/lambda/" + self.name
        logs = aws("logs", "describe-log-groups", "--log-group-name-prefix", prefix)["logGroups"]
        schedules = aws("scheduler", "list-schedules", "--name-prefix", self.name)["Schedules"]
        queues = aws("sqs", "list-queues", "--queue-name-prefix", self.name).get("QueueUrls", [])
        groups: list[str] = []
        for region in (("us-east-1", "us-west-2") if self.multi else self.regions):
            expected = f"arn:aws:resource-groups:{region}:{self.inputs.account}:group/{self.name}"
            groups.extend(
                g["GroupArn"]
                for g in aws("resource-groups", "list-groups", "--region", region)["GroupIdentifiers"]
                if g["GroupArn"] == expected
            )
        return (
            [r["Arn"] for r in roles if r["Arn"] == self.admin or r["RoleName"] in role_names]
            + [
                g["logGroupName"]
                for g in logs
                if g["logGroupName"] in {prefix + "-cycle", prefix + "-settings"}
            ]
            + [
                s["Arn"]
                for s in schedules
                if s["Name"] == self.name + "-cycle" and s["GroupName"] == self.name
            ]
            + [url for url in queues if url.rsplit("/", 1)[-1] == self.name]
            + groups
        )

    def check_sandbox(self, assume_same: bool) -> None:
        """Refuse --cleanup, before any AWS call, if today's inputs name another sandbox than the
        ledger's. Names the differing input, not its values. A ledger written before the sandbox was
        recorded needs the operator's ``--assume-same-sandbox``; the ledger records it only once the
        credentials match it (``verify_identity``), so wrong inputs can't lock a rerun out."""
        today = self.inputs.sandbox()
        if self.sandbox is None:
            if not assume_same:
                raise SystemExit(
                    f"{self.ledger} does not record the sandbox its run started in, so cleanup can't "
                    "check that today's account, role, boundary, IAM path and Project tag are the same. If they are, "
                    "rerun with --assume-same-sandbox."
                )
            self.verify_identity()
            self.sandbox = today
            self.checkpoint()
            return
        differing = [field for field in today if today[field] != self.sandbox.get(field)]
        if differing:
            raise SystemExit(
                f"Refusing cleanup: {', '.join(differing)} {'differs' if len(differing) == 1 else 'differ'}"
                f" from the run's ledger {self.ledger}. "
                "Run --cleanup with the inputs and credentials of the sandbox the run started in."
            )

    def verify_identity(self) -> None:
        identity = aws("sts", "get-caller-identity")
        require(
            identity["Account"] == self.inputs.account
            and identity["Arn"].startswith(self.inputs.assumed_role_prefix()),
            "Expected sandbox project role",
        )

    def preflight(self) -> None:
        print(timings(), flush=True)
        self.verify_identity()
        baseline = dict(
            stack=self.resources("alertx:stack"),
            fixture=self.resources("SmokeRun"),
            named=self.named_resources(),
            buckets=self.buckets(),
            reservations=self.reservations(),
        )
        self.result["baseline"] = baseline
        require(not any(baseline.values()), "Run name already in use")
        for region in self.regions:
            self.check_region(region)
        self.zone = self.zones["ap-northeast-1" if self.multi else self.home]["ZoneName"]

    def check_region(self, region: str) -> None:
        quota = aws(
            "service-quotas",
            "get-service-quota",
            "--service-code",
            "ec2",
            "--quota-code",
            "L-DB2E81BA",
            "--region",
            region,
        )["Quota"]["Value"]
        offers = aws(
            "ec2",
            "describe-instance-type-offerings",
            "--region",
            region,
            "--location-type",
            "availability-zone-id",
            "--filters",
            f"Name=instance-type,Values={TYPE}",
        )["InstanceTypeOfferings"]
        require(
            quota >= 20 and len(offers) >= 2,
            f"Need at least 20 vCPUs of G/VT quota and two offering AZs in {region}",
        )
        zone_id = sorted({o["Location"] for o in offers})[1]
        zones = aws("ec2", "describe-availability-zones", "--region", region, "--zone-ids", zone_id)[
            "AvailabilityZones"
        ]
        self.zones[region] = next(z for z in zones if z["ZoneId"] == zone_id)
        if self.multi:
            self.result.setdefault("preflight_by_region", {})[region] = dict(quota=quota, offerings=offers)
        else:
            self.result.update(quota=quota, offerings=offers)
        try:
            filters = [
                f"Type=TERM_MATCH,Field={k},Value={v}"
                for k, v in dict(
                    instanceType=TYPE,
                    regionCode=region,
                    operatingSystem="Linux",
                    tenancy="Shared",
                    preInstalledSw="NA",
                    capacitystatus="Used",
                    operation="RunInstances",
                ).items()
            ]
            products = aws(
                "pricing",
                "get-products",
                "--region",
                "us-east-1",
                "--service-code",
                "AmazonEC2",
                "--filters",
                *filters,
            )["PriceList"]
            prices = {
                float(d["pricePerUnit"]["USD"])
                for p in products
                for term in json.loads(p)["terms"]["OnDemand"].values()
                for d in term["priceDimensions"].values()
                if d["unit"] == "Hrs"
            }
            (price,) = prices
            require(price > 0, "Empty price")
            self.prices[region] = price
            self.result["hourly_usd_by_region"] = self.prices
            if not self.multi:
                self.price = price
            self.result["price_source"] = "AWS Pricing GetProducts"
        except (RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
            if self.multi:
                raise ValueError(f"Missing On-Demand price for {region}") from error
            print(f"Pricing lookup: {error}; using ${self.price}/hour", flush=True)

    def provision(self) -> None:
        shutil.copytree(
            ROOT / "smoke/terraform",
            self.fixture,
            ignore=shutil.ignore_patterns(".terraform", "tests", "*.tfstate*"),
        )
        policies = render(
            (ROOT / "docs/admin-permissions.md").read_text(), self.name, self.home, inputs=self.inputs
        )
        ends = (datetime.now(UTC) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        (self.fixture / "terraform.tfvars.json").write_text(
            json.dumps(
                dict(
                    injection_zone=self.zones["us-east-1"]["ZoneId"] if self.multi else None,
                    home=self.home,
                    group_region=self.group_region,
                    reference_region="ap-northeast-1" if self.multi else self.home,
                    stack=self.name,
                    zone=self.zone,
                    ends=ends,
                    admin_policies={key: json.dumps(policy) for key, policy in policies.items()},
                    account=self.inputs.account,
                    project_role_arn=self.inputs.project_role_arn,
                    permissions_boundary_arn=self.inputs.boundary_arn,
                    iam_path=self.inputs.iam_path,
                    project_tag=self.inputs.project_tag,
                )
            )
        )
        self.tf("init", "-input=false")
        self.fixture_started = True
        self.checkpoint()
        # Persist each fixture dependency before starting the next create. The
        # final un-targeted apply creates the billed reference and checks convergence.
        addresses = {
            "aws_iam_role.admin": "global",
            'aws_iam_policy.admin["stack"]': "global",
            'aws_iam_policy.admin["admin"]': "global",
            'aws_iam_role_policy_attachment.admin["stack"]': "global",
            'aws_iam_role_policy_attachment.admin["admin"]': "global",
            "aws_resourcegroups_group.pool": self.group_region,
            "aws_sqs_queue.alerts": self.home,
            "aws_sqs_queue_policy.alerts": self.home,
        }
        if self.multi:
            addresses.update(
                {
                    "aws_resourcegroups_group.east[0]": "us-east-1",
                    "aws_iam_role.fis[0]": "global",
                    "aws_iam_role_policy.injection[0]": "global",
                    "aws_fis_experiment_template.fallback[0]": "us-east-1",
                }
            )
        for address, region in addresses.items():
            self.fixture_regions[address] = region
            self.checkpoint()
            self.tf("apply", "-auto-approve", "-input=false", "-target=" + address)
            self.fixture_resources.append(address)
            self.checkpoint()
        self.fixture_regions["aws_ec2_capacity_reservation.reference"] = (
            "ap-northeast-1" if self.multi else self.home
        )
        self.checkpoint()
        self.tf("apply", "-auto-approve", "-input=false")
        self.fixture_resources.append("aws_ec2_capacity_reservation.reference")
        self.reference = self.tf("output", "-raw", "reference")
        self.checkpoint()
        self.queue = self.tf("output", "-raw", "queue")

    def deploy(self) -> None:
        self.stack_started = True
        self.checkpoint()
        self.cli(
            "deploy",
            "--home-region",
            self.home,
            "--alert-email",
            self.email,
            "--iam-role-path",
            self.inputs.iam_path,
            "--permissions-boundary-arn",
            self.inputs.boundary_arn,
            "--extra-tags",
            json.dumps({"Project": self.inputs.project_tag}),
            "--probe-frequency-minutes",
            "1",
            "--yes",
        )

        # Slots in the Search schedule recur weekly. Stop the underlying rate schedule permanently,
        # leaving additional Cycles after the Hold deadlines for cancellation.
        schedule = aws("scheduler", "get-schedule", "--group-name", self.name, "--name", self.name + "-cycle")
        for field in ("Arn", "CreationDate", "LastModificationDate"):
            schedule.pop(field, None)
        schedule["EndDate"] = (self.started + timedelta(hours=3)).isoformat()
        aws("scheduler", "update-schedule", "--cli-input-json", json.dumps(schedule))

    def subscribe(self) -> None:
        self.deploy()
        endpoint = f"arn:aws:sqs:{self.home}:{self.inputs.account}:{self.name}"
        self.subscribing = True
        self.checkpoint()
        self.subscription = aws(
            "sns",
            "subscribe",
            "--topic-arn",
            self.topic,
            "--protocol",
            "sqs",
            "--notification-endpoint",
            endpoint,
        )["SubscriptionArn"]
        self.checkpoint()
        print(
            f"Confirm the SNS subscription at {self.email} within 30 minutes: open the link in the email"
            " from AWS Notifications, then click Confirm subscription on the page; the page then says"
            " 'Subscription confirmed!'.",
            flush=True,
        )

        def confirmed() -> bool:
            subs = aws("sns", "list-subscriptions-by-topic", "--topic-arn", self.topic)["Subscriptions"]
            return any(
                s["Protocol"] == "email"
                and s["Endpoint"] == self.email
                and s["SubscriptionArn"].startswith(self.topic + ":")
                for s in subs
            )

        self.wait(
            "SNS email confirmation timed out",
            confirmed,
            min(1800, int(os.environ.get("SMOKE_EMAIL_TIMEOUT_SECONDS", "1800"))),
        )

    def add(self, name: str, mode: str, count: int, *args: str) -> dict[str, Any]:
        routes = {
            "notify": ["ap-northeast-1", "us-east-1"],
            "fallback": ["us-east-1", "us-west-2"],
            "like": ["ap-northeast-1"],
        }
        candidates: list[str] = []
        for region in routes[name] if self.multi else [self.home]:
            candidate = f"{TYPE}:{count}:{region}"
            if self.multi and name != "like":
                candidate += ":" + self.zones[region]["ZoneId"]
            candidates.extend(("--candidate", candidate))
        self.cli(
            "request",
            "add",
            "--name",
            name,
            "--mode",
            mode,
            "--schedule",
            f"{self.day} {self.slot} UTC",
            *candidates,
            "--yes",
            *args,
        )

        request: dict[str, Any] = next(
            r for r in json.loads(self.cli("request", "ls", "--json")) if r["name"] == name
        )
        require(
            request["search_schedule"] == {"timezone": "UTC", "days": [self.day], "slots": [self.slot]},
            "Request Search schedule differs",
        )
        if mode == "hold":
            require(
                datetime.fromisoformat(request["hold_end"]["deadline"]) == self.deadline,
                "Hold deadline differs",
            )
        return request

    def status(self) -> dict[str, Any]:
        status: dict[str, Any] = json.loads(self.cli("status", "--json"))
        return status

    def released_probes(self, previous: dict[str, Any], requests: dict[str, int], since: datetime) -> bool:
        events = aws(
            "logs",
            "filter-log-events",
            "--log-group-name",
            f"/aws/lambda/{self.name}-cycle",
            "--start-time",
            str(int(since.timestamp() * 1000)),
            "--filter-pattern",
            # A selector must reach a value node: one pointing to an array or object never matches.
            "{ $.cycle.probes[*].outcome = * }",
        )["events"]
        rows = {rid: row for rid, row in self.observe().items() if rid not in previous}
        available = set()
        reported = set()
        for event in events:
            for probe in json.loads(event["message"])["cycle"]["probes"]:
                name = probe["request"].split("/")[0]
                require(
                    name in requests and probe.get("request_id") == requests[name], "Unexpected Probe Request"
                )
                if self.multi and probe["reservation_id"]:
                    rid = probe["reservation_id"]
                    region = probe["request"].split("@")[-1]
                    if region not in self.regions or rid in previous:
                        return False
                    row = self.reservation(rid, region)
                    if (
                        not row
                        or row["State"] != "cancelled"
                        or row["AvailabilityZoneId"] != probe["availability_zone_id"]
                    ):
                        return False
                    rows[rid] = row
                    if probe["outcome"] == "available":
                        available.add((name, region))
                if probe["reservation_id"]:
                    reported.add(probe["reservation_id"])
        expected = {("notify", "ap-northeast-1")}
        if "fallback" in requests:
            expected.add(("fallback", "us-east-1"))
        if self.multi and not expected <= available:
            return False
        tokens = set()
        for row in rows.values():
            labels = tags(row)
            token = labels.get("alertx:client-token", "")
            require(
                labels.get("alertx:stack") == self.name
                and re.fullmatch(r"[0-9a-f]{32}", token)
                and token not in tokens
                and not {"SmokeRun", "Winner", "Sample"}.intersection(labels),
                "Unexpected restored reservation or invalid Probe client token",
            )
            tokens.add(token)
        return (
            bool(rows) and set(rows) == reported and all(row["State"] == "cancelled" for row in rows.values())
        )

    def verify_home(self) -> None:
        def read(*args: str) -> dict[str, Any]:
            def visible() -> dict[str, Any] | None:
                try:
                    return aws(*args)
                except RuntimeError as error:
                    if any(
                        code in str(error) for code in ("NotFound", "NoSuchBucket", "NonExistentResource")
                    ):
                        return None
                    raise

            return self.wait(f"Home resource not visible: {args[1]}", visible, 120)

        location = read(
            "s3api", "get-bucket-location", "--bucket", self.bucket, "--expected-bucket-owner", self.inputs.account
        )["LocationConstraint"]
        require(location in ("eu-west-1", "EU"), "State bucket outside home region")
        for suffix in ("cycle", "settings"):
            name = f"{self.name}-{suffix}"
            function = read(
                "lambda", "get-function-configuration", "--function-name", name, "--region", self.home
            )
            require(
                function["FunctionArn"] == f"arn:aws:lambda:{self.home}:{self.inputs.account}:function:{name}",
                "Wrong Lambda region",
            )
        for suffix in ("config", "state"):
            name = f"{self.name}-{suffix}"
            table = read("dynamodb", "describe-table", "--table-name", name, "--region", self.home)["Table"]
            require(
                table["TableArn"] == f"arn:aws:dynamodb:{self.home}:{self.inputs.account}:table/{name}",
                "Wrong table region",
            )
        attributes = read("sns", "get-topic-attributes", "--topic-arn", self.topic, "--region", self.home)[
            "Attributes"
        ]
        require(attributes["TopicArn"] == self.topic, "Wrong SNS region")
        schedule = read(
            "scheduler",
            "get-schedule",
            "--group-name",
            self.name,
            "--name",
            self.name + "-cycle",
            "--region",
            self.home,
        )
        require(
            schedule["Arn"]
            == f"arn:aws:scheduler:{self.home}:{self.inputs.account}:schedule/{self.name}/{self.name}-cycle",
            "Wrong schedule region",
        )

    def wrong_group(self) -> None:
        try:
            self.cli(
                "request",
                "add",
                "--name",
                "wrong-group",
                "--mode",
                "hold",
                "--candidate",
                f"{TYPE}:1:ap-northeast-1",
                "--ends",
                self.deadline.isoformat(),
                "--group",
                self.group,
                "--yes",
                errors=True,
            )
        except RuntimeError as exc:
            require("not in every Candidate's region" in str(exc) and self.group in str(exc), str(exc))
            self.result["wrong_group"] = str(exc)
            return
        raise ValueError("CLI accepted wrong-region group")

    def start_experiment(self) -> str:
        assert self.template
        response = aws(
            "fis",
            "start-experiment",
            "--region",
            "us-east-1",
            "--experiment-template-id",
            self.template,
            "--client-token",
            self.name,
            "--tags",
            json.dumps({"Project": self.inputs.project_tag, "SmokeRun": self.name}),
        )
        return str(response["experiment"]["id"])

    def experiment_state(self) -> dict[str, Any]:
        experiment_id = self.experiment
        assert experiment_id

        def read() -> dict[str, Any] | None:
            try:
                return dict(
                    aws("fis", "get-experiment", "--region", "us-east-1", "--id", experiment_id)["experiment"]
                )
            except RuntimeError as error:
                if "ResourceNotFoundException" in str(error):
                    return None
                raise

        return self.wait("FIS experiment not visible", read, 120)

    def injection_running(self) -> bool:
        experiment = self.experiment_state()
        action = experiment.get("actions", {}).get("inject", {}).get("state", {})
        require(
            action.get("status") != "failed"
            and experiment["state"]["status"] in {"pending", "initiating", "running"},
            "FIS ended before fallback verification: "
            + str(action.get("reason", experiment["state"]["status"])),
        )
        return bool(action.get("status") == "running")

    def inject(self) -> None:
        self.template = self.tf("output", "-raw", "template")
        self.injecting = True
        self.checkpoint()
        self.result["fallback_timestamps"] = {"inject": datetime.now(UTC).isoformat()}
        self.experiment = self.start_experiment()
        self.checkpoint()
        self.wait("FIS did not begin injection", self.injection_running, 120)

    def run_experiments(self) -> list[dict[str, Any]]:
        return [
            experiment
            for experiment in aws("fis", "list-experiments", "--region", "us-east-1")["experiments"]
            if experiment["experimentTemplateId"] == self.template
            and experiment.get("tags", {}).get("SmokeRun") == self.name
            and experiment.get("tags", {}).get("Project") == self.inputs.project_tag
        ]

    def stop_experiment(self) -> None:
        if not self.experiment:
            self.template = self.template or self.tf("output", "-raw", "template")
            empty_since = None
            while True:
                active = [e for e in self.run_experiments() if e["state"]["status"] not in FIS_TERMINAL]
                if active:
                    self.experiment = active[0]["id"]
                    self.checkpoint()
                    break
                now = time.monotonic()
                if empty_since is None:
                    empty_since = now
                if now - empty_since >= fis_quiet_seconds():
                    break
                time.sleep(poll_seconds())
        if self.experiment:
            self.stop_running_experiment()
        self.injecting = False
        self.checkpoint()

    def stop_running_experiment(self) -> None:
        assert self.experiment

        def stoppable_or_ending() -> str | None:
            state = str(self.experiment_state()["state"]["status"])
            return state if state in FIS_TERMINAL | {"running", "stopping"} else None

        status = self.wait("FIS experiment still initiating", stoppable_or_ending, 180)
        if status == "running":
            aws("fis", "stop-experiment", "--region", "us-east-1", "--id", self.experiment)
        if status not in FIS_TERMINAL:
            self.wait(
                "FIS did not stop", lambda: self.experiment_state()["state"]["status"] in FIS_TERMINAL, 180
            )

    def fallback(self) -> None:
        self.add(
            "fallback",
            "hold",
            1,
            "--group",
            self.name,
            "--ends",
            self.deadline.isoformat(),
            "--matching",
            "targeted",
            "--tag",
            f"SmokeRun={self.name}",
            "--tag",
            "Winner=fallback",
        )

        def joined() -> str | None:
            status = self.status()
            if not self.outcomes(status, "fallback", "us-west-2"):
                return None
            for hold in status["holds"]:
                if hold["request"] == "fallback" and any(g["joined"] for g in hold["groups"]):
                    return str(hold["reservation"])
            return None

        self.fallback_id = self.wait("No joined fallback Hold", joined, 480)
        self.result["fallback_timestamps"]["joined"] = datetime.now(UTC).isoformat()
        self.checkpoint()
        rid = self.fallback_id
        self.described(
            rid,
            lambda row: row["State"] == "active" and self.member(rid),
            "Wrong fallback group or region",
            region=self.group_region,
        )

        self.result["fallback_timestamps"]["member"] = datetime.now(UTC).isoformat()

    def outcomes(self, status: dict[str, Any], name: str, winner: str) -> bool:
        for request in status["requests"]:
            if request["name"] == name:
                actual = {c["candidate"].split("@")[-1]: c["last_probe"] for c in request["candidates"]}
                return actual == {"us-east-1": "no_capacity", winner: "available"}
        return False

    def after_injection(self) -> None:
        self.wait("Injection ended before fallback verification", self.injection_running, 120)
        self.stop_experiment()
        since = str(int(time.time() * 1000) + 1)
        self.wait(
            "No Cycle after injection",
            lambda: any(
                event["message"].lstrip().startswith("{")
                and isinstance(json.loads(event["message"]).get("cycle", {}).get("probes"), list)
                for event in aws(
                    "logs",
                    "filter-log-events",
                    "--log-group-name",
                    f"/aws/lambda/{self.name}-cycle",
                    "--start-time",
                    since,
                    "--filter-pattern",
                    '"cycle"',
                )["events"]
            ),
            180,
        )
        rid = self.fallback_id
        assert rid
        self.described(
            rid, lambda row: row["State"] == "active", "Fallback Hold ended", region=self.group_region
        )
        self.wait(
            "Expected one fallback Hold",
            lambda: {
                key
                for key, row in self.observe().items()
                if tags(row).get("Winner") == "fallback" and row["State"] not in TERMINAL
            }
            == {rid},
            180,
        )

    def notify(self) -> None:
        previous = self.reservations()
        since = datetime.now(UTC)
        request = self.add("notify", "notify", 1)

        alert_regions: list[str] = []
        if self.multi:
            self.result["notify_alert_regions"] = alert_regions

        def alert() -> str | None:
            subject = None
            messages = aws(
                "sqs",
                "receive-message",
                "--queue-url",
                self.queue,
                "--wait-time-seconds",
                "10",
                "--max-number-of-messages",
                "10",
            )
            for msg in messages.get("Messages", []):
                envelope = json.loads(msg["Body"])
                attrs = envelope.get("MessageAttributes", {})
                aws(
                    "sqs",
                    "delete-message",
                    "--queue-url",
                    self.queue,
                    "--receipt-handle",
                    msg["ReceiptHandle"],
                )
                if (
                    envelope.get("TopicArn") == self.topic
                    and attrs.get("alert_kind", {}).get("Value") == "available"
                    and attrs.get("request", {}).get("Value", "").split("/")[0] == "notify"
                ):
                    if self.multi:
                        region = attrs["request"]["Value"].rsplit("@", 1)[-1]
                        require(region in ("us-east-1", "ap-northeast-1"), "Unexpected notify Candidate region")
                        if region == "us-east-1":
                            if region not in alert_regions:
                                alert_regions.append(region)
                            continue
                        zone = self.zones[region]
                        lines = envelope["Message"].splitlines()
                        require(
                            f"Region: {region}" in lines
                            and f"AZ ID: {zone['ZoneId']} ({zone['ZoneName']} in your account)" in lines,
                            "Regional Alert differs",
                        )
                        if region not in alert_regions:
                            alert_regions.append(region)
                    subject = str(envelope["Subject"])
            return subject

        try:
            self.result["subject"] = self.wait("No availability Alert", alert)
        except TimeoutError as error:
            if self.multi:
                observed = ", ".join(alert_regions) or "none"
                raise TimeoutError(
                    f"No ap-northeast-1 notify availability Alert. Observed available regions: {observed}"
                ) from error
            raise
        print("Match this email subject:", self.result["subject"], flush=True)
        self.wait(
            "No successful notify Probe in ap-northeast-1 status" if self.multi else "No successful Probe in status",
            lambda: any(
                c["last_probe"] == "available"
                for r in self.status()["requests"]
                if r["name"] == "notify"
                for c in r["candidates"]
                if not self.multi or c["candidate"].endswith("@ap-northeast-1")
            ),
        )
        self.wait(
            "Missing cancelled ap-northeast-1 notify Probe evidence" if self.multi else "Probe not cancelled",
            lambda: self.released_probes(previous, {"notify": request["id"]}, since),
        )

    def reservation(self, rid: str, region: str) -> dict[str, Any] | None:
        """Reservation ``rid`` by its ID, or None while EC2 doesn't describe it yet: EC2 is eventually
        consistent, so a read after a change is polled. A tag-filtered describe may omit the row.
        https://docs.aws.amazon.com/ec2/latest/devguide/eventual-consistency.html"""
        try:
            (row,) = aws(
                "ec2", "describe-capacity-reservations", "--capacity-reservation-ids", rid, "--region", region
            )["CapacityReservations"]
        except RuntimeError as error:
            if "NotFound" in str(error):
                return None
            raise
        require(row["CapacityReservationId"] == rid and row["OwnerId"] == self.inputs.account, "Reservation ownership mismatch")
        return dict(row, Region=region)

    def described(
        self,
        rid: str,
        check: Callable[[dict[str, Any]], object],
        message: str,
        seconds: int = 180,
        region: str | None = None,
    ) -> dict[str, Any]:
        """Poll reservation ``rid`` by its ID until ``check`` holds for it."""
        region = region or self.result["reservations"].get(rid, {}).get("region", self.home)
        return self.wait(
            message, lambda: row if (row := self.reservation(rid, region)) and check(row) else None, seconds
        )

    def member(self, rid: str) -> bool:
        groups = aws(
            "ec2",
            "get-groups-for-capacity-reservation",
            "--capacity-reservation-id",
            rid,
            "--region",
            self.group_region,
        )["CapacityReservationGroups"]
        return any(g["GroupArn"] == self.group for g in groups)

    def hold(self, name: str) -> None:
        assert self.reference is not None
        partial = name == "partial"
        expected = {"SmokeRun": self.name, "Winner": name}
        options = ("--partial",) if partial else ("--like", self.reference)
        request = self.add(
            name,
            "hold",
            2 if partial else 1,
            "--ends",
            self.deadline.isoformat(),
            "--matching",
            "targeted",
            *(("--group", self.group) if not self.multi else ()),
            "--tag",
            f"SmokeRun={self.name}",
            "--tag",
            "Winner=" + name,
            *options,
        )

        def joined() -> str | None:
            for h in self.status()["holds"]:
                if h["request"] == name and (
                    self.multi or any(g["group"] == self.group and g["joined"] for g in h["groups"])
                ):
                    return str(h["reservation"])
            return None

        rid = self.wait(f"{name} Hold not joined", joined)
        # The Cycle records `joined` once Resource Groups accepts the reservation; EC2 shows the
        # membership later. Poll this row and its group, by ID, until the Hold deadline.
        seconds = min(
            int(os.environ.get("SMOKE_HOLD_TIMEOUT_SECONDS", "900")),
            int((self.deadline - datetime.now(UTC)).total_seconds()),
        )
        row = self.described(
            rid,
            lambda r: r["State"] == "active" and (self.multi or self.member(rid)),
            f"{name} Hold {rid} is not active in its group {self.group} after {seconds} s",
            seconds,
            region="ap-northeast-1" if self.multi else self.home,
        )
        self.observe()
        expected.update({"ManagedBy": "AleRTX", "alertx:stack": self.name})
        require(
            expected.items() <= tags(row).items() and tags(row).get("alertx:client-token"), "Hold tags differ"
        )
        if partial:
            require(1 <= row["TotalInstanceCount"] <= 2, "Unexpected partial Hold size")
            require(request["candidates"][0]["partial"], "Partial Candidate disabled")
            self.result["partial_observation"] = (
                "Accepted one of two instances"
                if row["TotalInstanceCount"] == 1
                else "Full capacity was available or the Hold had already grown"
            )
            self.partial = rid
            self.checkpoint()
        else:
            ref = self.described(self.reference, bool, f"Reference {self.reference} not described")
            candidate = request["candidates"][0]
            require(
                (
                    not self.multi
                    or (
                        row["Region"] == ref["Region"] == "ap-northeast-1" and ref["EndDateType"] == "limited"
                    )
                )
                and candidate["like"] == self.reference
                and candidate["availability_zone_ids"] == [ref["AvailabilityZoneId"]]
                and ref["AvailabilityZone"] == self.zone
                and candidate["tags"].get("Winner") == "reference"
                and candidate["tags"].get("Sample") == "reference"
                and candidate["platform"] == ref["InstancePlatform"]
                and candidate["tenancy"] == ref["Tenancy"]
                and candidate["instance_type"] == ref["InstanceType"],
                "Reference Candidate differs",
            )
            require(
                all(
                    row[k] == ref[k]
                    for k in ("InstanceType", "InstancePlatform", "AvailabilityZone", "Tenancy")
                ),
                "Reference attributes differ",
            )
            require(tags(row).get("Sample") == "reference", "Reference user tag missing")
            self.kept = rid
            self.checkpoint()
            self.user_tags = {
                k: v
                for k, v in tags(row).items()
                if k not in ("ManagedBy", "alertx:stack", "alertx:client-token")
            }

    def release(self) -> None:
        assert self.partial is not None
        self.cli("release", "--reservation", self.partial, "--yes")
        self.verify_cancelled(self.partial)

    def verify_cancelled(self, rid: str) -> None:
        self.described(rid, lambda row: row["State"] == "cancelled", f"{rid} not cancelled", 900)
        self.observe()

    def unsubscribe(self) -> None:
        if self.subscribing and not self.subscription:
            endpoint = f"arn:aws:sqs:{self.home}:{self.inputs.account}:{self.name}"
            subs = aws("sns", "list-subscriptions-by-topic", "--topic-arn", self.topic)["Subscriptions"]
            self.subscription = next(
                (s["SubscriptionArn"] for s in subs if s["Protocol"] == "sqs" and s["Endpoint"] == endpoint),
                None,
            )
        if self.subscription:
            require(self.subscription.startswith(self.topic + ":"), "Unexpected observer subscription")
            aws("sns", "unsubscribe", "--subscription-arn", self.subscription)
            self.subscription = None
        self.subscribing = False
        self.checkpoint()

    def teardown(self, *options: str, unsubscribe: bool = True) -> None:
        if unsubscribe:
            self.unsubscribe()
        inventory = self.cli(
            "teardown",
            "--delete-all",
            "--yes",
            "--export-to",
            str(self.out / (secrets.token_hex(4) + ".yaml")),
            *options,
        )
        if self.multi and options:
            require(
                f"{self.fallback_id} us-west-2: delete" in inventory
                and f"{self.kept} ap-northeast-1: leave alive" in inventory,
                "Regional teardown inventory differs",
            )
            assert self.fallback_id
            self.verify_cancelled(self.fallback_id)
        # Restore deploys the same name next: wait until S3 reports the bucket gone, not just unlisted.
        self.wait("Stack bucket still exists", self.bucket_gone, 180)
        self.wait(
            "Stack resources still present",
            lambda: not self.tagged_resources("alertx:stack", self.observe()),
            180,
        )
        self.stack_started = False
        self.checkpoint()

    def handover(self) -> None:
        kept = self.kept
        assert kept is not None
        self.teardown("--keep", kept)
        self.described(
            kept,
            lambda row: row["State"] == "active"
            and self.user_tags.items() <= tags(row).items()
            and not {"ManagedBy", "alertx:stack", "alertx:client-token"}.intersection(tags(row))
            and (self.multi or self.member(kept)),
            "Handover changed user tags, state or group",
        )
        self.observe()
        self.cancel(kept)
        self.verify_cancelled(kept)

    def cancel(self, rid: str) -> None:
        row = self.described(rid, bool, f"{rid} not described")
        if row["State"] not in TERMINAL:
            aws(
                "ec2",
                "cancel-capacity-reservation",
                "--capacity-reservation-id",
                rid,
                "--region",
                row["Region"],
            )

    def restore(self) -> None:
        self.deploy()
        document = yaml.safe_load(self.export.read_text())
        requests = document["requests"]
        require(
            sorted(r["name"] for r in requests)
            == sorted(["like", "notify", "fallback" if self.multi else "partial"]),
            "Export omitted a Request",
        )
        for request in requests:
            request["mode"] = "notify"
            for key in ("tags", "groups", "hold_end", "instance_match_criteria"):
                request.pop(key, None)
        edited = self.out / "notify-only.yaml"
        edited.write_text(yaml.safe_dump(document))
        before = self.reservations()
        since = datetime.now(UTC)
        self.cli("restore", str(edited), "--yes")
        restored = json.loads(self.cli("request", "ls", "--json"))
        ids = {r["name"]: r.pop("id") for r in restored}
        require(restored == requests, "Restored Requests differ from notify-only export")
        for original, actual in zip(
            yaml.safe_load(self.export.read_text())["requests"], restored, strict=True
        ):
            for key in set(original) - {"mode", "tags", "groups", "hold_end", "instance_match_criteria"}:
                require(actual.get(key) == original[key], "Restored Requests differ from original export")

        def probed() -> bool:
            status = self.status()
            require(not status["holds"], "Restored stack has a Hold")
            return {
                r["name"] for r in status["requests"] if any(c["last_probe"] for c in r["candidates"])
            } == set(ids)

        self.wait("Restored Requests did not probe", probed)
        self.wait("Restored Probes not cancelled", lambda: self.released_probes(before, ids, since), 120)

    def tagged_resources(
        self, tag: str, rows: dict[str, Any], regions: tuple[str, ...] | None = None
    ) -> list[str]:
        # EC2 can still describe a terminal reservation and its tags after billing ends.
        ended = {
            f"arn:aws:ec2:{row['Region']}:{self.inputs.account}:capacity-reservation/{rid}"
            for rid, row in rows.items()
            if row["State"] in TERMINAL
        }
        if self.experiment and not self.injecting:
            ended.add(f"arn:aws:fis:us-east-1:{self.inputs.account}:experiment/{self.experiment}")
        remaining = [r["ResourceARN"] for r in self.resources(tag, regions) if r["ResourceARN"] not in ended]
        prefix = f"arn:aws:fis:us-east-1:{self.inputs.account}:experiment/"
        if self.template and any(arn.startswith(prefix) for arn in remaining):
            ended.update(
                prefix + e["id"] for e in self.run_experiments() if e["state"]["status"] in FIS_TERMINAL
            )
        return [arn for arn in remaining if arn not in ended]

    def region_clean(self, region: str) -> bool:
        rows = self.reservations((region,))
        return all(row["State"] in TERMINAL for row in rows.values()) and all(
            not self.tagged_resources(tag, rows, (region,)) for tag in ("alertx:stack", "SmokeRun")
        )

    def scan(self) -> bool:
        rows = self.observe()
        return (
            not self.tagged_resources("alertx:stack", rows)
            and self.bucket_gone()
            and all(r["State"] in TERMINAL for rid, r in rows.items() if rid != self.reference)
            and all(
                not aws("resource-groups", "list-group-resources", "--group", self.name, "--region", region)[
                    "Resources"
                ]
                for region in ((self.group_region, "us-east-1") if self.multi else (self.group_region,))
            )
        )

    def cleanup(self) -> None:
        errors = []

        def attempt(action: Callable[[], object]) -> None:
            for retry in range(2):
                try:
                    action()
                    return
                except Exception as error:
                    print(f"Cleanup: {error}", file=sys.stderr)
                    if retry:
                        errors.append(str(error))

        if self.injecting:
            attempt(self.stop_experiment)
        if self.fixture_started:
            try:
                self.unsubscribe()
            except Exception as error:
                print(f"Unsubscribe: {error}; verifying subscription removal after teardown", file=sys.stderr)
            if self.stack_started:
                try:
                    self.teardown(unsubscribe=False)
                except Exception as error:
                    print(f"Teardown: {error}; checking run state for fallback", file=sys.stderr)
                    attempt(self.destroy_stack)

            def cancel_all() -> None:
                for rid, row in self.observe().items():
                    if row["State"] not in TERMINAL:
                        attempt(lambda: self.cancel(rid))
                        attempt(lambda: self.verify_cancelled(rid))

            attempt(cancel_all)
            if self.stack_started:
                # A failed teardown and fallback leave the bucket: wait for S3 only after a clean one.
                if not self.bucket_gone():
                    require(not errors, "Stack cleanup incomplete: " + ", ".join(errors))
                    self.wait("Stack cleanup incomplete: stack bucket still exists", self.bucket_gone, 180)
                self.stack_started = False
                self.checkpoint()
            attempt(lambda: self.tf("destroy", "-auto-approve", "-input=false"))
            attempt(
                lambda: require(not self.tf("state", "list"), "Fixture Terraform state still has resources")
            )

            def clean() -> bool:
                rows = self.observe()
                return (
                    self.bucket_gone()
                    and not self.named_resources()
                    and not any(
                        s["TopicArn"] == self.topic and s["Protocol"] == "sqs"
                        for s in aws("sns", "list-subscriptions")["Subscriptions"]
                    )
                    and not self.tagged_resources("alertx:stack", rows)
                    and not self.tagged_resources("SmokeRun", rows)
                    and all(row["State"] in TERMINAL for row in rows.values())
                )

            attempt(lambda: self.wait("Final leak scan", clean, 180))
            if self.multi:
                scan = self.result["final_scan"] = {}
                for region in SCAN:
                    try:
                        self.wait(f"Final leak scan in {region}", lambda: self.region_clean(region), 180)
                        scan[region] = "clean"
                    except Exception as error:
                        scan[region] = str(error)
                        errors.append(f"{region}: {error}")
                self.write()
        require(not errors, "Cleanup incomplete: " + ", ".join(errors))
        self.subscription = None
        self.subscribing = False
        self.cleanup_verified = True
        self.result["cleanup_verified"] = True
        self.write()
        self.checkpoint()

    def destroy_stack(self) -> None:
        if self.bucket_gone():
            return
        from alertx.cli.terraform import prepare

        work = prepare(Path(tempfile.mkdtemp(prefix="fallback-", dir=self.out)))
        (work / "terraform.tfvars.json").write_text(
            json.dumps(
                dict(
                    name=self.name,
                    home_region=self.home,
                    alert_email=self.email,
                    allowed_account_ids=[self.inputs.account],
                    iam_role_path=self.inputs.iam_path,
                    permissions_boundary_arn=self.inputs.boundary_arn,
                )
            )
        )
        command(
            "terraform",
            "init",
            "-input=false",
            f"-backend-config=bucket={self.bucket}",
            f"-backend-config=key={self.name}/terraform.tfstate",
            f"-backend-config=region={self.home}",
            "-backend-config=use_lockfile=true",
            cwd=work,
        )
        state_key = self.name + "/terraform.tfstate"
        lock_key = state_key + ".tflock"
        owner = ("--bucket", self.bucket, "--expected-bucket-owner", self.inputs.account)
        listing = aws("s3api", "list-objects-v2", *owner, "--prefix", lock_key)
        if any(obj["Key"] == lock_key for obj in listing.get("Contents", [])):
            local = self.out / "observed-lock.json"
            aws("s3api", "get-object", *owner, "--key", lock_key, str(local))
            lock = json.loads(local.read_text())
            path = self.bucket + "/" + state_key
            require(lock["Path"] == path, "Unexpected Terraform lock path")
            trace = self.out / "terraform-core.log"
            with trace.open() as events:
                for line in events:
                    if (
                        "Locked remote state (S3 Native only)" in line
                        and f"tf_backend.lock.path={path}" in line.split()
                        and (match := re.search(r"\btf_backend\.lock\.id=([0-9a-f-]{36})\b", line))
                    ):
                        self.lock_id = match[1]
            require(self.lock_id and self.lock_id == lock["ID"], "Terraform lock does not belong to this run")
            self.checkpoint()
            assert self.lock_id is not None
            command("terraform", "force-unlock", "-force", self.lock_id, cwd=work)
        command("terraform", "destroy", "-auto-approve", "-input=false", cwd=work)
        require(
            not command("terraform", "state", "list", cwd=work), "Stack Terraform state still has resources"
        )
        # A partial deploy may have left a bucket before it published its stack record.
        # Inspect every version before deleting any. Refuse objects outside this stack.
        versions = aws("s3api", "list-object-versions", *owner)
        objects = versions.get("Versions", []) + versions.get("DeleteMarkers", [])
        known = {
            self.name + "/" + k
            for k in (
                "terraform.tfstate",
                "terraform.tfstate.tflock",
                "terraform.tfvars.json",
                "stack.json",
                "teardown.lock",
                "deploy.lock",
                "teardown.json",
            )
        }
        require(all(v["Key"] in known for v in objects), "Unexpected object in fallback bucket")
        for version in objects:
            aws(
                "s3api",
                "delete-object",
                *owner,
                "--key",
                version["Key"],
                "--version-id",
                version["VersionId"],
            )
        aws("s3api", "delete-bucket", *owner)

    def run(self) -> None:
        print(f"Run folder: {self.out}\nCleanup: smoke/run.sh --cleanup {self.ledger}", flush=True)
        self.export = self.out / "requests.yaml"
        phases: list[tuple[str, Callable[[], object]]] = [
            ("preflight", self.preflight),
            ("fixture", self.provision),
            ("deploy", self.subscribe),
        ]
        if self.multi:
            phases.extend(
                [
                    ("home stack", self.verify_home),
                    ("wrong group", self.wrong_group),
                    ("notify", self.notify),
                    ("inject", self.inject),
                    ("fallback", self.fallback),
                    ("stop injection", self.after_injection),
                    ("like", lambda: self.hold("like")),
                ]
            )
        else:
            phases.extend(
                [
                    ("notify", self.notify),
                    ("partial", lambda: self.hold("partial")),
                    ("like", lambda: self.hold("like")),
                    ("release", self.release),
                ]
            )
        phases.extend(
            [
                ("export", lambda: self.cli("export", str(self.export))),
                ("handover", self.handover),
                ("restore", self.restore),
                ("teardown", self.teardown),
                ("leak scan", lambda: self.wait("Stack leak scan", self.scan, 180)),
            ]
        )

        stopping = False

        def interrupted(signum: int, frame: FrameType | None) -> None:
            nonlocal stopping
            if not stopping:
                stopping = True
                raise SmokeInterrupted(f"Interrupted by signal {signum}")

        for sig in SIGNALS:
            signal.signal(sig, interrupted)
        signal.alarm(self.alarm_seconds)
        monitor = threading.Thread(target=self.monitor, daemon=True)
        try:
            for phase, action in phases:
                if self.guard_error:
                    raise self.guard_error
                print(phase, flush=True)
                action()
                if phase == "preflight":
                    monitor.start()
                self.observe()
                require(self.result["estimated_usd"] < 10, "$10 reservation cost limit reached")
                self.result["phases"].append(phase)
            if self.guard_error:
                raise self.guard_error
        except BaseException as error:
            self.result["failure"] = str(error)
            raise
        finally:
            stopping = True
            for sig in SIGNALS:
                signal.signal(sig, lambda *_: None)
            signal.alarm(0)
            self.stop.set()
            if monitor.is_alive():
                monitor.join()
            self.guard_error = None  # Cleanup must continue after the guard trips.
            try:
                self.cleanup()
                self.result["cleanup_verified"] = True
            finally:
                self.write()
                (self.out / "summary.md").write_text(
                    f"# {self.name}\n\nCompleted phases: {', '.join(self.result['phases'])}\n\n"
                    f"Alert subject: {self.result.get('subject', 'unobserved')}\n\nEmail received (owner): ____\n\n"
                    f"Estimated reservation cost: ${self.result.get('estimated_usd', 0):.4f}. Cancellation times are first observed terminal states.\n"
                )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--cleanup", type=Path)
    parser.add_argument(
        "--assume-same-sandbox",
        action="store_true",
        help="with --cleanup: accept a ledger that does not record its sandbox",
    )
    arguments = parser.parse_args()
    # Before anything reaches AWS: the project role's session credentials, all three.
    for name in CREDENTIALS:
        if not os.environ.get(name):
            raise SystemExit(
                f"Missing {name}: export the project role's session credentials ({', '.join(CREDENTIALS)}). "
                "See docs/maintainers/smoke-test.md."
            )
    recovery = arguments.cleanup
    run = Run(recovery)
    if recovery:
        if not run.cleanup_verified:
            run.check_sandbox(arguments.assume_same_sandbox)
            run.verify_identity()
            run.cleanup()
    else:
        run.run()
