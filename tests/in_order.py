"""Tests that tests/test_isolation.py runs in this order, in a pytest of their own without xdist,
through the suite's real fixtures (tests/conftest.py). Not a test_ file: the suite collects it only
through that run."""

from typing import Any

import boto3
import boto3.session
import pytest
from botocore.httpsession import URLLib3Session

from emulator import Emulator
from harness import World
from spares import Spares

LEFT = "left-behind"


def test_a_test_leaves_a_bucket_a_cancelled_reservation_and_an_item(world: World) -> None:
    boto3.client("s3").create_bucket(Bucket=LEFT)
    ec2 = boto3.client("ec2")
    zone = ec2.describe_availability_zones()["AvailabilityZones"][0]["ZoneName"]
    left = ec2.create_capacity_reservation(InstanceType="m5.large", InstancePlatform="Linux/UNIX",
                                           AvailabilityZone=zone, InstanceCount=1)["CapacityReservation"]
    ec2.cancel_capacity_reservation(CapacityReservationId=left["CapacityReservationId"])  # it still reads, cancelled
    boto3.client("dynamodb").put_item(TableName=world.table_name, Item={"pk": {"S": LEFT}})


def test_the_next_test_sees_none_of_it(world: World) -> None:
    assert LEFT not in [b["Name"] for b in boto3.client("s3").list_buckets()["Buckets"]]
    assert boto3.client("ec2").describe_capacity_reservations()["CapacityReservations"] == []
    assert "Item" not in boto3.client("dynamodb").get_item(TableName=world.table_name, Key={"pk": {"S": LEFT}})


def test_a_spare_starts_in_a_process_of_its_own(spares: Spares, monkeypatch: pytest.MonkeyPatch) -> None:
    # After World tests, spares start while this test patches botocore process-wide: none of
    # their calls may go through its patches.
    calls: list[str] = []
    send, client = URLLib3Session.send, boto3.session.Session.client

    def sent(self: URLLib3Session, request: Any) -> Any:
        calls.append(f"send {request.url}")
        return send(self, request)

    def made(self: boto3.session.Session, *args: Any, **kwargs: Any) -> Any:
        calls.append(f"client {args or kwargs}")
        return client(self, *args, **kwargs)

    monkeypatch.setattr(URLLib3Session, "send", sent)
    monkeypatch.setattr(boto3.session.Session, "client", made)
    spares.close()
    started = spares.prepare(tables=True)
    spares.settle()

    assert started and all(emu.proc is not None and emu.proc.poll() is None for emu in started), "".join(
        f"\n{emu.home / 'starter.log'}, its tail:\n" + "\n".join(starter_log(emu)[-20:]) for emu in started)
    assert calls == []


def starter_log(emu: Emulator) -> list[str]:
    log = emu.home / "starter.log"
    return log.read_text().splitlines() if log.exists() else ["(none)"]
