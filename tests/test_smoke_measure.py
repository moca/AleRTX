import json
from typing import Any

import pytest

from harness import World, notify_request
from smoke.measure import budget, measure, percentile, report


def test_percentiles_interpolate_in_seconds() -> None:
    assert percentile([4.0, 1.0, 3.0, 2.0], 0.5) == 2.5
    assert percentile([1.0, 21.0], 0.95) == 20
    assert percentile([3.0], 0.95) == 3


def test_budget_requires_six_seconds_remaining_at_start() -> None:
    assert budget(1) == (4, 27, 22)
    assert budget(0.5) == (4, 54, 43)
    assert budget(7) == (4, 3, 3)
    table = report(
        [
            {
                "operation": "CreateCapacityReservation",
                "outcome": "success",
                "seconds": 1.0,
            }
        ]
    )
    assert "27 Creates" in table and "estimate: False" in table


def test_live_measurement_entry_point_against_local_ec2(world: World) -> None:
    ec2 = world.regional_session().client("ec2", region_name="us-east-1")
    samples: list[dict[str, Any]] = []
    measure(ec2, "us-east-1", "use1-az1", "local", 1, samples, project_tag="example-alertx")
    [reservation] = world.reservations()
    assert reservation["State"] == "cancelled"
    assert reservation["EndDateType"] == "limited"
    assert reservation["InstanceMatchCriteria"] == "targeted"
    assert reservation["TotalInstanceCount"] == 1
    assert {"Key": "Project", "Value": "example-alertx"} in reservation["Tags"]
    assert {s["operation"] for s in samples} == {
        "CreateCapacityReservation",
        "Describe by ID",
        "Describe by tag",
        "Tag visibility lag",
        "Modify to 2",
        "Modify to 1",
        "CancelCapacityReservation",
        "DescribeAvailabilityZones",
    }


def test_lambda_records_ice_latency_on_the_target_role(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.configure(
        requests=[notify_request("smoke", "g4dn.xlarge", 1, "use1-az1")],
        extra_tags={"SmokeRun": "local"},
    )
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=[0])
    world.run_cycle()
    [sample] = [
        json.loads(line)["smoke_ice"]
        for line in capsys.readouterr().out.splitlines()
        if line.startswith('{"smoke_ice"')
    ]
    assert (
        sample["run"] == "local"
        and sample["az"] == "use1-az1"
        and sample["seconds"] > 0
    )
