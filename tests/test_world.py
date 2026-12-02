"""The scenario World's setup: both of the stack's tables are ACTIVE when it returns, and they
are created together. The emulator holds every new table in CREATING for a fixed 3 s, so one
after the other would take at least 6 s."""

import boto3

from alertx.aws_faults import FaultLayer
from harness import World


def test_a_new_world_can_write_both_tables_at_once(faults: FaultLayer) -> None:
    # A write, not DescribeTable: the emulator's DescribeTable blocks until the table is
    # ACTIVE, but a write to a table still CREATING fails with ResourceNotFoundException.
    world = World(faults)
    dynamodb = boto3.client("dynamodb")
    for table in (world.table_name, world.config_table_name):
        dynamodb.put_item(TableName=table, Item={"pk": {"S": "probe"}})


def test_a_new_world_creates_its_tables_together(faults: FaultLayer) -> None:
    # The order, not the time it takes: a busy host can slow a correct World down.
    calls: list[str] = []
    boto3.DEFAULT_SESSION.events.register(
        "before-call.dynamodb", lambda model, **_: calls.append(model.name))
    World(faults)
    assert calls[:3] == ["CreateTable", "CreateTable", "DescribeTable"]  # then it waits for both
