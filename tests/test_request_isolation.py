"""A failed Request owns only its part of the Cycle."""

import time
from datetime import datetime
from threading import Barrier, Event, Lock, current_thread, main_thread
from typing import Any

import boto3.session
import pytest
from botocore.exceptions import ClientError, ReadTimeoutError

from alertx import engine
from alertx.timing import RETURN_SECONDS
from harness import World, config_of, notify_request


def configure_three(world: World) -> None:
    world.configure(
        requests=[
            notify_request(name, kind, 1, "use1-az1")
            for name, kind in [
                ("first", "g5.xlarge"),
                ("broken", "g4dn.xlarge"),
                ("last", "g6e.xlarge"),
            ]
        ]
    )


def test_unexpected_request_error_preserves_sibling_alerts(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    configure_three(world)

    def fail(params: dict[str, Any]) -> None:
        if params["InstanceType"] == "g4dn.xlarge":
            raise RuntimeError("unexpected adapter error")

    for instance_type in ["g4dn.xlarge", "g5.xlarge", "g6e.xlarge"]:
        world.faults.no_capacity(instance_type, "use1-az1", cycles=[0])
    world.run_cycle()
    world.faults.before_call("CreateCapacityReservation", fail, cycles=[1])
    result = world.run_cycle()
    assert result["transient_requests"] == ["broken"]
    assert "broken" in caplog.text and "unexpected adapter error" in caplog.text
    item = world.stored_request("broken")
    assert item["last_outcome"] == "no_capacity"
    assert item["last_error"] == "unexpected adapter error"
    assert datetime.fromisoformat(item["transient_at"]) < world.now
    assert_healthy_siblings(world, result)


def assert_healthy_siblings(world: World, result: dict[str, Any]) -> None:
    assert sorted((a.request, a.kind) for a in world.alerts()) == [
        ("first", "available"),
        ("last", "available"),
    ]
    assert [a["request"] for a in result["alerts"]] == ["first", "last"]
    for name in ["first", "last"]:
        assert world.stored_request(name)["last_outcome"] == "available"


class LambdaContext:
    """A Lambda invocation context that, from the handler's first reading it, leaves
    ``work_seconds`` of Request work, then the Cycle's ``drain_seconds`` (Create and call
    allowances) and ``RETURN_SECONDS``.

    The handler reads it once, after building its clients and just before the Cycle starts,
    so the Cycle's deadline is ``deadline - RETURN_SECONDS`` however long that setup takes
    (several seconds on a loaded box), give or take the instant between the read and the
    Cycle starting. A test can then time a stall against the Cycle's own deadlines rather
    than against a guess of when the Cycle started."""

    def __init__(self, work_seconds: float, drain_seconds: float) -> None:
        self.work_seconds = work_seconds
        self.drain_seconds = drain_seconds
        self.work_until = self.deadline = float("inf")
        """When the Cycle's Request work is cut off, and recovery runs until
        ``deadline - RETURN_SECONDS``: both set on the first read."""

    def get_remaining_time_in_millis(self) -> int:
        if self.work_until == float("inf"):
            self.work_until = time.monotonic() + self.work_seconds
            self.deadline = self.work_until + self.drain_seconds + RETURN_SECONDS
        return int((self.deadline - time.monotonic()) * 1000)


@pytest.mark.parametrize("budget", ["request", "lambda"])
def test_hung_adapter_returns_transient_before_deadline(
    world: World, monkeypatch: pytest.MonkeyPatch, budget: str
) -> None:
    configure_three(world)
    concurrent_creates = Barrier(3)
    entered = Event()
    call_seconds = create_call_seconds = 0.2
    monkeypatch.setattr(engine, "CALL_SECONDS", call_seconds)
    monkeypatch.setattr(engine, "CREATE_CALL_SECONDS", create_call_seconds)
    drain_seconds = create_call_seconds + call_seconds
    # Either budget leaves the healthy Requests about 2.5 s of work, plenty under load.
    work_seconds = 2.5
    context = LambdaContext(work_seconds, drain_seconds) if budget == "lambda" else None
    if budget == "request":
        monkeypatch.setattr(engine, "REQUEST_BUDGET_SECONDS", work_seconds)
    released_at = 0.0

    def hang(params: dict[str, Any]) -> None:
        nonlocal released_at
        concurrent_creates.wait(timeout=4)
        if params["InstanceType"] == "g4dn.xlarge":
            # The hung Create holds its worker through all of its Request's work budget and
            # the drain after it: to the Lambda deadline less the return reserve or, as the
            # Cycle started before this call, the Request budget and drain from now.
            if context is not None:
                released_at = context.deadline - RETURN_SECONDS
            else:
                released_at = time.monotonic() + work_seconds + drain_seconds
            entered.set()
            time.sleep(max(0, released_at - time.monotonic()))

    world.faults.before_call("CreateCapacityReservation", hang, cycles=[0])
    result = world.run_cycle(context=context)
    assert entered.is_set()
    # Once the hung call is released, the Cycle waits on nothing else: with a Lambda
    # context, this is returning before the Lambda deadline.
    assert time.monotonic() < released_at + RETURN_SECONDS
    assert result["transient_requests"] == ["broken"]
    assert_healthy_siblings(world, result)


def test_state_conflict_is_transient_and_other_requests_finish(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    configure_three(world)

    def conflict(params: dict[str, Any]) -> None:
        if params["Item"]["pk"]["S"] == world.pk("broken"):
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem")

    world.faults.before_call("PutItem", conflict, cycles=[0])
    result = world.run_cycle()
    assert result["transient_requests"] == ["broken"]
    assert "last_error" not in world.stored_request("broken")
    assert "StateConflict" in caplog.text and "broken" in caplog.text
    assert_healthy_siblings(world, result)


def test_slow_region_client_setup_allows_other_region_to_alert(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.configure(
        requests=[
            notify_request("broken", "g4dn.xlarge", 1, "usw2-az1", region="us-west-2"),
            notify_request("healthy", "g5.xlarge", 1, "use1-az1"),
        ]
    )
    initializing = Event()
    client = boto3.session.Session.client

    def region_client(session: Any, service: str, **kwargs: Any) -> Any:
        if service == "ec2" and kwargs.get("region_name") == "us-west-2":
            initializing.set()
            time.sleep(0.1)
            raise TimeoutError("region unavailable")
        return client(session, service, **kwargs)

    def load(params: dict[str, Any]) -> None:
        if params["Key"]["pk"]["S"] == world.pk("healthy"):
            assert initializing.wait(4)

    world.faults.before_call("GetItem", load, cycles=[0])
    monkeypatch.setattr(boto3.session.Session, "client", region_client)
    result = world.run_cycle()
    assert result["transient_requests"] == ["broken"]
    assert [a.request for a in world.alerts()] == ["healthy"]
    assert world.stored_request("healthy")["last_outcome"] == "available"


@pytest.mark.parametrize("operation", ["CreateCapacityReservation", "Publish"])
def test_cycle_drains_stalled_side_effect_before_return(
    world: World, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    world.configure(requests=[
        notify_request("broken", "g4dn.xlarge", 1, "use1-az1"),
        notify_request("scarce", "g5.xlarge", 1, "use1-az1"),
    ])
    world.faults.no_capacity("g5.xlarge", "use1-az1", cycles=[0, 1])
    budget_seconds, call_seconds = 2.5, 0.1
    monkeypatch.setattr(engine, "REQUEST_BUDGET_SECONDS", budget_seconds)
    monkeypatch.setattr(engine, "CALL_SECONDS", call_seconds)
    monkeypatch.setattr(engine, "CREATE_CALL_SECONDS", call_seconds)

    def stall(params: dict[str, Any]) -> None:
        # The Cycle started before this call, so this outlasts the Request budget and drain.
        time.sleep(budget_seconds + 2 * call_seconds)

    world.faults.before_call(operation, stall, cycles=[0])
    assert world.run_cycle()["transient_requests"] == ["broken"]
    if operation == "Publish":
        assert [alert.kind for alert in world.alerts()] == ["available"]
        world.run_cycle()
        assert [alert.kind for alert in world.alerts()] == ["available"]
    else:
        assert [r["State"] for r in world.reservations()] == ["active"]
        assert "probe_intent" in world.stored_request("broken")
        world.run_cycle()
        assert [r["State"] for r in world.reservations()] == ["cancelled"]


def test_warm_cycles_reuse_clients_with_operation_specific_timeouts(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure_three(world)
    built: list[tuple[Any, str, Any]] = []
    client = boto3.session.Session.client

    def capture(session: Any, service: str, **kwargs: Any) -> Any:
        assert current_thread() is main_thread()
        result = client(session, service, **kwargs)
        built.append((session, service, result.meta.config))
        return result

    monkeypatch.setattr(boto3.session.Session, "client", capture)
    timeouts = {}

    def capture_call(model: Any, context: dict[str, Any], **_: Any) -> None:
        timeouts[model.name] = context["client_config"].read_timeout

    world.regional_session().events.register("provide-client-params.ec2", capture_call)
    for _ in range(2):
        assert world.run_cycle()["transient_requests"] == []
    assert timeouts == {
        "CreateCapacityReservation": 5,
        "DescribeCapacityReservations": 2,
        "CancelCapacityReservation": 2,
        "DescribeInstances": 2,
        "DescribeInstanceTypes": 2,
        "DescribeAvailabilityZones": 2,
    }
    assert sorted(service for _, service, _ in built) == [
        "dynamodb",
        "ec2",
        "ec2",
        "resource-groups",  # a Hold's group joins: made with the region's other clients
        "service-quotas",
        "sns",
        "sts",
    ]
    assert len({id(session) for session, _, _ in built}) == 1
    for _, service, config in built:
        assert config.connect_timeout == 1
        if service != "ec2":
            assert config.read_timeout == 2
        assert config.retries == {"mode": "standard", "total_max_attempts": 1}
        assert config.max_pool_connections == 16


def test_short_lease_leaves_too_little_time_to_start_a_probe(world: World) -> None:
    world.configure(requests=[notify_request("broken", "g4dn.xlarge", 1, "use1-az1")],
                    probe_frequency_minutes=0.25)
    result = world.run_cycle()
    assert result["transient_requests"] == ["broken"]
    assert world.probe_attempts == 0


def test_request_stops_before_starting_a_call_without_its_allowance(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.configure(requests=[notify_request("slow", "g4dn.xlarge", 1, "use1-az1")])
    monkeypatch.setattr(engine, "REQUEST_BUDGET_SECONDS", 3.5)
    world.faults.before_call("GetItem", lambda _: time.sleep(0.6), cycles=[0])
    assert world.run_cycle()["transient_requests"] == ["slow"]
    assert "budget" in world.stored_request("slow")["last_error"]
    assert world.probe_attempts == 0


def test_config_rejects_duplicate_request_names() -> None:
    request = notify_request("gpu", "g4dn.xlarge", 1, "use1-az1")
    config = config_of([request, request])
    assert not config.requests
    skipped, = config.skipped_requests
    assert skipped.name == "gpu" and any("duplicated" in reason for reason in skipped.reasons)


def test_at_most_sixteen_requests_call_ports_at_once(world: World) -> None:
    world.configure(requests=[notify_request(str(i), "g4dn.xlarge", 1, "use1-az1") for i in range(17)])
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=[0])
    lock = Lock()
    overflow = Event()
    active = 0

    def load(_: dict[str, Any]) -> None:
        nonlocal active
        with lock:
            active += 1
            if active > 16:
                overflow.set()
        overflow.wait(0.3)
        with lock:
            active -= 1

    world.faults.before_call("GetItem", load, cycles=[0])
    assert world.run_cycle()["transient_requests"] == []
    assert not overflow.is_set()


def test_stalled_save_lands_before_the_timeout_diagnostic(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A sibling leaves a worker free to race the stalled save with the diagnostic.
    world.configure(requests=[notify_request(name, "g4dn.xlarge", 1, "use1-az1")
                             for name in ("slow", "fast")])
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=[0])
    call_seconds, create_call_seconds = 0.4, 2.0
    monkeypatch.setattr(engine, "CALL_SECONDS", call_seconds)
    monkeypatch.setattr(engine, "CREATE_CALL_SECONDS", create_call_seconds)
    # A Create is admitted only with its allowance left, so 4 s of work leaves both Requests
    # about 2 s to reach theirs, plenty under load.
    context = LambdaContext(4.0, create_call_seconds + call_seconds)

    def stall(params: dict[str, Any]) -> None:
        # Half the diagnostic's slack (the recovery budget less its call allowance) past the
        # work deadline, and half before the diagnostic can no longer start: 1 s either way
        # outlasts a garbage collection's pause.
        if params["Item"]["pk"]["S"] == world.pk("slow"):
            time.sleep(max(0, context.work_until + create_call_seconds / 2 - time.monotonic()))

    world.faults.before_call("PutItem", stall, cycles=[0])
    assert world.run_cycle(context=context)["transient_requests"] == ["slow"]
    item = world.stored_request("slow")
    assert item["last_outcome"] == "no_capacity"
    assert item["last_error"] == "Request slow: timed out"


def test_create_requires_its_full_transport_allowance(world: World) -> None:
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 1, "use1-az1")])

    class Context:
        def get_remaining_time_in_millis(self) -> int:
            # After 6 s drain, 3 s diagnostic and 1 s return, 5 s remain for work.
            return 15000

    assert world.run_cycle(context=Context())["transient_requests"] == ["gpu"]
    item = world.stored_request("gpu")
    assert "probe_intent" in item and "budget" in item["last_error"]
    assert world.probe_attempts == 0


def test_create_read_timeout_has_a_distinct_log_event(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 1, "use1-az1")])

    def timeout(_: dict[str, Any]) -> None:
        raise ReadTimeoutError(endpoint_url="https://ec2.example")

    world.faults.before_call("CreateCapacityReservation", timeout, cycles=[0])
    assert world.run_cycle()["transient_requests"] == ["gpu"]
    assert "CreateCapacityReservation read timeout in us-east-1" in caplog.messages
