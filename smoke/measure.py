"""Measure project-role EC2 latency and optionally include the Lambda's FIS samples.

The sandbox inputs (account, project role, Project tag) come from ``smoke/local.env`` or the
environment, as for the live smoke: see ``smoke/inputs.py``."""

from __future__ import annotations

import argparse
import json
import math
import signal
import time
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import FrameType
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

if __package__:
    from .inputs import load
else:
    from inputs import load  # type: ignore[no-redef,import-not-found]


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    offset = (len(ordered) - 1) * fraction
    lower = math.floor(offset)
    return ordered[lower] + (ordered[math.ceil(offset)] - ordered[lower]) * (
        offset - lower
    )


def budget(seconds: float) -> tuple[int, int, int]:
    """Conservative full charges, latency alone, and latency with the actual admission gate."""
    elapsed_only = math.floor(27 / seconds)
    admitted = min(elapsed_only, 1 + math.floor((27 - 6) / seconds))
    return 27 // 6, elapsed_only, admitted


def measure(
    ec2: Any,
    region: str,
    az: str,
    run: str,
    count: int,
    rows: list[dict[str, Any]],
    *,
    project_tag: str,
) -> None:
    def call(label: str, operation: Any, **kwargs: Any) -> Any:
        start = time.monotonic()
        outcome = "interrupted"
        rid = kwargs.get("CapacityReservationId")
        try:
            result = operation(**kwargs)
            if label == "CreateCapacityReservation":
                rid = result["CapacityReservation"]["CapacityReservationId"]
            outcome = "success"
            return result
        except ClientError as exc:
            outcome = exc.response["Error"]["Code"]
            raise
        except Exception as exc:
            outcome = type(exc).__name__
            raise
        finally:
            rows.append(
                dict(
                    operation=label,
                    outcome=outcome,
                    seconds=time.monotonic() - start,
                    region=region,
                    az=az,
                    run=run,
                    reservation_id=rid,
                )
            )

    def verify(rid: str, field: str, value: object) -> None:
        for _ in range(30):
            try:
                result = call(
                    "Describe by ID",
                    ec2.describe_capacity_reservations,
                    CapacityReservationIds=[rid],
                )
                if result["CapacityReservations"][0][field] == value:
                    return
            except ClientError as exc:
                if (
                    exc.response["Error"]["Code"]
                    != "InvalidCapacityReservationId.NotFound"
                ):
                    raise
            time.sleep(1)
        raise RuntimeError(f"{rid} did not reach {field}={value}")

    if not 1 <= count <= 10:
        raise ValueError("Measurement requires between one and ten Create attempts")
    modified = False
    for _ in range(count):
        call("DescribeAvailabilityZones", ec2.describe_availability_zones, ZoneIds=[az])
        try:
            result = call(
                "CreateCapacityReservation",
                ec2.create_capacity_reservation,
                InstanceType="g4dn.xlarge",
                InstancePlatform="Linux/UNIX",
                InstanceCount=1,
                AvailabilityZoneId=az,
                InstanceMatchCriteria="targeted",
                EndDateType="limited",
                EndDate=datetime.now(UTC) + timedelta(hours=1),
                ClientToken=str(uuid.uuid4()),
                TagSpecifications=[
                    {
                        "ResourceType": "capacity-reservation",
                        "Tags": [
                            {"Key": "Project", "Value": project_tag},
                            {"Key": "SmokeRun", "Value": run},
                        ],
                    }
                ],
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "InsufficientInstanceCapacity":
                continue
            raise
        created = time.monotonic()
        rid = result["CapacityReservation"]["CapacityReservationId"]
        print(f"Created {rid}", flush=True)

        def check_tag() -> bool:
            result = call(
                "Describe by tag",
                ec2.describe_capacity_reservations,
                Filters=[{"Name": "tag:SmokeRun", "Values": [run]}],
            )
            if any(
                r["CapacityReservationId"] == rid
                for r in result["CapacityReservations"]
            ):
                rows.append(
                    dict(
                        operation="Tag visibility lag",
                        outcome="success",
                        seconds=time.monotonic() - created,
                        region=region,
                        az=az,
                        run=run,
                        reservation_id=rid,
                    )
                )
                return True
            return False

        # Poll independently so Modify, immediate Cancel and its verification do not bias lag.

        def poll_tag() -> None:
            while time.monotonic() - created < 120:
                if check_tag():
                    return
                time.sleep(0.5)
            raise TimeoutError(f"{rid} was not visible by tag within 120 seconds")

        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                observation = pool.submit(poll_tag)
                verify(rid, "State", "active")
                if not modified:
                    for size in (2, 1):
                        call(
                            f"Modify to {size}",
                            ec2.modify_capacity_reservation,
                            CapacityReservationId=rid,
                            InstanceCount=size,
                        )
                        verify(rid, "TotalInstanceCount", size)
                    modified = True
            finally:
                call(
                    "CancelCapacityReservation",
                    ec2.cancel_capacity_reservation,
                    CapacityReservationId=rid,
                )
                verify(rid, "State", "cancelled")
                print(f"Verified {rid} cancelled", flush=True)
            observation.result()
    if not modified:
        raise RuntimeError(
            "No successful Create to measure. Try another offering AZ or region."
        )


def report(rows: list[dict[str, Any]]) -> str:
    groups: dict[str, list[float]] = defaultdict(list)
    for row in rows:
        groups[f"{row['operation']} ({row['outcome']})"].append(row["seconds"])
    lines = ["| Operation | n | p50 s | p95 s | max s |", "|---|---:|---:|---:|---:|"]
    budgets = []
    for label, values in sorted(groups.items()):
        p95 = percentile(values, 0.95)
        lines.append(
            f"| {label} | {len(values)} | {percentile(values, 0.5):.3f} | {p95:.3f} | {max(values):.3f} |"
        )
        if label.startswith("CreateCapacityReservation") and p95 > 0:
            conservative, elapsed, admitted = budget(p95)
            budgets.append(
                f"{label} at p95: {conservative} full 6 s charges in 27 s, {elapsed} Creates by latency alone, "
                f"{admitted} with 6 s remaining required at each start. All 27 Creates "
                f"(3 candidates × 3 AZs × 3 counts) fit by this estimate: {admitted >= 27}."
            )
    return (
        "\n".join(
            lines
            + [
                "",
                *budgets,
                "These upper bounds exclude quota, state, Describe and release calls.",
            ]
        )
        + "\n"
    )


def recover_reservations(
    ec2: Any, run: str, known_ids: set[str], uncertain_create: bool
) -> None:
    """Reconcile an interrupted measurement without replaying or spending another Create."""
    deadline = time.monotonic() + 120
    while True:
        reservations = ec2.describe_capacity_reservations(
            Filters=[{"Name": "tag:SmokeRun", "Values": [run]}]
        )["CapacityReservations"]
        visible_ids = {r["CapacityReservationId"] for r in reservations}
        for rid in known_ids - visible_ids:
            try:
                reservations.extend(
                    ec2.describe_capacity_reservations(CapacityReservationIds=[rid])[
                        "CapacityReservations"
                    ]
                )
            except ClientError as exc:
                if (
                    exc.response["Error"]["Code"]
                    != "InvalidCapacityReservationId.NotFound"
                ):
                    raise
                uncertain_create = True
        active = [r for r in reservations if r["State"] in {"active", "pending"}]
        print(
            "Remaining measurement ODCRs:",
            [(r["CapacityReservationId"], r["State"]) for r in active],
            flush=True,
        )
        if not active and not uncertain_create:
            return
        for reservation in active:
            rid = reservation["CapacityReservationId"]
            print(f"Cancelling {rid}", flush=True)
            try:
                ec2.cancel_capacity_reservation(CapacityReservationId=rid)
            except ClientError as exc:
                print(f"Cancellation of {rid}: {exc}", flush=True)
        if time.monotonic() >= deadline:
            if active:
                raise RuntimeError(f"Unverified release for SmokeRun={run}")
            print(f"No active ODCR visible for SmokeRun={run} after 120 seconds.")
            return
        time.sleep(2)


def stop_on_signal(signum: int, frame: FrameType | None) -> None:
    raise SystemExit(128 + signum)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", required=True)
    parser.add_argument("--az", required=True, help="An AZ ID offering g4dn.xlarge")
    parser.add_argument("--creates", type=int, choices=range(1, 11), default=3)
    parser.add_argument(
        "--fis-log", type=Path, help="fis.json recorded under injection by smoke/run.sh"
    )
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    rows: list[dict[str, Any]] = []
    if args.fis_log:
        for entry in json.loads(args.fis_log.read_text()):
            if (sample := entry.get("smoke_ice")) and sample["region"] == args.region:
                rows.append(
                    dict(
                        **sample,
                        operation="CreateCapacityReservation",
                        outcome="FIS InsufficientInstanceCapacity",
                    )
                )
        if not rows:
            parser.error("No FIS ICE samples for this region")
    inputs = load()
    session = boto3.Session(region_name=args.region)
    arn = session.client("sts").get_caller_identity()["Arn"]
    if not arn.startswith(inputs.assumed_role_prefix()):
        parser.error(f"Expected sandbox project role, found {arn}")
    run = str(uuid.uuid4())
    print(f"Measurement SmokeRun={run}", flush=True)
    ec2 = session.client("ec2", config=Config(retries={"total_max_attempts": 1}))
    signal.signal(signal.SIGTERM, stop_on_signal)
    try:
        measure(
            ec2,
            args.region,
            args.az,
            run,
            args.creates,
            rows,
            project_tag=inputs.project_tag,
        )
    except BaseException:
        # A transport failure can lose the Create response before the ID becomes visible by tag.
        uncertain = any(
            row["operation"] == "CreateCapacityReservation"
            and row["run"] == run
            and row["outcome"] not in {"success", "InsufficientInstanceCapacity"}
            for row in rows
        )
        known_ids = {
            row["reservation_id"]
            for row in rows
            if row["run"] == run and row.get("reservation_id")
        }
        recover_reservations(ec2, run, known_ids, uncertain)
        raise
    finally:
        (args.out / "samples.json").write_text(json.dumps(rows, indent=2) + "\n")
        table = report(rows)
        (args.out / "latency.md").write_text(table)
        print(table)


if __name__ == "__main__":
    main()
