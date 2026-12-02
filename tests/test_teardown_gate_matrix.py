"""The gate's fault matrix (ADR 0015): faults between each destructive call's proof and the call,
for the destroy (between its deploy-lock acquisition and the fake Terraform apply), Cancel and
DeleteTags, the fence and restore writes, and the state's cleanup (version deletes, DeleteBucket)."""

import io
import json
import shlex
import time
from collections import Counter
from collections.abc import Callable, Sequence
from itertools import groupby
from pathlib import Path
from typing import Any

import boto3
import jmespath
import pytest
from botocore.exceptions import ClientError
from botocore.exceptions import EndpointConnectionError
from click.testing import CliRunner, Result
from test_release_cli import holding
from test_request_cli import settings_lambda  # noqa: F401 (fixture)
from test_teardown import interrupted_export_with_kept_hold
from test_teardown import Deployed, cancel, delete_versions, deployed, died, document, inspect_line, intent, kept_lines, tagged, teardown  # noqa: F401 (fixtures)

from alertx.cli import backup, main
from alertx.cli.teardown import TeardownDeps, TeardownReads


class Window:
    def __init__(self, stack: Deployed, event: Callable[[str, str], None]) -> None:
        self.stack, self.event = stack, event
        self.active = False
        self.version = False
        self.events: list[tuple[str, str]] = []
        self.applies = sum(c.startswith("apply ") for c in stack.terraform_calls())

    def record(self, when: str, operation: str, params: dict[str, Any]) -> None:
        if not self.active or sum(c.startswith("apply ") for c in self.stack.terraform_calls()) > self.applies:
            return
        kind = operation
        if operation == "ec2.DescribeCapacityReservations":
            kind += "/" + (params["Filters"][0]["Name"] if "Filters" in params else "id")
        elif operation == "dynamodb.DescribeTable" or params.get("TableName") == "alertx-state":
            kind += "/" + params["TableName"]
        elif operation in ("dynamodb.GetItem", "dynamodb.Scan"):
            # The same history is read for exclusions, then again after table identity checks.
            kind += "/version" if self.version else "/left-out"
            if "ExclusiveStartKey" in params:
                kind += "/next-page"
        elif "FunctionName" in params:
            kind += "/" + params["FunctionName"]
        elif "Key" in params:
            kind += "/" + str(params["Key"])
        self.events.append((when, kind))
        self.event(when, kind)
        if operation == "dynamodb.DescribeTable":
            self.version = True

    def before(self, operation: str, params: dict[str, Any]) -> None:
        if operation == "s3.DeleteObject" and params["Key"] == "alertx/deploy.lock":
            self.active = False
        self.record("before", operation, params)

    def after(self, operation: str, params: dict[str, Any], outcome: Any) -> None:
        self.record("after", operation, params)
        if operation == "s3.PutObject" and params["Key"] == "alertx/deploy.lock" and not isinstance(outcome, Exception):
            self.active = True

    def before_export(self, path: Path) -> None:
        self.record("before", "file.ExportDigest", {})

    def after_export(self, path: Path, outcome: Any) -> None:
        self.record("after", "file.ExportDigest", {})

    def invoke(self, *flags: str, answers: str | None = None) -> Result:
        deps = TeardownDeps(self.stack.clock, lambda session, region: TeardownReads(session, region, self))
        return CliRunner().invoke(main, ["teardown", "--yes", "--delete-all", *flags], obj=deps, input=answers)


# ADR 0015 destroy rules, in observation order for an inventory with a Probe intent.
# Regional scans and paginated reads can repeat consecutively. A digest is always a single read.
BEFORE = {
    # Fence: schedule and both functions.
    "scheduler.GetSchedule": "schedule",
    "lambda.GetFunctionConfiguration/alertx-cycle": "fence",
    "lambda.GetFunctionConcurrency/alertx-cycle": "fence",
    "lambda.GetFunctionConfiguration/alertx-settings": "settings-fence",
    "lambda.GetFunctionConcurrency/alertx-settings": "settings-fence",
    # Inventory and the Requests left out of the export.
    "dynamodb.Scan/alertx-state": "reservation",
    "ec2.DescribeRegions": "reservation",
    "ec2.DescribeCapacityReservations/tag:alertx:stack": "reservation",
    "ec2.DescribeCapacityReservations/tag:alertx:client-token": "left-out",
    "ec2.DescribeCapacityReservations/id": "left-out",
    "ec2.GetGroupsForCapacityReservation": "left-out",
    "dynamodb.GetItem/left-out": "left-out",
    "dynamodb.Scan/left-out": "lock",
    "dynamodb.Scan/left-out/next-page": "lock",
    # Lock ownership, then the identities of both tables.
    "s3.GetObject/alertx/teardown.lock": "lock",
    "dynamodb.DescribeTable/alertx-state": "table",
    "dynamodb.DescribeTable/alertx-config": "version",
    # Current Requests and history, then the local digest.
    "dynamodb.GetItem/version": "version",
    "dynamodb.Scan/version": "history",
    "dynamodb.Scan/version/next-page": "delete-export",
    "file.ExportDigest": "alter-export",
}
TOKEN = "ec2.DescribeCapacityReservations/tag:alertx:client-token"
EXPECTED = [read for kind in BEFORE for read in ((kind, "scheduler.GetSchedule", kind) if kind == TOKEN else (kind,))]
AFTER = [
    ("lambda.GetFunctionConcurrency/alertx-settings", "late-fence"),
    ("ec2.DescribeCapacityReservations/tag:alertx:stack", "left-out"),  # after the first region
    ("ec2.DescribeCapacityReservations/tag:alertx:stack", "late-reservation"),  # after the last region
    (TOKEN, "left-out"),  # before the schedule is read again
    ("s3.GetObject/alertx/teardown.lock", "late-lock"),
    ("dynamodb.DescribeTable/alertx-state", "late-table"),
    ("dynamodb.Scan/left-out/next-page", "lock"),  # before another continuation page
    ("dynamodb.Scan/version", "delete-export"),  # unpaginated history ends here
    ("dynamodb.Scan/version", "late-version"),  # one page in this scenario
    ("dynamodb.Scan/version/next-page", "alter-export"),  # after the first continuation page
    ("file.ExportDigest", "operator-owned-export"),
]
ROWS = [(read, fact, when, run) for when, cells in (("before", BEFORE.items()), ("after", AFTER))
        for read, fact in cells for run in ("fresh", "resumed")]
ROWS += [(read, "version-gone", "before", "fresh") for read in (
    "dynamodb.GetItem/left-out", "dynamodb.GetItem/version", "dynamodb.Scan/version", "file.ExportDigest")]
ROWS += [(f"dynamodb.DescribeTable/{name}", "table-gone", "before", run)
         for name in ("alertx-config", "alertx-state") for run in ("fresh", "resumed")]
ROWS += [("ec2.DescribeCapacityReservations/tag:alertx:stack", "late-reservation-failed-apply", "after", "fresh")]
ROWS += [("scheduler.GetSchedule", "schedule", "before", "died"), ("file.ExportDigest", "alter-export", "before", "died")]

FULL = pytest.mark.matrix_full
"""A row the local full check and a release tag run, but not CI on a PR or main."""


def outcome(row: tuple[str, str, str, str]) -> tuple[str, ...]:
    """What test_destroy_fault asserts a row ends in: its fact (each refusal message, containment or
    accepted change), with the table where the refusal names it, and the history fallback (the
    digest row of version-gone, whose export notes the missing current document) on its own."""
    read, fact, _, _ = row
    if fact == "table-gone":
        return fact, read.split("/")[-1]
    if fact == "version-gone":
        return fact, "history" if read == "file.ExportDigest" else "current"
    return (fact,)


def sentinel(index: int, rows: list[Any] | None = None, key: Callable[[Any], tuple[str, ...]] | None = None,
             allowed: Sequence[Any] = (), every_late: bool = True) -> bool:
    """Whether every PR runs ``rows[index]`` (ROWS by default): the first row of each outcome
    (``key``, ``outcome`` by default: each refusal message, containment and accepted change, so
    each gate check and fact class), the first of each run (fresh, resumed, died) unless an
    ``allowed`` row of that run stands in for it, each ``allowed`` row, and every row whose fact
    is late- (the containment rows: drift after the gate's last read, which the call or the
    destroy then contains or stops at); with ``every_late`` false, a late- row only as the first
    of its outcome. One row per outcome, not per read boundary: the other reads of a check, and
    the resumed variants of each check, are ``FULL``, and run on release tags and in the local
    full check."""
    rows, key = rows or ROWS, key or outcome
    row = rows[index]
    earlier = rows[:index]
    return (row in allowed or (every_late and row[1].startswith("late-")) or all(key(e) != key(row) for e in earlier)
            or all(e[3] != row[3] for e in [*earlier, *allowed]))


REAL_WAITS = ("table", "late-table", "table-gone")
"""Facts whose rows delete a table and wait, in real time, for the emulator to let its name go."""
DESTROY_FAULTS = [pytest.param(*row, marks=(() if sentinel(i) else (FULL,)) + (
    (pytest.mark.real_waits,) if row[1] in REAL_WAITS else ())) for i, row in enumerate(ROWS)]


GATE_CHECKS = {"schedule", "fence", "settings-fence", "reservation", "left-out", "lock", "table", "table-gone",
               "version", "version-gone", "history", "delete-export", "alter-export", "operator-owned-export"}
"""Each check of the evidence before the destroy (ADR 0015), named by the fact a row changes."""
FACT_CLASSES = {"refused before the destroy", "contained after the destroy", "stops after the destroy", "gone",
                "the operator's export"}
"""How a row's change ends: what test_destroy_fault asserts of it."""


def check_kind(fact: str) -> str:
    """The gate check a fact exercises: a late- fact changes its evidence after the gate's last read."""
    return fact.removeprefix("late-").removesuffix("-failed-apply")


def fact_class(fact: str) -> str:
    if fact in ("version-gone", "table-gone"):
        return "gone"
    if fact == "operator-owned-export":
        return "the operator's export"
    if fact in ("late-lock", "late-reservation-failed-apply"):
        return "stops after the destroy"
    return "contained after the destroy" if fact.startswith("late-") else "refused before the destroy"


def test_every_pull_request_runs_a_row_of_each_gate_check_and_fact_class() -> None:
    assert [tuple(param.values) for param in DESTROY_FAULTS] == ROWS
    every = ROWS
    on_prs = [row for row, param in zip(ROWS, DESTROY_FAULTS) if FULL not in param.marks]
    assert {outcome(row) for row in on_prs} == {outcome(row) for row in every}
    # The key set itself, not only the rule: a key collapsed to the fact alone drops these rows.
    assert len({outcome(row) for row in every}) == 22
    assert {("table-gone", "alertx-state"), ("version-gone", "history")} <= {outcome(row) for row in on_prs}
    # Each outcome's first row (fresh where it has one) runs on PRs, not a resumed stand-in.
    firsts = {outcome(row): row for row in reversed(every)}
    assert [row for row in firsts.values() if row not in on_prs] == []
    assert {check_kind(fact) for _, fact, _, _ in every} == GATE_CHECKS
    assert {fact_class(fact) for _, fact, _, _ in every} == FACT_CLASSES
    assert {check_kind(fact) for _, fact, _, _ in on_prs} == GATE_CHECKS
    assert {fact_class(fact) for _, fact, _, _ in on_prs} == FACT_CLASSES
    assert {run for *_, run in on_prs} == {"fresh", "resumed", "died"}
    # A refusal on a resumed run, not only on one that died (its lock force-unlocked).
    assert ("refused before the destroy", "resumed") in {(fact_class(fact), run) for _, fact, _, run in on_prs}
    assert [row for row in every if row[1].startswith("late-")] == [row for row in on_prs if row[1].startswith("late-")]
    assert len(on_prs) < len(every)  # the rest run in the full check and on release tags

    # Cancel and DeleteTags, and the fence and restore writes: the same rules over their own windows.
    assert [tuple(param.values) for param in CALL_FAULTS] == CALL_ROWS
    calls_on_prs = [row for row, param in zip(CALL_ROWS, CALL_FAULTS) if FULL not in param.marks]
    assert {call_outcome(row) for row in CALL_ROWS} == {call_outcome(row) for row in calls_on_prs} == CALL_OUTCOMES
    assert len({outcome(row) for row in every} | {call_outcome(row) for row in CALL_ROWS}) == 47
    call_firsts = {call_outcome(row): row for row in reversed(CALL_ROWS)}
    assert [row for row in call_firsts.values() if row not in calls_on_prs] == []
    assert {(mutation, run) for *_, run, mutation in calls_on_prs} == set(CALL_READS)
    assert ("cancel", "resumed") in {(mutation, run) for _, fact, _, run, mutation in calls_on_prs
                                     if not fact.startswith("late-")}
    assert set(SEMANTIC) <= set(calls_on_prs)
    # Each late outcome and each containment sentence, once: the resumed twins are FULL.
    late = {call_outcome(row) for row in CALL_ROWS if row[1].startswith("late-")}
    late_on_prs = [call_outcome(row) for row in calls_on_prs if row[1].startswith("late-")]
    assert sorted(late_on_prs) == sorted(late) == sorted(CONTAINMENT)
    assert {CONTAINMENT[key] for key in late_on_prs} == set(CONTAINMENT.values())
    # Each late Cancel and Handover key's PR row is the fresh run's; its resumed twin is FULL.
    calls_full = [row for row in CALL_ROWS if row not in calls_on_prs]
    reservation_late = [key for key in CONTAINMENT if key[0] in ("cancel", "handover")]
    assert len(reservation_late) == 9
    for mutation, fact in reservation_late:
        assert (f"{SETTLED}#2", fact, "after", "fresh", mutation) in calls_on_prs
        assert (f"{SETTLED}#2", fact, "after", "resumed", mutation) in calls_full
    assert len(calls_on_prs) < len(CALL_ROWS)

    # The state's cleanup: the same rules over its window.
    assert [tuple(param.values) for param in CLEANUP_FAULTS] == CLEANUP_ROWS
    tier = [row for row, param in zip(CLEANUP_ROWS, CLEANUP_FAULTS) if FULL not in param.marks]
    assert {cleanup_outcome(row) for row in CLEANUP_ROWS} == {cleanup_outcome(row) for row in tier} == CLEANUP_OUTCOMES
    assert [row for row in {cleanup_outcome(row): row for row in reversed(CLEANUP_ROWS)}.values() if row not in tier] == []
    assert [row for row in CLEANUP_ROWS if row[1].startswith("late-")] == [row for row in tier if row[1].startswith("late-")]
    assert len(tier) < len(CLEANUP_ROWS)
    assert [tuple(param.values) for param in DECLINE_FAULTS] == DECLINE_ROWS
    decline_tier = [row for row, param in zip(DECLINE_ROWS, DECLINE_FAULTS) if FULL not in param.marks]
    assert {decline_outcome(row) for row in DECLINE_ROWS} == {decline_outcome(row) for row in decline_tier} \
        == DECLINE_OUTCOMES
    # Each matrix's keys, pinned by name above: 22 + 25 + 22 + 6.
    assert len({outcome(row) for row in every} | {call_outcome(row) for row in CALL_ROWS}) + len(CLEANUP_OUTCOMES) + len(DECLINE_OUTCOMES) == 75


def another_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    machine = Path.cwd() / "another-machine"
    machine.mkdir()
    monkeypatch.chdir(machine)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(machine / "config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(machine / "cache"))


def paginate_history(deployed: Deployed) -> None:
    def one_item(params: dict[str, Any], **_: Any) -> None:
        if "FilterExpression" in params and params["TableName"] == deployed.world.config_table_name:
            params["Limit"] = 1
    deployed.on("provide-client-params.dynamodb.Scan", one_item)


def test_every_observed_destroy_read_has_a_fault_row(deployed: Deployed) -> None:
    kept = holding(deployed.world)
    intent(deployed, "training~1/g5.xlarge@us-east-1", "interrupted")
    paginate_history(deployed)
    window = Window(deployed, lambda *_: None)
    result = window.invoke("--keep", kept)
    assert result.exit_code == 0, result.output
    assert window.events[-1] == ("after", "file.ExportDigest")
    reads = [kind for when, kind in window.events if when == "before"]
    assert reads.count("file.ExportDigest") == 1
    assert [kind for kind, _ in groupby(reads)] == EXPECTED
    assert set(reads) == {kind for kind, _, _, _ in ROWS}


@pytest.mark.parametrize(("window_read", "fact", "when", "run"), DESTROY_FAULTS)
def test_destroy_fault(deployed: Deployed, monkeypatch: pytest.MonkeyPatch,
                       window_read: str, fact: str, when: str, run: str) -> None:
    # Most rows exercise one evidence boundary. Keep two real regional scans so first and last
    # stay distinct. The completeness and every-enabled-region cases use the full region list.
    regions = ["us-east-1", "us-west-2"]

    def two_regions(params: dict[str, Any], **_: Any) -> None:
        params["RegionNames"] = regions

    deployed.on("provide-client-params.ec2.DescribeRegions", two_regions)
    kept = holding(deployed.world)
    if window_read == TOKEN:
        intent(deployed, "training~1/g5.xlarge@us-east-1", "interrupted")
    if window_read.endswith("/next-page"):
        paginate_history(deployed)
    unlock: tuple[str, ...] = ()
    if run in ("resumed", "died"):
        def leave_lock(params: dict[str, Any], **_: Any) -> None:
            if params["Key"] == "alertx/teardown.lock":
                raise RuntimeError("interrupted during release")
        if run == "died":
            deployed.on("provide-client-params.s3.DeleteObject", leave_lock)
        def stop(_when: str, _read: str) -> None:
            raise RuntimeError("interrupted after approval")
        stopped = Window(deployed, stop).invoke("--keep", kept)
        assert stopped.exit_code == 1
        if run == "died":
            assert str(stopped.exception) == "interrupted during release"
            deployed.hooks.remove(("provide-client-params.s3.DeleteObject", leave_lock))
            unlock = died(deployed)
            assert unlock and unlock[0] == "--force-unlock"
        else:
            assert "interrupted after approval" in stopped.output

    fired = False
    live = {kept: "us-east-1"}
    table = deployed.world.config_table_name
    db = boto3.client("dynamodb")
    path = Path.cwd() / "approved.yaml"

    # For the digest row the plan and export read history. Restore the identical current
    # item at the start of the gate so its deletion at the digest is a real transition.
    history_export = fact == "version-gone" and window_read == "file.ExportDigest"
    if history_export:
        saved_current = db.get_item(TableName=table, Key={"pk": {"S": "config"}})["Item"]
        deployed.world.delete_document()

    late = fact.startswith("late-")
    # ADR 0014: "after a destroy that stopped halfway, the rest is shown and approved".
    # Let apply run but leave the resources in place so the next run can decide on the changed fact.
    if fact == "late-reservation-failed-apply":
        monkeypatch.setenv("FAKE_APPLY_FAILURE", "1")
    matches = 0

    def change(edge: str, read: str) -> None:
        nonlocal fired, matches
        if history_export and (edge, read) == ("before", "scheduler.GetSchedule"):
            db.put_item(TableName=table, Item=saved_current)
        if fired or (edge, read) != (when, window_read):
            return
        matches += 1
        if fact.startswith("late-reservation") and matches < len(regions):
            return
        fired = True
        changed = fact.removeprefix("late-").removesuffix("-failed-apply")
        if changed == "schedule":
            scheduler = boto3.client("scheduler")
            found = scheduler.get_schedule(GroupName="alertx", Name="alertx-cycle")
            scheduler.update_schedule(**{k: v for k, v in found.items() if k not in (
                "Arn", "CreationDate", "LastModificationDate", "ResponseMetadata")} | {"State": "ENABLED"})
        elif changed in ("settings-fence", "fence"):
            function = "alertx-settings" if changed == "settings-fence" else "alertx-cycle"
            boto3.client("lambda").put_function_concurrency(FunctionName=function, ReservedConcurrentExecutions=1)
        elif changed == "reservation":
            region = regions[-1] if fact.startswith("late-reservation") else regions[0]
            live[tagged(region)] = region
        elif changed == "lock":
            boto3.client("s3").put_object(Bucket=deployed.bucket, Key="alertx/teardown.lock",
                                         Body=json.dumps({"nonce": "successor"}).encode())
        elif changed == "table-gone":
            name = window_read.split("/")[-1]
            db.delete_table(TableName=name)
            while name in db.list_tables()["TableNames"]:
                deployed.clock.poll(1)
        elif changed == "table":
            state = deployed.world.table_name
            original = db.describe_table(TableName=state)["Table"]["CreationDateTime"]
            db.delete_table(TableName=state)
            # DynamoDB in the emulator transitions asynchronously. Use the fixture's
            # bounded poll clock for that transition, just as teardown does.
            while state in db.list_tables()["TableNames"]:
                deployed.clock.poll(1)
            db.create_table(TableName=state, BillingMode="PAY_PER_REQUEST",
                            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
                            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}])
            while (replacement := db.describe_table(TableName=state)["Table"])["TableStatus"] != "ACTIVE":
                deployed.clock.poll(1)
            assert replacement["CreationDateTime"] != original
        elif changed == "version-gone":
            deployed.world.delete_document()
        elif changed == "left-out":
            document(deployed, version=2)  # removes the Request whose handed-over Hold is still live
        elif changed in ("version", "history"):
            current = db.get_item(TableName=table, Key={"pk": {"S": "config"}})["Item"]
            newer = current | {"version": {"N": "99"}}
            if changed == "version":
                db.put_item(TableName=table, Item=newer)
            db.put_item(TableName=table, Item=newer | {"pk": {"S": "config#v99"}})
        elif changed == "delete-export":
            path.unlink()
        else:
            path.write_bytes(b"changed after publication")

    keep = () if fact == "version-gone" else ("--keep", kept)
    window = Window(deployed, change)
    result = window.invoke(*keep, "--export-to", str(path), *unlock)
    assert fired, result.output
    assert ("Resuming the teardown" in result.output) == (run != "fresh")
    applied = [c for c in deployed.terraform_calls() if c.startswith("apply ")]
    if fact == "version-gone":
        assert result.exit_code == 0 and len(applied) == 1 and not deployed.bucket_exists(), result.output
        exported = path.read_text()
        assert "# Requests version: 1" in exported.splitlines()
        assert [request["name"] for request in backup.load(exported)["requests"]] == ["training"]
        if history_export:
            assert window.events[-1] == ("after", "file.ExportDigest")
            assert "The current Requests document is missing: the export is its history's latest, version 1." in result.output.splitlines()
        return
    if fact == "operator-owned-export":
        assert result.exit_code == 0 and len(applied) == 1, result.output
        assert path.read_bytes() == b"changed after publication" and not deployed.bucket_exists()
        assert cancel(kept) in result.output and deployed.state(kept) == "active"
        return

    if fact in ("late-reservation", "late-fence", "late-table", "late-version"):
        assert result.exit_code == 0 and len(applied) == 1 and not deployed.bucket_exists(), result.output
        if fact == "late-reservation":
            # Drift after the last read: a successful destroy can leave it billing without naming it.
            extra, = live.keys() - {kept}
            assert deployed.state(extra, live[extra]) == "active" and extra not in result.output
        elif fact == "late-fence":
            # If someone lifts the fence, the destroy still deletes both functions.
            functions = boto3.client("lambda").list_functions()["Functions"]
            assert {f["FunctionName"] for f in functions}.isdisjoint({"alertx-cycle", "alertx-settings"})
        elif fact == "late-table":
            # The destroy can also delete a replacement table.
            assert deployed.world.table_name not in db.list_tables()["TableNames"]
        else:
            # The export keeps the version it read.
            assert "# Requests version: 1" in path.read_text().splitlines()
        return

    if late:
        assert len(applied) == 1 and result.exit_code == 1, result.output
        if fact == "late-lock":
            # Cleanup checks the lock before deleting any batch (ADR 0014, round 5).
            assert "Another teardown took over the lock" in result.output
            assert "it is left as it is" in result.output
            assert died(deployed) == ("--force-unlock", "successor")
        else:
            monkeypatch.delenv("FAKE_APPLY_FAILURE")
    else:
        refusal = {"settings-fence": "alertx-settings reads reserved concurrency 1", "schedule": "the schedule is ENABLED",
                   "fence": "alertx-cycle reads reserved concurrency 1", "reservation": "new since the plan",
                   "lock": "Another teardown took over the lock", "table": "isn't the one this run planned with",
                   "left-out": "Requests to leave out of the export changed", "version": "document changed since the export",
                   "history": "history's latest v99", "delete-export": "isn't as it was exported",
                   "table-gone": f"The table {window_read.split('/')[-1]} isn't the one this run planned with "
                                 "(one then, none now): re-run `alertx teardown`.",
                   "alter-export": "isn't as it was exported"}[fact]
        assert result.exit_code == 1 and refusal in result.output, result.output
        assert not applied and deployed.schedule_state() == ("ENABLED" if fact == "schedule" else "DISABLED")
        assert deployed.concurrency("alertx-settings") == (1 if fact == "settings-fence" else 0)
        assert deployed.concurrency("alertx-cycle") == (1 if fact == "fence" else 0)
        disclosure = result.output.split("Reservations now:")[-1]
        for reservation, region in live.items():
            assert cancel(reservation, region) in disclosure and deployed.state(reservation, region) == "active"
    if fact == "history":
        db.delete_item(TableName=table, Key={"pk": {"S": "config#v99"}})
    another_machine(monkeypatch)
    again = teardown("--stack", "alertx", "--yes", "--delete-all", *died(deployed))
    assert again.exit_code == 0 and not deployed.bucket_exists(), again.output
    assert deployed.state(kept) == "active" and cancel(kept) in again.output
    for extra, region in live.items():
        if extra != kept:
            assert extra in again.output and deployed.state(extra, region) == "cancelled"


class Answers(io.BytesIO):
    """The operator's answers, a line at a time; ``answered`` is told each one as it is read."""

    def __init__(self, lines: list[str], answered: Callable[[str], None]) -> None:
        super().__init__()
        self.lines, self.answered = lines, answered

    def read1(self, size: int | None = -1) -> bytes:
        if size == 0 or not self.lines:
            return b""
        self.answered(line := self.lines.pop(0))
        return f"{line}\n".encode()

    read = read1


class CallWindow:
    """The reads between a Cancel's or a DeleteTags' proof and the call (ADR 0015, "Cancel and
    DeleteTags"): from the journal write that records the approved decisions to the call. A kind
    read again in the window is numbered (``#2``); a journal write is named by what it records.

    Or it ``opens`` at the journal's first read ("journal": the fence comes next) or at the plan
    declined ("declined": the restore comes next), and records each fence or restore write among
    its reads."""

    CALLS = ("ec2.CancelCapacityReservation", "ec2.DeleteTags")

    def __init__(self, stack: Deployed, event: Callable[[str, str], None], opens: str = "decisions") -> None:
        self.stack, self.event, self.opens = stack, event, opens
        self.active = self.opened = False
        self.events: list[tuple[str, str]] = []
        self.sent: list[str] = []
        """Each Cancel and DeleteTags this run sent, in or after the window."""
        self.seen: Counter[str] = Counter()

    def record(self, when: str, operation: str, params: dict[str, Any]) -> None:
        if not self.active:
            return
        kind = operation
        if operation == "ec2.DescribeCapacityReservations" and "CapacityReservationIds" in params:
            kind += "/id"
        elif "Key" in params:
            kind += "/" + str(params["Key"])
        elif "FunctionName" in params:
            kind += "/" + params["FunctionName"]
        if operation == "s3.PutObject" and params["Key"] == "alertx/teardown.json":
            body = json.loads(params["Body"])
            kind += ":pending" if body.get("pending") else ":baseline" if body.get("baselines") else ":originals"
        if when == "before":
            self.seen[kind] += 1
        label = kind if self.seen[kind] == 1 else f"{kind}#{self.seen[kind]}"
        self.events.append((when, label))
        self.event(when, label)

    def before(self, operation: str, params: dict[str, Any]) -> None:
        if operation in self.CALLS:
            self.sent.append(operation)
            self.active = False
            return
        self.record("before", operation, params)

    def after(self, operation: str, params: dict[str, Any], outcome: Any) -> None:
        self.record("after", operation, params)
        if self.opened or params.get("Key") != "alertx/teardown.json":
            return
        if self.opens == "journal" and operation == "s3.GetObject" or self.opens == "decisions" \
                and operation == "s3.PutObject" and b'"decisions"' in params["Body"] and not isinstance(outcome, Exception):
            self.active = self.opened = True

    def declined(self, answer: str) -> None:
        if self.opens == "declined" and answer == "no":
            self.active = self.opened = True

    def invoke(self, *flags: str) -> Result:
        deps = TeardownDeps(self.stack.clock, lambda session, region: TeardownReads(session, region, self))
        if self.opens == "declined":  # the identity question, then the plan, declined
            return CliRunner().invoke(main, ["teardown", *flags], obj=deps, input=Answers(["y", "no"], self.declined))
        return CliRunner().invoke(main, ["teardown", "--yes", *flags], obj=deps)


SETTLED = "ec2.DescribeCapacityReservations/id"
"""The read of the reservation the call is decided on (``Teardown.settled``): its proof."""
LOCK, LOCK_AGAIN = "s3.GetObject/alertx/teardown.lock", "s3.GetObject/alertx/teardown.lock#2"
PENDING = "s3.PutObject/alertx/teardown.json:pending"
CONFIG, CONCURRENCY = "lambda.GetFunctionConfiguration", "lambda.GetFunctionConcurrency"
WRITES = ("scheduler.UpdateSchedule", "lambda.PutFunctionConcurrency", "lambda.DeleteFunctionConcurrency")
"""The fence's and the restore's writes: each right after the lock read again (ADR 0014,
"Ownership before each mutation")."""
OPENS = {"fence": "journal", "restore": "declined"}
CALL_READS = {
    ("cancel", "fresh"): [LOCK, SETTLED, PENDING, LOCK_AGAIN, f"{SETTLED}#2"],
    ("cancel", "resumed"): [LOCK, SETTLED, PENDING, LOCK_AGAIN, f"{SETTLED}#2"],
    ("handover", "fresh"): [LOCK, SETTLED, "ec2.GetGroupsForCapacityReservation",
                            "s3.PutObject/alertx/teardown.json:baseline", PENDING, LOCK_AGAIN, f"{SETTLED}#2"],
    ("handover", "resumed"): [LOCK, SETTLED, PENDING, LOCK_AGAIN, f"{SETTLED}#2"],
    ("fence", "fresh"): ["scheduler.GetSchedule", f"{CONFIG}/alertx-cycle", f"{CONFIG}/alertx-settings",
                         f"{CONCURRENCY}/alertx-cycle", f"{CONCURRENCY}/alertx-settings",
                         "s3.PutObject/alertx/teardown.json:originals", LOCK, "scheduler.UpdateSchedule",
                         f"{CONCURRENCY}/alertx-cycle#2", LOCK_AGAIN, "lambda.PutFunctionConcurrency/alertx-cycle",
                         f"{CONCURRENCY}/alertx-settings#2", f"{LOCK}#3", "lambda.PutFunctionConcurrency/alertx-settings"],
    ("restore", "declined"): [f"{CONFIG}/alertx-cycle#2", LOCK_AGAIN, "lambda.PutFunctionConcurrency/alertx-cycle",
                              f"{CONFIG}/alertx-settings#2", f"{LOCK}#3", "lambda.DeleteFunctionConcurrency/alertx-settings",
                              "scheduler.GetSchedule#2", f"{LOCK}#4", "scheduler.UpdateSchedule"],
}
"""Each read and write between the approved decisions' journal write and a Cancel or DeleteTags,
in order, the gate's last (ADR 0015): the pending entry, the lock, and the reservation's tags
read again. The resumed run's earlier one stopped just before its pending write, a handover's
baseline saved: the resumed handover reads no groups and saves no baseline.

A fence's and a restore's (its plan declined) reads and writes, in order, from the read of what
its first write sets to its last write: each write's last read is the lock's, and the fence
saves the originals first. Numbered from the window's opening (``CallWindow.opens``)."""
DECLINED_LAST = "scheduler.GetSchedule"
"""The last read of a declined plan's checks (``Teardown.missing_resources``) before its restore."""
CALL_FACTS = {"cancel":("tag-removed", "other-tag", "lock", "pending-refused"),
              "handover": ("tag-removed", "other-tag", "ended", "lock", "pending-refused")}
LAST = {"lock": LOCK_AGAIN, "pending-refused": PENDING}
"""The last read before the call that sees a fact; the tags' (and so ``ended``'s) is the gate's
last, ``SETTLED#2``. Each late- row changes its fact after the gate's last read: nothing is
between it and the call."""
CALL_ROWS = [(read, fact, "before", run, mutation) for (mutation, run), reads in CALL_READS.items()
             if mutation in CALL_FACTS for fact in CALL_FACTS[mutation]
             for read in reversed(reads[:reads.index(LAST.get(fact, f"{SETTLED}#2")) + 1])]
CALL_ROWS += [(f"{SETTLED}#2", f"late-{fact}", "after", run, mutation)
              for mutation, run in CALL_READS if mutation in CALL_FACTS for fact in CALL_FACTS[mutation]]


def write_windows(reads: list[str]) -> list[list[str]]:
    """The reads before each write of a fence or restore, from the write before it."""
    windows, start = [], 0
    for at, read in enumerate(reads):
        if read.startswith(WRITES):
            windows.append(reads[start:at])
            start = at + 1
    return windows


# The lock taken over before each read of a write's window: its last, the lock's, refuses the
# write; or after it: the write is sent, and the next ownership check stops the run.
WRITE_PATHS = [path for path in CALL_READS if path[0] in OPENS]
CALL_ROWS += [(read, "lock", "before", run, mutation) for mutation, run in WRITE_PATHS
              for window in write_windows(CALL_READS[mutation, run]) for read in reversed(window)]
CALL_ROWS += [(window[-1], "late-lock", "after", run, mutation) for mutation, run in WRITE_PATHS
              for window in write_windows(CALL_READS[mutation, run])]


def call_outcome(row: tuple[str, str, str, str, str]) -> tuple[str, ...]:
    """What test_call_fault asserts a row ends in: its call and fact, and two cells of their
    own. A handover that ends before its reservation is read is already ended, nothing to hand
    over; a resumed handover (its baseline saved) whose stack tag is gone by then is only
    checked, as ADR 0014 says, and stops on AleRTX's other tags. After the restore's last lock
    read, no ownership check is left: the restore reads back, and the run stops at its release."""
    read, fact, _, run, mutation = row
    if (mutation, fact) == ("restore", "late-lock") and read == CALL_READS[mutation, run][-2]:
        return mutation, fact, "last write"
    early = read in (LOCK, SETTLED)
    if (mutation, fact) == ("handover", "ended") and early:
        return mutation, fact, "already ended"
    if (mutation, fact, run) == ("handover", "tag-removed", "resumed") and early:
        return mutation, fact, "checked only"
    return mutation, fact


SEMANTIC = [(LOCK_AGAIN, "tag-removed", "before", run, "cancel") for run in ("fresh", "resumed")]
"""Kept on every PR: the stack tag removed before the lock's re-read, so only the gate's last read
sees it. Without that read the Cancel is sent, and these rows fail on the call itself, not only on
a cell that never fires. The resumed one is its run's first row on PRs."""
CALL_FAULTS = [pytest.param(*row, marks=() if sentinel(i, CALL_ROWS, call_outcome, SEMANTIC, every_late=False)
                             else (FULL,))
               for i, row in enumerate(CALL_ROWS)]


CALL_OUTCOMES = {
    *(("cancel", fact) for fact in ("tag-removed", "other-tag", "lock", "pending-refused")),
    *(("cancel", f"late-{fact}") for fact in ("tag-removed", "other-tag", "lock", "pending-refused")),
    *(("handover", fact) for fact in ("tag-removed", "other-tag", "ended", "lock", "pending-refused")),
    *(("handover", f"late-{fact}") for fact in ("tag-removed", "other-tag", "ended", "lock", "pending-refused")),
    ("handover", "ended", "already ended"), ("handover", "tag-removed", "checked only"),
    ("fence", "lock"), ("fence", "late-lock"), ("restore", "lock"), ("restore", "late-lock"),
    ("restore", "late-lock", "last write"),
}
"""Each outcome test_call_fault and test_write_fault assert, by name: 25 keys beside the
destroy's 22."""
OWNERSHIP = "ADR 0014, \"Ownership before each mutation\""
DRIFT = "docs/safety.md, \"Drift after the last read\""
CONTAINMENT: dict[tuple[str, ...], str] = {
    ("cancel", "late-tag-removed"): DRIFT, ("cancel", "late-other-tag"): DRIFT, ("handover", "late-tag-removed"): DRIFT,
    ("handover", "late-other-tag"): "ADR 0014, \"Another stack's tag stops teardown\"",
    ("handover", "late-ended"): "ADR 0014, \"A Handover that ends since is a mismatch\"",
    ("cancel", "late-lock"): "ADR 0014, \"A superseded worker's one call is settled\"",
    ("handover", "late-lock"): "ADR 0014, \"A DeleteTags removes only AleRTX's tags\"",
    ("cancel", "late-pending-refused"): "ADR 0014, \"A journal write the bucket can't take stops the run\"",
    ("handover", "late-pending-refused"): "ADR 0014, \"A journal write the bucket can't take stops the run\"",
    ("fence", "late-lock"): OWNERSHIP, ("restore", "late-lock"): OWNERSHIP,
    ("restore", "late-lock", "last write"): "ADR 0014, \"never released or taken from another teardown\"",
}
"""The sentence that contains each late outcome: a change after the gate's last read."""


def flags_of(mutation: str, kept: str) -> tuple[str, ...]:
    return ("--delete-all",) if mutation == "cancel" else ("--keep", kept)


def stopped_before_its_call(deployed: Deployed, mutation: str, kept: str) -> None:
    """An earlier run, stopped just before its call's pending write: the decisions recorded, a
    handover's baseline saved, nothing sent."""
    def stop(when: str, read: str) -> None:
        if (when, read) == ("before", PENDING):
            raise RuntimeError("interrupted before the call")

    stopped = CallWindow(deployed, stop)
    result = stopped.invoke(*flags_of(mutation, kept))
    assert result.exit_code == 1 and "interrupted before the call" in result.output, result.output
    assert stopped.sent == []


@pytest.mark.parametrize(("mutation", "run"), list(CALL_READS))
def test_every_observed_call_read_has_a_fault_row(deployed: Deployed, mutation: str, run: str) -> None:
    if mutation in OPENS:
        window = CallWindow(deployed, lambda *_: None, OPENS[mutation])
        result = window.invoke()
        assert result.exit_code == (0 if mutation == "fence" else 1), result.output
        reads = [kind for when, kind in window.events if when == "before"]
        last = max(at for at, read in enumerate(reads) if read.startswith(WRITES))
        expected = CALL_READS[mutation, run]
        if mutation == "fence":
            assert reads[:last + 1] == expected  # the fence begins at the window's opening
        else:
            # The restore begins right after the decline's checks: the lock, then the stack's
            # resources, the schedule's the last.
            assert reads[0] == LOCK
            assert reads[reads.index(DECLINED_LAST) + 1:last + 1] == expected
            assert "Nothing changed; the stack runs again." in result.output
        assert all(window[-1].startswith(LOCK) for window in write_windows(expected))
        assert {read for read in expected if not read.startswith(WRITES)} == \
            {read for read, _, _, r, m in CALL_ROWS if (m, r) == (mutation, run)}
        return
    kept = holding(deployed.world)
    if run == "resumed":
        stopped_before_its_call(deployed, mutation, kept)
    window = CallWindow(deployed, lambda *_: None)
    result = window.invoke(*flags_of(mutation, kept))
    assert result.exit_code == 0, result.output
    assert window.sent == ["ec2.CancelCapacityReservation" if mutation == "cancel" else "ec2.DeleteTags"]
    reads = [kind for when, kind in window.events if when == "before"]
    assert reads == CALL_READS[mutation, run]
    assert set(reads) == {read for read, _, _, r, m in CALL_ROWS if (m, r) == (mutation, run)}


@pytest.mark.parametrize(("window_read", "fact", "when", "run", "mutation"),
                         [param for param in CALL_FAULTS if param.values[4] in CALL_FACTS])
def test_call_fault(deployed: Deployed, monkeypatch: pytest.MonkeyPatch,
                    window_read: str, fact: str, when: str, run: str, mutation: str) -> None:
    regions = ["us-east-1", "us-west-2"]
    deployed.on("provide-client-params.ec2.DescribeRegions",
                lambda params, **_: params.update(RegionNames=regions))
    kept = holding(deployed.world)
    if run == "resumed":
        stopped_before_its_call(deployed, mutation, kept)
    ec2, s3 = boto3.client("ec2"), boto3.client("s3")
    changed, late = fact.removeprefix("late-"), fact.startswith("late-")
    fired = False
    successor: list[Result] = []

    def change(edge: str, read: str) -> None:
        nonlocal fired
        if fired or (edge, read) != (when, window_read):
            return
        fired = True
        if changed == "tag-removed":
            ec2.delete_tags(Resources=[kept], Tags=[{"Key": "alertx:stack"}])
        elif changed == "other-tag":
            ec2.create_tags(Resources=[kept], Tags=[{"Key": "alertx:stack", "Value": "other"}])
        elif changed == "ended":
            ec2.cancel_capacity_reservation(CapacityReservationId=kept)
        elif changed == "pending-refused":  # another writer: the same journal, other bytes, so another ETag
            body = s3.get_object(Bucket=deployed.bucket, Key="alertx/teardown.json")["Body"].read()
            s3.put_object(Bucket=deployed.bucket, Key="alertx/teardown.json", Body=json.dumps(json.loads(body)).encode())
        elif late:  # the lock forced by a successor that runs now, while this run's call is in flight
            successor.append(teardown("--yes", *died(deployed)))
        else:
            s3.put_object(Bucket=deployed.bucket, Key="alertx/teardown.lock", Body=json.dumps({"nonce": "successor"}).encode())

    window = CallWindow(deployed, change)
    result = window.invoke(*flags_of(mutation, kept))
    assert fired, result.output
    assert ("Resuming the teardown" in result.output) == (run == "resumed")
    call = "ec2.CancelCapacityReservation" if mutation == "cancel" else "ec2.DeleteTags"
    disclosure = result.output.split("Reservations now:")[-1]
    key = call_outcome((window_read, fact, when, run, mutation))
    done = "cancelled" if mutation == "cancel" else "active"

    def alertx_tags() -> dict[str, str]:
        return {k: v for k, v in deployed.tags(kept).items() if k.startswith("alertx:")}

    if key[2:] == ("already ended",):  # AWS ended it before this run read it: nothing to hand over
        assert result.exit_code == 0 and window.sent == [] and not deployed.bucket_exists(), result.output
        assert f"{kept}: already cancelled: nothing to hand over." in result.output
        return
    if late and changed in ("tag-removed", "other-tag") and (mutation, changed) != ("handover", "other-tag"):
        # docs/safety.md, "Drift after the last read": "A change made directly in AWS after a
        # fact's last read can go unseen": the call is made, and only AleRTX's tags go.
        assert result.exit_code == 0 and window.sent == [call] and not deployed.bucket_exists(), result.output
        assert deployed.state(kept) == done and (mutation == "cancel" or alertx_tags() == {})
        return
    if late and changed == "lock" and mutation == "handover":
        # ADR 0014, fix round 5: "A DeleteTags removes only AleRTX's tags, which every later step
        # reads before acting, so the two reads settle it." The successor settles it and finishes;
        # this run's DeleteTags lands on the tags already removed, and it stops.
        [then] = successor
        assert then.exit_code == 0 and not deployed.bucket_exists(), then.output
        assert f"{kept}: an earlier teardown's DeleteTags is settled: it reads active." in then.output
        assert result.exit_code == 1 and window.sent == [call], result.output
        assert deployed.state(kept) == "active" and alertx_tags() == {}
        return

    assert result.exit_code == 1 and not any(c.startswith("apply ") for c in deployed.terraform_calls()), result.output
    assert deployed.schedule_state() == "DISABLED"
    assert (deployed.concurrency("alertx-cycle"), deployed.concurrency("alertx-settings")) == (0, 0)
    # Named with its cancel command while it may bill; one this run's Cancel verified reads so.
    assert (f"  {kept} (us-east-1): cancelled." if (mutation, fact) == ("cancel", "late-lock")
            else cancel(kept)) in disclosure
    if late:
        assert window.sent == [call]
        if changed == "lock":
            # ADR 0014, fix round 5: "A superseded worker's one call is settled": the successor reads
            # the pending Cancel live twice, so it may yet land; it stops, and this run stops at its
            # next ownership check.
            [then] = successor
            assert then.exit_code == 1 and f"An earlier teardown was cancelling {kept} (us-east-1), and it still " \
                "reads active: that Cancel may yet land" in then.output, then.output
            assert "Another teardown took over the lock" in result.output and deployed.state(kept) == "cancelled"
        elif changed == "pending-refused":
            # ADR 0014, fix round 5: the call recorded pending stays in the journal another writer
            # changed; the next run settles it from there.
            assert "teardown.json changed: another teardown of this stack is running" in result.output
        elif changed == "other-tag":
            # ADR 0014, "Another stack's tag stops teardown": the DeleteTags names AleRTX's tags with
            # the values it read, so the other stack's tag stays, and the run stops on it.
            assert f"{kept} still carries AleRTX's tags after DeleteTags." in result.output
            assert deployed.tags(kept)["alertx:stack"] == "other"
        else:
            # ADR 0014, fix round 5: "A Handover that ends since is a mismatch": the DeleteTags
            # landed, but no live describe shows it handed over.
            assert f"{kept} still carries AleRTX's tags after DeleteTags." in result.output
    else:
        refusal = {
            ("tag-removed",): f"{kept} no longer carries alertx:stack=alertx: not "
                              f"{'cancelled' if mutation == 'cancel' else 'handed over'}.",
            ("tag-removed", "checked only"): f"{kept} still carries AleRTX's tags. Inspect it",
            ("ended",): f"{kept} reads cancelled now: not handed over.",
            ("lock",): "Another teardown took over the lock",
            ("pending-refused",): f"s3://{deployed.bucket}/alertx/teardown.json changed: another teardown of this "
                                  "stack is running.",
        }[(changed, *key[2:])] if changed != "other-tag" else \
            f"{kept} no longer carries alertx:stack=alertx: not {'cancelled' if mutation == 'cancel' else 'handed over'}."
        assert refusal in result.output, result.output
        assert window.sent == [] and deployed.state(kept) == ("cancelled" if changed == "ended" else "active")
        if mutation == "handover" and changed not in ("tag-removed", "other-tag"):
            assert alertx_tags()["alertx:stack"] == "alertx"

    if changed in ("tag-removed", "other-tag"):  # put back as it was: the next run decides on it as this one did
        ec2.create_tags(Resources=[kept], Tags=[{"Key": "alertx:stack", "Value": "alertx"}])
    another_machine(monkeypatch)
    again = teardown("--stack", "alertx", "--yes", *died(deployed))
    assert again.exit_code == 0 and not deployed.bucket_exists(), again.output
    assert deployed.state(kept) == ("cancelled" if changed == "ended" else done)
    if mutation == "handover" and changed != "ended":
        assert alertx_tags() == {} and cancel(kept) in again.output


class CleanupWindow:
    """The reads and deletes of the state's cleanup, once the destroy applied (ADR 0015, "Version
    deletes" and "DeleteBucket"): from its first read of the bucket to DeleteBucket. A kind seen
    again is numbered (``#2``); a delete is an event too, so a row can change a fact between two
    batches."""

    DELETES = ("s3.DeleteObjects", "s3.DeleteObject", "s3.DeleteBucket")

    def __init__(self, stack: Deployed, event: Callable[[str, str], None]) -> None:
        self.stack, self.event = stack, event
        self.applies = sum(c.startswith("apply ") for c in stack.terraform_calls())
        self.active = False
        self.events: list[tuple[str, str]] = []
        self.deletes: list[tuple[str, dict[str, Any]]] = []
        """Each delete this run sent in the window, with its parameters."""
        self.seen: Counter[str] = Counter()

    def record(self, when: str, operation: str, params: dict[str, Any]) -> None:
        kind = operation + (f"/{params['Key']}" if "Key" in params else "")
        if when == "before":
            self.seen[kind] += 1
        label = kind if self.seen[kind] == 1 else f"{kind}#{self.seen[kind]}"
        self.events.append((when, label))
        self.event(when, label)

    def before(self, operation: str, params: dict[str, Any]) -> None:
        if not self.active and operation == "s3.HeadBucket" \
                and sum(c.startswith("apply ") for c in self.stack.terraform_calls()) > self.applies:
            self.active = True
        if not self.active:
            return
        if operation in self.DELETES:
            self.deletes.append((operation, params))
        self.record("before", operation, params)

    def after(self, operation: str, params: dict[str, Any], outcome: Any) -> None:
        if self.active:
            self.record("after", operation, params)

    def invoke(self, *flags: str, reads: type[TeardownReads] = TeardownReads) -> Result:
        deps = TeardownDeps(self.stack.clock, lambda session, region: reads(session, region, self))
        return CliRunner().invoke(main, ["teardown", "--yes", *flags], obj=deps)

    def deleted(self) -> list[dict[str, str]]:
        """Each version this run's DeleteObjects named."""
        return [v for operation, params in self.deletes if operation == "s3.DeleteObjects"
                for v in params["Delete"]["Objects"]]


VERSIONING = "s3.GetBucketVersioning"
CLEANUP_LOCK = "s3.GetObject/alertx/teardown.lock"
RECORD = "s3.GetObject/alertx/stack.json"
COORDINATION = ("alertx/teardown.lock", "alertx/teardown.json")
BATCH, RELEASE, JOURNAL = "s3.DeleteObjects", "s3.DeleteObject/alertx/teardown.lock", "s3.DeleteObject/alertx/teardown.json"
LISTED = ["s3.HeadBucket", "s3.GetBucketLocation", "s3.ListBuckets", "s3.ListObjectVersions", VERSIONING, CLEANUP_LOCK,
          RECORD]
"""The cleanup's reads under the lock: where the bucket is, its creation date, the stack's
versions, whether its versioning is Enabled, the lock (the listing was under it), and the stack
record, read again."""


def cleanup_reads(batches: int) -> list[str]:
    """Each read and delete of the cleanup, in order, with ``batches`` batches of the stack's
    ordinary versions: each right after the gate's lock and versioning reads. Then the release,
    the lock's versions, the journal's conditional delete, its versions and the record's, each
    batch right after a versioning read, and the emptiness and creation-date reads before
    DeleteBucket."""
    def n(kind: str, at: int) -> str:
        return kind if at == 1 else f"{kind}#{at}"

    reads = list(LISTED)
    for batch in range(1, batches + 1):
        reads += [n(CLEANUP_LOCK, batch + 1), n(VERSIONING, batch + 1), n(BATCH, batch)]
    reads.append(RELEASE)
    for batch in range(batches + 1, batches + 4):
        reads += [JOURNAL] if batch == batches + 2 else []  # the journal as the lock: its conditional delete first
        reads += [n(VERSIONING, batch + 1), n(BATCH, batch)]
    return reads + ["s3.ListObjectVersions#2", "s3.ListBuckets#2", "s3.DeleteBucket"]


CLEANUP_READS = {("fresh", 1): cleanup_reads(1), ("resumed", 1): cleanup_reads(1), ("fresh", 2): cleanup_reads(2)}
"""The cleanup's window for each run and number of ordinary batches (two: more than 1000 versions)."""


Row = tuple[str, str, str, str, int]


def cleanup_rows(run: str, batches: int) -> list[Row]:
    """Each fact changed before each read of the window up to the last read that sees it, and
    just after a batch: versioning suspended (up to the last batch's versioning read), the lock
    taken over (up to the gate's last lock read; just after the last ordinary batch, the
    conditional release meets it), the stack record another deployment's (up to its read when
    cleanup starts), the bucket made again (once the lock is let go of, up to the creation-date
    read), that date unreadable (a transport error at either of its reads), and versioning
    suspended across the release, Enabled again just after it (the marker the release leaves).
    With two ordinary batches, only between them. Each late- row changes its fact after the
    last read that sees it: fresh runs only."""
    reads = CLEANUP_READS[run, batches]
    at = reads.index
    ordinary = [r for r in reads[:at(RELEASE)] if r.startswith(BATCH)]

    def before(fact: str, last: int, first: int = 0) -> list[Row]:
        return [(r, fact, "before", run, batches) for r in reads[first:last + 1] if not r.startswith("s3.Delete")]

    if batches == 2:
        return [(ordinary[0], fact, "after", run, batches) for fact in ("suspended", "lock")] + \
            before("suspended", at(ordinary[1]), at(ordinary[0])) + [(f"{CLEANUP_LOCK}#3", "lock", "before", run, batches)]
    last_versioning = max(i for i, r in enumerate(reads) if r.startswith(VERSIONING))
    last_lock = max(i for i, r in enumerate(reads) if r.startswith(CLEANUP_LOCK))
    rows = before("suspended", last_versioning)
    rows += [(r, "suspended", "after", run, batches) for r in reads[:last_versioning] if r.startswith(BATCH)]
    rows += before("lock", last_lock) + [(ordinary[-1], "lock", "after", run, batches)]
    rows += before("other-deployment", at(RECORD))
    rows += before("recreated", at("s3.ListBuckets#2"), at(RELEASE) + 1)
    rows += [(r, "date-unreadable", "before", run, batches) for r in ("s3.ListBuckets", "s3.ListBuckets#2")]
    rows += [(RELEASE, "toggled", "before", run, batches)]
    if run == "fresh":
        # The bucket made again without versioning before cleanup reads it, holding only this
        # run's lock and journal, as they were: nothing of the stack's is left to name.
        rows += [("s3.HeadBucket", "replaced-unversioned", "before", run, batches)]
        # A version named only by null, listed: as it was, an ordinary one; replaced in a brief
        # suspension, an ordinary one before its batch; the journal by a successor, once this run
        # let go of the lock; the record's own, a marker, under the record written again as it was.
        rows += [("s3.HeadBucket", "null-listed", "before", run, batches),
                 ("s3.HeadBucket", "null-record", "before", run, batches),
                 ("s3.HeadBucket", "null-journal-listed", "before", run, batches),
                 (f"{CLEANUP_LOCK}#2", "null-replaced", "before", run, batches),
                 (RELEASE, "null-journal-replaced", "after", run, batches)]
        # Versioning suspended at the lock's batch, Enabled again before the journal's: the
        # suspension seen stands for the rest. A successor's journal, once versioning is seen
        # suspended: the journal goes only on this run's ETag.
        rows += [(r, "date-absent", "before", run, batches) for r in ("s3.ListBuckets", "s3.ListBuckets#2")]
        rows += [(f"{VERSIONING}#3", "suspended-once", "before", run, batches),
                 (RELEASE, "suspended-journal-changed", "after", run, batches)]
        rows += [(reads[last_versioning], "late-suspended", "after", run, batches),
                 (reads[last_lock], "late-lock", "after", run, batches),
                 (RECORD, "late-other-deployment", "after", run, batches),
                 ("s3.ListBuckets#2", "late-recreated", "after", run, batches)]
    return rows


CLEANUP_ROWS = [row for key in CLEANUP_READS for row in cleanup_rows(*key)]


def cleanup_outcome(row: Row) -> tuple[str, ...]:
    """What test_cleanup_fault asserts a row ends in: its fact; for a suspended bucket, where the
    cleanup first sees it: at the listing (nothing of the stack deleted), at the first ordinary
    batch, or between batches (what went before stands); and a lock taken over just before the
    release, which the conditional release meets."""
    read, fact, when, run, batches = row
    reads = CLEANUP_READS[run, batches]
    at = reads.index(read) + (when == "after")
    if fact == "lock" and reads[at] == RELEASE:
        return fact, "at the release"
    if fact != "suspended":
        return (fact,)
    if at <= reads.index(VERSIONING):
        return fact, "listed"
    return fact, "first batch" if at <= reads.index(BATCH) else "between batches"


CLEANUP_FAULTS = [pytest.param(*row, marks=(() if sentinel(i, CLEANUP_ROWS, cleanup_outcome) else (FULL,)) + (
    (pytest.mark.real_waits,) if row[1].endswith("recreated") else ())) for i, row in enumerate(CLEANUP_ROWS)]
CLEANUP_OUTCOMES = {("suspended", "listed"), ("suspended", "first batch"), ("suspended", "between batches"),
                    ("lock",), ("lock", "at the release"), ("other-deployment",), ("recreated",),
                    ("date-unreadable",), ("toggled",), ("late-suspended",), ("late-lock",),
                    ("late-other-deployment",), ("late-recreated",), ("null-listed",), ("null-journal-listed",), ("null-replaced",), ("null-journal-replaced",),
                    ("null-record",), ("suspended-once",), ("suspended-journal-changed",), ("date-absent",), ("replaced-unversioned",)}
"""Each outcome test_cleanup_fault asserts, by name: 22 keys beside the destroy's 22 and the calls' 25."""


class Listed(TeardownReads):
    """A reader whose listing of the stack's versions also names 1001 versions already gone, as
    if another cleanup had deleted them: real S3 holds more than 1000 versions, which take two
    batches; the emulator keeps at most 1000 in a bucket. A version already gone counts as deleted."""

    def object_versions(self, bucket_: str, prefix: str) -> list[dict[str, str]]:
        found = super().object_versions(bucket_, prefix)
        gone = [{"Key": "alertx/gone", "VersionId": f"gone{i:04}"} for i in range(1001)]
        return gone + found if prefix == "alertx/" else found  # the stack's own in the second batch


EXTRA = "alertx/extra.json"
"""An ordinary object of the stack's, for the rows that name it by null."""


def named_by(version: dict[str, str]) -> tuple[str, str]:
    return version["Key"], version["VersionId"]


def stack_versions(bucket: str) -> list[dict[str, str]]:
    s3 = boto3.client("s3")
    found = [{"Key": v["Key"], "VersionId": v["VersionId"]} for page in s3.get_paginator("list_object_versions").paginate(
        Bucket=bucket, Prefix="alertx/") for kind in ("Versions", "DeleteMarkers") for v in page.get(kind, [])]
    return sorted(found, key=lambda v: (v["Key"], v["VersionId"]))


@pytest.mark.parametrize(("window_read", "fact", "when", "run", "batches"), CLEANUP_FAULTS)
def test_cleanup_fault(deployed: Deployed, monkeypatch: pytest.MonkeyPatch,
                       window_read: str, fact: str, when: str, run: str, batches: int) -> None:
    if run == "resumed":
        def interrupt(_when: str, _read: str) -> None:
            raise RuntimeError("interrupted after approval")
        stopped = Window(deployed, interrupt).invoke()
        assert stopped.exit_code == 1 and "interrupted after approval" in stopped.output
    s3, bucket = boto3.client("s3"), deployed.bucket
    changed = fact.removeprefix("late-")
    fired = False
    before: list[dict[str, str]] = []
    """The stack's versions when the fact changed."""
    sent = 0
    """How many deletes this run had sent then."""
    dateless = False
    """The next ListBuckets answers its bucket without a creation date."""

    def suspended(write: Callable[[], None]) -> None:
        s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Suspended"})
        write()
        s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})

    journal_body = b""
    """This run's journal, as the rows that name it by null wrote it again."""

    def change(edge: str, read: str) -> None:
        nonlocal fired, sent, dateless, journal_body
        if (edge, read) == ("before", "s3.HeadBucket") and changed.startswith("null-"):  # named by null when listed
            if changed in ("null-listed", "null-replaced"):
                suspended(lambda: s3.put_object(Bucket=bucket, Key=EXTRA, Body=b"this deployment's"))
            elif changed == "null-record":  # a marker at null, then the record's bytes again: it reads as it was
                body = s3.get_object(Bucket=bucket, Key="alertx/stack.json")["Body"].read()
                suspended(lambda: s3.delete_object(Bucket=bucket, Key="alertx/stack.json"))
                s3.put_object(Bucket=bucket, Key="alertx/stack.json", Body=body)
                journal_body = body
            else:  # this run's journal, written again as it is: its ETag stays this run's
                body = s3.get_object(Bucket=bucket, Key="alertx/teardown.json")["Body"].read()
                suspended(lambda: s3.put_object(Bucket=bucket, Key="alertx/teardown.json", Body=body))
                journal_body = body
        if changed == "suspended-once" and fired and (edge, read) == ("after", f"{VERSIONING}#3"):
            s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
        if changed == "toggled" and fired and (edge, read) == ("after", RELEASE):
            s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
        if fired or (edge, read) != (when, window_read):
            return
        fired = True
        before.extend(stack_versions(bucket))
        sent = len(window.deletes)
        if changed in ("suspended", "toggled", "suspended-once"):
            s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Suspended"})
        elif changed == "lock":
            s3.put_object(Bucket=bucket, Key="alertx/teardown.lock", Body=json.dumps({"nonce": "successor"}).encode())
        elif changed == "other-deployment":  # a redeploy's record
            record = json.loads(s3.get_object(Bucket=bucket, Key="alertx/stack.json")["Body"].read())
            s3.put_object(Bucket=bucket, Key="alertx/stack.json",
                          Body=json.dumps(record | {"deployment_id": "d1"}).encode())
        elif changed in ("null-listed", "null-journal-listed", "null-record"):  # nothing written since: listed as it is now
            pass
        elif changed == "null-replaced":
            suspended(lambda: s3.put_object(Bucket=bucket, Key=EXTRA, Body=b"a later deploy's"))
        elif changed == "null-journal-replaced":  # a successor takes the lock, and writes its journal
            def successor() -> None:
                s3.put_object(Bucket=bucket, Key="alertx/teardown.lock", Body=json.dumps({"nonce": "successor"}).encode())
                s3.put_object(Bucket=bucket, Key="alertx/teardown.json", Body=b'{"successor": true}')
            suspended(successor)
        elif changed == "suspended-journal-changed":  # a successor takes the lock, and writes its journal
            s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Suspended"})
            s3.put_object(Bucket=bucket, Key="alertx/teardown.lock", Body=json.dumps({"nonce": "successor"}).encode())
            s3.put_object(Bucket=bucket, Key="alertx/teardown.json", Body=b'{"successor": true}')
        elif changed == "replaced-unversioned":  # another cleanup deletes the bucket; it is made again, unversioned
            coordination = {k: s3.get_object(Bucket=bucket, Key=k)["Body"].read() for k in COORDINATION}
            delete_versions(s3, bucket, "")
            s3.delete_bucket(Bucket=bucket)
            s3.create_bucket(Bucket=bucket)
            for k, body in coordination.items():  # the same bytes: the ETags this run holds
                s3.put_object(Bucket=bucket, Key=k, Body=body)
        elif changed == "date-absent":  # an answer that names the bucket without its date
            dateless = True
        elif changed == "recreated":  # another cleanup deletes the bucket; a deploy makes it again
            delete_versions(s3, bucket, "")
            s3.delete_bucket(Bucket=bucket)
            time.sleep(1.1)  # S3 dates a bucket to the second
            s3.create_bucket(Bucket=bucket)
            s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
        else:
            raise EndpointConnectionError(endpoint_url="https://s3.us-east-1.amazonaws.com")

    def without_date(parsed: dict[str, Any], **_: Any) -> None:
        nonlocal dateless
        if dateless:
            dateless = False
            for found in parsed.get("Buckets", []):
                found.pop("CreationDate", None)

    deployed.on("after-call.s3.ListBuckets", without_date)
    window = CleanupWindow(deployed, change)
    result = window.invoke(reads=Listed if batches == 2 else TeardownReads)
    assert fired, result.output
    assert ("Resuming the teardown" in result.output) == (run == "resumed")
    key = cleanup_outcome((window_read, fact, when, run, batches))
    after = window.deletes[sent:]
    batched = [v for o, p in after if o == "s3.DeleteObjects" for v in p["Delete"]["Objects"]]
    named = f"aws s3api delete-bucket --bucket {bucket} --region us-east-1"
    # Each version by an ID that names it alone: never null, nor a condition S3 checks only on a
    # key's current version (ADR 0015).
    assert all(v["VersionId"] != "null" and set(v) == {"Key", "VersionId"} for v in window.deleted())
    # Only versions listed under the lock, or the delete markers this run's own deletes left.
    assert all(named_by(v) in map(named_by, before) or v["Key"] in ("alertx/gone", *COORDINATION) for v in batched)

    if changed == "null-journal-replaced":
        # ADR 0014, fix round 6: the journal goes only "conditionally on the ETag this run wrote": a
        # successor's, written at null since, is another teardown's, and the run stops; the null
        # version this run listed was never named in a batch.
        assert result.exit_code == 1 and deployed.bucket_exists(), result.output
        assert f"s3://{bucket}/alertx/teardown.json changed: another teardown of this stack is running. Nothing " \
            "more is deleted." in result.output
        assert s3.get_object(Bucket=bucket, Key="alertx/teardown.json")["Body"].read() == b'{"successor": true}'
        assert "s3.DeleteBucket" not in [o for o, _ in after] and "alertx/stack.json" in deployed.keys()
        return
    if changed == "null-record":
        # ADR 0015: the record and the bucket stay with a version named by null: the record's own
        # too. Found before any of its versions is sent, so the record stays whole, as it reads.
        assert result.exit_code == 0 and deployed.bucket_exists(), result.output
        assert "alertx/stack.json" not in {v["Key"] for v in batched} and "s3.DeleteBucket" not in [o for o, _ in after]
        assert s3.get_object(Bucket=bucket, Key="alertx/stack.json")["Body"].read() == journal_body
        record = [v for v in before if v["Key"] == "alertx/stack.json"]
        assert {"Key": "alertx/stack.json", "VersionId": "null"} in record
        assert [v for v in stack_versions(bucket) if v["Key"] == "alertx/stack.json"] == record
        assert all(kept_lines(bucket, "alertx/stack.json", v["VersionId"]) in result.output for v in record), result.output
        # Codex round 4: S3 answers a versioned HEAD of a delete marker with 405; the null one here
        # is a marker, and its inspect command, as the shell passes it, finds it.
        assert "null" in {m["VersionId"] for m in s3.list_object_versions(
            Bucket=bucket, Prefix="alertx/stack.json").get("DeleteMarkers", [])}
        [line] = [line for line in result.output.splitlines()
                  if "list-object-versions" in line and "--prefix alertx/stack.json" in line and "'null'" in line]
        command = shlex.split(line)
        assert command[:3] == ["aws", "s3api", "list-object-versions"]
        args = dict(zip(command[3::2], command[4::2], strict=True))
        found = jmespath.search(args["--query"], s3.list_object_versions(Bucket=args["--bucket"], Prefix=args["--prefix"]))
        assert [(v["Key"], v["VersionId"]) for v in found] == [("alertx/stack.json", "null")]
        return
    if changed.startswith("null-"):
        # ADR 0015: a version named by null names whatever is written there next, and S3 checks a
        # delete's condition only on a key's current version: a batch never names one. It stays,
        # as it was or as written since, and is reported with its commands; so does the bucket.
        assert result.exit_code == 0 and deployed.bucket_exists(), result.output
        key_, body = {"null-listed": (EXTRA, b"this deployment's"), "null-replaced": (EXTRA, b"a later deploy's"),
                      "null-journal-listed": ("alertx/teardown.json", journal_body)}[changed]
        assert s3.get_object(Bucket=bucket, Key=key_, VersionId="null")["Body"].read() == body
        assert kept_lines(bucket, key_, "null") in result.output  # to inspect, then to delete
        assert "after you verify it's yours" in result.output
        assert f"aws s3api list-object-versions --bucket {bucket} --prefix alertx/" in result.output
        assert "s3.DeleteBucket" not in [o for o, _ in after] and "alertx/stack.json" in deployed.keys()
        return

    if fact == "replaced-unversioned":
        # ADR 0014, fix round 6: a bucket whose versioning isn't Enabled at cleanup keeps "the
        # bucket": with nothing of the stack's left in it to name too. Only the lock and the
        # journal go, each on this run's ETag; DeleteBucket is never sent.
        assert result.exit_code == 0 and deployed.bucket_exists(), result.output
        assert "s3.DeleteBucket" not in [o for o, _ in after] and batched == []
        assert f"The state bucket {bucket} doesn't have versioning enabled" in result.output
        assert f"Deleted the state bucket {bucket}." not in result.output and stack_versions(bucket) == []
        return
    if key[0] == "suspended":
        # ADR 0014, fix round 6: "A bucket whose versioning isn't Enabled at cleanup keeps every object
        # of the stack and the bucket: only the lock and the journal are deleted, each conditionally on
        # the ETag this run wrote, and every other version is reported with its command." What a batch
        # deleted before the change stands.
        assert result.exit_code == 0 and deployed.bucket_exists(), result.output
        assert "s3.DeleteBucket" not in [o for o, _ in after] and {v["Key"] for v in batched} <= set(COORDINATION)
        # The journal goes by its conditional delete, on this run's ETag (``bucket.delete_if``, the
        # only DeleteObject of it); once versioning reads otherwise, its versions never in a batch.
        reads = CLEANUP_READS[run, batches]
        at = reads.index(window_read) + (when == "after")
        if at <= reads.index(f"{BATCH}#{batches + 2}"):  # before its batch
            assert "alertx/teardown.json" not in {v["Key"] for v in batched}
        if at <= reads.index(JOURNAL):
            assert ("s3.DeleteObject", {"Bucket": bucket, "Key": "alertx/teardown.json"}) in after
        left = stack_versions(bucket)
        for v in left:
            if v["Key"] not in COORDINATION:  # each to inspect, then to delete
                assert kept_lines(bucket, v["Key"], v["VersionId"]) in result.output, result.output
        assert "alertx/stack.json" in {v["Key"] for v in left} and named in result.output
        if key[1:] == ("listed",):  # nothing of the stack's own
            assert [v for v in left if v["Key"] not in COORDINATION] == \
                [v for v in before if v["Key"] not in COORDINATION]
        elif key[1:] == ("first batch",) or batches == 2:
            assert {v["Key"] for v in left} >= {"alertx/terraform.tfstate", "alertx/terraform.tfvars.json"}
        assert "alertx/teardown.lock" not in {o["Key"] for o in s3.list_objects_v2(Bucket=bucket).get("Contents", [])}
        another_machine(monkeypatch)
        again = teardown("--stack", "alertx", "--yes", *died(deployed))
        assert again.exit_code == 0 and deployed.bucket_exists(), again.output
        assert f"The state bucket {bucket} doesn't have versioning enabled" in again.output
        return
    if fact == "suspended-once":
        # ADR 0015: once a batch reads versioning otherwise, "the rest of the stack's versions are
        # kept ... the record's too", though it reads Enabled again by the next: the journal goes
        # by its conditional delete, and the record and the bucket stay, reported.
        assert result.exit_code == 0 and deployed.bucket_exists(), result.output
        assert ("s3.DeleteObject", {"Bucket": bucket, "Key": "alertx/teardown.json"}) in after
        assert "s3.DeleteBucket" not in [o for o, _ in after] and {v["Key"] for v in batched} <= {"alertx/teardown.lock"}
        assert "alertx/stack.json" in deployed.keys()
        assert f"The state bucket {bucket} doesn't have versioning enabled now" in result.output
        record = [v for v in stack_versions(bucket) if v["Key"] == "alertx/stack.json"]
        assert record and all(f"--key alertx/stack.json --version-id {v['VersionId']}\n" in result.output for v in record)
        return
    if fact == "suspended-journal-changed":
        # ADR 0014, fix round 6: the journal goes only "conditionally on the ETag this run wrote":
        # a successor's journal is another teardown's, and the run stops, deleting nothing more.
        assert result.exit_code == 1 and deployed.bucket_exists(), result.output
        assert f"s3://{bucket}/alertx/teardown.json changed: another teardown of this stack is running. Nothing " \
            "more is deleted." in result.output
        assert s3.get_object(Bucket=bucket, Key="alertx/teardown.json")["Body"].read() == b'{"successor": true}'
        assert "alertx/teardown.json" not in {v["Key"] for v in batched} and "alertx/stack.json" in deployed.keys()
        assert f"aws s3api list-object-versions --bucket {bucket} --prefix alertx/" in result.output
        return
    if fact == "late-suspended":
        # docs/safety.md: "Cleanup's in-flight call is a delete of versions this run listed under its
        # lock, by version ID." After the last versioning read, the record's versions go by their IDs,
        # and DeleteBucket only deletes an empty bucket.
        assert result.exit_code == 0 and not deployed.bucket_exists(), result.output
        return
    if fact == "late-recreated":
        # docs/safety.md: "The residual is the gap between that re-read and `DeleteBucket`: a single
        # call. A bucket deleted and made again, empty, within it would be deleted."
        assert result.exit_code == 0 and not deployed.bucket_exists(), result.output
        return

    if key[0] in ("lock", "late-lock", "other-deployment"):
        # ADR 0015: "Some differences stop the run instead, and nothing more is deleted."
        assert result.exit_code == 1 and deployed.bucket_exists(), result.output
        assert "terraform destroy finished. Cleanup stopped. Re-run `alertx teardown` to finish." in result.output
        assert "s3.DeleteBucket" not in [o for o, _ in after]
        if key == ("other-deployment",):
            assert f"The stack record s3://{bucket}/alertx/stack.json isn't the one this run found under its lock " \
                "(another deployment now): nothing more is deleted." in result.output
            assert after == [("s3.DeleteObject", {"Bucket": bucket, "Key": "alertx/teardown.lock"})]  # its lock let go of
        elif key == ("lock",):
            assert "Another teardown took over the lock" in result.output and "it is left as it is" in result.output
            assert batched == []
        else:
            assert "this one stops, and deletes nothing more" in result.output
            # docs/safety.md, "A superseded worker": a teardown that lost its lock "can have one AWS call
            # already in flight". Cleanup's "is a delete of versions this run listed under its lock".
            assert [o for o, _ in after] == ([BATCH] if fact == "late-lock" else []) + ["s3.DeleteObject"]
        # The build brief: the bucket and its objects reported with their commands; another
        # teardown's or deploy's, maybe, so named for inspection, never offered for deletion.
        assert f"What is left of s3://{bucket}/alertx/ stays as it is. Inspect it: `aws s3api list-object-versions " \
            f"--bucket {bucket} --prefix alertx/`." in result.output
        assert "delete-object" not in result.output and named not in result.output
        # Each version this run listed and kept, by key and version ID, to inspect (codex round 2).
        kept = [v for v in stack_versions(bucket) if v in before]
        assert kept and all(inspect_line(bucket, v["Key"], v["VersionId"]) in result.output for v in kept), result.output
        if changed == "lock":
            assert died(deployed) == ("--force-unlock", "successor")
        another_machine(monkeypatch)
        again = teardown("--stack", "alertx", "--yes", *died(deployed))
        assert again.exit_code == 0 and not deployed.bucket_exists(), again.output
        return
    if fact == "late-other-deployment":
        # ADR 0015: the deletes after the release "name only versions this run listed or wrote": the
        # redeploy's record, written after the listing, stays, and so does its bucket.
        assert result.exit_code == 0 and deployed.bucket_exists(), result.output
        assert f"Deleted the versions of s3://{bucket}/alertx/ this run listed; the bucket stays: it holds other " \
            f"objects. Inspect it (`aws s3api list-object-versions --bucket {bucket}`)." in result.output
        assert json.loads(s3.get_object(Bucket=bucket, Key="alertx/stack.json")["Body"].read())["deployment_id"] == "d1"
        another_machine(monkeypatch)
        again = teardown("--stack", "alertx", "--yes")
        assert again.exit_code == 0 and not deployed.bucket_exists(), again.output
        return

    # ADR 0014, fix round 6: "A later date, or one that can't be read, keeps the bucket and names
    # it"; so too the marker a suspended bucket's release left, named only by null: it stays, and
    # is reported with its command, and so do the record and the bucket.
    assert result.exit_code == 0 and deployed.bucket_exists(), result.output
    assert "s3.DeleteBucket" not in [o for o, _ in after]
    if fact == "toggled":
        assert f"Deleted s3://{bucket}/alertx/" not in result.output and "Deleted the versions" not in result.output
        assert f"  aws s3api delete-object --bucket {bucket} --key alertx/teardown.lock --version-id null\n" \
            in result.output
        assert f"aws s3api list-object-versions --bucket {bucket} --prefix alertx/" in result.output
        assert {"Key": "alertx/teardown.lock", "VersionId": "null"} in stack_versions(bucket)
        assert "alertx/stack.json" in deployed.keys()
        return
    assert f"The state bucket {bucket} stays: it isn't the one this run listed under its lock (its creation date " \
        f"{'reads otherwise now' if fact == 'recreated' else 'could not be read'}). Inspect it (`aws s3api " \
        f"list-object-versions --bucket {bucket}`); after you verify it's yours, delete it: `{named}`." in result.output
    assert stack_versions(bucket) == []
    another_machine(monkeypatch)  # the next run, without a record of the stack, names the bucket again
    again = teardown("--stack", "alertx", "--yes")
    assert again.exit_code == 1 and named in again.output, again.output
    assert f"its state bucket {bucket} is there, without a stack record" in again.output


@pytest.mark.parametrize(("window_read", "fact", "when", "run", "mutation"),
                         [param for param in CALL_FAULTS if param.values[4] in OPENS])
def test_write_fault(deployed: Deployed, monkeypatch: pytest.MonkeyPatch,
                     window_read: str, fact: str, when: str, run: str, mutation: str) -> None:
    fired = False

    def take_over(edge: str, read: str) -> None:  # as --force-unlock does, from another machine
        nonlocal fired
        if fired or (edge, read) != (when, window_read):
            return
        fired = True
        boto3.client("s3").put_object(Bucket=deployed.bucket, Key="alertx/teardown.lock",
                                      Body=json.dumps({"nonce": "successor"}).encode())

    window = CallWindow(deployed, take_over, OPENS[mutation])
    result = window.invoke()
    assert fired, result.output
    reads = CALL_READS[mutation, run]
    # Each write before the takeover is sent; after the lock's re-read, the write it was read for too.
    then = reads[:reads.index(window_read) + (2 if fact == "late-lock" else 0)]
    sent = [read for edge, read in window.events if edge == "before" and read.startswith(WRITES)]
    assert sent == [read for read in then if read.startswith(WRITES)], result.output
    assert result.exit_code == 1 and not any(c.startswith("apply ") for c in deployed.terraform_calls()), result.output
    key = call_outcome((window_read, fact, when, run, mutation))
    if key[2:] == ("last write",):
        # ADR 0014: the lock is "released by a conditional delete, so it is never released or
        # taken from another teardown": the restore reads back, and the journal's removal reads
        # the lock first (ADR 0015) and stops. The journal and the successor's lock stay; nothing
        # claims nothing changed, and the run says the stack runs again, as it reads back, and
        # that the journal is kept (pi round 1, Sp-3).
        assert "Another teardown took over the lock" in result.output
        assert "Nothing changed" not in result.output and "alertx/teardown.json" in deployed.keys()
        assert "The stack was set back: it runs again. Read back: the schedule ENABLED;" in result.output
        assert f"What is left of the journal s3://{deployed.bucket}/alertx/teardown.json is kept" in result.output
        assert died(deployed) == ("--force-unlock", "successor")
    else:
        # ADR 0014, "Ownership before each mutation": the write the lock was read for is the last.
        stopped = "Another teardown took over the lock"
        if mutation == "restore":
            stopped = f"The stack's settings couldn't all be set back ({stopped}"
        assert stopped in result.output, result.output
    another_machine(monkeypatch)
    again = teardown("--stack", "alertx", "--yes", *died(deployed))
    assert again.exit_code == 0 and not deployed.bucket_exists(), again.output


@pytest.mark.parametrize("mutation", ["cancel", "handover"])
def test_a_reservation_not_found_at_the_gates_last_read_is_refused(deployed: Deployed, mutation: str) -> None:
    kept = holding(deployed.world)

    def not_found(edge: str, read: str) -> None:  # EC2 answers NotFound to the gate's re-read, once
        if (edge, read) == ("before", f"{SETTLED}#2"):
            raise ClientError({"Error": {"Code": "InvalidCapacityReservationId.NotFound", "Message": kept}},
                              "DescribeCapacityReservations")

    window = CallWindow(deployed, not_found)
    result = window.invoke(*flags_of(mutation, kept))
    assert result.exit_code == 1, result.output
    assert f"{kept} no longer carries alertx:stack=alertx: not " \
           f"{'cancelled' if mutation == 'cancel' else 'handed over'}." in result.output
    journal = deployed.journal()
    assert ("before", PENDING) in window.events and journal is not None and journal.get("pending") is None
    assert window.sent == []
    assert not any(c.startswith("apply ") for c in deployed.terraform_calls())
    assert deployed.schedule_state() == "DISABLED"
    assert (deployed.concurrency("alertx-cycle"), deployed.concurrency("alertx-settings")) == (0, 0)
    assert cancel(kept) in result.output.split("Reservations now:")[-1] and deployed.state(kept) == "active"


@pytest.mark.parametrize("removal", ["cleanup", "declined"])
def test_a_downgrade_between_journal_batches_keeps_the_rest_without_a_takeover(
        deployed: Deployed, monkeypatch: pytest.MonkeyPatch, removal: str) -> None:
    s3, bucket, journal = boto3.client("s3"), deployed.bucket, "alertx/teardown.json"
    monkeypatch.setattr("alertx.cli.bucket.BATCH", 1)  # a batch for each version: the journal's take several
    suspended: list[str] = []

    def change(edge: str, read: str) -> None:  # versioning suspended once the first batch of the journal's is sent
        if (edge, read) == ("before", "s3.ListObjectVersions") and removal == "declined":
            # Versions of the journal under this run's: other bytes, then this run's again (its ETag).
            body = s3.get_object(Bucket=bucket, Key=journal)["Body"].read()
            s3.put_object(Bucket=bucket, Key=journal, Body=json.dumps(json.loads(body)).encode())
            s3.put_object(Bucket=bucket, Key=journal, Body=body)
        if edge == "after" and read.startswith(BATCH) and not suspended and any(v["Key"] == journal for v in sent[-1:]):
            suspended.append(read)
            s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Suspended"})

    sent: list[dict[str, str]] = []
    """Each version this run's batches named, a batch of one each."""

    def batch(params: dict[str, Any], **_: Any) -> None:
        sent.extend(params["Delete"]["Objects"])

    deployed.on("provide-client-params.s3.DeleteObjects", batch)
    if removal == "cleanup":
        cleanup = CleanupWindow(deployed, change)
        result = cleanup.invoke("--delete-all")
    else:
        result = CallWindow(deployed, change, "declined").invoke()
    assert suspended, result.output
    # ADR 0015: a batch that reads versioning otherwise keeps the rest, which this run listed and
    # hasn't deleted; the journal this run wrote went by its own conditional delete, so no
    # takeover is read into what this run deleted itself. Each version kept is named.
    assert "another teardown of this stack is running" not in result.output, result.output
    assert result.exit_code == (0 if removal == "cleanup" else 1) and deployed.bucket_exists(), result.output
    left = [v for v in stack_versions(bucket) if v["Key"] == journal]
    assert left and all(f"--key {journal} --version-id {v['VersionId']}\n" in result.output for v in left)
    assert not any(named_by(v) in map(named_by, left) for v in sent)  # none named again once deleted
    if removal == "declined":
        assert "Nothing changed; the stack runs again." in result.output and "delete-bucket" not in result.output
    else:
        assert "alertx/stack.json" in deployed.keys() and "s3.DeleteBucket" not in [o for o, _ in cleanup.deletes]


def test_a_batch_that_deletes_some_versions_and_not_others_names_only_those_left(deployed: Deployed) -> None:
    s3, bucket, denied = boto3.client("s3"), deployed.bucket, "alertx/terraform.tfstate"
    withheld: list[dict[str, str]] = []
    """The versions S3 answers AccessDenied for: never deleted."""

    def deny(params: dict[str, Any], **_: Any) -> None:  # the first batch: S3 keeps one key, deletes its siblings
        if not withheld:
            withheld.extend(v for v in params["Delete"]["Objects"] if v["Key"] == denied)
            params["Delete"]["Objects"] = [v for v in params["Delete"]["Objects"] if v["Key"] != denied]

    def answer(parsed: dict[str, Any], **_: Any) -> None:
        if withheld and "Errors" not in parsed:
            parsed["Errors"] = [v | {"Code": "AccessDenied", "Message": "Access Denied"} for v in withheld]

    window = CleanupWindow(deployed, lambda *_: None)
    deployed.on("provide-client-params.s3.DeleteObjects", deny)
    deployed.on("after-call.s3.DeleteObjects", answer)
    result = window.invoke()
    [(_, first)] = [d for d in window.deletes if d[0] == BATCH][:1]
    siblings = [v for v in first["Delete"]["Objects"] if v["Key"] != denied]
    assert withheld and siblings, result.output
    left = stack_versions(bucket)
    assert all(v in left for v in withheld) and not any(v in left for v in siblings)  # as S3 answered
    # ADR 0015: a cleanup that stops names each version it listed and didn't delete, with its
    # inspect command: the one S3 refused, never a sibling the same batch deleted.
    assert result.exit_code == 1 and f"Could not delete s3://{bucket}/{denied} (AccessDenied" in result.output
    assert all(inspect_line(bucket, denied, v["VersionId"]) in result.output for v in withheld), result.output
    assert not any(f"[?VersionId=='{v['VersionId']}']" in result.output for v in siblings), result.output


DECLINE_READS = ["s3.ListObjectVersions", f"{LOCK}#5", JOURNAL, f"{LOCK}#6", VERSIONING, BATCH, RELEASE]
"""A declined plan's journal removal, once the restore reads back (ADR 0015), as the state's
cleanup removes it: its versions listed while this run holds the lock; the lock read, then the
journal's conditional delete on this run's ETag; the lock read again, then versioning, then the
batch of its versions and the marker that delete left. Last, the run lets go of its lock."""
DECLINE_ROWS = [("s3.ListObjectVersions", "lock", "before", "declined", "journal"),
                ("s3.ListObjectVersions", "denied", "before", "declined", "journal"),
                (f"{LOCK}#5", "lock", "before", "declined", "journal"),
                (f"{LOCK}#5", "journal-changed", "after", "declined", "journal"),
                (f"{LOCK}#6", "lock", "before", "declined", "journal"),
                (VERSIONING, "suspended", "before", "declined", "journal"),
                (VERSIONING, "null-journal-replaced", "before", "declined", "journal")]
"""The lock taken over before each read of the window that sees it: before the journal's delete,
or after it; the journal's listing answered AccessDenied; the journal another writer's (other bytes) just before that delete; versioning
suspended before its read; and this run's journal named by null when listed, then a successor's
lock and journal written there, in a suspension, after the window's last lock read."""


def decline_outcome(row: tuple[str, str, str, str, str]) -> tuple[str, ...]:
    read, fact, *_ = row
    if fact == "lock":
        return fact, "after its delete" if DECLINE_READS.index(read) > DECLINE_READS.index(JOURNAL) else "before its delete"
    return (fact,)


DECLINE_FAULTS = [pytest.param(*row, marks=() if sentinel(i, DECLINE_ROWS, decline_outcome) else (FULL,))
                  for i, row in enumerate(DECLINE_ROWS)]
DECLINE_OUTCOMES = {("lock", "before its delete"), ("lock", "after its delete"), ("journal-changed",), ("suspended",),
                    ("null-journal-replaced",), ("denied",)}


def test_every_observed_decline_journal_read_has_a_fault_row(deployed: Deployed) -> None:
    window = CallWindow(deployed, lambda *_: None, "declined")
    result = window.invoke()
    assert result.exit_code == 1 and "Nothing changed; the stack runs again." in result.output, result.output
    reads = [read for edge, read in window.events if edge == "before"]
    # From the journal's listing to the run's end, every read and delete, in order; and both ways:
    # each row's read is observed, and each evidence read observed has a row.
    assert reads[reads.index("s3.ListObjectVersions"):] == DECLINE_READS
    assert {read for read, *_ in DECLINE_ROWS} == {read for read in DECLINE_READS if not read.startswith("s3.Delete")}


@pytest.mark.parametrize(("window_read", "fact", "when", "run", "removal"), DECLINE_FAULTS)
def test_decline_journal_fault(deployed: Deployed, window_read: str, fact: str, when: str, run: str,
                               removal: str) -> None:
    s3, bucket, journal = boto3.client("s3"), deployed.bucket, "alertx/teardown.json"
    fired = False

    def change(edge: str, read: str) -> None:
        nonlocal fired
        if (edge, read) == ("before", "s3.ListObjectVersions") and fact == "null-journal-replaced":
            body = s3.get_object(Bucket=bucket, Key=journal)["Body"].read()  # this run's journal, written again as it is
            s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Suspended"})
            s3.put_object(Bucket=bucket, Key=journal, Body=body)
            s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
        if fired or (edge, read) != (when, window_read):
            return
        fired = True
        if fact == "denied":
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "Access Denied"}}, "ListObjectVersions")
        if fact in ("suspended", "null-journal-replaced"):
            s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Suspended"})
        if fact in ("lock", "null-journal-replaced"):
            s3.put_object(Bucket=bucket, Key="alertx/teardown.lock", Body=json.dumps({"nonce": "successor"}).encode())
        if fact in ("journal-changed", "null-journal-replaced"):
            s3.put_object(Bucket=bucket, Key=journal, Body=b'{"successor": true}')

    window = CallWindow(deployed, change, "declined")
    result = window.invoke()
    assert fired, result.output
    key = decline_outcome((window_read, fact, when, run, removal))
    # A decline exits 1 whatever its journal's removal finds, and never offers the running
    # stack's bucket for deletion.
    assert result.exit_code == 1 and deployed.bucket_exists(), result.output
    assert "delete-bucket" not in result.output and deployed.schedule_state() == "ENABLED"
    left = [v for v in stack_versions(bucket) if v["Key"] == journal]
    if key[0] in ("lock", "journal-changed", "denied"):
        # ADR 0014: the journal goes only "conditionally on the ETag this run wrote", and only while
        # the lock reads this run's: the run stops, saying the stack runs again, set back and read
        # back, and that what is left of the journal is kept (pi round 1, Sp-3); so it does on any
        # error there (codex round 3).
        assert {"lock": "Another teardown took over the lock",
                "journal-changed": f"s3://{bucket}/{journal} changed: another teardown of this stack is running.",
                "denied": "(AccessDenied) when calling the ListObjectVersions operation"}[key[0]] in result.output
        assert "The stack was set back: it runs again. Read back: the schedule ENABLED;" in result.output
        assert f"What is left of the journal s3://{bucket}/{journal} is kept" in result.output
        assert "Nothing changed" not in result.output and left
        if key == ("lock", "before its delete"):
            assert JOURNAL not in [read for edge, read in window.events if edge == "before"]
        if key[0] == "journal-changed":
            assert s3.get_object(Bucket=bucket, Key=journal)["Body"].read() == b'{"successor": true}'
        elif key[0] == "denied":
            assert JOURNAL not in [read for edge, read in window.events if edge == "before"]
        else:
            assert died(deployed) == ("--force-unlock", "successor")
        return
    # Versioning that reads otherwise keeps the journal's versions, each named with its command
    # (ADR 0015): the null one, a successor's since, too, to delete only after you verify it's yours.
    assert "Nothing changed; the stack runs again." in result.output
    assert left and all(f"  aws s3api delete-object --bucket {bucket} --key {journal} --version-id {v['VersionId']}\n"
                        in result.output for v in left)
    assert "delete each after you verify it's yours" in result.output
    if fact == "null-journal-replaced":
        assert s3.get_object(Bucket=bucket, Key=journal)["Body"].read() == b'{"successor": true}'
        assert died(deployed) == ("--force-unlock", "successor")
        assert "Another teardown holds this stack's lock now: it is left as it is." in result.output


def destructive_calls(trees: dict[str, Any] | None = None) -> set[str]:
    """Each call site in teardown and its gate that may change AWS: an operation, not a read, of
    a service alertx.cli makes a client of; a function of alertx.cli that makes one (a bucket
    helper that deletes or writes the state, say); and the destroy's apply. However it is spelled
    (``getattr`` too), by site: a second site of a call already covered is a new obligation."""
    from test_module_boundaries import cli_trees, mutating_helpers, mutation_sites

    trees = trees or cli_trees()
    sites = mutation_sites(trees, ("teardown", "gate"), {"applying"} | mutating_helpers(trees))
    assert len(sites) == len(set(sites))
    return set(sites)


def test_the_completeness_rule_sees_each_spelling_of_a_new_destructive_call() -> None:
    """pi round 1, Sp-1: another service's client, ``getattr``, and a new bucket helper."""
    import ast

    from test_module_boundaries import cli_trees

    trees = cli_trees()
    trees["teardown"].body += ast.parse(
        "def probe(self, s3):\n    self.client('sns').publish(TopicArn='t', Message='m')\n"
        "    getattr(s3, 'delete_object')(Bucket='b', Key='k')\n    bucket.wipe(s3, 'b')\n").body
    trees["bucket"].body += ast.parse(
        "def wipe(s3, bucket):\n    s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={})\n").body
    assert destructive_calls(trees) - destructive_calls() == {
        "teardown.probe:publish", "teardown.probe:delete_object", "teardown.probe:wipe"}


def write_rows(mutation: str, write: str) -> list[tuple[str, str, str, str, str]]:
    """The fence's or the restore's rows in the window of each ``write``."""
    windows = {(path, read) for path in WRITE_PATHS if path[0] == mutation for sent, window in zip(
        [r for r in CALL_READS[path] if r.startswith(WRITES)], write_windows(CALL_READS[path]))
        if sent.startswith(write) for read in window}
    return [row for row in CALL_ROWS if ((row[4], row[3]), row[0]) in windows]


DESTRUCTIVE: dict[str, list[Any]] = {
    "teardown.destroy:applying": ROWS,  # terraform apply, the destroy
    "teardown.cancel:cancel_capacity_reservation": [row for row in CALL_ROWS if row[4] == "cancel"],
    "teardown.hand_over:delete_tags": [row for row in CALL_ROWS if row[4] == "handover"],
    **{f"teardown.{mutation}:{xform}": write_rows(mutation, write) for mutation, xform, write in (
        ("fence", "update_schedule", "scheduler.UpdateSchedule"),
        ("fence", "put_function_concurrency", "lambda.PutFunctionConcurrency"),
        ("restore", "update_schedule", "scheduler.UpdateSchedule"),
        ("restore", "put_function_concurrency", "lambda.PutFunctionConcurrency"),
        ("restore", "delete_function_concurrency", "lambda.DeleteFunctionConcurrency"))},
    "teardown.delete_listed:delete_batch": [row for row in CLEANUP_ROWS if row[1].removeprefix("late-") in (
        "suspended", "lock", "toggled", "null-listed", "null-journal-listed", "null-replaced", "null-journal-replaced", "null-record",
        "suspended-once")] + [row for row in DECLINE_ROWS if row[0] in (f"{LOCK}#6", VERSIONING)],
    "teardown.release:delete_if": [row for row in CLEANUP_ROWS if cleanup_outcome(row) == ("lock", "at the release")],
    # The journal's conditional removal: in a bucket without versioning Enabled, or once it reads otherwise.
    "teardown.remove_journal:delete_if": [row for row in CLEANUP_ROWS if cleanup_outcome(row) in (
        ("suspended", "listed"), ("suspended-once",), ("suspended-journal-changed",), ("replaced-unversioned",),
        ("null-journal-listed",), ("null-journal-replaced",))] + [row for row in DECLINE_ROWS if row[0] in (
        "s3.ListObjectVersions", f"{LOCK}#5")],
    "teardown.remove_state:delete_bucket": [row for row in CLEANUP_ROWS if row[1].removeprefix("late-") in (
        "recreated", "date-unreadable", "date-absent", "toggled", "replaced-unversioned")],
}
"""Each destructive call site in teardown, and the matrix rows that change its evidence."""
NOT_DESTRUCTIVE = {site: "the lock's and the journal's conditional writes: they record, and delete nothing"
                   for site in ("teardown.acquire:put_if", "teardown.acquire:put_if#2", "teardown.persist:put_if")}


def test_the_matrix_covers_every_destructive_call_teardown_makes() -> None:
    """A destructive call site added to teardown or its gate without matrix rows fails here, a
    second site of a call already covered too (ADR 0015)."""
    assert destructive_calls() == set(DESTRUCTIVE) | set(NOT_DESTRUCTIVE)
    assert all(DESTRUCTIVE.values())


NO_ROW = {("fresh", 2): {*LISTED, f"{CLEANUP_LOCK}#2", f"{VERSIONING}#2", f"{VERSIONING}#4", f"{VERSIONING}#5",
                         f"{VERSIONING}#6", "s3.ListObjectVersions#2", "s3.ListBuckets#2"}}
"""Each evidence read of a cleanup window without a row of its own, by name: of two ordinary
batches, all but the lock's and versioning's between them (the one-batch windows' rows read the
same evidence elsewhere). A read new to that window fails the trace test, not exempted here."""


def no_row(run: str, batches: int) -> set[str]:
    return NO_ROW.get((run, batches), set())
BATCHES_AFTER = (BATCH, *(f"{BATCH}#{n}" for n in range(2, 6)), RELEASE)
"""The deletes a row changes its fact just after: events of the window, not reads."""


@pytest.mark.parametrize(("run", "batches"), list(CLEANUP_READS))
def test_every_observed_cleanup_read_has_a_fault_row(deployed: Deployed, run: str, batches: int) -> None:
    if run == "resumed":
        def interrupt(_when: str, _read: str) -> None:
            raise RuntimeError("interrupted after approval")
        assert Window(deployed, interrupt).invoke().exit_code == 1
    window = CleanupWindow(deployed, lambda *_: None)
    result = window.invoke(reads=Listed if batches == 2 else TeardownReads)
    assert result.exit_code == 0 and not deployed.bucket_exists(), result.output
    reads = [kind for when, kind in window.events if when == "before"]
    assert reads == CLEANUP_READS[run, batches]
    # Both ways: each row's read is observed, and each evidence read observed has a row, but the
    # deletes themselves and the reads no_row names.
    evidence = {read for read in reads if not read.startswith("s3.Delete")} - no_row(run, batches)
    assert {read for read, _, _, r, b in CLEANUP_ROWS if (r, b) == (run, batches)} - set(BATCHES_AFTER) == evidence


@pytest.mark.parametrize("run", ["fresh", "resumed"])
def test_cleanup_stops_at_conditional_lock_release(deployed: Deployed, run: str) -> None:
    if run == "resumed":
        def interrupt(_when: str, _read: str) -> None:
            raise RuntimeError("interrupted after approval")
        stopped = Window(deployed, interrupt).invoke()
        assert stopped.exit_code == 1 and "interrupted after approval" in stopped.output

    def take_over(params: dict[str, Any], **_: Any) -> None:
        if params["Key"] == "alertx/teardown.lock":
            boto3.client("s3").put_object(Bucket=deployed.bucket, Key=params["Key"],
                                         Body=json.dumps({"nonce": "successor"}).encode())

    # ADR 0014: a conditional release that finds the lock taken over stops the run.
    deployed.on("provide-client-params.s3.DeleteObject", take_over)
    result = Window(deployed, lambda *_: None).invoke()
    assert sum(c.startswith("apply ") for c in deployed.terraform_calls()) == 1
    assert ("Resuming the teardown" in result.output) == (run == "resumed")
    assert result.exit_code == 1 and "this one stops, and deletes nothing more" in result.output, result.output
    assert deployed.bucket_exists() and died(deployed) == ("--force-unlock", "successor")
    assert "terraform destroy finished. Cleanup stopped." in result.output


def test_inventory_scans_each_enabled_region_once(deployed: Deployed) -> None:
    regions = sorted(r["RegionName"] for r in boto3.client("ec2").describe_regions()["Regions"])
    assert len(regions) >= 2
    scans: list[str] = []
    live: dict[str, str] = {}

    def inject(when: str, read: str) -> None:
        if (when, read) == ("before", "ec2.DescribeRegions"):
            for region in (regions[0], regions[-1]):
                live[tagged(region)] = region

    window = Window(deployed, inject)

    def scanned(params: dict[str, Any], context: dict[str, Any], **_: Any) -> None:
        if window.active and params.get("Filters") == [{"Name": "tag:alertx:stack", "Values": ["alertx"]}]:
            scans.append(context["client_region"])

    deployed.on("provide-client-params.ec2.DescribeCapacityReservations", scanned)
    result = window.invoke()
    assert result.exit_code == 1 and "new since the plan" in result.output, result.output
    assert Counter(scans) == Counter(regions)
    assert len(live) == 2 and all(cancel(id_, region) in result.output for id_, region in live.items())


@pytest.mark.parametrize("changed", [False, True], ids=["matching", "changed"])
def test_destroy_with_carried_left_out_request(
    deployed: Deployed, monkeypatch: pytest.MonkeyPatch, changed: bool
) -> None:
    kept = interrupted_export_with_kept_hold(deployed, monkeypatch)

    def during_gate(edge: str, read: str) -> None:
        if changed and (edge, read) == ("before", "dynamodb.GetItem/left-out"):
            document(deployed, version=2)  # training no longer exists in the current Requests

    window = Window(deployed, during_gate)
    result = window.invoke("--export-to", "resumed.yaml")

    assert ("before", "dynamodb.GetItem/left-out") in window.events
    assert backup.load(Path("resumed.yaml").read_text())["requests"] == []
    assert deployed.state(kept) == "active"
    applies = deployed.terraform_calls().count("apply -input=false deploy.tfplan")
    if changed:
        assert result.exit_code == 1 and applies == 1, result.output
        assert "The Requests to leave out of the export changed since it was written (now none)" in result.output
        assert deployed.bucket_exists()
    else:
        assert result.exit_code == 0 and applies == 2, result.output
        assert window.events[-1] == ("after", "file.ExportDigest") and not deployed.bucket_exists()


@pytest.mark.real_waits  # the destroy deletes the tables again: the config table's own delete must be done
@pytest.mark.parametrize("choice", ["inherited", "lost"])
def test_destroy_with_config_table_gone(deployed: Deployed, monkeypatch: pytest.MonkeyPatch, choice: str) -> None:
    path = Path.cwd() / "inherited.yaml"

    def interrupt(when: str, kind: str) -> None:
        raise RuntimeError("stop after publishing the export")

    first = Window(deployed, interrupt).invoke("--export-to", str(path))
    assert first.exit_code == 1 and path.is_file()
    db = boto3.client("dynamodb")
    db.delete_table(TableName=deployed.world.config_table_name)
    approved = path.read_bytes()
    if choice == "lost":
        path.unlink()

    def change(when: str, kind: str) -> None:
        if choice == "lost" and (when, kind) == ("after", "dynamodb.DescribeTable/alertx-config"):
            path.write_bytes(b"file recreated after accepting the loss")
        elif (when, kind) == ("before", "file.ExportDigest"):
            path.unlink()

    window = Window(deployed, change)
    if choice == "lost":
        result = window.invoke("--export-lost", answers="destroy without export\n")
        assert result.exit_code == 0 and not deployed.bucket_exists(), result.output
        assert window.events[-1] == ("after", "dynamodb.DescribeTable/alertx-config")
        assert ("before", "file.ExportDigest") not in window.events
        assert path.read_bytes() == b"file recreated after accepting the loss"
    else:
        result = window.invoke()
        assert result.exit_code == 1 and "restore it, or re-run with `--export-lost`" in result.output, result.output
    reads = [kind for edge, kind in window.events if edge == "before"]
    tail = ["s3.GetObject/alertx/teardown.lock", "dynamodb.DescribeTable/alertx-state",
            "dynamodb.DescribeTable/alertx-config"]
    if choice == "inherited":
        tail.append("file.ExportDigest")
    assert reads[-len(tail):] == tail
    assert sum(c.startswith("apply ") for c in deployed.terraform_calls()) == int(choice == "lost")
    if choice == "inherited":
        path.write_bytes(approved)
        another_machine(monkeypatch)
        again = teardown("--stack", "alertx", "--yes")
        assert again.exit_code == 0 and not deployed.bucket_exists(), again.output


def test_export_observer_preserves_the_file_error(emulator: Any, tmp_path: Path) -> None:
    from alertx.cli.teardown import Unobserved

    class Unreadable(Path):
        def read_bytes(self) -> bytes:
            raise OSError("read failed")

    outcomes = []

    class Observer(Unobserved):
        def before_export(self, path: Path) -> None:
            pass

        def after_export(self, path: Path, outcome: Any) -> None:
            outcomes.append(outcome)
            raise RuntimeError("observer failed")

    path = Unreadable(tmp_path / "export.yaml")
    path.touch()
    with pytest.raises(OSError, match="read failed") as error:
        TeardownReads(boto3.Session(), "us-east-1", Observer()).export_digest(path)
    assert outcomes == [error.value]
