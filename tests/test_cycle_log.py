"""Each cycle writes one log line with its Probes and Alerts, so its CloudWatch Logs show
what it found (an asynchronous invocation's return value is logged nowhere)."""

import json

import pytest

from harness import World, notify_request


# The log names each Candidate by its key (alertx.config.candidate_key).
G4DN = "g4dn/g4dn.xlarge@us-east-1"


def _cycle_logs(out: str) -> list[dict[str, object]]:
    return [json.loads(line)["cycle"] for line in out.splitlines() if line.startswith('{"cycle"')]


def test_a_cycle_logs_each_probe_outcome_and_reservation(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=[0])

    world.run_cycle()
    world.run_cycle()

    [scarce, available] = _cycle_logs(capsys.readouterr().out)
    assert scarce == {
        "transient_requests": [],
        "recovered_requests": [],
        "transient_candidates": [],
        "probes": [
            {
                "request": G4DN,
                "availability_zone_id": "use1-az1",
                "outcome": "no_capacity",
                "reservation_id": None,
            }
        ],
        "alerts": [],
    }
    [reservation] = world.reservations()
    assert available == {
        "transient_requests": [],
        "recovered_requests": [],
        "transient_candidates": [],
        "probes": [
            {
                "request": G4DN,
                "availability_zone_id": "use1-az1",
                "outcome": "available",
                "reservation_id": reservation["CapacityReservationId"],
            }
        ],
        "alerts": [{"request": G4DN, "kind": "available"}],
    }


def test_a_cycle_logs_the_requests_it_recovered(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.no_op("CancelCapacityReservation", cycles=[0])
    world.run_cycle()
    world.configure(requests=[])

    world.run_cycle()

    [_, recovery] = _cycle_logs(capsys.readouterr().out)
    assert recovery == {
        "transient_requests": [],
        "recovered_requests": [G4DN],
        "transient_candidates": [],
        "probes": [],
        "alerts": [{"request": G4DN, "kind": "available"}],
    }


def test_invalid_request_logs_one_reason_and_only_valid_request_probes_and_alerts(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.configure(requests=[
        notify_request("invalid", "mac2.metal", 1, "use1-az1"),
        notify_request("valid", "g4dn.xlarge", 1, "use1-az1"),
    ])
    world.run_cycle()
    (skipped,) = [
        json.loads(line)["skipped_request"] for line in capsys.readouterr().out.splitlines()
        if line.startswith('{"skipped_request"')
    ]
    assert skipped["request"] == "invalid" and "instance_type" in skipped["reasons"][0]
    creates = world.ec2_calls_of("CreateCapacityReservation")
    assert [call.params["InstanceType"] for call in creates] == ["g4dn.xlarge"]
    assert [(alert.kind, alert.request) for alert in world.alerts()] == [("available", "valid")]
