"""Scenario tests: an Alert about capacity names its AZ ID with that AZ's name in the user's
account, and says to launch into a subnet there; a failed name lookup never holds it up."""

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import ClientError

from alertx import engine
from alertx.engine import _RequestIO
from alertx.timing import CALL_SECONDS, CREATE_CALL_SECONDS, MAX_WORKERS, RETURN_SECONDS
from harness import World, hold_request, notify_request

NAMED = "AZ ID use1-az2 (us-east-1b in your account)"
LAUNCH = f"Launch into a subnet in {NAMED}."


@pytest.mark.usefixtures("holds_in_use")
@pytest.mark.parametrize("mode", ["notify", "hold"])
def test_an_alert_names_the_az_id_with_its_account_name_and_says_where_to_launch(
    world: World, mode: str
) -> None:
    factory = hold_request if mode == "hold" else notify_request
    world.configure(requests=[factory("gpu", "g4dn.xlarge", 1, ["use1-az1", "use1-az2"])])
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=[0])
    world.run_cycle()
    (alert,) = world.alerts()
    assert alert.kind == ("hold" if mode == "hold" else "available")
    assert NAMED in alert.message and LAUNCH in alert.message
    assert "use1-az2" in alert.subject


@pytest.mark.usefixtures("holds_in_use")
def test_partial_and_grown_hold_alerts_say_where_to_launch(world: World) -> None:
    world.configure(requests=[hold_request("gpu", "g4dn.xlarge", 4, "use1-az2", partial=True)])
    world.faults.no_capacity("g4dn.xlarge", "use1-az2", count=4, cycles=[0])
    world.run_cycle()
    world.run_cycle()
    held, grown = world.alerts()
    assert (held.kind, grown.kind) == ("hold", "hold_grown")
    assert "Count: 2 of 4" in held.message
    for alert in (held, grown):
        assert LAUNCH in alert.message


def test_an_alert_whose_az_name_cannot_be_read_names_the_az_id_alone(world: World) -> None:
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 1, "use1-az2")])
    world.faults.error("DescribeAvailabilityZones", "UnauthorizedOperation", cycles=[0])
    assert world.run_cycle()["transient_requests"] == []
    (alert,) = world.alerts()
    assert alert.kind == "available"
    assert "Launch into a subnet in AZ ID use1-az2." in alert.message
    assert "in your account" not in alert.message


def test_az_names_are_read_once_per_region(world: World) -> None:
    world.configure(requests=[notify_request(name, "g4dn.xlarge", 1, "use1-az2") for name in ("a", "b")])
    # Both Requests finish, so a failure below is about the lookups, not a failed Request.
    assert world.run_cycle()["transient_requests"] == []
    assert len(world.alerts()) == 2
    assert len(world.ec2_calls_of("DescribeAvailabilityZones")) == 1


def test_a_throttled_az_name_lookup_is_sent_once_per_region_and_cycle(world: World) -> None:
    world.configure(requests=[notify_request(name, "g4dn.xlarge", 1, "use1-az2") for name in ("a", "b")])
    world.faults.error("DescribeAvailabilityZones", "Throttling", cycles=[0])
    world.run_cycle()
    assert len(world.alerts()) == 2
    assert len(world.ec2_calls_of("DescribeAvailabilityZones")) == 1


def test_an_alert_with_little_time_left_is_published_without_its_az_name(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.configure(requests=[notify_request("gpu", "g4dn.xlarge", 1, "use1-az2")])
    world.faults.error("Publish", "InternalError", cycles=[0])
    world.run_cycle()
    assert world.alerts() == []

    # The engine's clock stands still but where the test moves it, so host speed plays no part.
    now = [0.0]
    lookups: list[dict[str, Any]] = []
    claims: list[float] = []

    def slow_failure(params: dict[str, Any]) -> None:
        # A lookup sent anyway takes its whole allowance, leaving the Publish too little.
        lookups.append(params)
        now[0] += CALL_SECONDS
        raise ClientError({"Error": {"Code": "Throttling"}}, "DescribeAvailabilityZones")

    # A generous work budget, so the Cycle's real timeouts are watchdogs that a slow host never
    # reaches; it is used up on the injected clock as the Request is claimed, its last call
    # before the lookup's admission, so only the admission sees how little is left.
    work = 20.0
    remaining_ms = round((RETURN_SECONDS + CREATE_CALL_SECONDS + CALL_SECONDS + work) * 1000)
    # Just short of a name lookup's allowance plus the Publish's: the lookup is skipped, and
    # the Publish keeps nearly a call's worth of slack for the work before it.
    left = 2 * CALL_SECONDS - 0.1

    claimed = world.pk("gpu")

    def use_up_budget(params: dict[str, Any]) -> None:
        if params["Key"]["pk"]["S"] == claimed:  # the Request's claim, not its list's
            now[0] = work - left
            claims.append(now[0])

    class Context:
        def get_remaining_time_in_millis(self) -> int:
            return remaining_ms

    world.faults.before_call("UpdateItem", use_up_budget, cycles=[1])
    world.faults.before_call("DescribeAvailabilityZones", slow_failure, cycles=[1])
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: now[0]))
    assert world.run_cycle(context=Context())["transient_requests"] == []
    # Checked here, not in the hooks: the best-effort lookup swallows what its hook raises.
    assert claims, "the clock never moved at the Request's claim"
    assert lookups == [], "the name lookup was sent despite too little time left"
    (alert,) = world.alerts()
    assert alert.kind == "available"
    assert "Launch into a subnet in AZ ID use1-az2." in alert.message


def test_a_name_lookup_queued_behind_busy_workers_never_defers_the_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The lookup is admitted while the budget is ample, but starts only once every worker
    # is free again: by then it would leave the Publish too little time, so it is skipped.
    # The engine's clock is injected and the workers are gated, so host speed plays no part.
    now = [0.0]
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: now[0]))
    deadline = 2 * CALL_SECONDS + 1.0  # the lookup's allowance plus the Publish's, and 1 s
    busy_until = 1.5  # once the workers are free, the lookup's allowance no longer fits

    class GatedPool(ThreadPoolExecutor):
        """Releases the busy workers only once the lookup is queued behind them."""

        submitted = 0

        def submit(self, fn: Any, /, *args: Any, **kwargs: Any) -> Any:
            future = super().submit(fn, *args, **kwargs)
            self.submitted += 1
            if self.submitted == MAX_WORKERS + 1:
                release.set()
            return future

    release = Event()

    def busy() -> None:
        assert release.wait(timeout=30)
        now[0] = max(now[0], busy_until)

    lookups: list[str] = []
    published: list[str] = []

    def lookup(region: str) -> dict[str, str]:
        lookups.append(region)
        now[0] += CALL_SECONDS  # sent anyway, it takes its whole allowance
        return {"use1-az2": "us-east-1b"}

    pool = GatedPool(max_workers=MAX_WORKERS)
    io = _RequestIO(pool, deadline, time.sleep)

    queued: list[int] = []

    async def cycle() -> dict[str, str] | None:
        workers = [asyncio.ensure_future(io.call(busy)) for _ in range(MAX_WORKERS)]
        await asyncio.sleep(0)
        names: dict[str, str] | None = await io.best_effort(lookup, "us-east-1", reserve=CALL_SECONDS)
        queued.append(pool.submitted)  # before the Publish: was the lookup queued at all?
        await io.call(published.append, "available")
        await asyncio.gather(*workers)
        return names

    try:
        assert asyncio.run(cycle()) is None
    finally:
        release.set()
        pool.shutdown()
    assert queued == [MAX_WORKERS + 1], "the lookup was skipped before it was queued behind the workers"
    assert lookups == []
    assert published == ["available"]
