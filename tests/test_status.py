"""``status``: the settings Lambda's one-screen report of the stack, its Requests by owner key,
their Holds, pending work and free quota, run in-process against the emulator."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import boto3
import pytest
from harness import HOME_REGION, World, request
from harness import invoke
from test_release import RELEASE_CYCLE, held, stack, two_generations  # noqa: F401  (the fixture)


def status(world: World, **fields: Any) -> dict[str, Any]:
    """``status`` at the World's time, with the World's ample quota (its fault layer edits)."""
    world.faults.cycle = RELEASE_CYCLE
    try:
        answer = invoke("status", now=world.now, **fields)
    finally:
        world.faults.cycle = None
    assert answer["ok"] is True, answer
    return answer


def test_status_of_a_stack_without_requests(stack: World) -> None:
    answer = status(stack)

    account = boto3.client("sts").get_caller_identity()["Account"]
    assert answer["stack"] == {
        "name": "alertx", "account": account, "region": HOME_REGION, "probe_frequency_minutes": 5, "last_probe": None,
    }
    assert (answer["requests"], answer["holds"], answer["pending"], answer["quota"]) == ([], [], [], [])


def test_status_shows_a_live_hold_its_use_its_requests_activity_and_the_free_quota(stack: World) -> None:
    probed = stack.now
    reservation = held(stack)
    started = datetime.fromisoformat(stack.stored_request("training~1/g4dn.xlarge@us-east-1")["hold"]["created_at"])
    stack.holds_in_use(cycles=[RELEASE_CYCLE])

    answer = status(stack)

    [hold] = answer["holds"]
    assert {k: hold[k] for k in ("request", "request_id", "current", "reservation", "availability_zone_id",
                                 "instance_type", "instance_count", "total", "used", "end", "started")} == {
        "request": "training", "request_id": 1, "current": True, "reservation": reservation,
        "availability_zone_id": "use1-az1", "instance_type": "g4dn.xlarge", "instance_count": 1,
        "total": 1, "used": 1, "end": None, "started": started.isoformat(),
    }
    [row] = answer["requests"]
    assert row["activity"] == f"holding {reservation} open-ended"
    assert row["candidates"] == [{"candidate": "training/g4dn.xlarge@us-east-1", "listed": True,
                                  "last_probe": "available", "probed_at": probed.isoformat(),
                                  "quota_blocked": None}]
    assert answer["stack"]["last_probe"] == probed.isoformat()  # the Probe's, not the Hold's StartDate
    assert answer["quota"] == [{"region": "us-east-1", "quota": "Running On-Demand G and VT instances",
                                "code": "RunningOnDemandGAndVTInstances", "value": 100000, "free": 100000 - 4}]


def test_status_keeps_the_last_probe_and_its_time_once_the_hold_ended(stack: World) -> None:
    probed = stack.now
    held(stack)
    assert invoke("release", name="training")["released"] == "verified"

    answer = status(stack)

    [row] = answer["requests"]
    assert row["candidates"] == [{"candidate": "training/g4dn.xlarge@us-east-1", "listed": True,
                                  "last_probe": "available", "probed_at": probed.isoformat(),
                                  "quota_blocked": None}]
    assert answer["stack"]["last_probe"] == probed.isoformat()


def test_an_unreadable_document_keeps_the_holds_and_never_calls_a_request_removed(stack: World) -> None:
    reservation = held(stack)
    stack.config_version = 1
    stack.write_document({"requests": []}, schema=99)  # a schema this runtime can't read

    answer = status(stack)
    preview = invoke("release", name="training", preview=True)

    assert answer["document"] == "unavailable" and preview["document"] == "unavailable"
    assert [(r["name"], r["request_id"], r["current"], r["activity"]) for r in answer["requests"]] == [
        ("training", 1, None, "unknown: Requests document unavailable"),
    ]
    assert [(h["reservation"], h["current"]) for h in answer["holds"]] == [(reservation, None)]
    assert [(h["reservation"], h["current"]) for h in preview["holds"]] == [(reservation, None)]
    assert answer["pending"] == []


def test_a_lost_document_read_keeps_the_holds_found_through_the_index(stack: World) -> None:
    reservation = held(stack)
    config_table = stack.config_table_name
    stack.faults.reply_lost("GetItem", cycles=[RELEASE_CYCLE], when=lambda p: p["TableName"] == config_table)

    answer = status(stack)
    stack.faults.cycle = RELEASE_CYCLE
    try:
        preview = invoke("release", name="training", preview=True)
    finally:
        stack.faults.cycle = None

    assert answer["document"] == "unavailable" and preview["document"] == "unavailable", preview
    assert [(h["reservation"], h["current"]) for h in answer["holds"]] == [(reservation, None)]
    assert [(h["reservation"], h["current"]) for h in preview["holds"]] == [(reservation, None)]


def test_status_shows_an_alert_not_yet_sent_and_the_cooldown(stack: World) -> None:
    probed = stack.now
    assert invoke("add", request=request("inference", candidates=[{"instance_type": "g5.xlarge", "instance_count": 1}]))["ok"]
    stack.faults.error("Publish", "InternalError", cycles=[0])
    stack.run_cycle()

    answer = status(stack)

    assert answer["pending"] == [{"request": "inference", "request_id": 1, "owner": "inference~1", "current": True,
                                  "candidate": "inference/g5.xlarge@us-east-1", "kind": "alert", "alert": "available"}]
    [row] = answer["requests"]
    assert row["activity"] == f"cooldown until {(probed + timedelta(minutes=30)).isoformat()}"


def test_status_groups_generations_by_owner_and_marks_the_removed_one(stack: World) -> None:
    first, later = two_generations(stack)

    answer = status(stack)

    assert [(r["name"], r["request_id"], r["current"], r["activity"]) for r in answer["requests"]] == [
        ("training", 3, True, f"holding {later} open-ended"), ("training", 1, False, "removed"),
    ]
    assert [(h["reservation"], h["request_id"], h["current"]) for h in answer["holds"]] == [
        (later, 3, True), (first, 1, False),
    ]


def test_a_requests_activity_names_every_stored_hold_not_just_the_first() -> None:
    from dataclasses import replace

    from harness import config_of, hold_request

    from alertx.engine import CandidatesState, Hold, RequestState
    from alertx.status import Generation, activity

    config = config_of([hold_request("train", "g5.xlarge", 1, None, groups=["pool"])])
    candidate = config.requests[0]
    now = datetime(2025, 1, 1)
    first = Hold("cr-0000000000000000a", candidate, now, end_date=None, joined=("pool",))
    second = replace(first, reservation_id="cr-0000000000000000b", joined=())
    generation = Generation(candidate.request_candidates, {}, CandidatesState(),
                            {"a": RequestState(hold=first), "b": RequestState(hold=second)})

    assert activity(generation, [], now) == (
        "skipped, holding cr-0000000000000000a open-ended, groups pool: joined; "
        "holding cr-0000000000000000b open-ended, groups pool: not joined")
