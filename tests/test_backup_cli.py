"""``alertx export`` and ``alertx restore``, end to end on the emulator through the settings
Lambda, as tests/test_request_cli.py runs ``alertx request``."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import boto3
import pytest
import yaml
from click.testing import CliRunner
from harness import World
from test_request_cli import SettingsLambda, alertx, settings_lambda  # noqa: F401  (the fixture)

from alertx import settings
from alertx.cli import backup, main, questions
from alertx.cli.requests import deployed, invoke
from alertx.validation import validate_request


def add(*args: str) -> None:
    result = alertx("request", "add", *args)
    assert result.exit_code == 0, result.output


def listed() -> list[Any]:
    result = alertx("request", "ls", "--json")
    assert result.exit_code == 0, result.output
    requests: list[Any] = json.loads(result.output)
    return requests


def test_export_writes_a_header_and_every_request_without_its_id(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path
) -> None:
    add("--name", "training", "--candidate", "g4dn.xlarge:1:us-east-1")
    add("--name", "second", "--mode", "hold", "--candidate", "g5.xlarge:2:us-east-1")
    target = tmp_path / "out.yaml"

    result = alertx("export", str(target))

    assert result.exit_code == 0, result.output
    assert result.output == f"Exported 2 Requests (Requests version 2) to {target.resolve()}.\n"
    text = target.read_text()
    account = boto3.client("sts").get_caller_identity()["Account"]
    header = [line for line in text.splitlines() if line.startswith("#")]
    assert header[:5] == [
        "# AleRTX Requests export",
        "# Stack: alertx",
        f"# Account: {account}",
        "# Region: us-east-1",
        "# Requests version: 2",
    ]
    assert header[5].startswith("# Exported at: 20")
    assert yaml.safe_load(text) == {"requests": [{k: v for k, v in r.items() if k != "id"} for r in listed()]}


def test_export_refuses_to_overwrite_a_file_unless_forced(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path
) -> None:
    add("--name", "training", "--candidate", "g4dn.xlarge:1:us-east-1")
    target = tmp_path / "out.yaml"
    target.write_text("mine\n")

    refused = alertx("export", str(target))

    assert refused.exit_code == 1
    assert f"{target} already exists: choose another file, or overwrite it with --force." in refused.output
    assert target.read_text() == "mine\n"
    forced = alertx("export", str(target), "--force")
    assert forced.exit_code == 0, forced.output
    assert yaml.safe_load(target.read_text())["requests"][0]["name"] == "training"


def test_export_refuses_a_dangling_symlink_at_the_target_unless_forced(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path
) -> None:
    add("--name", "training", "--candidate", "g4dn.xlarge:1:us-east-1")
    folder = tmp_path / "exports"
    folder.mkdir()
    (folder / "out.yaml").symlink_to(folder / "missing.yaml")

    refused = alertx("export", str(folder / "out.yaml"))

    assert refused.exit_code == 1
    assert f"{folder / 'out.yaml'} already exists" in refused.output
    assert sorted(p.name for p in folder.iterdir()) == ["out.yaml"]
    assert (folder / "out.yaml").is_symlink()
    forced = alertx("export", str(folder / "out.yaml"), "--force")
    assert forced.exit_code == 0, forced.output
    assert sorted(p.name for p in folder.iterdir()) == ["out.yaml"]
    assert not (folder / "out.yaml").is_symlink()


def test_export_writes_to_a_dated_file_in_the_current_directory_by_default(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    result = alertx("export")

    assert result.exit_code == 0, result.output
    [written] = tmp_path.glob("alertx-requests-alertx-*.yaml")
    assert len(written.name) == len("alertx-requests-alertx-2027-01-31.yaml")
    assert result.output == f"Exported 0 Requests (Requests version 0) to {written.resolve()}.\n"
    assert yaml.safe_load(written.read_text()) == {"requests": []}


def test_the_default_file_is_named_for_the_stack_and_the_utc_date() -> None:
    late = datetime(2027, 1, 31, 23, 30, tzinfo=timezone(timedelta(hours=-5)))  # 04:30 UTC on Feb 1

    assert backup.default_path("prod", late) == Path("alertx-requests-prod-2027-02-01.yaml")


def test_export_counts_one_request_in_the_singular(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path
) -> None:
    add("--name", "training", "--candidate", "g4dn.xlarge:1:us-east-1")

    result = alertx("export", str(tmp_path / "out.yaml"))

    assert result.output == f"Exported 1 Request (Requests version 1) to {(tmp_path / 'out.yaml').resolve()}.\n"


GOOD: dict[str, Any] = {"name": "training", "mode": "notify",
        "candidates": [{"instance_type": "g4dn.xlarge", "instance_count": 1, "region": "us-east-1", "partial": False}]}


def test_a_request_the_cycle_skips_is_exported_as_it_is_under_skipped_with_its_reasons(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path
) -> None:
    legacy = {**GOOD, "name": "legacy", "search_schedule": {"timezone": "UTC", "days": 5, "slots": ["09:00-10:00"]}}
    world.write_document({"requests": [legacy, GOOD, 7]})
    target = tmp_path / "out.yaml"

    result = alertx("export", str(target))

    assert result.exit_code == 0, result.output
    assert yaml.safe_load(target.read_text()) == {"requests": [GOOD], "skipped": [
        {"request": legacy, "reasons": ["Request 'legacy' search_schedule.days must list distinct weekdays MON through SUN"]},
        {"request": 7, "reasons": ["Request <unnamed>: expected a Request object"]},
    ]}
    assert "WARNING: Request requests[2] is skipped by the Cycle" in result.output


@pytest.mark.parametrize("number", [
    "1e400", "-1e400", "123456789012345678901234567890", "1.5e-7", "-0.0", "0.1", "1.00000000000000000001", "7",
    "1e1000000", "1.00000000000000000000000000002",
])
def test_a_number_reads_back_from_the_export_as_the_same_json_number(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path, number: str
) -> None:
    good = json.dumps(GOOD)
    world.write_document(f'{{"requests": [{{"name": "odd", "extra": {number}}}, {good}]}}')
    target = tmp_path / "out.yaml"

    result = alertx("export", str(target))

    assert result.exit_code == 0, result.output
    [skipped] = backup.load(target.read_text())["skipped"]
    back = skipped["request"]["extra"]
    assert type(back) is (int if number.isdigit() else Decimal)
    assert Decimal(back) == Decimal(number) and str(back).startswith("-") == number.startswith("-")


def test_a_number_no_decimal_holds_refuses_the_export_naming_the_request(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path
) -> None:
    world.write_document(f'{{"requests": [{json.dumps(GOOD)}, {{"name": "huge", "extra": 1e9999999999999999999}}]}}')

    result = alertx("export", str(tmp_path / "out.yaml"))

    assert result.exit_code == 1
    assert result.output.startswith("Error: Request requests[1] 'huge' can't be written as YAML (")
    assert result.output.endswith("): nothing was exported.\n")
    assert not (tmp_path / "out.yaml").exists()


def test_an_export_that_would_not_read_back_the_same_is_refused_naming_the_request(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path
) -> None:
    deep = '{"name": "deep", "extra": ' + "[" * 400 + "]" * 400 + "}"
    world.write_document(f'{{"requests": [{json.dumps(GOOD)}, {deep}]}}')
    target = tmp_path / "out.yaml"

    result = alertx("export", str(target))

    assert result.exit_code == 1
    assert "Request requests[1] 'deep' can't be written as YAML" in result.output
    assert "nothing was exported" in result.output
    assert not target.exists()


def test_restore_writes_an_export_back_as_new_requests_with_numbers_exact(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path
) -> None:
    hold = ('{"name": "exact", "mode": "hold", "hold_end": {"kind": "duration", "hours": 1.00000000000000000001},'
            ' "candidates": [{"instance_type": "g5.xlarge", "instance_count": 2, "region": "us-east-1", "partial": false}]}')
    world.write_document(f'{{"requests": [{json.dumps(GOOD)[:-1]}, "id": 1}}, {hold[:-1]}, "id": 1}}]}}')
    target = tmp_path / "out.yaml"
    assert alertx("export", str(target)).exit_code == 0
    world.write_document({"requests": []})

    result = alertx("restore", str(target), "--yes")

    assert result.exit_code == 0, result.output
    assert result.output.endswith("Restored 2 Requests (Requests version 3): training, exact. They're searched from the next Cycle.\n")
    texts = settings.handler({"api": 1, "op": "ls", "op_id": str(uuid.uuid4()), "raw": True}, None)["texts"]
    assert texts == [json.dumps(GOOD)[:-1] + ', "id": 3}', hold[:-1] + ', "id": 3}']


def test_a_restore_whose_outcome_is_unknown_settles_when_resent_with_its_op_id_and_basis(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path
) -> None:
    target = tmp_path / "out.yaml"
    target.write_text(f"requests:\n- {json.dumps(GOOD)}\n")
    written = False

    def mark(_: dict[str, Any]) -> bool:
        nonlocal written
        written = True
        return True

    world.faults.reply_lost("TransactWriteItems", cycles=[0], when=mark)
    world.faults.reply_lost("GetItem", cycles=[0], when=lambda _: written)
    world.faults.cycle = 0

    unknown = alertx("restore", str(target), "--yes")

    op_id = json.loads(settings_lambda.calls[-1]["Payload"])["op_id"]
    assert unknown.exit_code == 1
    assert "Whether the Requests were restored is unknown (" in unknown.output
    assert f"Run the same command again with `--op-id {op_id} --based-on 0` to settle it." in unknown.output
    world.faults.cycle = None
    settled = alertx("restore", str(target), "--op-id", op_id, "--based-on", "0", "--yes")
    assert settled.exit_code == 0, settled.output
    assert "Restored 1 Request (Requests version 1): training. It's searched" in settled.output
    assert [r["name"] for r in listed()] == ["training"]
    assert [a.kind for a in world.alerts()] == ["requests_changed"]


def restore_file(tmp_path: Path, body: str) -> Path:
    target = tmp_path / "in.yaml"
    target.write_text(body)
    return target


@pytest.mark.parametrize(("body", "errors"), [
    (f"requests:\n- {json.dumps(GOOD)}\n- {{name: bad, mode: notify, candidates: []}}\n- {json.dumps(GOOD)}\n", [
        "requests[1]: Request 'bad' candidates must list 1 to 20 Candidates",
        "requests[2]: the name 'training' is listed twice",
    ]),
    (f"requests:\n- {json.dumps(GOOD)[:-1]}, \"hold_end\": {{\"kind\": \"deadline\", \"deadline\": 2027-01-31}}}}\n",
     ["The file is not an AleRTX export: requests[0] 'training': line 2: a YAML timestamp has no JSON form: quote it"]),
    ("requests:\n- &a [1]\n- *a\n", ["The file is not an AleRTX export: aliases (*name) aren't supported"]),
    ("- 1\n", ["The file is not an AleRTX export: the file must hold `requests: [...]`, then optionally "
               "`skipped: [...]`, and nothing else"]),
    ("requests:\n- !!python/object:os.system {}\n", None),
    ("requests:\n- {hours: .inf}\n", None),
    (f"requests:\n- {json.dumps(GOOD | {'mode': 'hold'})[:-1]}, \"tags\": {{\"team\": \"\\ud800\"}}}}\n",
     ["requests[0]: Request 'training' tags: keys and values must be valid Unicode (no lone surrogates)"]),
])
def test_restore_refuses_a_file_before_any_write_naming_every_problem(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path, body: str, errors: list[str] | None
) -> None:
    result = alertx("restore", str(restore_file(tmp_path, body)))
    assert result.exit_code == 2
    assert result.output.startswith("Error: Refused:\n")
    if errors is not None:
        assert result.output == "Error: Refused:\n" + "".join(f"  {e}\n" for e in errors)
    else:
        assert ("could not determine a constructor for the tag 'tag:yaml.org,2002:python/object:os.system'"
                in result.output or "'.inf' is not a JSON number" in result.output)
    assert settings_lambda.calls == []


def test_restore_onto_a_stack_with_requests_is_refused(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path
) -> None:
    add("--name", "kept", "--candidate", "g4dn.xlarge:1:us-east-1")

    result = alertx("restore", str(restore_file(tmp_path, f"requests:\n- {json.dumps(GOOD)}\n")), "--yes")

    assert result.exit_code == 2
    assert result.output == (
        "Error: Refused:\n  The stack alertx already lists 1 Request(s): restore works only onto a stack with no "
        "Requests.\n  Remove them with `alertx request rm` first, or restore into a fresh stack.\n"
    )
    assert [r["name"] for r in listed()] == ["kept"]


def test_restore_warns_per_name_an_earlier_generation_still_holds_and_asks_first(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add("--name", "training", "--mode", "hold", "--ends", "open", "--candidate", "g4dn.xlarge:1:us-east-1")
    world.run_cycle()
    [held] = world.reservations()
    assert alertx("request", "rm", "training", "--yes").exit_code == 0
    other = GOOD | {"name": "other"}
    target = restore_file(tmp_path, f"requests:\n- {json.dumps(GOOD)}\n- {json.dumps(other)}\n")
    warning = (f"Request 'training' removed earlier still holds {held['CapacityReservationId']} until released (open-ended); "
               "the restored Request searches separately and may make a second Hold.\n")

    # A pipe supplying both answers cannot confirm reuse of an earlier Hold.
    later = datetime.now(timezone.utc) + timedelta(minutes=5)
    settings_lambda.answer = lambda event, context: settings.handler(event, context, now=later)
    piped = CliRunner().invoke(main, ["restore", str(target)], input="y\ny\n")
    assert piped.exit_code == 2 and "Supply --yes" in piped.output
    assert listed() == []
    settings_lambda.answer = settings.handler
    monkeypatch.setattr(questions, "interactive", lambda: True)
    declined = CliRunner().invoke(main, ["restore", str(target)], input="y\nn\n")

    assert declined.exit_code == 1
    assert "Request 'training' was removed less than 123 seconds ago." in declined.output
    assert declined.output.endswith(warning + "Start separate searches? [y/N]: n\nAborted!\n")
    assert listed() == []
    confirmed = alertx("restore", str(target), "--yes")
    assert confirmed.exit_code == 0, confirmed.output
    assert warning + "Restored 2 Requests" in confirmed.output
    assert [r["name"] for r in listed()] == ["training", "other"]


def test_an_id_in_the_file_is_ignored_with_a_warning_and_each_request_gets_a_new_one(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path
) -> None:
    world.write_document({"requests": []})
    target = restore_file(tmp_path, f"requests:\n- {json.dumps(GOOD | {'id': 1})}\n")

    result = alertx("restore", str(target), "--yes")

    assert result.exit_code == 0, result.output
    assert ("WARNING: requests[0] 'training' carries an id (1): ignored, "
            "a restore gives each Request a new one.\n") in result.output
    assert listed() == [GOOD | {"id": 2}]


def test_restore_shows_a_summary_and_writes_nothing_if_declined(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path
) -> None:
    hold = GOOD | {"name": "big", "mode": "hold", "hold_end": {"kind": "duration", "hours": 8},
                   "candidates": [*GOOD["candidates"], GOOD["candidates"][0] | {"instance_type": "g5.xlarge"}]}
    target = restore_file(tmp_path, f"requests:\n- {json.dumps(GOOD)}\n- {json.dumps(hold)}\n")

    declined = CliRunner().invoke(main, ["restore", str(target)], input="n\n")

    assert declined.exit_code == 1
    assert declined.output == (
        "Restore 2 Requests to alertx:\n"
        "  training  notify  1. g4dn.xlarge × 1 us-east-1, any AZ\n"
        "  big  hold  holds 8h  open matching  1. g4dn.xlarge × 1 us-east-1, any AZ; 2. g5.xlarge × 1 us-east-1, any AZ\n"
        "Restore these Requests? [y/N]: n\nAborted!\n"
    )
    assert listed() == []


def test_export_then_restore_onto_an_empty_stack_gives_the_same_requests_but_ids(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path
) -> None:
    add("--name", "notify-any", "--candidate", "g4dn.xlarge:1:us-east-1")
    add("--name", "notify-scheduled", "--schedule", "MON,TUE,FRI 09:00-12:00,14:00-18:00 Europe/Berlin",
        "--candidate", "g5.xlarge:2:us-east-1:use1-az1,use1-az2", "--candidate", "g6.xlarge:1:us-west-2")
    add("--name", "hold-hours", "--mode", "hold", "--ends", "8h", "--matching", "targeted", "--partial",
        "--candidate", "p4d.24xlarge:4:us-east-1", "--candidate", "p5.48xlarge:2:us-east-1:use1-az2")
    add("--name", "hold-deadline", "--mode", "hold", "--ends", "2099-01-31T18:00:00Z", "--matching", "open",
        "--candidate", "g5.12xlarge:1:us-east-1")
    from harness import capacity_group

    capacity_group("pool")
    spare = capacity_group("spare")
    add("--name", "hold-open", "--mode", "hold", "--ends", "open", "--candidate", "g6.12xlarge:1:us-east-1",
        "--tag", "karpenter.sh/pool=gpu", "--tag", "Cost Center=42", "--tag", "note=", "--group", "pool", "--group", spare)
    before = listed()
    assert {r["mode"] for r in before} == {"notify", "hold"}
    assert before[-1]["tags"] == {"karpenter.sh/pool": "gpu", "Cost Center": "42", "note": ""}
    assert before[-1]["groups"] == ["pool", spare]
    assert {r.get("hold_end", {}).get("kind") for r in before} == {None, "duration", "deadline", "open"}
    raw_before = settings.handler({"api": 1, "op": "ls", "op_id": str(uuid.uuid4()), "raw": True}, None)["texts"]
    target = tmp_path / "out.yaml"
    assert alertx("export", str(target)).exit_code == 0
    for request in before:
        assert alertx("request", "rm", request["name"], "--yes").exit_code == 0

    restored = alertx("restore", str(target), "--yes")

    assert restored.exit_code == 0, restored.output
    after = listed()
    assert [r["id"] for r in after] == [11] * 5
    assert [{k: v for k, v in r.items() if k != "id"} for r in after] == [
        {k: v for k, v in r.items() if k != "id"} for r in before]
    assert [validate_request(r) for r in after] == [validate_request(r | {"id": 11}) for r in before]
    raw_after = settings.handler({"api": 1, "op": "ls", "op_id": str(uuid.uuid4()), "raw": True}, None)["texts"]
    assert [json.loads(t) | {"id": 0} for t in raw_after] == [json.loads(t) | {"id": 0} for t in raw_before]


@pytest.mark.parametrize(("body", "error"), [
    (f"requests: [{{name: broken}}]\nrequests:\n- {json.dumps(GOOD)}\n",
     "line 2: the key 'requests' is repeated"),
    (f"requests:\n- {json.dumps(GOOD)[:-1]}, \"name\": \"other\"}}\n",
     "requests[0] 'training': line 2: the key 'name' is repeated"),
])
def test_a_repeated_key_is_refused_naming_its_line_and_request(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path, body: str, error: str
) -> None:
    result = alertx("restore", str(restore_file(tmp_path, body)), "--yes")

    assert result.exit_code == 2
    assert result.output == f"Error: Refused:\n  The file is not an AleRTX export: {error}\n"
    assert settings_lambda.calls == []


@pytest.mark.parametrize("value", ["010", "0o17", "0x1F", "1:30", "+0b1", "-0x_1f", "0_17", "190:20:30", "yes", "No", "ON", "off", "y", "N"])
def test_a_yaml_1_1_form_that_would_retype_a_value_is_refused(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path, value: str
) -> None:
    body = f"requests:\n- {json.dumps(GOOD)[:-1]}, \"extra\": {value}}}\n"

    result = alertx("restore", str(restore_file(tmp_path, body)), "--yes")

    assert result.exit_code == 2
    assert result.output == (f"Error: Refused:\n  The file is not an AleRTX export: requests[0] 'training': line 2: "
                             f"{value!r} is ambiguous in YAML: write a decimal number, true or false, or quote it\n")
    assert settings_lambda.calls == []


@pytest.mark.parametrize("name", ["0backup", "0ops", "0xray", "0b2", "0o8", "0x"])
def test_a_plain_name_that_only_starts_like_a_yaml_1_1_int_restores_as_a_string(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path, name: str
) -> None:
    world.write_document({"requests": []})
    body = f"requests:\n- {{name: {name}, mode: notify, candidates: {json.dumps(GOOD['candidates'])}}}\n"

    result = alertx("restore", str(restore_file(tmp_path, body)), "--yes")

    assert result.exit_code == 0, result.output
    assert [r["name"] for r in listed()] == [name]


def test_a_genuine_null_round_trips_as_bare_null(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path
) -> None:
    world.write_document({"requests": [GOOD | {"search_schedule": None}]})
    target = tmp_path / "out.yaml"
    assert alertx("export", str(target)).exit_code == 0
    assert "search_schedule: null\n" in target.read_text()
    world.write_document({"requests": []})

    result = alertx("restore", str(target), "--yes")

    assert result.exit_code == 0, result.output
    texts = settings.handler({"api": 1, "op": "ls", "op_id": str(uuid.uuid4()), "raw": True}, None)["texts"]
    assert [json.loads(t) for t in texts] == [GOOD | {"search_schedule": None, "id": 3}]


@pytest.mark.parametrize("spelling", ["~", "Null", "NULL", ""])
def test_a_null_spelled_other_than_bare_null_is_refused_naming_its_line_and_request(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path, spelling: str
) -> None:
    body = f"requests:\n- name: training\n  mode: notify\n  search_schedule: {spelling}\n  candidates: {json.dumps(GOOD['candidates'])}\n"

    result = alertx("restore", str(restore_file(tmp_path, body)), "--yes")

    assert result.exit_code == 2
    assert result.output == (f"Error: Refused:\n  The file is not an AleRTX export: requests[0] 'training': line 4: "
                             f"{spelling!r} is ambiguous in YAML: write null, or quote it\n")
    assert settings_lambda.calls == []


@pytest.mark.parametrize(("body", "error"), [
    (f"!unknown\nrequests:\n- {json.dumps(GOOD)}\n", "line 1: the file must be a plain mapping, not tagged '!unknown'"),
    (f"!!set\nrequests:\n- {json.dumps(GOOD)}\n", "line 1: the file must be a plain mapping, not tagged 'tag:yaml.org,2002:set'"),
    (f"requests: !unknown\n- {json.dumps(GOOD)}\n", "line 1: requests must be a plain sequence, not tagged '!unknown'"),
    (f"requests: !unexpected [{json.dumps(GOOD)}]\n", "line 1: requests must be a plain sequence, not tagged '!unexpected'"),
])
def test_a_tag_on_the_file_or_its_requests_is_refused_with_its_line(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path, body: str, error: str
) -> None:
    result = alertx("restore", str(restore_file(tmp_path, body)), "--yes")

    assert result.exit_code == 2
    assert result.output == f"Error: Refused:\n  The file is not an AleRTX export: {error}\n"
    assert settings_lambda.calls == []


@pytest.mark.parametrize(("body", "error"), [
    (f"requests:\n- {json.dumps(GOOD | {'mode': 'X'}).replace('"X"', '!!bool maybe')}\n",
     "requests[0] 'training': line 2: 'maybe' can't be read as tag:yaml.org,2002:bool"),
    (f"requests:\n- {json.dumps(GOOD | {'mode': 'X'}).replace('"X"', '!!str [wrong]')}\n",
     "requests[0] 'training': line 2: a sequence can't be read as tag:yaml.org,2002:str"),
    (f"requests:\n- {json.dumps(GOOD)[:-1]}, \"extra\": !!int {{}}}}\n",
     "requests[0] 'training': line 2: a mapping can't be read as tag:yaml.org,2002:int"),
    (f"? [a]\n: 1\nrequests:\n- {json.dumps(GOOD)}\n", "line 1: a key must be a string, not a sequence"),
    (f"requests:\n- {json.dumps(GOOD)[:-1]}, [a]: 1}}\n",
     "requests[0] 'training': line 2: a key must be a string, not a sequence"),
])
def test_a_value_its_tag_cant_construct_or_a_key_that_cant_be_one_is_refused_with_its_line(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path, body: str, error: str
) -> None:
    result = alertx("restore", str(restore_file(tmp_path, body)), "--yes")

    assert result.exit_code == 2
    assert result.output == f"Error: Refused:\n  The file is not an AleRTX export: {error}\n"
    assert settings_lambda.calls == []


def test_quoted_forms_true_false_and_decimal_ints_still_read(world: World, settings_lambda: SettingsLambda) -> None:
    assert backup.read("requests:\n- {a: '010', b: 'yes', c: true, d: False, e: 0, f: -12, g: 1_000}\n") == [
        {"a": "010", "b": "yes", "c": True, "d": False, "e": 0, "f": -12, "g": 1000}]


def test_export_quotes_every_string_the_strict_reader_would_refuse_plain(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path
) -> None:
    words = ["y", "N", "on", "0o17", "010", "0x1F", "1:30", "+0b1"]
    world.write_document({"requests": [{"name": "odd", "extra": words}, GOOD]})
    target = tmp_path / "out.yaml"

    result = alertx("export", str(target))

    assert result.exit_code == 0, result.output
    assert backup.load(target.read_text())["skipped"][0]["request"]["extra"] == words


G5 = [GOOD["candidates"][0] | {"instance_type": "g5.xlarge"}]
"""A skipped entry's Candidate: no Create may ever be for it."""
HOLD_ID_0 = {"name": "zero", "mode": "hold", "hold_end": {"kind": "open"}, "id": 0,
             "candidates": [{"instance_type": "g5.xlarge", "instance_count": 1, "region": "us-east-1", "partial": False}]}


@pytest.mark.parametrize(("document", "skipped", "restored"), [
    ([HOLD_ID_0, GOOD], [(HOLD_ID_0, ["Request 'zero' id must be a positive integer"])], ["training"]),
    ([HOLD_ID_0 | {"name": "odd", "id": 1, "color": "red"}, GOOD],
     [(HOLD_ID_0 | {"name": "odd", "id": 1, "color": "red"}, ["Request 'odd' color: unknown field"])], ["training"]),
    ([GOOD | {"name": "good", "candidates": G5}, GOOD, HOLD_ID_0 | {"name": "good", "id": 1}],
     [(GOOD | {"name": "good", "candidates": G5}, ["Request 'good' name is duplicated in the document"]),
      (HOLD_ID_0 | {"name": "good", "id": 1}, ["Request 'good' name is duplicated in the document"])], ["training"]),
])
def test_a_request_the_cycle_skips_is_exported_under_skipped_and_never_restored(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path,
    document: list[Any], skipped: list[tuple[Any, list[str]]], restored: list[str],
) -> None:
    world.write_document({"requests": document})
    target = tmp_path / "out.yaml"

    exported = alertx("export", str(target))

    assert exported.exit_code == 0, exported.output
    names = [entry["name"] for entry, _ in skipped]
    assert "".join(f"WARNING: Request '{n}' is skipped by the Cycle: written under `skipped:`, not restored.\n"
                   for n in names) in exported.output
    text = target.read_text()
    assert f"# {len(skipped)} Request(s) under `skipped:` are not restored.\n" in text
    assert backup.load(text) == {"requests": [GOOD], "skipped": [{"request": e, "reasons": r} for e, r in skipped]}
    world.write_document({"requests": []})
    result = alertx("restore", str(target), "--yes")
    assert result.exit_code == 0, result.output
    assert "".join(f"WARNING: skipped[{i}] '{n}' is not restored: the Cycle skipped it.\n"
                   for i, n in enumerate(names)) in result.output
    assert [r["name"] for r in listed()] == restored
    world.run_cycle()
    assert {c.params["InstanceType"] for c in world.ec2_calls_of("CreateCapacityReservation")} == {"g4dn.xlarge"}


@pytest.mark.parametrize("document", [[], [GOOD]])
def test_export_against_a_settings_lambda_from_before_export_says_to_deploy(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path, document: list[Any]
) -> None:
    world.write_document({"requests": document})
    settings_lambda.answer = lambda event, context: settings.handler(
        {k: v for k, v in event.items() if k != "raw"}, context)  # as before the restore receipt: raw unknown

    result = alertx("export", str(tmp_path / "out.yaml"))

    assert result.exit_code == 1
    assert result.output == "Error: This stack's settings Lambda predates `alertx export`; run `alertx deploy` first.\n"
    assert not (tmp_path / "out.yaml").exists()


@pytest.mark.parametrize(("extra", "error"), [
    ("2026-02-31", "requests[0] 'training': line 2: a YAML timestamp has no JSON form: quote it"),
    ("2026-02-01", "requests[0] 'training': line 2: a YAML timestamp has no JSON form: quote it"),
    ("!!binary aGk=", "requests[0] 'training': line 2: a YAML binary has no JSON form: quote it"),
    ("!!set {a: null}", "requests[0] 'training': line 2: a YAML set has no JSON form: quote it"),
])
def test_a_value_yaml_cant_make_or_json_cant_hold_is_refused_naming_the_request(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path, extra: str, error: str
) -> None:
    body = f"requests:\n- {json.dumps(GOOD)[:-1]}, \"extra\": {extra}}}\n"

    result = alertx("restore", str(restore_file(tmp_path, body)), "--yes")

    assert result.exit_code == 2
    assert result.output == f"Error: Refused:\n  The file is not an AleRTX export: {error}\n"
    assert settings_lambda.calls == []


def test_restore_names_each_name_an_earlier_generation_still_has_holds_or_pending_work_for(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add("--name", "training", "--mode", "hold", "--ends", "open", "--candidate", "g4dn.xlarge:1:us-east-1")
    world.run_cycle()
    [held] = world.reservations()
    add("--name", "train", "--candidate", "g5.xlarge:1:us-east-1")
    world.faults.error("Publish", "AccessDenied", cycles=[1])  # train's available email: still pending
    world.run_cycle()
    assert alertx("request", "rm", "training", "--yes").exit_code == 0
    assert alertx("request", "rm", "train", "--yes").exit_code == 0
    files = [GOOD | {"name": n} for n in ("train", "other", "training")]
    target = restore_file(tmp_path, "requests:\n" + "".join(f"- {json.dumps(r)}\n" for r in files))

    monkeypatch.setattr(questions, "interactive", lambda: True)
    declined = CliRunner().invoke(main, ["restore", str(target)], input="y\nn\n")

    for name in ("train", "training"):
        assert f"Request {name!r} was removed less than 123 seconds ago." in declined.output
    assert declined.output.endswith(
        f"Request 'training' removed earlier still holds {held['CapacityReservationId']} until released (open-ended); "
        "the restored Request searches separately and may make a second Hold.\n"
        "An earlier Request named 'train' still has pending work.\n"
        "Start separate searches? [y/N]: n\nAborted!\n")
    assert listed() == []


def test_an_empty_export_restores_onto_an_empty_stack_as_nothing_to_restore(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path
) -> None:
    world.write_document({"requests": []})
    target = tmp_path / "out.yaml"
    assert alertx("export", str(target)).exit_code == 0
    settings_lambda.calls.clear()

    result = alertx("restore", str(target), "--yes")

    assert result.exit_code == 0, result.output
    assert result.output == "Nothing to restore: the file lists no Requests, and alertx lists none.\n"
    assert [json.loads(c["Payload"])["op"] for c in settings_lambda.calls] == ["ls"]
    assert listed() == []


def test_an_empty_export_onto_a_stack_with_requests_is_still_refused(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path
) -> None:
    add("--name", "training", "--candidate", "g4dn.xlarge:1:us-east-1")

    result = alertx("restore", str(restore_file(tmp_path, "requests: []\n")), "--yes")

    assert result.exit_code == 2
    assert "already lists 1 Request(s)" in result.output


@pytest.mark.parametrize(("flags", "error"), [
    (["--op-id", "4b0d6c1e-8f0a-4d3e-9a51-2f6c7d8e9f01"], "--op-id resends an earlier restore: give its --based-on too."),
    (["--based-on", "0"], "--based-on resends an earlier restore: give its --op-id too."),
])
def test_a_resend_needs_both_its_op_id_and_its_basis(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path, flags: list[str], error: str
) -> None:
    target = restore_file(tmp_path, f"requests:\n- {json.dumps(GOOD)}\n")

    result = alertx("restore", str(target), "--yes", *flags)

    assert result.exit_code == 2
    assert result.output.endswith(f"Error: {error}\n")
    assert settings_lambda.calls == []


@pytest.mark.parametrize("tagged", [
    "!!python/object:os.system {}", "!!python/object/apply:os.system [echo]", "!!python/name:os.system ''",
    "!!python/tuple [1]", "!!python/module:os ''", "!<tag:example.com,2026:x> 1",
])
def test_a_python_or_unknown_tag_is_refused_before_any_write(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path, tagged: str
) -> None:
    result = alertx("restore", str(restore_file(tmp_path, f"requests:\n- {tagged}\n")), "--yes")

    assert result.exit_code == 2
    assert "could not determine a constructor for the tag" in result.output
    assert settings_lambda.calls == []


def test_an_alias_bomb_is_refused_at_its_first_alias_before_any_write(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path
) -> None:
    levels = ["a0: &a0 [lol]"] + [f"a{i}: &a{i} [{', '.join([f'*a{i - 1}'] * 9)}]" for i in range(1, 10)]
    body = "requests:\n- {" + ", ".join(levels) + "}\n"

    result = alertx("restore", str(restore_file(tmp_path, body)), "--yes")

    assert result.exit_code == 2
    assert result.output == "Error: Refused:\n  The file is not an AleRTX export: aliases (*name) aren't supported\n"
    assert settings_lambda.calls == []


@pytest.mark.parametrize(("size", "refused"), [(5_000_000, False), (5_000_001, True)])
def test_a_file_over_5_mb_is_refused_before_it_is_parsed(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path, size: int, refused: bool
) -> None:
    world.write_document({"requests": []})
    body = f"requests:\n- {json.dumps(GOOD)}\n"
    target = restore_file(tmp_path, body + "#" * (size - len(body) - 1) + "\n")

    result = alertx("restore", str(target), "--yes")

    if refused:
        assert result.exit_code == 2
        assert result.output == f"Error: Refused:\n  {target} is over 5 MB: no Requests document is that large.\n"
        assert settings_lambda.calls == []
    else:
        assert result.exit_code == 0, result.output
        assert [r["name"] for r in listed()] == ["training"]


def exported_with(path: Path, **options: Any) -> backup.Exported:
    found, alias = deployed(boto3.Session(), None)
    document = invoke(boto3.Session(), found, alias, "ls", raw=True)
    return backup.export(document["texts"], stack=found, version=document["version"], path=path, **options)


def legacy(index: int) -> dict[str, Any]:
    """A skipped entry with 80 reasons, each naming its 64-character name."""
    return {"name": f"{index:03}" + "x" * 61, "mode": "notify", "candidates": [{}] * 20}


def test_an_export_of_many_skipped_entries_keeps_five_reasons_each_and_restores_its_valid_request(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path
) -> None:
    world.write_document({"requests": [*map(legacy, range(850)), GOOD]})
    target = tmp_path / "out.yaml"

    exported = alertx("export", str(target))

    assert exported.exit_code == 0, exported.output
    assert target.stat().st_size <= backup.MAX_FILE
    first = backup.load(target.read_text())["skipped"][0]["reasons"]
    assert first == [f"Request '000{'x' * 61}' candidates[0].instance_type must be an EC2 instance type",
                     f"Request '000{'x' * 61}' candidates[0].instance_count must be a positive integer",
                     f"Request '000{'x' * 61}' candidates[0].partial must be a boolean",
                     f"Request '000{'x' * 61}' candidates[0].region must be an AWS region name",
                     f"Request '000{'x' * 61}' candidates[1].instance_type must be an EC2 instance type",
                     "… and 75 more"]
    world.write_document({"requests": []})
    restored = alertx("restore", str(target), "--yes")
    assert restored.exit_code == 0, restored.output
    assert [r["name"] for r in listed()] == ["training"]


def test_an_export_larger_than_restore_reads_is_refused_and_the_earlier_file_kept(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path
) -> None:
    nested: Any = [1] * 26_000
    for _ in range(100):  # each level indents every 1 by two more spaces
        nested = [nested]
    world.write_document({"requests": [GOOD | {"name": "deep", "extra": nested}, GOOD]})
    folder = tmp_path / "exports"
    folder.mkdir()
    target = folder / "out.yaml"
    target.write_bytes(b"# my earlier backup\nrequests: []\n")

    result = alertx("export", str(target), "--force")

    assert result.exit_code == 1
    assert result.output.startswith("Error: The export would be ")
    assert result.output.endswith(" MB; restore reads at most 5 MB: nothing was exported.\n")
    assert target.read_bytes() == b"# my earlier backup\nrequests: []\n"
    assert [p.name for p in folder.iterdir()] == ["out.yaml"]


def test_teardown_can_leave_requests_out_of_the_export_and_the_header_names_them(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path
) -> None:
    for name in ("training", "kept", "second"):
        add("--name", name, "--candidate", "g4dn.xlarge:1:us-east-1")
    target = tmp_path / "out.yaml"

    done = exported_with(target, exclude={"kept~2", "second~3", "training", "absent"})  # by owner key

    assert (done.count, done.excluded) == (1, ["kept", "second"])
    text = target.read_text()
    assert "# 2 Request(s) left out of this export: 'kept', 'second'\n" in text
    assert [r["name"] for r in yaml.safe_load(text)["requests"]] == ["training"]


def test_an_export_whose_write_fails_leaves_no_file_behind(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add("--name", "training", "--candidate", "g4dn.xlarge:1:us-east-1")
    folder = tmp_path / "exports"
    folder.mkdir()
    (folder / "out.yaml").write_text("mine\n")

    def disk_full(fd: int) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("os.fsync", disk_full)
    result = alertx("export", str(folder / "out.yaml"), "--force")

    assert result.exit_code == 1
    assert "Could not write" in result.output and "No space left on device" in result.output
    assert [p.name for p in folder.iterdir()] == ["out.yaml"]
    assert (folder / "out.yaml").read_text() == "mine\n"


def test_an_export_that_does_not_read_back_from_disk_is_refused_and_removed(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    add("--name", "training", "--candidate", "g4dn.xlarge:1:us-east-1")
    real = os.fsync

    def lost_tail(fd: int) -> None:  # the disk kept only the header
        os.ftruncate(fd, 40)
        real(fd)

    folder = tmp_path / "exports"
    folder.mkdir()
    monkeypatch.setattr("os.fsync", lost_tail)
    result = alertx("export", str(folder / "out.yaml"))

    assert result.exit_code == 1
    assert f"{(folder / 'out.yaml').resolve()} did not read back as the bytes written" in result.output
    assert list(folder.iterdir()) == []


def test_reference_snapshot_survives_export_removal_restore_and_listing(
    world: World, settings_lambda: SettingsLambda, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness import guard_reference

    ref = "cr-0123456789abcdef0"
    guard_reference(ref, monkeypatch)
    # CLI operations open their own sessions. Exercise the guard through one of them.
    with pytest.raises(AssertionError, match="CancelCapacityReservation targeted reference"):
        boto3.Session().client("ec2").cancel_capacity_reservation(CapacityReservationId=ref)
    with pytest.raises(AssertionError, match="GroupResources targeted reference"):
        boto3.Session().client("resource-groups").group_resources(
            Group="training", ResourceArns=[f"arn:aws:ec2:us-east-1:123456789012:capacity-reservation/{ref}"]
        )
    candidate = GOOD["candidates"][0] | dict(
        like=ref,
        platform="Windows",
        tenancy="dedicated",
        placement_group_arn="arn:aws:ec2:us-east-1:123456789012:placement-group/train",
        tags={"team": "gpu"},
    )
    world.write_document({"requests": [GOOD | {"candidates": [candidate]}]})
    target = tmp_path / "copy.yaml"
    assert listed()[0]["candidates"] == [candidate]
    assert alertx("export", str(target)).exit_code == 0
    assert alertx("request", "rm", GOOD["name"], "--yes").exit_code == 0
    result = alertx("restore", str(target), "--yes")
    assert result.exit_code == 0, result.output
    assert listed()[0]['candidates'] == [candidate]
