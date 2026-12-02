"""A Request that uses a feature that is not active yet is skipped as a whole, with one log line
naming it and the feature; every other Request runs as usual (the v1 spec: "accepted and ignored").

Every feature of the contract is active now, so these tests register a stand-in one."""

import json
from typing import Any

import pytest

from conftest import STAND_IN_FEATURE as FEATURE
from harness import World, config_of, notify_request

pytestmark = pytest.mark.usefixtures("stand_in_feature")


def _skip_logs(out: str) -> list[dict[str, object]]:
    return [
        json.loads(line)["skipped_request"]
        for line in out.splitlines()
        if line.startswith('{"skipped_request"')
    ]


def test_only_the_eligible_request_of_a_mixed_config_runs(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.configure(
        requests=[
            notify_request("hold", "g6e.xlarge", 1, "use1-az1", mode="hold", stand_in="x"),
            notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1"),
        ]
    )

    # A skipped Request is not transient: nothing about it failed.
    assert world.run_cycle()["transient_requests"] == []

    # The Hold is not probed at all, not even as a notify Probe.
    assert [
        (c.params["InstanceType"], c.params["InstanceMatchCriteria"])
        for c in world.ec2_calls
        if c.operation == "CreateCapacityReservation"
    ] == [("g4dn.xlarge", "targeted")]
    assert [(a.kind, a.request) for a in world.alerts()] == [("available", "g4dn")]
    assert world.stored_request("hold") == {}
    assert _skip_logs(capsys.readouterr().out) == [
        {"request": "hold", "not_yet_active": [FEATURE]},
    ]


@pytest.mark.parametrize(
    ("fields", "feature"),
    [
        ({"stand_in": "x"}, FEATURE),
    ],
)
def test_each_not_yet_active_feature_skips_its_request(
    world: World, capsys: pytest.CaptureFixture[str], fields: dict[str, Any], feature: str
) -> None:
    world.configure(
        requests=[{**notify_request("w", "g4dn.xlarge", 1, "use1-az1"), **fields}],
    )

    world.run_cycle()

    assert world.probe_attempts == 0
    assert _skip_logs(capsys.readouterr().out) == [{"request": "w", "not_yet_active": [feature]}]


def test_a_skipped_request_still_counts_toward_duplicate_names() -> None:
    hold = notify_request("gpu", "g6e.xlarge", 1, "use1-az1", mode="hold", stand_in="x")
    config = config_of([hold, notify_request("gpu", "g4dn.xlarge", 1, "use1-az1")])
    assert not config.requests
    assert any("duplicated" in reason for skip in config.skipped_requests for reason in skip.reasons)
