import io
import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import boto3
import click
from click.testing import CliRunner, Result
import pytest

from alertx.cli import fields as request_fields
from alertx import validation
from alertx.cli import main, questions, requests


@pytest.mark.parametrize(
    ("kind", "count", "expected"),
    [
        ("g5.xlarge", 2, "2 GPUs, 48 GiB GPU memory, 8 vCPUs"),
        ("g6f.xlarge", 8000000, "8000000 GPU partitions (1000000 physical GPUs), 24000000 GiB GPU memory, 32000000 vCPUs"),
        ("p5.48xlarge", 1, "8 GPUs, 640 GiB GPU memory, 192 vCPUs"),
        ("inf1.xlarge", 2, "2 Inferentia chips, 8 vCPUs"),
        ("p6e-gb200.36xlarge", 1, "4 GPUs, 740.1 GiB GPU memory, 144 vCPUs"),
        ("p5.48xlarge", 2000, "16000 GPUs, 1280000 GiB GPU memory, 384000 vCPUs"),
        ("inf2.xlarge", 2, "2 Inferentia2 chips, 8 vCPUs"),
        ("trn1.32xlarge", 1, "16 Trainium chips, 128 vCPUs"),
        ("trn2.48xlarge", 1, "16 Trainium2 chips, 192 vCPUs"),
        ("f1.2xlarge", 1, "1 FPGA, 8 vCPUs"),
        ("f2.6xlarge", 2, "2 FPGAs, 48 vCPUs"),
    ],
)
def test_candidate_accelerator_totals(kind: str, count: int, expected: str) -> None:
    root = Path(__file__).resolve().parents[1]
    facts = json.loads((root / "tests/fixtures/instance-types.json").read_text())
    facts.update(json.loads((root / "tests/accelerators.json").read_text()))
    assert questions.totals(facts[kind], count) == expected


def test_flags_can_express_each_candidates_partial_answer() -> None:
    from alertx.cli.fields import candidate

    assert candidate("g5.xlarge:1:us-east-1:partial", False)["partial"]
    selected = candidate("g5.xlarge:1:us-east-1:use1-az1:full", True)
    assert selected["availability_zone_ids"] == ["use1-az1"] and not selected["partial"]


class StackSession:
    """An admin login whose Lambda returns deterministic assessment facts."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.saved: list[dict[str, Any]] = []
        self.admin = Mock()
        self.committed_edit: dict[str, Any] | None = None
        self.free = 2
        self.covered = True
        self.zones = {"use1-az1": "us-east-1b"}
        monkeypatch.setattr(questions, "interactive", lambda: True)
        monkeypatch.setattr(boto3, "Session", lambda: self.admin)
        monkeypatch.setattr(requests, "deployed", lambda *_: (Mock(region="us-east-1"), "alias"))
        monkeypatch.setattr(requests, "invoke", self.invoke)

    def invoke(self, session: Any, stack: Any, alias: str, op: str, *args: Any, **fields: Any) -> dict[str, Any]:
        if op == "ls":
            return {"requests": self.saved.copy(), "version": 2}
        if op == "lookup":
            return {
                "frequency": 5,
                "cooldown": 7,
                "facts": {"VCpuInfo": {"DefaultVCpus": 4}},
                "zones": self.zones,
                "quota": (
                    [{"code": "L-family", "value": 10, "free": self.free, "running": 5, "reserved": 3}]
                    if self.covered
                    else []
                ),
            }
        if op == "receipt" and "edit_name" in fields:
            if self.committed_edit is None:
                return {"committed": False}
            return {"committed": True, "based_on": 2, "request": self.committed_edit}
        if op == "receipt":
            return {"committed": True}
        if op == "edit":
            self.saved.clear()
        assert op in ("add", "edit")
        self.saved.append(fields["request"])
        return {"version": 3}


def run(args: list[str], answers: list[str]) -> Result:
    result = CliRunner().invoke(main, ["request", *args], input="\n".join(answers) + "\n")
    assert result.exit_code == 0, result.output
    return result


@pytest.mark.parametrize("answer", ["yes", "y", "YES", " yes", "yes "])
def test_shortfall_is_reported_and_filed_only_on_exact_yes(monkeypatch: pytest.MonkeyPatch, answer: str) -> None:
    stack = StackSession(monkeypatch)
    result = run(
        ["add", "--name", "train", "--candidate", "m5.large:2:us-east-1", "--schedule", "continuous"],
        ["", answer, "yes", ""],
    )
    assert "Short by 6 vCPUs." in result.output
    assert "Increase L-family from 10 to 16 vCPUs." in result.output
    assert "Non-G instance type. AleRTX primarily watches G-family GPUs." in result.output
    assert "Request name" not in result.output and "Instance count" not in result.output
    assert "Family usage: 5 running On-Demand vCPUs outside reservations, 3 reserved vCPUs." in result.output
    assert "Quota L-family in us-east-1: 10 vCPUs, 2 free, 8 needed." in result.output
    assert "File this quota increase? Type yes to file" in result.output
    if answer == "yes":
        assert "Filed quota increase." in result.output
        stack.admin.client.assert_called_once_with("service-quotas", region_name="us-east-1")
        stack.admin.client.return_value.request_service_quota_increase.assert_called_once_with(
            ServiceCode="ec2", QuotaCode="L-family", DesiredValue=16
        )
    else:
        stack.admin.client.assert_not_called()


def test_uncovered_family_message(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.covered = False
    result = run(["add", "--name", "train", "--candidate", "q9.large:1:us-east-1"], ["", "", "no"])
    assert "No Running On-Demand vCPU quota covers q9.large." in result.output
    assert not stack.saved


def test_combined_quota_counts_only_largest_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 12
    stack.saved.append(
        dict(
            name="existing",
            mode="hold",
            candidates=[
                request_fields.candidate(c, False) for c in ("g4dn.xlarge:2:us-east-1", "g5.xlarge:1:us-east-1")
            ],
        )
    )
    result = run(
        [
            "add",
            "--mode",
            "hold",
            "--ends",
            "8h",
            "--matching",
            "open",
            "--no-partial",
            "--candidate",
            "g4dn.xlarge:2:us-east-1",
        ],
        ["new", "", "", "", "yes", ""],
    )
    assert result.output.count("Combined quota warning: concurrent Holds compete for quota.") == 1
    assert "16 vCPUs needed (existing, new), 12 free" in result.output


def test_edit_prefills_every_candidate_and_schedule(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    before: dict[str, Any] = dict(
        name="train",
        mode="hold",
        hold_end={"kind": "duration", "hours": 8},
        instance_match_criteria="targeted",
        search_schedule=request_fields.schedule("MON 09:00-10:00 UTC"),
        candidates=[request_fields.candidate("g5.xlarge:2:us-east-1:use1-az1", True)],
    )
    stack.saved.append(before)
    result = run(["edit", "train"], ["", "", "", "", "", "", "", "3", "", "", "", "", "", "yes"])
    for shown in (
        "[hold]",
        "[8h]",
        "[targeted]",
        "[MON 09:00-10:00 UTC]",
        "[g5.xlarge]",
        "[2]",
        "use1-az1 (us-east-1b)",
        "[use1-az1]",
    ):
        assert shown in result.output
    assert stack.saved == [before | {"candidates": [before["candidates"][0] | {"instance_count": 3}]}]


def test_request_field_flags_and_questions_have_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    # Save is consent, not a field. --yes turns off questions; --stack and
    # the two resend parameters also describe the command, not the Request.
    control = {"stack", "yes", "op_id", "based_on"}
    parts = {"candidate.type", "candidate.count", "candidate.region", "candidate.az_ids", "candidate.partial"}
    for command in (requests.add, requests.edit):
        fields = {p.name for p in command.params} - control
        schedule = {"when", "no_schedule"} if command is requests.edit else {"search_schedule"}
        candidates = (
            {"candidate", "add_candidate", "at", "remove_candidate", "move_candidate"}
            if command is requests.edit
            else {"candidates"}
        )
        fields.remove("candidate_tags")
        fields.remove("partial")  # asked per Candidate: candidate.partial
        fields.add("candidate.tags")
        tags = {"tags", "untag", "clear_tags"} if command is requests.edit else {"tags"}
        groups = {"groups", "ungroup", "clear_groups"} if command is requests.edit else {"groups"}
        assert schedule | candidates | tags | groups <= fields
        expected = (fields - schedule - candidates - tags - groups) | {"search_schedule", "candidates", "tags", "groups"} | parts
        assert {q.field for q in questions.Question} == expected


def test_failed_optional_quota_filing_keeps_request_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    from botocore.exceptions import ClientError

    stack = StackSession(monkeypatch)
    stack.admin.client.return_value.request_service_quota_increase.side_effect = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "denied"}}, "RequestServiceQuotaIncrease"
    )
    result = run(["add", "--candidate", "g5.xlarge:2:us-east-1"], ["train", "", "", "yes", "yes", ""])
    assert "Could not file the quota increase" in result.output
    assert stack.saved[0]["name"] == "train"


def test_cost_uses_stack_settings_and_candidate_count(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    result = run(["add", "--name", "train", "--candidate", "g5.xlarge:2:us-east-1"], ["", "", "no"])
    assert "206 successful Probes/day" in result.output
    assert "7-minute cooldown" in result.output
    assert "2 instances × 1 minute of On-Demand" in result.output


def test_complete_flags_show_assessment_without_prompting_or_filing(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    monkeypatch.setattr(questions, "interactive", lambda: False)
    result = run(["add", "--name", "train", "--mode", "notify", "--candidate", "p5.48xlarge:2:us-east-1", "--yes"], [])
    assert (
        "Short by 6 vCPUs." in result.output and "Consider EC2 Capacity Blocks for P-family instances." in result.output
    )
    assert "Type yes" not in result.output
    stack.admin.client.assert_not_called()
    assert stack.saved[0]["name"] == "train"


def test_second_request_offers_previous_schedule_and_new_name(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    schedule = "MON 09:00-10:00 UTC"
    result = run(
        ["add", "--candidate", "g4dn.xlarge:1:us-east-1", "--schedule", schedule],
        ["", "", "yes", "y", "", "", "", "", "", "", "", "", "yes", ""],
    )
    assert "[MON 09:00-10:00 UTC]" in result.output
    assert [r["name"] for r in stack.saved] == ["request-1", "request-2"]
    assert all(r["search_schedule"] == request_fields.schedule(schedule) for r in stack.saved)


def test_edit_keeps_per_candidate_partial_override(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    stack.saved.append(
        dict(name="train", mode="notify", candidates=[request_fields.candidate("g5.xlarge:1:us-east-1", False)])
    )
    run(["edit", "train", "--candidate", "g5.xlarge:2:us-east-1:partial", "--no-partial", "--yes"], [])
    assert stack.saved[0]["candidates"][0]["partial"]


def test_continuous_answer_removes_schedule_through_edit_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.saved.append(
        dict(
            name="train",
            mode="notify",
            search_schedule=request_fields.schedule("MON 09:00-10:00 UTC"),
            candidates=[request_fields.candidate("g5.xlarge:1:us-east-1", False)],
        )
    )
    run(["edit", "train", "--schedule", "continuous", "--yes"], [])
    assert "search_schedule" not in stack.saved[0]


def test_uncertain_interactive_save_prints_replayable_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    import shlex
    from types import SimpleNamespace

    stack = StackSession(monkeypatch)
    stack.free = 100
    original_invoke = stack.invoke
    saved = []

    def lost(session: Any, found: Any, alias: str, op: str, *args: Any, **fields: Any) -> dict[str, Any]:
        if op == "add":
            saved.append((args[0], fields["request"]))
            if len(saved) > 1:
                return {"confirm_version": 2, "holds": [], "pending": True}
            raise click.ClickException("Whether the Request was saved is unknown.")
        return original_invoke(session, found, alias, op, *args, **fields)

    monkeypatch.setattr(requests, "deployed", lambda *_: (SimpleNamespace(region="us-east-1", name="lab"), "alias"))
    monkeypatch.setattr(requests, "invoke", lost)
    result = CliRunner().invoke(
        main,
        ["request", "add", "--candidate", "g5.xlarge:2:us-east-1:partial"],
        input="train\nhold\n8h\ntargeted\n\n\nMON 09:00-10:00 UTC\nyes\n",
    )
    assert result.exit_code == 1
    [line] = [line for line in result.output.splitlines() if line.startswith("alertx request add ")]
    args = shlex.split(line)
    assert "--yes" not in args
    again = CliRunner().invoke(main, args[1:], input="n\n")
    assert "Start a separate search?" in again.output
    assert again.exit_code == 1 and len(saved) == 2 and saved[0] == saved[1]


@pytest.mark.parametrize("command", ["add", "edit"])
def test_resend_skips_field_questions_and_quota_filing(monkeypatch: pytest.MonkeyPatch, command: str) -> None:
    stack = StackSession(monkeypatch)
    item = request_fields.candidate("g5.xlarge:2:us-east-1", False)
    stack.saved.append(dict(name="train", mode="notify", candidates=[item]))
    stack.committed_edit = stack.saved[0] | {"candidates": [item | {"instance_count": 3}]}
    args = ["--name", "train", "--candidate", "g5.xlarge:2:us-east-1"] if command == "add" else ["train", "--candidate", "g5.xlarge:3:us-east-1"]
    result = CliRunner().invoke(main, ["request", command, *args, "--yes", "--op-id", "11111111-1111-4111-8111-111111111111"])
    assert result.exit_code == 0, result.output
    assert "File this quota increase?" not in result.output
    stack.admin.client.assert_not_called()


@pytest.mark.parametrize("command", ["add", "edit"])
def test_old_lambda_without_assessment_saves_flag_request(monkeypatch: pytest.MonkeyPatch, command: str) -> None:
    invoke = requests.invoke
    stack = StackSession(monkeypatch)

    if command == "edit":
        stack.saved.append(dict(name="train", mode="notify", candidates=[request_fields.candidate("g5.xlarge:2:us-east-1", False)]))

    def older(session: Any, found: Any, alias: str, op: str, *args: Any, **fields: Any) -> dict[str, Any]:
        if op == "lookup":
            reply = {"api": 1, "ok": False, "error": "unknown op 'lookup'"}
            session.client.return_value.invoke.return_value = {"Payload": io.BytesIO(json.dumps(reply).encode())}
            return invoke(session, found, alias, op, *args, **fields)
        return stack.invoke(session, found, alias, op, *args, **fields)

    monkeypatch.setattr(requests, "invoke", older)
    args = ["--name", "train"] if command == "add" else ["train"]
    result = run([command, *args, "--candidate", "g5.xlarge:1:us-east-1:use1-az9", "--yes"], [])
    assert stack.saved[0]["candidates"][0]["availability_zone_ids"] == ["use1-az9"]
    assert "Assessment unavailable: The settings Lambda alias failed: unknown op 'lookup'" in result.output
    assert "update the settings Lambda with `alertx deploy`" in result.output
    assert stack.saved[0]["name"] == "train"


def test_guided_edit_keeps_unasked_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    before: dict[str, Any] = dict(
        name="train",
        mode="notify",
        group="training",  # a field a later version may add, which no question asks
        candidates=[request_fields.candidate("g5.xlarge:1:us-east-1", False) | {"platform": "Linux/UNIX"}],
    )
    result = questions.collect(
        stack.admin,
        Mock(region="us-east-1"),
        "alias",
        [],
        {"name": "train", "mode": "notify", "search_schedule": "continuous", "candidates": ["g5.xlarge:2:us-east-1"]},
        before,
        invoke=stack.invoke,
    )
    assert result == before | {"candidates": [before["candidates"][0] | {"instance_count": 2}]}


def test_candidate_typo_then_unknown_type_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100

    def lookup(session: Any, found: Any, alias: str, op: str, *args: Any, **fields: Any) -> dict[str, Any]:
        if fields.get("instance_type") == "unknown.large":
            raise click.ClickException("Unknown instance type")
        return stack.invoke(session, found, alias, op, *args, **fields)

    monkeypatch.setattr(requests, "invoke", lookup)
    result = run(
        ["add"], ["train", "", "", "unknown.large", "two", "2", "", "g5.xlarge", "", "", "", "", "", "yes", ""]
    )
    assert result.output.count("Request name") == 1
    assert "Unknown instance type" in result.output and "--candidate" not in result.output
    assert stack.saved[0]["candidates"] == [request_fields.candidate("g5.xlarge:2:us-east-1", False)]


def test_only_offered_zone_ids_can_be_selected(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    result = run(["add"], ["train", "", "", "", "", "", "y", "use1-az2", "use1-az1", "", "yes", ""])
    assert "use1-az1 (us-east-1b)" in result.output
    assert stack.saved[0]["candidates"][0]["availability_zone_ids"] == ["use1-az1"]


def test_quota_error_and_usage_class_messages(capsys: pytest.CaptureFixture[str]) -> None:
    item = request_fields.candidate("g5.xlarge:1:us-east-1", False)
    facts = {"VCpuInfo": {"DefaultVCpus": 4}}
    questions.assess(None, item, {"facts": facts, "quota": [{"error": "access denied"}]}, None)
    assert "Quota not checked in us-east-1: access denied" in capsys.readouterr().out
    with pytest.raises(click.UsageError, match=r"^g5\.xlarge has no On-Demand capacity to reserve\.$"):
        questions.assess(None, item, {"facts": facts | {"SupportedUsageClasses": ["spot"]}}, None)


@pytest.mark.parametrize(
    "mode,end,specific,when",
    [
        ("notify", None, False, "continuous"),
        ("hold", "open", True, "continuous"),
        ("hold", "8h", False, "MON 09:00-10:00 UTC"),
        ("hold", "2099-01-01T00:00:00Z", True, "continuous"),
    ],
)
def test_all_field_prompts_are_registered(
    monkeypatch: pytest.MonkeyPatch, mode: str, end: str | None, specific: bool, when: str
) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    observed = set()
    labels = {q.label for q in questions.Question}
    for method in ("prompt", "confirm"):

        def record(label: str, *args: Any, fn: Any = getattr(click, method), **kwargs: Any) -> Any:
            observed.add(label)
            assert label in labels | {"Save this Request? Type yes to save", "Add another Request?"}, label
            return fn(label, *args, **kwargs)

        monkeypatch.setattr(click, method, record)
    result = run(
        ["add"],
        [
            "train",
            mode,
            *([end, "", "", ""] if end else []),
            when,
            "",
            "",
            "",
            *(["y", "use1-az1"] if specific else [""]),
            "",
            "yes",
            "",
        ],
    )
    assert "Candidate 1: 4 vCPUs" in result.output
    if end:
        assert "At most one Candidate can hold." in result.output
        formula = {
            "8h": "8 hours × 1 instance × hourly On-Demand rate in total",
            "open": "up to 24 hours/day × 1 instance × hourly On-Demand rate until you release it",
            "2099-01-01T00:00:00Z": "up to 24 hours/day × 1 instance × hourly On-Demand rate until 2099-01-01T00:00:00Z",
        }[end]
        assert formula in result.output
    skipped = {questions.Question.LIKE, questions.Question.PLATFORM, questions.Question.TENANCY, questions.Question.GROUP, questions.Question.COPIED_TAGS, questions.Question.KEEP_COPIED_TAGS, questions.Question.KEEP_TAGS,
               questions.Question.KEEP_GROUPS, questions.Question.ADD_COPIED_TAGS, questions.Question.TAGS,
               questions.Question.PARTIAL}  # no tags added; one instance is never partial
    if mode == "notify":
        skipped.update([
            questions.Question.END, questions.Question.MATCH, questions.Question.ADD_TAGS,
            questions.Question.GROUPS,
        ])
    if not specific:
        skipped.add(questions.Question.ZONES)
    assert observed & labels == labels - {q.label for q in skipped}


def test_name_deadline_and_schedule_reprompt(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    item = request_fields.candidate("g5.xlarge:1:us-east-1", False)
    stack.saved.extend(
        [
            dict(name=name, mode="notify", candidates=[item], search_schedule=request_fields.schedule(when))
            for name, when in [("request-1", "MON 10:00-11:00 UTC"), ("request-3", "TUE 09:00-10:00 UTC")]
        ]
    )
    result = run(
        ["add", "--candidate", "g5.xlarge:1:us-east-1"],
        ["request-1", "", "hold", "2001-01-01T00:00:00Z", "8h", "", "", "", "oops", "", "yes", ""],
    )
    assert "[request-2]" in result.output and "[TUE 09:00-10:00 UTC]" in result.output
    assert "Choose a future Hold deadline." in result.output
    assert stack.saved[-1]["hold_end"] == {"kind": "duration", "hours": 8}
    assert "AleRTX keeps tracking a Hold after you remove its Request." in result.output
    assert stack.saved[-1]["name"] == "request-2"


def test_ml_type_refusal_explains_sagemaker() -> None:
    result = CliRunner().invoke(
        main, ["request", "add", "--name", "train", "--candidate", "ml.g5.xlarge:1:us-east-1", "--yes"]
    )
    assert result.exit_code == 2
    assert "SageMaker doesn't use EC2 reservations. Choose an EC2 instance type." in result.output


def test_combined_quota_requires_two_requests_in_one_family(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.saved.append(
        dict(name="existing", mode="hold", candidates=[request_fields.candidate("g5.xlarge:2:us-west-2", False)])
    )
    result = run(["add", "--name", "train", "--mode", "hold", "--candidate", "g5.xlarge:2:us-east-1", "--yes"], [])
    assert "Short by 6 vCPUs." in result.output and "Combined quota warning" not in result.output


def test_combined_quota_lookup_failure_names_request(capsys: pytest.CaptureFixture[str]) -> None:
    def missing(kind: str, region: str) -> dict[str, Any]:
        raise click.ClickException("access denied")

    item = request_fields.candidate("g5.xlarge:1:us-east-1", False)
    questions.combined([dict(name=name, mode="hold", candidates=[item]) for name in ["first", "second"]], missing)
    assert "Could not check combined quota for first: access denied" in capsys.readouterr().err


def test_second_candidate_questions_match_registry_on_add_and_edit(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    labels = {q.label for q in questions.Question}
    controls = {"Save this Request? Type yes to save", "Save this edit? Type yes to save", "Add another Request?"}
    asked: list[str] = []
    for method in ("prompt", "confirm"):
        def record(label: str, *args: Any, fn: Any = getattr(click, method), **kwargs: Any) -> Any:
            assert label in labels | controls, label
            asked.append(label)
            return fn(label, *args, **kwargs)
        monkeypatch.setattr(click, method, record)
    run(["add"], ["train", "", "", "", "", "", "", "y", "g5.xlarge", "", "", "", "", "yes", ""])
    assert asked.count(questions.Question.TYPE.label) == 2
    asked.clear()
    run(["edit", "train"], ["", "", "", "2", "", "", "", "", "", "", "", "", "", "yes"])
    assert asked.count(questions.Question.TYPE.label) == 2 and questions.Question.NAME.label not in asked


def test_skipped_request_still_owns_its_name(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    stack.saved.append({"name": "request-1", "mode": "broken"})
    result = run(["add", "--candidate", "g5.xlarge:1:us-east-1"], ["request-1", "", "", "", "yes", ""])
    assert "[request-2]" in result.output and stack.saved[-1]["name"] == "request-2"


def test_guided_supplied_candidate_reprompts_for_an_offered_az(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    result = run(["add", "--candidate", "g5.xlarge:1:us-east-1:use1-az2"],
                 ["train", "", "", "use1-az1,use1-az1", "use1-az1", "yes", ""])
    assert "use1-az1 (us-east-1b)" in result.output
    assert stack.saved[0]["candidates"][0]["availability_zone_ids"] == ["use1-az1"]


@pytest.mark.parametrize("replay", [False, True])
def test_compact_edit_replacement_uses_committed_snapshot_fields_only_on_replay(monkeypatch: pytest.MonkeyPatch, replay: bool) -> None:
    stack = StackSession(monkeypatch)
    item = request_fields.candidate("g5.xlarge:1:us-east-1", False) | {"platform": "Windows"}
    stack.saved.append(dict(name="train", mode="notify", candidates=[item]))
    stack.committed_edit = stack.saved[0] | {"candidates": [item | {"instance_count": 2, "platform": "Linux/UNIX"}]}
    resend = ["--based-on", "2", "--op-id", "11111111-1111-4111-8111-111111111111"] if replay else []
    run(["edit", "train", "--candidate", "g5.xlarge:2:us-east-1", *resend, "--yes"], [])
    expected = request_fields.candidate("g5.xlarge:2:us-east-1", False)
    if replay:
        expected["platform"] = "Linux/UNIX"
    assert stack.saved[0]["candidates"] == [expected]


@pytest.mark.parametrize("command", ["add", "edit"])
def test_flag_unoffered_zone_refused(monkeypatch: pytest.MonkeyPatch, command: str) -> None:
    stack = StackSession(monkeypatch)
    args = ["--name", "train"] if command == "add" else ["train"]
    if command == "edit":
        stack.saved.append(dict(name="train", mode="notify", candidates=[request_fields.candidate("g5.xlarge:2:us-east-1", False)]))
    before = stack.saved.copy()
    result = CliRunner().invoke(main, ["request", command, *args, "--candidate", "g5.xlarge:1:us-east-1:use1-az9", "--yes"])
    assert result.exit_code == 2
    assert "use1-az9 doesn't offer g5.xlarge in us-east-1. Offered: use1-az1 (us-east-1b)." in result.output
    assert stack.saved == before


@pytest.mark.parametrize("command,message", [("add", "Supply --yes to confirm a separate search."),
                                              ("edit", "Supply --yes to save this edit without a terminal.")])
def test_no_terminal_refusal(monkeypatch: pytest.MonkeyPatch, command: str, message: str) -> None:
    stack = StackSession(monkeypatch)
    monkeypatch.setattr(questions, "interactive", lambda: False)
    if command == "add":
        def pending(session: Any, found: Any, alias: str, op: str, *args: Any, **fields: Any) -> dict[str, Any]:
            if op == "add":
                return {"confirm_version": 2, "holds": [], "pending": True}
            return stack.invoke(session, found, alias, op, *args, **fields)
        monkeypatch.setattr(requests, "invoke", pending)
        args = ["--name", "train"]
    else:
        stack.saved.append(dict(name="train", mode="notify", candidates=[request_fields.candidate("g5.xlarge:2:us-east-1", False)]))
        args = ["train"]
    result = CliRunner().invoke(main, ["request", command, *args, "--candidate", "g5.xlarge:1:us-east-1"])
    assert result.exit_code == 2
    assert result.output.splitlines()[-1] == f"Error: {message}"


@pytest.mark.parametrize("guided", [False, True])
def test_cost_uses_settings_from_first_candidate(monkeypatch: pytest.MonkeyPatch, guided: bool) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100

    def updated(session: Any, found: Any, alias: str, op: str, *args: Any, **fields: Any) -> dict[str, Any]:
        answer = stack.invoke(session, found, alias, op, *args, **fields)
        if fields.get("instance_type") == "g4dn.xlarge":
            answer.update(frequency=30, cooldown=60)
        return answer

    monkeypatch.setattr(requests, "invoke", updated)
    args = ["add", "--name", "train", "--candidate", "g5.xlarge:1:us-east-1", "--candidate", "g4dn.xlarge:1:us-east-1"]
    result = run(args if guided else [*args, "--yes"], ["", "", "no"] if guided else [])
    assert result.output.count("206 successful Probes/day (1440 minutes / 7-minute cooldown)") == 2


@pytest.mark.parametrize("guided", [False, True])
def test_notify_beside_competing_holds(monkeypatch: pytest.MonkeyPatch, guided: bool) -> None:
    stack = StackSession(monkeypatch)
    item = request_fields.candidate("g5.xlarge:1:us-east-1", False)
    stack.saved.extend(dict(name=name, mode="hold", candidates=[item]) for name in ("first", "second"))
    args = ["add", "--name", "train", "--mode", "notify", "--candidate", "g5.xlarge:1:us-east-1"]
    result = run(args if guided else [*args, "--yes"], ["", "no", "yes", ""] if guided else [])
    assert "Combined quota warning" not in result.output
    assert stack.saved[-1]["name"] == "train"


@pytest.mark.parametrize("command", ["add", "edit"])
def test_flag_hold_saves_when_quota_list_fails(monkeypatch: pytest.MonkeyPatch, command: str) -> None:
    stack = StackSession(monkeypatch)
    remaining_reads = 0
    args = ["--name", "train"]
    if command == "edit":
        stack.saved.append(dict(name="train", mode="notify", candidates=[request_fields.candidate("g5.xlarge:2:us-east-1", False)]))
        remaining_reads = 1
        args = ["train"]

    def unavailable(session: Any, found: Any, alias: str, op: str, *args: Any, **fields: Any) -> dict[str, Any]:
        nonlocal remaining_reads
        if op == "ls":
            if not remaining_reads:
                raise click.ClickException("access denied")
            remaining_reads -= 1
        return stack.invoke(session, found, alias, op, *args, **fields)

    monkeypatch.setattr(requests, "invoke", unavailable)
    result = run([command, *args, "--mode", "hold", "--candidate", "g5.xlarge:1:us-east-1", "--yes"], [])
    assert "Combined quota not checked: access denied" in result.output
    assert stack.saved[0]["mode"] == "hold"


def test_flag_notify_skips_quota_list(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)

    def invoke(session: Any, found: Any, alias: str, op: str, *args: Any, **fields: Any) -> dict[str, Any]:
        assert op != "ls", "notify assessment asked for competing Holds"
        return stack.invoke(session, found, alias, op, *args, **fields)

    monkeypatch.setattr(requests, "invoke", invoke)
    run(["add", "--name", "train", "--candidate", "g5.xlarge:1:us-east-1", "--yes"], [])


def test_tag_flags_set_the_requests_hold_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    args = ["add", "--name", "train", "--mode", "hold", "--candidate", "g5.xlarge:1:us-east-1"]
    result = run([*args, "--tag", "team=ml", "--tag", "pool=gpu=a", "--tag", "note=", "--yes"], [])
    assert stack.saved[0]["tags"] == {"team": "ml", "pool": "gpu=a", "note": ""}
    assert "tags team=ml; pool=gpu=a; note=" in result.output


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["--tag", "team=infra", "--tag", "cost=42"], {"team": "infra", "pool": "gpu", "cost": "42"}),
        (["--untag", "pool"], {"team": "ml"}),
        (["--clear-tags"], None),
        (["--clear-tags", "--tag", "only=this"], {"only": "this"}),
    ],
)
def test_edit_tag_flags_change_only_the_named_tags(
    monkeypatch: pytest.MonkeyPatch, args: list[str], expected: dict[str, str] | None
) -> None:
    stack = StackSession(monkeypatch)
    item = request_fields.candidate("g5.xlarge:1:us-east-1", False)
    stack.saved.append(dict(name="train", mode="hold", tags={"team": "ml", "pool": "gpu"}, candidates=[item]))
    run(["edit", "train", *args, "--yes"], [])
    assert stack.saved[0].get("tags") == expected


@pytest.mark.parametrize(
    ("command", "flag", "message"),
    [
        ("add", ["--tag", "team"], "'team': use key=value"),
        ("add", ["--tag", "ManagedBy=me"], "tags: key 'ManagedBy' is reserved"),
        ("add", ["--tag", "aws:x=1"], "tags: key 'aws:x' is reserved"),
        ("add", ["--tag", "managedby=me"], "tags: key 'managedby' is reserved"),
        ("edit", ["--tag", "alertx:stack=other"], "tags: key 'alertx:stack' is reserved"),
        ("edit", ["--untag", "missing"], "No tag 'missing' to remove."),
    ],
)
def test_bad_or_reserved_tag_flags_are_refused(
    monkeypatch: pytest.MonkeyPatch, command: str, flag: list[str], message: str
) -> None:
    stack = StackSession(monkeypatch)
    item = request_fields.candidate("g5.xlarge:1:us-east-1", False)
    stack.saved.append(dict(name="train", mode="hold", candidates=[item]))
    before = [r.copy() for r in stack.saved]
    args = ["--name", "other", "--candidate", "g5.xlarge:1:us-east-1", "--mode", "hold"] if command == "add" else ["train"]
    result = CliRunner().invoke(main, ["request", command, *args, *flag, "--yes"])
    assert result.exit_code == 2, result.output
    assert message in result.output
    assert stack.saved == before


def test_tags_require_hold_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    StackSession(monkeypatch)
    result = CliRunner().invoke(
        main, ["request", "add", "--name", "train", "--candidate", "g5.xlarge:1:us-east-1", "--tag", "a=b", "--yes"]
    )
    assert result.exit_code == 2
    assert "Request 'train' Hold tags apply to hold Requests only" in result.output


def test_switching_a_tagged_hold_to_notify_drops_its_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    item = request_fields.candidate("g5.xlarge:1:us-east-1", False)
    stack.saved.append(dict(name="train", mode="hold", tags={"team": "ml"}, candidates=[item]))
    run(["edit", "train", "--mode", "notify", "--yes"], [])
    assert "tags" not in stack.saved[0]


def test_the_hold_tag_question_takes_one_tag_per_prompt_exactly_and_reprompts(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    result = run(
        ["add", "--mode", "hold", "--ends", "open", "--matching", "open", "--no-partial",
         "--candidate", "g5.xlarge:1:us-east-1"],
        ["train", "y", "team", "aws:x=1", "team=ml", "team=again", "pool=gpu=a, b", "owner=M  L", "", "", "", "yes", ""],
    )
    assert "Hold tag (k=v; blank to finish)" in result.output
    assert "'team': use key=value" in result.output
    assert "tags: key 'aws:x' is reserved" in result.output
    assert "'team' is given twice" in result.output
    assert stack.saved[0]["tags"] == {"team": "ml", "pool": "gpu=a, b", "owner": "M  L"}


TRICKY = {"pool": "gpu=a, b", "owner": "M  L", "note": ""}


def test_a_guided_edit_that_keeps_the_hold_tags_saves_the_exact_map(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    item = request_fields.candidate("g5.xlarge:1:us-east-1", False)
    stack.saved.append(dict(name="train", mode="hold", hold_end={"kind": "open"}, instance_match_criteria="open",
                            tags=TRICKY, candidates=[item]))
    # Mode, end, matching, keep the tags, groups, schedule, type: defaults; count 2; then defaults.
    result = run(["edit", "train"], ["", "", "", "", "", "", "", "2", "", "", "", "", "yes"])
    assert "Hold tags: pool=gpu=a, b; owner=M  L; note=" in result.output
    assert stack.saved[0]["tags"] == TRICKY and stack.saved[0]["candidates"][0]["instance_count"] == 2
    run(["edit", "train", "--mode", "hold", "--partial", "--yes"], [])  # flags that don't name tags
    assert stack.saved[0]["tags"] == TRICKY and stack.saved[0]["candidates"][0]["partial"]


def test_a_guided_edit_that_replaces_the_hold_tags_asks_for_each(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    item = request_fields.candidate("g5.xlarge:1:us-east-1", False)
    stack.saved.append(dict(name="train", mode="hold", tags=TRICKY, candidates=[item]))
    run(["edit", "train"], ["", "", "", "n", "team=infra", "", "", "", "", "", "", "", "", "yes"])
    assert stack.saved[0]["tags"] == {"team": "infra"}
    run(["edit", "train"], ["", "", "", "n", "", "", "", "", "", "", "", "", "yes"])
    assert "tags" not in stack.saved[0]


def test_uncertain_guided_save_replays_the_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    import shlex

    raw = dict(name="train", mode="hold", tags={"team": "ml", "a b": "c d", "pool": "gpu=a, b"},
               candidates=[request_fields.candidate("g5.xlarge:1:us-east-1", False)])
    args = shlex.split(requests.answered_command("lab", raw, "11111111-1111-4111-8111-111111111111"))
    sent = [request_fields.tag(a) for a, flag in zip(args[1:], args) if flag == "--tag"]
    assert dict(sent) == raw["tags"]
    edited = shlex.split(requests.answered_command("lab", raw | {"tags": {}}, "id", version=3))
    assert "--clear-tags" in edited and "--tag" not in edited


def test_like_flag_copies_reference_for_second_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    ref = "cr-0123456789abcdef0"

    def read(session: Any, found: Any, alias: str, op: str, *args: Any, **fields: Any) -> dict[str, Any]:
        if fields.get("like") == ref:
            return {
                "matching": "targeted",
                "reference": {
                    "like": ref,
                    "platform": "Windows",
                    "tenancy": "dedicated",
                    "instance_type": "g5.xlarge",
                    "availability_zone_ids": ["use1-az1"],
                    "tags": {"team": "gpu"},
                },
            }
        return stack.invoke(session, found, alias, op, *args, **fields)

    monkeypatch.setattr(requests, "invoke", read)
    result = run(
        [
            "add",
            "--yes",
            "--mode",
            "hold",
            "--name",
            "train",
            "--candidate",
            "g6.xlarge:1:us-east-1",
            "--candidate",
            "g5.xlarge:2:us-east-1",
            "--like",
            f"2={ref}",
            "--tenancy",
            "2=default",
        ],
        [],
    )
    first, second = stack.saved[0]["candidates"]
    assert "like" not in first
    assert second["like"] == ref and second["platform"] == "Windows" and second["tenancy"] == "default"
    assert "instance_match_criteria" not in stack.saved[0]
    assert "This Request uses open" in result.output
    reordered = run(["edit", "train", "--candidate", "g5.xlarge:2:us-east-1",
                     "--candidate", "g6.xlarge:1:us-east-1", "--yes"], [])
    assert f"Candidate 1 no longer copies {ref}" in reordered.output
    assert f"--like 1={ref}" in reordered.output


def test_guided_add_offers_region_references_before_type(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    ref = "cr-0123456789abcdef0"

    def read(session: Any, found: Any, alias: str, op: str, *args: Any, **fields: Any) -> dict[str, Any]:
        if fields.get("references"):
            assert fields == {"region": "us-east-1", "references": True}
            return {"references": [ref]}
        if fields.get("like"):
            return {
                "matching": "open",
                "reference": dict(
                    like=ref,
                    instance_type="g5.xlarge",
                    availability_zone_ids=["use1-az1"],
                    platform="Windows",
                    tenancy="dedicated",
                    tags={"team": "gpu"},
                ),
            }
        return stack.invoke(session, found, alias, op, *args, **fields)

    monkeypatch.setattr(requests, "invoke", read)
    result = run(
        ["add", "--name", "train", "--mode", "notify", "--schedule", "continuous", "--no-partial"],
        [ref, *([""] * 9), "yes", ""],  # Notify asks nothing about the copied tags
    )
    assert ref in result.output
    assert stack.saved[0]["candidates"][0]["platform"] == "Windows"
    assert stack.saved[0]["candidates"][0]["tags"] == {"team": "gpu"}


def test_edit_reference_replaces_group_without_changing_before(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    old = request_fields.candidate("g5.xlarge:1:us-east-1", False) | dict(
        like="cr-01234567", placement_group_arn="arn:aws:ec2:us-east-1:123456789012:placement-group/old"
    )
    stack.saved.append(dict(name="train", mode="notify", candidates=[old]))

    def read(session: Any, found: Any, alias: str, op: str, *args: Any, **fields: Any) -> dict[str, Any]:
        if "like" in fields:
            return {
                "matching": "targeted",
                "reference": {
                    "like": fields["like"],
                    "instance_type": "g5.xlarge",
                    "platform": "Windows",
                    "tenancy": "default",
                    "availability_zone_ids": ["use1-az1"],
                    "tags": {},
                },
            }
        return stack.invoke(session, found, alias, op, *args, **fields)

    monkeypatch.setattr(requests, "invoke", read)
    run(["edit", "train", "--like", "cr-87654321", "--yes"], [])
    assert "placement_group_arn" not in stack.saved[0]["candidates"][0]
    assert old["like"] == "cr-01234567"


def test_plain_candidate_replacement_warns_about_lost_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    old = request_fields.candidate("g5.xlarge:1:us-east-1", False) | dict(like="cr-01234567", platform="Windows")
    stack.saved.append(dict(name="train", mode="notify", candidates=[old]))
    result = run(["edit", "train", "--candidate", "g5.xlarge:2:us-east-1", "--yes"], [])
    assert "Candidate 1 no longer copies cr-01234567" in result.output
    assert "--like 1=cr-01234567" in result.output
    assert "like" not in stack.saved[0]["candidates"][0]


def test_guided_edit_of_reference_asks_for_type_once(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    item = request_fields.candidate("g5.xlarge:1:us-east-1", False) | dict(
        like="cr-01234567", platform="Windows", tenancy="dedicated", tags={"team": "gpu"}
    )
    stack.saved.append(dict(name="train", mode="notify", candidates=[item]))
    result = CliRunner().invoke(main, ["request", "edit", "train"], input="\n" * 20)
    assert "The edit changes nothing." in result.output
    assert result.output.count("Instance type [") == 1


@pytest.mark.parametrize(("answer", "matching"), [("y", "targeted"), ("", "open")])
def test_guided_reference_matching_requires_consent(
    monkeypatch: pytest.MonkeyPatch, answer: str, matching: str
) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    ref = "cr-01234567"

    def read(session: Any, found: Any, alias: str, op: str, *args: Any, **fields: Any) -> dict[str, Any]:
        if fields.get("like") == ref:
            return {
                "matching": "targeted",
                "reference": dict(
                    like=ref,
                    instance_type="g5.xlarge",
                    platform="Windows",
                    tenancy="dedicated",
                    tags={"team": "gpu"},
                    availability_zone_ids=["use1-az1"],
                ),
            }
        return stack.invoke(session, found, alias, op, *args, **fields)

    monkeypatch.setattr(requests, "invoke", read)
    result = run(
        [
            "add",
            "--name",
            "train",
            "--mode",
            "hold",
            "--ends",
            "open",
            "--matching",
            "open",
            "--no-partial",
            "--schedule",
            "continuous",
            "--candidate",
            "g5.xlarge:1:us-east-1",
            "--like",
            ref,
        ],
        ["", "", answer, "", "", "", "", "n", "malformed", "team=gpu=a", "", "", "", "yes", ""],
    )
    assert f"{ref} uses targeted matching; use targeted for this Request? [y/N]" in result.output
    assert stack.saved[0]["instance_match_criteria"] == matching
    assert "Keep these copied tags?" in result.output
    assert result.output.count("Copied tag (k=v; blank to finish)") == 3
    assert stack.saved[0]["candidates"][0]["tags"] == {"team": "gpu=a"}
    for question in (
        questions.Question.PLATFORM,
        questions.Question.TENANCY,
        questions.Question.GROUP,
        questions.Question.COPIED_TAGS,
    ):
        assert question.label in result.output


def test_copied_tag_flag_applies_only_to_selected_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    run(
        [
            "add",
            "--yes",
            "--mode",
            "hold",
            "--name",
            "train",
            "--candidate",
            "g6.xlarge:1:us-east-1",
            "--candidate",
            "g5.xlarge:1:us-east-1",
            "--like-tags",
            '2={"team":"gpu=a"}',
            "--tag",
            "team=request=a",
        ],
        [],
    )
    first, second = stack.saved[0]["candidates"]
    assert "tags" not in first and second["tags"] == {"team": "gpu=a"}
    assert stack.saved[0]["tags"] == {"team": "request=a"}


@pytest.mark.parametrize("keep_shape", [True, False])
def test_plain_edit_identifies_the_candidate_losing_its_reference(monkeypatch: pytest.MonkeyPatch, keep_shape: bool) -> None:
    stack = StackSession(monkeypatch)
    first = "g5.xlarge:1:us-east-1"
    second = "g6.xlarge:1:us-east-1"
    stack.saved.append(dict(name="train", mode="notify", candidates=[
        request_fields.candidate(first, False),
        request_fields.candidate(second + ":use1-az1", False) | {"like": "cr-01234567"},
    ]))
    args = ["--candidate", second] if keep_shape else []
    result = run(["edit", "train", *args, "--candidate", first, "--yes"], [])
    assert "no longer copies cr-01234567" in result.output
    if keep_shape:
        assert "--like 1=cr-01234567" in result.output
    else:
        assert "--like 2=cr-01234567" not in result.output


def test_replacement_keeps_only_one_of_two_copies_of_the_same_reference(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    ref = "cr-01234567"
    first = "g5.xlarge:1:us-east-1"
    second = "g6.xlarge:1:us-east-1"
    stack.saved.append(dict(name="train", mode="notify", candidates=[
        request_fields.candidate(spec, False) | {"like": ref} for spec in (first, second)
    ]))

    def lookup(session: Any, found: Any, alias: str, op: str, *args: Any, **fields: Any) -> dict[str, Any]:
        if fields.get("like") == ref:
            return {"reference": {"like": ref, "instance_type": "g6.xlarge"}, "matching": "targeted"}
        return stack.invoke(session, found, alias, op, *args, **fields)

    monkeypatch.setattr(requests, "invoke", lookup)
    result = run(["edit", "train", "--candidate", second, "--candidate", first, "--like", ref, "--yes"], [])
    assert result.output.count("no longer copies") == 1
    assert f"--like 2={ref}" in result.output


@pytest.mark.parametrize("count,asked", [("1", 0), ("4", 1)])
def test_the_owners_guided_hold_add_asks_about_partial_capacity_only_above_one_instance(
    monkeypatch: pytest.MonkeyPatch, count: str, asked: int
) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    refusal = "g7e.xlarge has no offering in us-east-1. Choose another type or region."

    def lookup(session: Any, found: Any, alias: str, op: str, *args: Any, **fields: Any) -> dict[str, Any]:
        if fields.get("instance_type") == "g7e.xlarge":
            raise click.ClickException(refusal)
        return stack.invoke(session, found, alias, op, *args, **fields)

    monkeypatch.setattr(requests, "invoke", lookup)
    answers = [
        "train", "hold", "open", "",  # name, mode, Hold end (no default: typed), matching
        "y", "workload=training", "team=ml", "",  # two Hold tags
        "",  # no group
        "continuous",
        "g7e.xlarge", count, "us-east-1",  # refused
        "g7e.2xlarge", count, "us-east-1", "n",  # no AZ
        *(["n"] if asked else []),
        "n", "yes", "n",  # no other Candidate, save, no other Request
    ]
    result = run(["add"], answers)

    assert refusal in result.output
    assert result.output.count("partial capacity") == asked, result.output
    assert stack.saved[0]["tags"] == {"workload": "training", "team": "ml"}
    assert stack.saved[0]["candidates"] == [
        dict(instance_type="g7e.2xlarge", instance_count=int(count), region="us-east-1", partial=False)
    ]


def test_a_guided_edit_of_partial_candidates_keeps_their_answers_as_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    first, second = (request_fields.candidate(c, partial) for c, partial in
                     [("g5.xlarge:2:us-east-1", True), ("g6.xlarge:4:us-east-1", False)])
    stack.saved.append(dict(name="train", mode="hold", candidates=[first, second]))
    # Mode, end, matching, tags, groups, schedule; then type, count, region, AZ, partial and another, twice.
    result = run(["edit", "train"], [""] * 6 + [""] * 12 + ["yes"])

    assert result.output.count("Accept partial capacity for this Candidate? [Y/n]") == 1
    assert result.output.count("Accept partial capacity for this Candidate? [y/N]") == 1
    assert stack.saved[0]["candidates"] == [first, second]


def test_a_guided_edit_keeps_the_partial_answer_of_a_one_instance_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    single = request_fields.candidate("g5.xlarge:1:us-east-1", True)
    stack.saved.append(dict(name="train", mode="notify", candidates=[single]))
    # Mode, a new schedule; then type, count, region, AZ and another, all left as they are.
    result = run(["edit", "train"], ["", "MON-FRI 09:00-18:00 Europe/Paris", "", "", "", "", "", "yes"])

    assert "partial capacity" not in result.output
    assert stack.saved[0]["candidates"] == [single]


HOLD_START = ["train", "hold", "open", ""]  # name, mode, Hold end (no default: typed), matching
CANDIDATE_DEFAULTS = ["", "", "", "", "", "", "yes", ""]  # schedule, type, count, region, AZ, another; save; no other


@pytest.mark.parametrize("answer,tags,expected", [
    ("n", [], None),
    ("y", ["team=ml", "pool=gpu", ""], {"team": "ml", "pool": "gpu"}),
])
def test_a_guided_hold_add_asks_whether_to_add_tags_first(
    monkeypatch: pytest.MonkeyPatch, answer: str, tags: list[str], expected: dict[str, str] | None
) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    result = run(["add"], [*HOLD_START, answer, *tags, "", *CANDIDATE_DEFAULTS])  # then no group

    assert result.output.count("Add tags to each Hold? [y/N]") == 1
    assert (questions.Question.TAGS.label in result.output) == bool(tags)
    assert stack.saved[0].get("tags") == expected


def test_a_guided_notify_add_says_it_has_no_tags_and_asks_none(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    result = run(["add"], ["train", "notify", *CANDIDATE_DEFAULTS])

    line = "Notify mode has no per-Request tags: its Probes carry only the stack's extra tags and AleRTX's own."
    assert result.output.count(line) == 1
    assert "tag" not in result.output.replace(line, "").lower()
    assert "tags" not in stack.saved[0]


def test_a_guided_edit_of_a_tagged_hold_asks_to_keep_the_tags_not_to_add_them(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    item = request_fields.candidate("g5.xlarge:1:us-east-1", False)
    stack.saved.append(dict(name="train", mode="hold", tags={"team": "ml"}, candidates=[item]))
    result = run(["edit", "train"], ["", "", "", "", "", "", "", "", "", "", "", "yes"])

    assert "Keep these Hold tags? [Y/n]" in result.output
    assert questions.Question.ADD_TAGS.label not in result.output
    assert stack.saved[0]["tags"] == {"team": "ml"}


def reference_session(monkeypatch: pytest.MonkeyPatch, tags: dict[str, str]) -> StackSession:
    """A stack whose region offers one reservation to copy, cr-0123456789abcdef0, with ``tags``."""
    stack = StackSession(monkeypatch)
    stack.free = 100

    def read(session: Any, found: Any, alias: str, op: str, *args: Any, **fields: Any) -> dict[str, Any]:
        if fields.get("references"):
            return {"references": [REFERENCE]}
        if fields.get("like"):
            return {"matching": "targeted", "reference": dict(
                like=REFERENCE, instance_type="g5.xlarge", availability_zone_ids=["use1-az1"], tags=tags)}
        return stack.invoke(session, found, alias, op, *args, **fields)

    monkeypatch.setattr(requests, "invoke", read)
    return stack


REFERENCE = "cr-0123456789abcdef0"


@pytest.mark.parametrize("answers,expected", [([""], {}), (["y", "team=gpu", ""], {"team": "gpu"})])
def test_a_hold_reference_with_no_tags_asks_whether_to_add_copied_tags(
    monkeypatch: pytest.MonkeyPatch, answers: list[str], expected: dict[str, str]
) -> None:
    stack = reference_session(monkeypatch, {})
    flags = ["--name", "train", "--mode", "hold", "--ends", "8h", "--matching", "targeted", "--tag", "pool=gpu",
             "--schedule", "continuous", "--no-partial"]
    # No group; the reference; count, region, type, platform, tenancy, placement group; then the AZ and another.
    result = run(["add", *flags], ["", REFERENCE, *([""] * 6), *answers, "", "", "", "yes", ""])

    assert result.output.count("Add tags to this Candidate's Holds? [y/N]") == 1
    assert (questions.Question.COPIED_TAGS.label in result.output) == bool(expected)
    assert stack.saved[0]["candidates"][0]["tags"] == expected


def test_a_notify_reference_keeps_its_copied_tags_and_asks_nothing_about_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = reference_session(monkeypatch, {"team": "gpu"})
    flags = ["--name", "train", "--mode", "notify", "--schedule", "continuous", "--no-partial"]
    # The reference; count, region, type, platform, tenancy, placement group; then the AZ and another.
    result = run(["add", *flags], [REFERENCE, *([""] * 6), "", "", "", "yes", ""])

    line = "Notify mode has no per-Request tags: its Probes carry only the stack's extra tags and AleRTX's own."
    transcript = result.output.split("Save this Request?")[0]  # every question and the preview, up to the confirmation
    assert "Candidate 1:" in transcript and "train  notify" in transcript
    assert transcript.count(line) == 1
    assert "tag" not in transcript.replace(line, "").lower(), result.output
    assert stack.saved[0]["candidates"][0]["tags"] == {"team": "gpu"}
    assert "tags={'team': 'gpu'}" in requests.summary(stack.saved[0], 0)  # the listing line still shows them


@pytest.mark.parametrize("mode", ["notify", "hold"])
def test_a_reference_review_prints_help_only_above_a_question_it_asks(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    stack = reference_session(monkeypatch, {"team": "gpu"})
    flags = ["--name", "train", "--mode", mode, "--schedule", "continuous", "--no-partial",
             "--candidate", "g5.xlarge:2:us-east-1:use1-az1", "--like", REFERENCE, "--platform", "Linux/UNIX"]
    if mode == "hold":
        flags += ["--ends", "8h", "--matching", "targeted", "--tag", "pool=gpu"]
    # (No group;) type, tenancy, placement group, (copied tags,) AZ and AZ IDs; save; no other Request.
    result = run(["add", *flags], [*([""] * (7 if mode == "hold" else 5)), "yes", ""])

    lines = result.output.splitlines()
    for question in questions.Question:
        for line in {explanation(question, m) for m in ("notify", "hold")}:
            first = line.splitlines()[0]
            for at in (i for i, printed in enumerate(lines) if printed == first):
                assert lines[at + len(line.splitlines())].startswith(question.label), (question, result.output)
    assert explanation(questions.Question.TYPE) in result.output  # reviewed, so asked
    assert explanation(questions.Question.PLATFORM) not in result.output  # given as a flag
    assert stack.saved[0]["candidates"][0]["tags"] == {"team": "gpu"}


def explanation(question: questions.Question, mode: str = "hold") -> str:
    return question.help[mode] if isinstance(question.help, dict) else question.help


def test_a_guided_add_explains_each_question_once_just_above_it(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    Q = questions.Question
    result = run(["add"], [
        "train", "hold", "open", "", "y", "team=ml", "", "",  # name, mode, end, matching, one tag, no group
        "", "", "2", "", "y", "use1-az1", "", "y",  # schedule; Candidate 1 in use1-az1; another
        "g5.xlarge", "2", "", "n", "", "n", "yes", "",  # Candidate 2; save; no other Request
    ])
    asked = [Q.NAME, Q.MODE, Q.END, Q.MATCH, Q.ADD_TAGS, Q.GROUPS, Q.SCHEDULE, Q.TYPE, Q.COUNT, Q.REGION,
             Q.SPECIFIC, Q.ZONES, Q.PARTIAL, Q.ANOTHER]
    for question in asked:
        line = explanation(question)
        assert result.output.count(line) == 1, (question, result.output)
        assert f"{line}\n{question.label}" in result.output, (question, result.output)
    assert explanation(Q.TAGS) not in result.output  # the add question explained the tags


def test_flag_given_values_and_yes_print_no_help(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    Q = questions.Question
    flags = ["--name", "train", "--mode", "hold", "--ends", "8h", "--schedule", "continuous"]
    result = run(["add", *flags], ["", "", "", "", "", "", "", "", "yes", ""])
    for question in (Q.NAME, Q.MODE, Q.END, Q.SCHEDULE):
        assert explanation(question) not in result.output, question
    assert explanation(Q.MATCH) in result.output and explanation(Q.TYPE) in result.output

    result = run(["add", *flags, "--candidate", "g5.xlarge:2:us-east-1", "--yes"], [])
    assert not [q for q in Q if explanation(q) in result.output]


def accepted_request(**fields: Any) -> bool:
    candidate = dict(instance_type="g6e.xlarge", instance_count=1, region="us-east-1", partial=False)
    raw = dict(name="training", mode="hold", candidates=[candidate | fields.pop("candidate", {})], **fields)
    return isinstance(validation.validate_request(raw), dict) and not validation.zone_errors(raw)


def accepted_schedule(text: str) -> bool:
    raw: dict[str, Any] = dict(name="training", mode="notify",
                               candidates=[request_fields.candidate("g6e.xlarge:1:us-east-1", False)])
    request_fields.set_schedule(raw, text)
    return not validation.settings_errors(raw) and accepted_request(**{k: v for k, v in raw.items() if k == "search_schedule"})


def accepted_end(text: str) -> bool:
    end = request_fields.hold_end(text)
    future = end["kind"] != "deadline" or datetime.fromisoformat(end["deadline"]) > datetime.now(UTC)
    return future and not validation.settings_errors({"hold_end": end}) and accepted_request(hold_end=end)


def accepted_tag(text: str) -> bool:
    key, value = request_fields.tag(text)
    return not validation.check_hold_tags({key: value}) and accepted_request(tags={key: value})


def accepted_copied_tag(text: str) -> bool:
    key, value = request_fields.tag(text)
    return accepted_request(candidate=dict(tags={key: value}))


Q = questions.Question
EXAMPLES = [
    (Q.NAME, "training", validation.valid_name),
    *[(Q.END, end, accepted_end) for end in ("open", "8h", questions.DEADLINE_EXAMPLE)],
    (Q.ADD_TAGS, "workload=training", accepted_tag),
    (Q.TAGS, "workload=training", accepted_tag),
    (Q.GROUPS, "gpu-training", lambda text: not validation.check_groups([text]) and accepted_request(groups=[text])),
    (Q.SCHEDULE, "MON-FRI 09:00-18:00 Europe/Paris", accepted_schedule),
    (Q.SCHEDULE, "continuous", accepted_schedule),
    *[(Q.PLATFORM, p, lambda text: accepted_request(candidate=dict(platform=text))) for p in ("Linux/UNIX", "Windows")],
    *[(Q.TENANCY, t, lambda text: accepted_request(candidate=dict(tenancy=text))) for t in ("default", "dedicated")],
    (Q.GROUP, "arn:aws:ec2:us-east-1:123456789012:placement-group/my-cluster",
     lambda text: accepted_request(candidate=dict(placement_group_arn=text))),
    (Q.ADD_COPIED_TAGS, "project=training", accepted_copied_tag),
    (Q.COPIED_TAGS, "project=training", accepted_copied_tag),
    (Q.TYPE, "g6e.xlarge", lambda text: accepted_request(candidate=dict(instance_type=request_fields.instance_type(text)))),
    (Q.COUNT, "1", lambda text: accepted_request(candidate=dict(instance_count=request_fields.instance_count(text)))),
    (Q.REGION, "us-east-1", lambda text: accepted_request(candidate=dict(region=text))),
    *[(q, z, lambda text: accepted_request(candidate=dict(availability_zone_ids=request_fields.zone_ids(text))))
      for q, z in ((Q.SPECIFIC, "use1-az1"), (Q.ZONES, "use1-az1,use1-az4"))],
]


@pytest.mark.parametrize("question,example,accepted", EXAMPLES, ids=[f"{q.name}:{e}" for q, e, _ in EXAMPLES])
def test_each_example_in_the_help_is_accepted_by_its_parser(
    question: questions.Question, example: str, accepted: Callable[[str], bool]
) -> None:
    assert example in explanation(question)
    assert accepted(example)


def test_the_az_example_in_the_help_passes_the_offered_zone_check(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    stack.zones = {"use1-az1": "us-east-1b", "use1-az4": "us-east-1a"}
    example = "use1-az1,use1-az4"
    assert example in explanation(Q.ZONES)

    run(["add"], ["train", "notify", "", "", "", "", "y", example, "n", "yes", ""])

    assert stack.saved[0]["candidates"][0]["availability_zone_ids"] == ["use1-az1", "use1-az4"]


AFTER_END = ["", "n", "", *CANDIDATE_DEFAULTS]  # matching, no tags, no group; then the Candidate defaults


def test_a_guided_hold_add_has_no_default_end_and_asks_again_on_enter(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    result = CliRunner().invoke(main, ["request", "add"], input="\n".join(["train", "hold", "", ""]) + "\n")

    assert result.exit_code, result.output  # the input ends while Hold end still waits for an answer
    assert result.output.count("Hold end: ") == 3, result.output
    assert "Hold end [" not in result.output
    assert not stack.saved


@pytest.mark.parametrize("typed,end", [("8h", {"kind": "duration", "hours": 8}), ("open", {"kind": "open"})])
def test_a_guided_hold_add_saves_the_end_typed_after_an_empty_answer(
    monkeypatch: pytest.MonkeyPatch, typed: str, end: dict[str, Any]
) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    result = run(["add"], ["train", "hold", "", typed, *AFTER_END])

    assert result.output.count("Hold end: ") == 2
    assert stack.saved[0]["hold_end"] == end


def test_the_hold_end_help_says_billing_lasts_until_the_reservation_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    help = explanation(questions.Question.END)

    assert len(help.splitlines()) <= 2
    assert "AWS bills it until then" not in help
    assert "AWS bills until the reservation ends: a timed Hold can bill up to about one hour after this time." in help
    assert "open bills until you run alertx release and the cancel succeeds." in help


def test_the_mode_help_says_a_repeat_notify_find_sends_no_new_email() -> None:
    help = explanation(questions.Question.MODE)

    assert help.startswith(
        "notify: AleRTX emails you an Alert when it finds capacity, "
        "but a repeat find after the Cooldown sends no new email. "
    )


def test_the_cost_before_the_save_is_not_called_worst_case_as_it_leaves_out_cancellation_delays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    result = run(["add"], ["train", "hold", "8h", *AFTER_END])

    assert "Worst-case" not in result.output
    assert "Cost formula (On-Demand rates, without cancellation delays):\n" in result.output
    assert "  g4dn.xlarge in us-east-1: 8 hours × 1 instance × hourly On-Demand rate in total\n" in result.output


def test_a_guided_edit_keeps_the_hold_end_as_its_default(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = StackSession(monkeypatch)
    stack.free = 100
    candidate = request_fields.candidate("g6e.xlarge:1:us-east-1", False)
    stack.saved.append(dict(name="train", mode="hold", hold_end={"kind": "duration", "hours": 8}, candidates=[candidate]))
    # Mode, end, matching, tags, groups, schedule; then type, count, region, AZ and another.
    result = run(["edit", "train"], [""] * 6 + [""] * 5 + ["yes"])

    assert "Hold end [8h]: " in result.output
    assert stack.saved[0]["hold_end"] == {"kind": "duration", "hours": 8}
