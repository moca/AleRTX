"""Scenario tests: each Cycle reads its Requests from the config table's document, and fails
closed when it can't (docs/configuration.md#when-the-document-cant-be-read): Recovery
only, no fresh Probe, nothing retired, one log line."""

import json
import subprocess
import sys
from datetime import timedelta
from threading import Event
from typing import Any

import boto3
import pytest

from alertx.config_store import write_transaction
from harness import World, document, duration, hold_request, notify_request, request
from test_any_az import hide_tag_lookups


def _logged(out: str, kind: str) -> list[dict[str, Any]]:
    return [json.loads(line)[kind] for line in out.splitlines() if line.startswith(f'{{"{kind}"')]


def _creates(world: World) -> list[dict[str, Any]]:
    return [c.params for c in world.ec2_calls_of("CreateCapacityReservation")]


def test_a_request_added_to_the_document_is_probed_on_the_next_cycle_with_the_same_input(
    world: World,
) -> None:
    world.configure(requests=[notify_request("a", "g4dn.xlarge", 1, "use1-az1")])
    world.run_cycle()
    payload = dict(world.payload)

    world.configure(requests=[
        notify_request("a", "g4dn.xlarge", 1, "use1-az1"), notify_request("b", "g6e.xlarge", 1, "use1-az1"),
    ])
    world.run_cycle()

    assert world.payload == payload  # the schedule's input never changes with the Requests
    assert [p["InstanceType"] for p in _creates(world)] == ["g4dn.xlarge", "g6e.xlarge"]
    assert [(a.kind, a.request) for a in world.alerts()] == [("available", "a"), ("available", "b")]


def test_each_cycle_reads_the_document_once_with_a_consistent_read(world: World) -> None:
    world.configure(requests=[request("train", "notify", candidates=[
        {"instance_type": "g6e.xlarge", "instance_count": 1}, {"instance_type": "g5.xlarge", "instance_count": 1},
    ])])

    world.run_cycle()

    reads = [p for op, p in world.dynamodb_calls if op == "GetItem" and p["TableName"] == world.config_table_name]
    assert reads == [{"TableName": world.config_table_name, "Key": {"pk": {"S": "config"}}, "ConsistentRead": True}]


def test_a_stack_with_no_document_yet_probes_nothing_and_logs_it_once(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.configure(requests=[notify_request("a", "g4dn.xlarge", 1, "use1-az1")])
    world.delete_document()

    world.run_cycle()

    out = capsys.readouterr().out
    assert _logged(out, "config_missing") == [
        {"level": "info", "reason": "no Requests document has been written yet"}
    ]
    assert _logged(out, "config_unavailable") == []
    assert world.ec2_calls == [] and world.alerts() == []


def _break(world: World, how: str, cycles: list[int]) -> None:
    """Make the Requests document unusable during these cycles, as ``how`` says."""
    if how == "unreadable":
        world.faults.error(
            "GetItem", "InternalServerError", cycles=cycles, when=lambda p: p["Key"]["pk"]["S"] == "config"
        )
    elif how == "malformed_json":
        world.write_document('{"requests": [')
    elif how == "unknown_schema":
        world.write_document({"requests": []}, schema=3)
    else:
        world.write_document({"requests": [], "watches": []})


BREAKS = {
    "unreadable": "unreadable: An error occurred (InternalServerError)",
    "malformed_json": "malformed JSON",
    "unknown_schema": "unknown schema '3'",
    "unknown_field": "malformed: unknown fields ['watches']",
}


@pytest.mark.parametrize("how", BREAKS)
def test_an_unusable_document_is_never_read_as_no_requests(
    world: World, capsys: pytest.CaptureFixture[str], how: str
) -> None:
    world.configure(requests=[notify_request("a", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.no_op("CancelCapacityReservation", cycles=[0])
    world.run_cycle()  # a's reservation is not released yet: pending work
    [reservation] = world.reservations()
    capsys.readouterr()
    _break(world, how, cycles=[1, 2])

    first, second = world.run_cycle(), world.run_cycle()

    out = capsys.readouterr().out
    reasons = [line["reason"] for line in _logged(out, "config_unavailable")]
    assert len(reasons) == 2 and all(r.startswith(BREAKS[how]) for r in reasons)
    assert all(line["level"] == "error" for line in _logged(out, "config_unavailable"))
    # Recovery only: the pending release finishes, and nothing is probed or retired.
    assert first["recovered_requests"] == ["a"] and first["probes"] == second["probes"] == []
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert len(_creates(world)) == 1
    assert [a.kind for a in world.alerts()] == ["available"]
    assert not world.is_retired("a")
    assert world.stored_request("a")["last_outcome"] == "available"


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_a_non_finite_json_constant_beside_a_valid_request_makes_the_document_unusable(
    world: World, capsys: pytest.CaptureFixture[str], constant: str
) -> None:
    world.configure(requests=[hold_request("train", "g6e.xlarge", 1, "use1-az1", duration(1))])
    created = world.now
    world.run_cycles_until(created + timedelta(hours=1))
    capsys.readouterr()
    [valid] = document([notify_request("a", "g4dn.xlarge", 1, "use1-az1")])[0]
    world.write_document(f'{{"requests": [{json.dumps(valid)}, {constant}]}}')

    report = world.run_cycle()  # train's Hold is due to end

    [line] = _logged(capsys.readouterr().out, "config_unavailable")
    assert line["reason"].startswith("malformed JSON")
    # Recovery only: the Hold ends on time, a is never probed, and train, unlisted, is not retired.
    assert report["recovered_requests"] == ["train"] and report["probes"] == []
    assert len(_creates(world)) == 1
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert not world.is_retired("train")


def test_a_number_too_large_for_a_float_written_by_the_command_line_writer_only_skips_its_request(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.configure(requests=[])
    valid = request("a", candidates=[{"instance_type": "g4dn.xlarge", "instance_count": 1}])
    huge = json.dumps(request("big", candidates=[{"instance_type": "g5.xlarge", "instance_count": 7}]))
    printed = subprocess.run(
        [sys.executable, "-m", "alertx.config_store", world.config_table_name, str(world.config_version)],
        input=f"[{json.dumps(valid)}, {huge.replace('"instance_count": 7', '"instance_count": 1e400')}]",
        capture_output=True, text=True, check=True,
    ).stdout
    boto3.client("dynamodb").transact_write_items(**json.loads(printed))

    world.run_cycle()

    [skipped] = _logged(capsys.readouterr().out, "skipped_request")
    assert skipped["request"] == "big" and skipped["reasons"]
    assert [c["InstanceType"] for c in _creates(world)] == ["g4dn.xlarge"]
    assert [(a.kind, a.request) for a in world.alerts()] == [("available", "a/g4dn.xlarge@us-east-1")]


def test_a_document_nested_too_deep_to_decode_still_ends_a_due_hold_on_time(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.configure(requests=[hold_request("train", "g6e.xlarge", 1, "use1-az1", duration(1))])
    created = world.now
    world.run_cycles_until(created + timedelta(hours=1))
    capsys.readouterr()
    world.write_document("[" * 16_000 + "?" + "]" * 16_000)  # 32 KB

    report = world.run_cycle()  # train's Hold is due to end

    [line] = _logged(capsys.readouterr().out, "config_unavailable")
    assert line["reason"].startswith("malformed JSON")
    assert report["recovered_requests"] == ["train"] and report["probes"] == []
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert len(world.ec2_calls_of("CancelCapacityReservation")) == 1


@pytest.mark.usefixtures("holds_in_use")
@pytest.mark.parametrize("how", BREAKS)
def test_a_live_hold_ends_at_its_saved_end_while_the_document_is_unusable_and_nothing_is_retired(
    world: World, how: str
) -> None:
    world.configure(requests=[hold_request("train", "g6e.xlarge", 1, "use1-az1", duration(1))])
    created = world.now
    world.run_cycle()
    [reservation] = world.reservations()
    assert [a.kind for a in world.alerts()] == ["hold"]
    _break(world, how, cycles=list(range(1, 100)))

    world.run_cycles_until(created + timedelta(hours=1))
    assert [r["State"] for r in world.reservations()] == ["active"]
    world.run_cycle()

    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    [ended] = world.alerts()
    assert ended.kind == "hold_ended" and reservation["CapacityReservationId"] in ended.message
    for _ in range(3):
        world.run_cycle()
    assert len(_creates(world)) == 1
    assert not world.is_retired("train")
    assert world.stored_request("train")["won_request_candidates"] == "train"


def test_adding_a_candidate_leaves_the_first_candidates_state_where_it_was(world: World) -> None:
    g6e = {"instance_type": "g6e.xlarge", "instance_count": 1, "availability_zone_ids": ["use1-az1"]}
    g5 = {**g6e, "instance_type": "g5.xlarge"}
    world.configure(requests=[request("train", "notify", candidates=[g6e])])
    world.run_cycle()
    assert [a.kind for a in world.alerts()] == ["available"]

    world.configure(requests=[request("train", "notify", candidates=[g6e, g5])])
    world.run_cycle()

    # The first Candidate is still in its Cooldown, so the Request tries the second one.
    assert [c["InstanceType"] for c in _creates(world)] == ["g6e.xlarge", "g5.xlarge"]
    [alert] = world.alerts()
    assert (alert.kind, alert.request) == ("available", "train/g5.xlarge@us-east-1")


@pytest.mark.usefixtures("holds_in_use")
def test_a_candidate_replaced_while_its_request_is_listed_is_settled_not_retired(world: World) -> None:
    world.configure(requests=[hold_request("train", "g5.xlarge", 1, "use1-az1", duration(1))])
    created = world.now
    world.run_cycle()
    world.configure(requests=[hold_request("train", "g6e.xlarge", 1, "use1-az1", duration(1))])

    world.run_cycles_until(created + timedelta(hours=1))
    world.run_cycle()  # the Hold's end
    world.run_cycle()

    # The old Candidate's Hold ended on time, and its state is kept while "train" is listed.
    assert [r["State"] for r in world.reservations()] == ["cancelled"]
    assert [a.kind for a in world.alerts()] == ["hold", "hold_ended"]
    assert world.is_settled("train/g5.xlarge@us-east-1")
    assert not world.is_retired("train/g5.xlarge@us-east-1")
    assert len(_creates(world)) == 1


def _original_create_lost(world: World, mode: str) -> tuple[dict[str, Any], str]:
    """Cycle 0 makes the reservation of "train" (g6e) but its reply is lost: the Create and
    the reservation's ID."""
    factory = hold_request if mode == "hold" else notify_request
    world.configure(requests=[factory("train", "g6e.xlarge", 1, "use1-az1")], probe_frequency_minutes=1)
    world.faults.reply_lost("CreateCapacityReservation", cycles=[0])
    world.run_cycle()
    [create] = _creates(world)
    [reservation] = world.reservations()
    return create, reservation["CapacityReservationId"]


def _corrected(world: World, mode: str) -> None:
    """A corrected version of "train": another instance type, so another Candidate."""
    factory = hold_request if mode == "hold" else notify_request
    world.configure(requests=[factory("train", "g5.xlarge", 1, "use1-az1")], probe_frequency_minutes=1)


@pytest.mark.usefixtures("holds_in_use")
def test_a_corrected_hold_request_never_replays_the_previous_versions_create(world: World) -> None:
    original, reservation_id = _original_create_lost(world, "hold")
    _corrected(world, "hold")
    hide_tag_lookups(world, cycles=[1])

    for _ in range(4):
        world.run_cycle()

    # The previous version's Create was only looked up: its own reservation is the Hold, and
    # no Create was sent again, nor one for the corrected Candidate beside that Hold.
    assert _creates(world) == [original]
    assert [(r["CapacityReservationId"], r["State"]) for r in world.reservations()] == [(reservation_id, "active")]
    assert world.stored_request("train/g6e.xlarge@us-east-1")["hold"]["reservation_id"] == reservation_id
    assert [a.kind for a in world.alerts()] == ["hold"]


@pytest.mark.usefixtures("holds_in_use")
@pytest.mark.parametrize("mode", ["notify", "hold"])
def test_recovery_settling_the_previous_versions_create_first_admits_no_probe_that_cycle(
    world: World, mode: str
) -> None:
    original, reservation_id = _original_create_lost(world, mode)
    _corrected(world, mode)

    published, timed_out = Event(), Event()

    def slow_replacement_read(params: dict[str, Any]) -> None:
        if params["Key"]["pk"]["S"] == "request#train/g5.xlarge@us-east-1":
            if not published.wait(30):
                timed_out.set()

    world.faults.before_call("GetItem", slow_replacement_read, cycles=[1])
    world.faults.edit_response("Publish", lambda _: published.set(), cycles=[1])
    report = world.run_cycle()
    assert published.is_set() and not timed_out.is_set()
    assert report["transient_requests"] == []

    # Recovery found the previous version's Create by its tag; the Request admits nothing new
    # in the Cycle that settles it.
    assert report["recovered_requests"] == ["train"] and report["probes"] == []
    assert _creates(world) == [original]
    if mode == "notify":
        assert [(r["CapacityReservationId"], r["State"]) for r in world.reservations()] == [
            (reservation_id, "cancelled")
        ]
        world.run_cycle()
        assert [c["InstanceType"] for c in _creates(world)] == ["g6e.xlarge", "g5.xlarge"]
    else:
        for _ in range(3):
            world.run_cycle()
        # Its found reservation is the Request's one Hold: no Create for the corrected Candidate.
        assert _creates(world) == [original]
        assert [(r["CapacityReservationId"], r["State"]) for r in world.reservations()] == [
            (reservation_id, "active")
        ]
        assert [a.kind for a in world.alerts()] == ["hold"]


@pytest.mark.parametrize("found", [True, False], ids=["found_in_the_grace", "never_found"])
def test_a_corrected_notify_request_waits_out_the_previous_versions_create_inside_the_expiry_grace(
    world: World, found: bool
) -> None:
    original, reservation_id = _original_create_lost(world, "notify")
    end = original["EndDate"]
    # Its replays fail until its EndDate passes, and its tag lookups find nothing until the
    # corrected version is written, inside AWS's expiry grace.
    world.faults.error("CreateCapacityReservation", "RequestLimitExceeded", cycles=[1, 2])
    hide_tag_lookups(world, cycles=range(1, 4) if found else range(1, 100))
    world.run_cycle()  # minute 1
    world.run_cycle(next_after=end - world.now + timedelta(minutes=10))  # minute 2
    sent = _creates(world)
    assert len(sent) > 1 and all(c == original for c in sent)  # replays: the same Create, token included
    _corrected(world, "notify")  # EndDate + 10 minutes

    world.run_cycle()
    assert _creates(world) == sent
    if found:
        world.run_cycle()  # its tag lookup now finds it: released, as the Create it was
        assert [(r["CapacityReservationId"], r["State"]) for r in world.reservations()] == [
            (reservation_id, "cancelled")
        ]
        assert [a.kind for a in world.alerts()] == ["available"]
    else:
        world.run_cycles_until(end + timedelta(hours=1))
        assert (_creates(world), world.alerts()) == (sent, [])
        # Given up once AWS would have expired it and an hour of lookups found nothing.
        alerts: list[Any] = []
        while not alerts and world.now < end + timedelta(hours=2):
            world.run_cycle()
            alerts = world.alerts()
        assert [a.kind for a in alerts] == ["create_not_found"] and _creates(world) == sent
        assert [(r["CapacityReservationId"], r["State"]) for r in world.reservations()] == [
            (reservation_id, "active")  # the emulator never expires it; AWS would have
        ]
    assert "probe_intent" not in world.stored_request("train/g6e.xlarge@us-east-1")
    assert world.run_cycle()["transient_requests"] == []

    after = _creates(world)[len(sent):]
    assert [c["InstanceType"] for c in after] == ["g5.xlarge"]
    assert after[0]["ClientToken"] != original["ClientToken"]


def _stored_documents(world: World) -> dict[str, tuple[str, str, str]]:
    """Every item of the config table: its version, document and timestamp, by key."""
    items = boto3.client("dynamodb").scan(TableName=world.config_table_name, ConsistentRead=True)["Items"]
    return {i["pk"]["S"]: (i["version"]["N"], i["doc"]["S"], i["updated_at"]["S"]) for i in items}


def test_a_writer_that_lost_the_race_for_a_version_writes_neither_item(world: World) -> None:
    dynamodb = boto3.client("dynamodb")
    first, second = '{"requests": []}', '{"requests": [{"name": "b"}]}'
    dynamodb.transact_write_items(**write_transaction(world.config_table_name, first, current=0, at=world.now))

    with pytest.raises(dynamodb.exceptions.TransactionCanceledException):
        dynamodb.transact_write_items(**write_transaction(world.config_table_name, second, current=0, at=world.now))

    stamp = world.now.isoformat()
    assert _stored_documents(world) == {"config": ("1", first, stamp), "config#v1": ("1", first, stamp)}


def test_a_version_already_in_the_history_is_never_written_again(world: World) -> None:
    dynamodb = boto3.client("dynamodb")
    first, second = '{"requests": []}', '{"requests": [{"name": "b"}]}'
    dynamodb.transact_write_items(**write_transaction(world.config_table_name, first, current=0, at=world.now))
    world.delete_document()

    with pytest.raises(dynamodb.exceptions.TransactionCanceledException):
        dynamodb.transact_write_items(**write_transaction(world.config_table_name, second, current=0, at=world.now))

    assert _stored_documents(world) == {"config#v1": ("1", first, world.now.isoformat())}


@pytest.mark.parametrize("stale", [0, 2])
def test_a_writer_whose_version_is_stale_never_overwrites_the_current_document(world: World, stale: int) -> None:
    dynamodb = boto3.client("dynamodb")
    current = '{"requests": []}'
    [put, _] = write_transaction(world.config_table_name, current, current=2, at=world.now)["TransactItems"]
    dynamodb.put_item(TableName=world.config_table_name, Item=put["Put"]["Item"])  # version 3, no history

    with pytest.raises(dynamodb.exceptions.TransactionCanceledException):
        dynamodb.transact_write_items(
            **write_transaction(world.config_table_name, '{"requests": [{"name": "b"}]}', current=stale, at=world.now)
        )

    assert _stored_documents(world) == {"config": ("3", current, world.now.isoformat())}
