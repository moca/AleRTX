from collections.abc import Callable
from typing import Any

import pytest
from harness import World, notify_request


def test_quota_shortfall_alerts_once_and_resets_after_raise(world: World) -> None:
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 2, "use1-az1")])

    def lower(page: dict[str, Any]) -> None:
        for quota in page["Quotas"]:
            quota["Value"] = 2

    world.faults.edit_response("ListServiceQuotas", lower, cycles=[0, 1, 3])
    world.run_overlapping_cycle("GetItem")
    world.run_cycle()
    assert world.probe_attempts == 0
    (alert,) = world.alerts()
    assert alert.kind == "quota_blocked"
    assert "2 free" in alert.message and "8 needed" in alert.message
    assert "--desired-value 8" in alert.message
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=[2])
    world.run_cycle()
    assert world.probe_attempts == 1
    world.run_cycle()
    assert [a.kind for a in world.alerts()] == ["quota_blocked"]


def test_probe_limit_is_quota_blocked(world: World) -> None:
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.error("CreateCapacityReservation", "VcpuLimitExceeded", cycles=[0])
    assert world.run_cycle()["probes"][0]["outcome"] == "quota_blocked"
    (alert,) = world.alerts()
    assert alert.kind == "quota_blocked"
    assert "Running On-Demand G and VT" in alert.message and "4 needed" in alert.message
    assert "aws service-quotas request-service-quota-increase" in alert.message


def test_throttling_retries_service_quotas_and_create(world: World) -> None:
    from botocore.exceptions import ClientError

    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 1, "use1-az1")])
    for operation in ["ListServiceQuotas", "CreateCapacityReservation"]:

        def throttle_once(params: dict[str, Any], left: list[int] = [1]) -> None:
            if left:
                left.pop()
                raise ClientError({"Error": {"Code": "RequestLimitExceeded"}}, "scripted")

        world.faults.before_call(operation, throttle_once, cycles=[0])
    assert world.run_cycle()["transient_requests"] == []
    assert world.probe_attempts == 2
    assert [a.kind for a in world.alerts()] == ["available"]


def test_family_quota_codes_match_service_quotas_names() -> None:
    import json
    from pathlib import Path
    from alertx.quota import quota_for

    fixtures = Path(__file__).resolve().parent / "fixtures"
    quotas = json.loads((fixtures / "quotas.json").read_text())["Quotas"]
    for line in (fixtures / "quota-families.txt").read_text().splitlines():
        kind, expected = line.split()
        actual = quota_for(kind, quotas)
        assert actual and actual["QuotaCode"] == expected
    assert quota_for("q9.large", quotas) is None


@pytest.mark.parametrize("instance_type", ["dl1.24xlarge", "hpc7a.96xlarge", "inf2.xlarge", "trn1.2xlarge"])
def test_a_family_whose_own_quota_is_missing_never_takes_another_familys(instance_type: str) -> None:
    import json
    import re
    from pathlib import Path
    from alertx.quota import quota_for

    quotas = json.loads((Path(__file__).resolve().parent / "fixtures/quotas.json").read_text())["Quotas"]
    others = [q for q in quotas if not re.search("DL|HPC|Inf|Trn", q["QuotaName"])]
    assert quota_for(instance_type, others) is None


def test_concurrent_requests_share_inventory_within_each_cycle(world: World) -> None:
    world.configure(requests=[notify_request(n, "g4dn.xlarge", 1, None) for n in ["a", "b", "c"]])
    for zone in ["use1-az1", "use1-az2"]:
        world.faults.no_capacity("g4dn.xlarge", zone, cycles=[0, 1])
    pages: list[str | None] = []
    world.faults.before_call(
        "ListServiceQuotas", lambda params: pages.append(params.get("NextToken")), cycles=[0, 1]
    )
    for cycle in [1, 2]:
        assert world.run_cycle()["transient_requests"] == []
        assert pages.count(None) == cycle
        for op in [
            "DescribeInstances",
            "DescribeCapacityReservations",
            "DescribeInstanceTypes",
            "DescribeInstanceTypeOfferings",
        ]:
            assert len(world.ec2_calls_of(op)) == cycle
        assert world.probe_attempts == 6 * cycle


def test_persistent_quota_throttling_stops_before_intent(world: World) -> None:
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.error("ListServiceQuotas", "ThrottlingException", cycles=[0])
    assert world.run_cycle()["transient_requests"] == ["gpu"]
    assert world.probe_attempts == 0 and world.alerts() == []
    state = world.stored_request("gpu")
    assert "ThrottlingException" in state["last_error"] and "probe_intent" not in state


def test_usage_counts_owned_reservations_and_unreserved_running_family_vcpus(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 1, "use1-az1")])
    # Three reserved g5.xlarge (12), one running outside (4), one running inside.
    # The shared reservation, its occupant, Spot, and the P family use other quota.
    account = world.regional_session().client("sts").get_caller_identity()["Account"]

    def reservations(page: dict[str, Any]) -> None:
        page["CapacityReservations"] = [
            dict(
                CapacityReservationId="cr-own",
                OwnerId=account,
                InstanceType="g5.xlarge",
                TotalInstanceCount=3,
            ),
            dict(
                CapacityReservationId="cr-shared",
                OwnerId="other",
                InstanceType="g5.xlarge",
                TotalInstanceCount=20,
            ),
        ]

    def running(page: dict[str, Any]) -> None:
        ordinary = dict(InstanceType="g5.xlarge", Placement={"Tenancy": "default"})
        page["Reservations"] = [
            {
                "Instances": [
                    ordinary,
                    dict(ordinary, CapacityReservationId="cr-own"),
                    dict(ordinary, CapacityReservationId="cr-shared"),
                    dict(ordinary, InstanceLifecycle="spot"),
                    dict(ordinary, Placement={"Tenancy": "host"}),
                    dict(ordinary, InstanceType="p5.48xlarge"),
                ]
            }
        ]

    def lower(page: dict[str, Any]) -> None:
        for quota in page["Quotas"]:
            quota["Value"] = 18

    world.faults.edit_response("ListServiceQuotas", lower, cycles=[0])
    world.faults.edit_response("DescribeCapacityReservations", reservations, cycles=[0])
    world.faults.edit_response("DescribeInstances", running, cycles=[0])
    world.run_cycle()
    assert world.probe_attempts == 0
    (alert,) = world.alerts()
    assert "2 free vCPUs, 4 needed" in alert.message
    assert "--desired-value 20" in alert.message

    from harness import invoke

    monkeypatch.setenv("ALERTX_PROBE_FREQUENCY_MINUTES", "5")
    monkeypatch.setenv("ALERTX_NOTIFY_COOLDOWN_MINUTES", "30")
    world.faults.cycle = 0
    reading = invoke("lookup", instance_type="g4dn.xlarge", region="us-east-1")
    assert reading["ok"], reading
    [quota] = reading["quota"]
    assert (quota["value"], quota["running"], quota["reserved"], quota["free"]) == (18, 4, 12, 2)


def _owned_inventory(world: World, reservations: Callable[[str], list[dict[str, Any]]],
                    instances: list[dict[str, Any]] = []) -> None:
    """A G quota of 18, this account's DescribeCapacityReservations ``reservations(account)``,
    and one ordinary g5.xlarge running outside them (4) plus ``instances``."""
    account = world.regional_session().client("sts").get_caller_identity()["Account"]

    def described(page: dict[str, Any]) -> None:
        page["CapacityReservations"] = reservations(account)

    def running(page: dict[str, Any]) -> None:
        page["Reservations"] = [{"Instances": [ORDINARY, *instances]}]

    def lower(page: dict[str, Any]) -> None:
        for quota in page["Quotas"]:
            quota["Value"] = 18

    world.faults.edit_response("ListServiceQuotas", lower, cycles=[0])
    world.faults.edit_response("DescribeCapacityReservations", described, cycles=[0])
    world.faults.edit_response("DescribeInstances", running, cycles=[0])


ORDINARY = dict(InstanceType="g5.xlarge", Placement={"Tenancy": "default"})
COMMON = dict(InstanceType="g5.xlarge", State="active", ReservationType="default",
              AvailabilityZoneId="use1-az1", InstancePlatform="Linux/UNIX")


def _lookup_quota(monkeypatch: pytest.MonkeyPatch, world: World) -> dict[str, Any]:
    from harness import invoke

    monkeypatch.setenv("ALERTX_PROBE_FREQUENCY_MINUTES", "5")
    monkeypatch.setenv("ALERTX_NOTIFY_COOLDOWN_MINUTES", "30")
    world.faults.cycle = 0
    reading = invoke("lookup", instance_type="g4dn.xlarge", region="us-east-1")
    assert reading["ok"], reading
    quota: dict[str, Any]
    [quota] = reading["quota"]
    return quota


def _interruptible(account: str) -> list[dict[str, Any]]:
    """As docs/research/v2-interruptible-reservations.md has them: this account's source
    reservation, 1 g5.xlarge after allocating 1 to its interruptible reservation, which is 1 and
    occupied; a second source, 1, that kept its interruptible reservation at zero (12 vCPUs
    between them); and another account's interruptible reservation."""
    return [
        dict(COMMON, CapacityReservationId="cr-src", OwnerId=account, EndDateType="unlimited",
             TotalInstanceCount=1, AvailableInstanceCount=1,
             InterruptibleCapacityAllocation=dict(
                 InstanceCount=1, TargetInstanceCount=1, Status="active", ZeroSizePreference="default",
                 InterruptibleCapacityReservationId="cr-int", InterruptionType="adhoc")),
        dict(COMMON, CapacityReservationId="cr-int", OwnerId=account, InstanceMatchCriteria="targeted",
             TotalInstanceCount=1, AvailableInstanceCount=0, Interruptible=True, ZeroSizePreference="default",
             InterruptionInfo=dict(SourceCapacityReservationId="cr-src", InterruptionType="adhoc")),
        dict(COMMON, CapacityReservationId="cr-kept", OwnerId=account, EndDateType="unlimited",
             TotalInstanceCount=1, AvailableInstanceCount=1,
             InterruptibleCapacityAllocation=dict(
                 InstanceCount=0, TargetInstanceCount=0, Status="active", ZeroSizePreference="retain",
                 InterruptibleCapacityReservationId="cr-empty", InterruptionType="adhoc")),
        dict(COMMON, CapacityReservationId="cr-empty", OwnerId=account, InstanceMatchCriteria="targeted",
             TotalInstanceCount=0, AvailableInstanceCount=0, Interruptible=True, ZeroSizePreference="retain",
             InterruptionInfo=dict(SourceCapacityReservationId="cr-kept", InterruptionType="adhoc")),
        dict(COMMON, CapacityReservationId="cr-theirs", OwnerId="444455556666", InstanceMatchCriteria="targeted",
             TotalInstanceCount=20, AvailableInstanceCount=19, Interruptible=True, ZeroSizePreference="default",
             InterruptionInfo=dict(SourceCapacityReservationId="cr-their-src", InterruptionType="adhoc")),
    ]


OUR_OCCUPANT = dict(ORDINARY, CapacityReservationId="cr-int", InstanceLifecycle="interruptible-capacity-reservation")
THEIR_OCCUPANT = dict(ORDINARY, CapacityReservationId="cr-theirs",
                      InstanceLifecycle="interruptible-capacity-reservation")


def test_cycle_quota_counts_owned_interruptible_reservations_in_full(world: World) -> None:
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 2, "use1-az1")])
    _owned_inventory(world, _interruptible, [OUR_OCCUPANT, THEIR_OCCUPANT])
    world.run_cycle()
    assert world.probe_attempts == 0
    (alert,) = world.alerts()
    assert "2 free vCPUs, 8 needed" in alert.message


def test_lookup_quota_counts_owned_interruptible_reservations_in_full(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    _owned_inventory(world, _interruptible, [OUR_OCCUPANT, THEIR_OCCUPANT])
    quota = _lookup_quota(monkeypatch, world)
    assert (quota["value"], quota["running"], quota["reserved"], quota["free"]) == (18, 4, 12, 2)


def _with_unsized_p_family(account: str) -> list[dict[str, Any]]:
    """The interruptible inventory plus an owned P reservation with no size AleRTX can read:
    the G quota never looks at it."""
    return [*_interruptible(account),
            dict(COMMON, CapacityReservationId="cr-p", OwnerId=account, InstanceType="p5.48xlarge")]


def test_cycle_quota_ignores_another_familys_unsized_reservation(world: World) -> None:
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 2, "use1-az1")])
    _owned_inventory(world, _with_unsized_p_family, [OUR_OCCUPANT, THEIR_OCCUPANT])
    world.run_cycle()
    assert world.probe_attempts == 0
    (alert,) = world.alerts()
    assert "2 free vCPUs, 8 needed" in alert.message


def test_lookup_quota_ignores_another_familys_unsized_reservation(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    _owned_inventory(world, _with_unsized_p_family, [OUR_OCCUPANT, THEIR_OCCUPANT])
    quota = _lookup_quota(monkeypatch, world)
    assert (quota["value"], quota["running"], quota["reserved"], quota["free"]) == (18, 4, 12, 2)


@pytest.mark.parametrize("interruptible", [True, False])
def test_lookup_quota_reports_an_owned_reservation_without_a_size_as_unknown(
    world: World, monkeypatch: pytest.MonkeyPatch, interruptible: bool
) -> None:
    def unsized(account: str) -> list[dict[str, Any]]:
        row = dict(COMMON, CapacityReservationId="cr-unsized", OwnerId=account, AvailableInstanceCount=0)
        return [dict(row, Interruptible=True) if interruptible else row]

    _owned_inventory(world, unsized)
    assert _lookup_quota(monkeypatch, world) == {
        "region": "us-east-1", "error": "Unknown reservation size for g5.xlarge"}


def test_lookup_quota_sizes_an_owned_reservation_without_a_total_by_its_commitment(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def committed(account: str) -> list[dict[str, Any]]:
        return [dict(COMMON, CapacityReservationId="cr-committed", OwnerId=account,
                     CommitmentInfo=dict(CommittedInstanceCount=2, CommitmentEndDate="2027-01-01T00:00:00Z"))]

    _owned_inventory(world, committed)
    quota = _lookup_quota(monkeypatch, world)
    assert (quota["value"], quota["running"], quota["reserved"], quota["free"]) == (18, 4, 8, 6)


def _fully_allocated(account: str) -> list[dict[str, Any]]:
    """An owned source that gave both its g5.xlarge to its interruptible reservation, shown
    at zero (UNVERIFIED: the published example is a partial allocation), and the interruptible
    reservation at 2 with one of ours in it (8 vCPUs); plus an ordinary owned reservation
    observed at zero."""
    return [
        dict(COMMON, CapacityReservationId="cr-src", OwnerId=account, EndDateType="unlimited",
             TotalInstanceCount=0, AvailableInstanceCount=0,
             InterruptibleCapacityAllocation=dict(
                 InstanceCount=2, TargetInstanceCount=2, Status="active", ZeroSizePreference="default",
                 InterruptibleCapacityReservationId="cr-int", InterruptionType="adhoc")),
        dict(COMMON, CapacityReservationId="cr-int", OwnerId=account, InstanceMatchCriteria="targeted",
             TotalInstanceCount=2, AvailableInstanceCount=1, Interruptible=True, ZeroSizePreference="default",
             InterruptionInfo=dict(SourceCapacityReservationId="cr-src", InterruptionType="adhoc")),
        dict(COMMON, CapacityReservationId="cr-zero", OwnerId=account, EndDateType="unlimited",
             TotalInstanceCount=0, AvailableInstanceCount=0),
    ]



def test_cycle_quota_counts_a_fully_allocated_source_at_zero(world: World) -> None:
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 2, "use1-az1")])
    _owned_inventory(world, _fully_allocated, [OUR_OCCUPANT])
    world.run_cycle()
    assert world.probe_attempts == 0
    (alert,) = world.alerts()
    assert "6 free vCPUs, 8 needed" in alert.message


def test_lookup_quota_counts_a_fully_allocated_source_at_zero(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    _owned_inventory(world, _fully_allocated, [OUR_OCCUPANT])
    quota = _lookup_quota(monkeypatch, world)
    assert (quota["value"], quota["running"], quota["reserved"], quota["free"]) == (18, 4, 8, 6)


def test_removed_hold_adopted_after_replay_quota_limit(world: World) -> None:
    from harness import hold_request

    world.configure(requests=[hold_request("gpu", "g4dn.xlarge", 1, None)])
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    world.faults.error("CreateCapacityReservation", "VcpuLimitExceeded", cycles=[1, 2])
    assert world.run_cycle()["transient_requests"] == ["gpu"]
    world.configure(requests=[])
    world.run_cycle()
    assert [a.kind for a in world.alerts()] == ["hold"]
    (reservation,) = world.reservations()
    assert world.stored_request("gpu")["hold"]["reservation_id"] == reservation["CapacityReservationId"]
    assert reservation["State"] == "active"


def test_connect_timeout_during_quota_read_retries(world: World) -> None:
    from botocore.exceptions import ConnectTimeoutError

    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 1, "use1-az1")])
    calls: list[object] = []

    def timeout_once(params: dict[str, Any]) -> None:
        calls.append(params)
        if len(calls) == 1:
            raise ConnectTimeoutError(endpoint_url="scripted")

    world.faults.before_call("ListServiceQuotas", timeout_once, cycles=[0])
    assert world.run_cycle()["transient_requests"] == []
    assert [a.kind for a in world.alerts()] == ["available"]


def test_concurrent_holds_reserve_quota_before_create(world: World) -> None:
    import time
    from harness import hold_request

    world.configure(requests=[hold_request(n, "g4dn.xlarge", 1, "use1-az1") for n in ["a", "b"]])

    def limit(page: dict[str, Any]) -> None:
        for quota in page["Quotas"]:
            quota["Value"] = 4

    world.faults.edit_response("ListServiceQuotas", limit, cycles=[0])
    world.faults.before_call("CreateCapacityReservation", lambda _: time.sleep(0.2), cycles=[0])
    assert world.run_cycle()["transient_requests"] == []
    assert world.probe_attempts == 1
    assert sorted(a.kind for a in world.alerts()) == ["hold", "quota_blocked"]


def test_missing_applied_family_uses_default_name_and_gets_applied_value(world: World) -> None:
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 1, "use1-az1")])

    def without_gpu(page: dict[str, Any]) -> None:
        page["Quotas"] = [
            q for q in page["Quotas"] if q["QuotaName"] != "Running On-Demand G and VT instances"
        ]

    def applied(page: dict[str, Any]) -> None:
        page["Quota"]["Value"] = 1

    world.faults.edit_response("ListServiceQuotas", without_gpu, cycles=[0])
    world.faults.edit_response("GetServiceQuota", applied, cycles=[0])
    assert world.run_cycle()["transient_requests"] == []
    assert world.probe_attempts == 0
    (alert,) = world.alerts()
    assert "1 free vCPUs, 4 needed" in alert.message


def test_create_throttle_then_capacity_miss(world: World) -> None:
    from botocore.exceptions import ClientError

    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 1, "use1-az1")])
    replies = iter([("RequestLimitExceeded", 503), ("InsufficientInstanceCapacity", 500)])

    def fail(_: dict[str, Any]) -> None:
        code, status = next(replies, ("InsufficientInstanceCapacity", 500))
        raise ClientError({"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, "CreateCapacityReservation")

    world.faults.before_call("CreateCapacityReservation", fail, cycles=[0])
    result = world.run_cycle()
    assert result["transient_requests"] == []
    assert result["probes"][0]["outcome"] == "no_capacity"
    assert "probe_intent" not in world.stored_request("gpu")


def test_persistent_create_throttle_keeps_intent(world: World) -> None:
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.error("CreateCapacityReservation", "RequestLimitExceeded", cycles=[0])
    assert world.run_cycle()["transient_requests"] == ["gpu"]
    assert world.probe_attempts > 1 and world.alerts() == []
    assert "probe_intent" in world.stored_request("gpu")


def test_quota_block_appends_to_queued_alert() -> None:
    from alertx.config import Request
    from alertx.engine import Alert, AlertKind, RequestState, _quota_blocked

    request = Request("gpu", "g4dn.xlarge", 1, "us-east-1", ("use1-az1",), request_candidates="gpu")
    queued = Alert(AlertKind.GONE, request)
    blocked = _quota_blocked(RequestState(pending_alerts=(queued,)), request, "quota")
    assert blocked.pending_alerts == (queued, Alert(AlertKind.QUOTA_BLOCKED, request, quota_message="quota"))


def test_edited_shortfall_alerts_again_and_passing_gate_clears_block(world: World) -> None:
    def lower(page: dict[str, Any]) -> None:
        for quota in page["Quotas"]:
            quota["Value"] = 1

    world.faults.edit_response("ListServiceQuotas", lower, cycles=[0, 1])
    for count in [1, 2]:
        world.configure(requests=[notify_request("gpu", "g4dn.xlarge", count, "use1-az1")])
        world.run_cycle()
        assert [a.kind for a in world.alerts()] == ["quota_blocked"]
    world.faults.error("CreateCapacityReservation", "RequestLimitExceeded", cycles=[2])
    assert world.run_cycle()["transient_requests"] == ["gpu"]
    assert "quota_blocked" not in world.stored_request("gpu")
    assert "probe_intent" in world.stored_request("gpu")


def test_unmapped_family_probes_and_logs_once(world: World, caplog: Any) -> None:
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 1, "use1-az1")])
    for op in ["ListServiceQuotas", "ListAWSDefaultServiceQuotas"]:
        world.faults.edit_response(op, lambda page: page.update(Quotas=[]), cycles=[0, 1])
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=[0, 1])
    for _ in range(2):
        assert world.run_cycle()["probes"][0]["outcome"] == "no_capacity"
    assert sum("No Running On-Demand family quota for g4dn.xlarge" in m for m in caplog.messages) == 1


def test_create_connect_timeout_then_capacity_miss_retires_intent(world: World) -> None:
    from botocore.exceptions import ClientError, ConnectTimeoutError

    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 1, "use1-az1")])
    attempts: list[str] = []

    def fail(params: dict[str, Any]) -> None:
        attempts.append(params["ClientToken"])
        if len(attempts) == 1:
            raise ConnectTimeoutError(endpoint_url="scripted")
        raise ClientError({"Error": {"Code": "InsufficientInstanceCapacity"}}, "CreateCapacityReservation")

    world.faults.before_call("CreateCapacityReservation", fail, cycles=[0])
    assert world.run_cycle()["transient_requests"] == []
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert world.stored_request("gpu")["last_outcome"] == "no_capacity"
    assert "probe_intent" not in world.stored_request("gpu")
    assert world.alerts() == []


def test_any_az_quota_replay_reports_shortfall_until_two_empty_lookups(world: World) -> None:
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 1, None)])
    world.faults.error("CreateCapacityReservation", "UnauthorizedOperation", cycles=[0])
    world.faults.error("CreateCapacityReservation", "VcpuLimitExceeded", cycles=[1, 2])
    assert world.run_cycle()["transient_requests"] == ["gpu"]
    for _ in range(2):
        assert world.run_cycle()["probes"][0]["outcome"] == "quota_blocked"
    assert "probe_intent" not in world.stored_request("gpu")
    (alert,) = world.alerts()
    assert "aws service-quotas request-service-quota-increase" in alert.message


def test_inflight_replay_counts_visible_reservation_once(world: World) -> None:
    import time
    from harness import hold_request

    first = hold_request("first", "g4dn.xlarge", 1, "use1-az1")
    world.configure(requests=[first])
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    assert world.run_cycle()["transient_requests"] == ["first"]
    world.configure(requests=[first, hold_request("second", "g4dn.xlarge", 1, "use1-az2")])

    def limit(page: dict[str, Any]) -> None:
        for quota in page["Quotas"]:
            quota["Value"] = 8

    def delay_replay(params: dict[str, Any]) -> None:
        if params["AvailabilityZoneId"] == "use1-az1":
            time.sleep(0.4)

    world.faults.edit_response("ListServiceQuotas", limit, cycles=[1])
    world.faults.before_call("CreateCapacityReservation", delay_replay, cycles=[1])
    assert world.run_cycle()["transient_requests"] == []
    assert [a.kind for a in world.alerts()] == ["hold", "hold"]


@pytest.mark.parametrize(('zone', 'mapped', 'code'), [
    ('use1-az1', True, 'VcpuLimitExceeded'),
    ('use1-az1', False, 'VcpuLimitExceeded'),
    (None, True, 'CapacityReservationLimitExceeded'),
])
def test_ec2_limit_alerts_once_over_four_cycles(world: World, zone: str | None, mapped: bool, code: str) -> None:
    world.configure(requests=[notify_request('gpu', 'g4dn.xlarge', 1, zone)])
    cycles = list(range(4))
    if not mapped:
        for op in ['ListServiceQuotas', 'ListAWSDefaultServiceQuotas']:
            world.faults.edit_response(op, lambda page: page.update(Quotas=[]), cycles=cycles)
    world.faults.error('CreateCapacityReservation', code, cycles=cycles)
    for _ in cycles:
        assert world.run_cycle()['probes'][0]['outcome'] == 'quota_blocked'
    assert [alert.kind for alert in world.alerts()] == ['quota_blocked']


def test_denied_create_leaves_quota_for_next_request(world: World) -> None:
    from threading import Event
    from botocore.exceptions import ClientError

    world.configure(requests=[notify_request(name, "g4dn.xlarge", 1, zone) for name, zone in
                             [("a", "use1-az1"), ("b", "use1-az2")]])
    denied = Event()

    def one_slot(page: dict[str, Any]) -> None:
        for quota in page["Quotas"]:
            quota["Value"] = 4

    def after_denial(params: dict[str, Any]) -> None:
        if params["Key"]["pk"]["S"] == world.pk("b"):
            assert denied.wait(timeout=5)

    def record_denial(params: dict[str, Any]) -> None:
        if "last_error" in params["UpdateExpression"]:
            denied.set()

    def deny_a(params: dict[str, Any]) -> None:
        if params["AvailabilityZoneId"] == "use1-az1":
            raise ClientError({"Error": {"Code": "UnauthorizedOperation"},
                               "ResponseMetadata": {"HTTPStatusCode": 403}}, "CreateCapacityReservation")

    world.faults.edit_response("ListServiceQuotas", one_slot, cycles=[0])
    world.faults.before_call("GetItem", after_denial, cycles=[0])
    world.faults.before_call("UpdateItem", record_denial, cycles=[0])
    world.faults.before_call("CreateCapacityReservation", deny_a, cycles=[0])
    assert world.run_cycle()["transient_requests"] == ["a"]
    assert [(alert.request, alert.kind) for alert in world.alerts()] == [("b", "available")]
