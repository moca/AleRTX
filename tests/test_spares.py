"""Every test gets a stack of its own: each warm spare a worker starts for the tests to come is a
new emulator, never one that a test used before (tests/spares.py)."""

import logging
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path
from time import monotonic

import boto3
import pytest

import spares
from emulator import Emulator
from spares import Spares


def pointed_at(emu: Emulator, monkeypatch: pytest.MonkeyPatch) -> None:
    """As the emulator fixture does: only ``emu``'s AWS_* variables."""
    for key in list(os.environ):
        if key.startswith("AWS_"):
            monkeypatch.delenv(key)
    for key, value in emu.env().items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(boto3, "DEFAULT_SESSION", None)  # put back after the test


@pytest.fixture
def pool(unstarted_emulator: Emulator, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Spares]:
    """A pool of this test's own, stopped even if the test fails (marked emulator, as it starts them)."""
    spares = Spares(tmp_path_factory)
    try:
        yield spares
    finally:
        spares.close()


def take(pool: Spares, request: pytest.FixtureRequest, *, tables: bool) -> Emulator | None:
    """``pool.take``, the spare stopped when the test ends even if the test fails before it is done."""
    emu = pool.take(tables=tables)
    if emu is not None:
        request.addfinalizer(lambda: pool.done(emu))
    return emu


def test_the_next_test_never_sees_what_the_previous_one_left(pool: Spares, monkeypatch: pytest.MonkeyPatch,
                                                              request: pytest.FixtureRequest) -> None:
    pool.prepare(tables=True)
    first = take(pool, request, tables=True)
    assert first is not None
    pointed_at(first, monkeypatch)
    s3, ec2, dynamodb = boto3.client("s3"), boto3.client("ec2"), boto3.client("dynamodb")
    s3.create_bucket(Bucket="left-behind")
    zone = ec2.describe_availability_zones()["AvailabilityZones"][0]["ZoneName"]
    left = ec2.create_capacity_reservation(InstanceType="m5.large", InstancePlatform="Linux/UNIX",
                                           AvailabilityZone=zone, InstanceCount=1)["CapacityReservation"]
    ec2.cancel_capacity_reservation(CapacityReservationId=left["CapacityReservationId"])  # it still reads, cancelled
    dynamodb.get_waiter("table_exists").wait(TableName="alertx-state", WaiterConfig={"Delay": 1})
    dynamodb.put_item(TableName="alertx-state", Item={"pk": {"S": "left-behind"}})

    pool.prepare(tables=True)
    pool.done(first)
    second = take(pool, request, tables=True)

    assert second is not None
    pointed_at(second, monkeypatch)
    s3, ec2, dynamodb = boto3.client("s3"), boto3.client("ec2"), boto3.client("dynamodb")
    assert s3.list_buckets()["Buckets"] == []
    assert ec2.describe_capacity_reservations()["CapacityReservations"] == []
    assert sorted(dynamodb.list_tables()["TableNames"]) == ["alertx-config", "alertx-state"]
    dynamodb.get_waiter("table_exists").wait(TableName="alertx-state", WaiterConfig={"Delay": 1})
    assert dynamodb.scan(TableName="alertx-state")["Items"] == []


def test_a_test_takes_only_a_spare_of_its_kind(pool: Spares, monkeypatch: pytest.MonkeyPatch,
                                               request: pytest.FixtureRequest) -> None:
    pool.prepare(tables=False)

    assert take(pool, request, tables=True) is None  # a World's test starts its own, as before
    spare = take(pool, request, tables=False)
    assert spare is not None
    pointed_at(spare, monkeypatch)
    assert boto3.client("dynamodb").list_tables()["TableNames"] == []  # a test without a World gets no tables
    pool.done(spare)
    assert spare.proc is not None and spare.proc.poll() is not None


def test_a_starter_that_hangs_makes_the_test_start_its_own_within_the_deadline(
        pool: Spares, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    hangs = tmp_path / "hangs.py"
    hangs.write_text("import time\ntime.sleep(600)\n")
    monkeypatch.setattr(spares, "STARTER", hangs)
    monkeypatch.setattr(spares, "START_TIMEOUT_S", 2)
    started = pool.prepare(tables=True)

    begun = monotonic()
    with caplog.at_level(logging.WARNING, logger="spares"):
        assert pool.take(tables=True) is None
        assert pool.take(tables=True) is None
    assert monotonic() - begun < 10  # not the emulator's idle timeout (120 s)

    assert all(emu.proc is not None and emu.proc.poll() is not None for emu in started)
    assert subprocess.run(["pgrep", "-f", str(hangs)], stdout=subprocess.DEVNULL).returncode == 1  # no starter left
    assert [r.getMessage() for r in caplog.records if r.name == "spares"] == [
        f"a spare's starter took over 2 s; the test starts its own (log: {started[0].home / 'starter.log'})"]


def test_a_change_of_kind_and_the_end_stop_every_spare_no_test_took(pool: Spares) -> None:
    bare = pool.prepare(tables=False)
    with_tables = pool.prepare(tables=True)  # the tests to come use a World
    assert len(bare) == len(with_tables) == 2

    pool.close()

    assert pool.take(tables=False) is None and pool.take(tables=True) is None
    assert all(emu.proc is not None and emu.proc.poll() is not None for emu in bare + with_tables)
