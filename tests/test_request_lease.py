"""Scenario tests: a cycle's lease on a Request never holds up the next cycle."""

from datetime import timedelta

import boto3

from alertx.aws import Boto3Aws
from alertx.engine import run_cycle
from alertx.notifier import SnsNotifier
from alertx.store import DynamoStateStore
from harness import World, notify_request


def test_at_a_one_minute_frequency_a_failed_cancel_is_cleaned_up_the_next_cycle(
    world: World,
) -> None:
    world.configure(
        requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")], probe_frequency_minutes=1
    )
    world.faults.no_op("CancelCapacityReservation", cycles=[0])
    result = world.run_cycle()
    assert result["transient_requests"] == ["g4dn"]

    world.run_cycle()

    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert [a.kind for a in world.alerts()] == ["available"]


def test_an_invocation_soon_after_a_finished_cycle_is_not_locked_out(world: World) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=[0, 1])

    world.run_cycle(next_after=timedelta(minutes=1))  # e.g. the Lambda invoked by hand
    world.run_cycle()

    assert world.probe_attempts == 2


def test_the_lease_runs_from_the_claim_not_from_the_cycle_start(world: World) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.no_op("CancelCapacityReservation", cycles=[0])
    cycle_start = world.now
    claimed_at = cycle_start + timedelta(minutes=3)  # e.g. after slow Requests before it
    world.faults.cycle = 0
    result = run_cycle(
        world.config(),
        cycle_start,
        Boto3Aws(
            lambda region: world.regional_session().client("ec2", region_name=region),
            quota_client=lambda region: world.regional_session().client(
                "service-quotas", region_name=region
            ),
        ),
        DynamoStateStore(boto3.client("dynamodb"), world.table_name),
        SnsNotifier(boto3.client("sns"), world.topic_arn),
        clock=lambda: claimed_at,
    )  # dies holding the lease: two minutes from the claim
    assert result.transient_requests == [world.keys["g4dn"]]
    world.faults.cycle = None
    world.cycle, world.now = 1, claimed_at + timedelta(minutes=1)

    world.run_cycle()  # after a lease from the cycle start, but inside one from the claim

    assert "CancelCapacityReservation" not in [c.operation for c in world.ec2_calls]
    assert [r["State"] for r in world.reservations()] == ["active"]
