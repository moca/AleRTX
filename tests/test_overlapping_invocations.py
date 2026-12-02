"""Scenario tests: two invocations of one cycle that overlap probe and alert only once."""

import pytest

from harness import World, notify_request


@pytest.mark.parametrize(
    "second_starts_after",
    ["GetItem", "UpdateItem"],
    ids=["after-the-first-reads-the-state", "after-the-first-claims-the-request"],
)
def test_two_overlapping_invocations_send_one_probe_and_one_alert(
    world: World, second_starts_after: str
) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])

    world.run_overlapping_cycle(second_starts_after)

    assert world.probe_attempts == 1
    assert [a.kind for a in world.alerts()] == ["available"]
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
