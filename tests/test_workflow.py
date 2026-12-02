"""The public CI contract, as consumed by GitHub Actions."""

import json
import re
import subprocess
from typing import Any

import pytest
import yaml

from checkout import ROOT
from scripts import ci_full_needed


def workflow() -> Any:
    # BaseLoader preserves Actions' literal `on` key.
    return yaml.load((ROOT / ".github/workflows/checks.yml").read_text(), Loader=yaml.BaseLoader)


def test_events_and_permissions() -> None:
    config = workflow()
    assert config["on"] == {
        "pull_request": {"types": ["opened", "synchronize", "reopened", "labeled"]},
        "push": {"branches": ["main"], "tags": ["v*"]},
        "workflow_dispatch": "",
    }
    assert config["permissions"] == {"contents": "read"}
    assert [name for name, job in config["jobs"].items() if "permissions" in job] == ["plan"]
    assert config["concurrency"]["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    assert config["concurrency"]["group"] == "${{ github.workflow }}-${{ github.event.pull_request.number || github.run_id }}"


def test_required_check_collects_every_job() -> None:
    jobs = workflow()["jobs"]
    assert jobs["checks"].keys() == {"timeout-minutes", "runs-on", "if", "needs", "steps"}
    assert set(jobs["checks"]["needs"]) == jobs.keys() - {"checks"}
    assert jobs["checks"]["if"] == "always()"
    # Keep each required tier even if its job and dependency are removed together.
    assert set(jobs["checks"]["needs"]) == {"plan", "static", "pytest", "smoke"}
    gate, = jobs["checks"]["steps"]
    assert gate.keys() == {"env", "run"}
    # plan is skipped on a PR, so PASSED names the jobs that must succeed instead of rejecting "skipped".
    assert gate["env"]["PASSED"] == (
        "${{ !contains(needs.*.result, 'failure') && !contains(needs.*.result, 'cancelled') "
        "&& needs.static.result == 'success' && needs.pytest.result == 'success' && needs.smoke.result == 'success' }}"
    )
    # Only a plan that succeeded on a push and said full=false skips the full jobs.
    assert gate["env"]["SKIP_FULL"] == (
        "${{ github.event_name != 'pull_request' && needs.plan.result == 'success' && needs.plan.outputs.full == 'false' }}"
    )
    assert gate["env"]["SKIP_REASON"] == "${{ needs.plan.outputs.reason }}"
    assert gate["env"]["SKIP_PASSED"] == (
        "${{ !contains(needs.*.result, 'failure') && !contains(needs.*.result, 'cancelled') "
        "&& needs.static.result == 'success' }}"
    )
    assert gate["env"]["MISSING_LABEL"] == (
        "${{ github.event_name == 'pull_request' && !contains(github.event.pull_request.labels.*.name, 'ci:full') }}"
    )


def run_gate(**env: str) -> subprocess.CompletedProcess[str]:
    gate, = workflow()["jobs"]["checks"]["steps"]
    defaults = {"NEEDS": "{}", "MISSING_LABEL": "false", "SKIP_FULL": "false", "SKIP_REASON": "", "SKIP_PASSED": "false",
                "PASSED": "false"}
    return subprocess.run(["bash", "-e", "-c", gate["run"]], capture_output=True, text=True, env={**defaults, **env})


@pytest.mark.parametrize(("missing_label", "passed", "status"), [
    ("true", "false", 1), ("true", "true", 1), ("false", "false", 1), ("false", "true", 0),
])
def test_required_check_result(missing_label: str, passed: str, status: int) -> None:
    result = run_gate(MISSING_LABEL=missing_label, PASSED=passed)
    assert result.returncode == status
    if missing_label == "true":
        assert result.stdout.splitlines() == ["Full CI not run: add the ci:full label before merging."]


def test_unlabelled_gate_reports_failed_jobs_before_label_message() -> None:
    gate, = workflow()["jobs"]["checks"]["steps"]
    needs = {"static": {"result": "failure"}, "pytest": {"result": "skipped"}, "smoke": {"result": "skipped"}}
    result = subprocess.run(
        ["bash", "-e", "-c", gate["run"]], capture_output=True, text=True,
        env={"MISSING_LABEL": "true", "PASSED": "false", "NEEDS": json.dumps(needs)},
    )
    assert result.returncode == 1
    assert result.stdout.splitlines() == ["static: failure", "Full CI not run: add the ci:full label before merging."]
    assert gate["env"]["NEEDS"] == "${{ toJSON(needs) }}"


def test_pinned_tools_and_offline_jobs() -> None:
    config = workflow()
    assert "secrets." not in str(config).lower()
    for job in config["jobs"].values():
        for step in job["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", step["uses"])
                if step["uses"].startswith("actions/checkout@"):
                    assert step["with"]["persist-credentials"] == "false"
    for job_name in ("static", "pytest", "smoke"):
        uv, = (step for step in config["jobs"][job_name]["steps"]
               if step.get("uses", "").startswith("astral-sh/setup-uv@"))
        assert re.fullmatch(r"[0-9a-f]{64}", uv["with"]["checksum"])
    # This mode delegates the full tracked-root discovery to check.sh.
    terraform, = (step for step in config["jobs"]["static"]["steps"]
                  if step.get("run", "").split()[-2:] == ["scripts/check.sh", "--terraform"])
    assert terraform["if"] == "success() || failure()"


@pytest.mark.parametrize(("job", "artifact", "unpack"), [
    ("static", r"terraform_[0-9.]+_linux_amd64\.zip", "unzip"),
    ("static", r"actionlint\.tar\.gz", "tar"),
    ("pytest", r"aws-emulator\.deb", "dpkg-deb"),
])
def test_binary_verified_before_unpack(job: str, artifact: str, unpack: str) -> None:
    pattern = rf"^curl .*?(?P<file>{artifact})"
    script, = (step["run"] for step in workflow()["jobs"][job]["steps"]
               if re.search(pattern, step.get("run", ""), re.MULTILINE))
    download = re.search(pattern, script, re.MULTILINE)
    assert download
    filename = re.escape(download["file"])
    check = re.search(
        rf"^(?:\(cd [^\n]+ && )?echo '[0-9a-f]{{64}}  {filename}' \| sha256sum -c -\)?$", script, re.MULTILINE,
    )
    extract = re.search(rf"^{unpack} .*{filename}", script, re.MULTILINE)
    assert check and extract
    assert download.end() < check.start() < extract.start()


def test_prs_and_main_leave_out_the_full_matrix_rows_and_a_release_tag_runs_every_test() -> None:
    # tests/test_teardown_gate_matrix.py keeps a sentinel row of every gate check unmarked.
    pytest_step, = (step for step in workflow()["jobs"]["pytest"]["steps"] if "pytest" in step.get("run", ""))
    assert pytest_step["run"] == (
        'uv run --locked pytest -m "$TESTS" -n 2 --splits ${{ strategy.job-total }} --group ${{ matrix.shard }} '
        "--splitting-algorithm least_duration"
    )
    assert pytest_step["env"] == {
        "TESTS": "${{ startsWith(github.ref, 'refs/tags/v') && 'emulator' || 'emulator and not matrix_full' }}"
    }
    # The plan runs the full CI for every tag (tests/test_ci_full_needed.py), so a tag reaches the shards.
    assert ci_full_needed.decide(lambda path: (500, None, ""), "push", "moca/AleRTX", "e" * 40, "refs/tags/v2.0.0")[0]


def test_job_timeouts() -> None:
    assert {name: job["timeout-minutes"] for name, job in workflow()["jobs"].items()} == {
        "plan": "5", "static": "35", "pytest": "25", "smoke": "25", "checks": "5",
    }


def test_offline_smoke_worker_count() -> None:
    smoke, = (step for step in workflow()["jobs"]["smoke"]["steps"] if step.get("run") == "smoke/tests/run.sh")
    assert smoke["env"]["SMOKE_WORKERS"] == "2"


def test_suite_logs_shown_after_failure_or_cancellation() -> None:
    logs, = (step for step in workflow()["jobs"]["static"]["steps"] if "check-*.latest.log" in step.get("run", ""))
    assert logs["if"] == "failure() || cancelled()"


def test_full_jobs_require_the_plan_or_the_full_label() -> None:
    jobs = workflow()["jobs"]
    assert "if" not in jobs["static"] and "needs" not in jobs["static"]
    for name in ("pytest", "smoke"):
        assert jobs[name]["needs"] == ["plan"]
        # !cancelled(): plan is skipped on a PR, and a skipped need would otherwise skip the job.
        assert jobs[name]["if"] == (
            "!cancelled() && (needs.plan.outputs.full == 'true' "
            "|| contains(github.event.pull_request.labels.*.name, 'ci:full'))"
        )


def test_plan_job_runs_on_push_and_manual_runs_with_read_only_access() -> None:
    plan = workflow()["jobs"]["plan"]
    assert plan["if"] == "github.event_name != 'pull_request'"
    assert "needs" not in plan
    assert plan["permissions"] == {"contents": "read", "pull-requests": "read", "actions": "read"}
    assert plan["outputs"] == {"full": "${{ steps.plan.outputs.full }}", "reason": "${{ steps.plan.outputs.reason }}"}
    step, = (step for step in plan["steps"] if "run" in step)
    assert step["id"] == "plan"
    assert step["run"] == "python3 scripts/ci_full_needed.py"
    assert step["env"] == {"GITHUB_TOKEN": "${{ github.token }}"}


def test_no_expression_is_interpolated_into_a_plan_or_gate_script() -> None:
    jobs = workflow()["jobs"]
    for name in ("plan", "checks"):
        for step in jobs[name]["steps"]:
            assert "${{" not in step.get("run", "")


def test_push_that_repeats_a_green_pr_passes_checks_with_the_reason() -> None:
    needs = {"plan": {"result": "success"}, "static": {"result": "success"},
             "pytest": {"result": "skipped"}, "smoke": {"result": "skipped"}}
    result = run_gate(NEEDS=json.dumps(needs), SKIP_FULL="true", SKIP_REASON="PR #144 merged as e8 has the tree of dbc",
                      SKIP_PASSED="true", PASSED="false")
    assert result.returncode == 0
    assert result.stdout.splitlines() == ["Full CI skipped: PR #144 merged as e8 has the tree of dbc"]


def test_skipped_full_ci_still_needs_static() -> None:
    needs = {"plan": {"result": "success"}, "static": {"result": "failure"},
             "pytest": {"result": "skipped"}, "smoke": {"result": "skipped"}}
    result = run_gate(NEEDS=json.dumps(needs), SKIP_FULL="true", SKIP_REASON="PR #144", SKIP_PASSED="false")
    assert result.returncode == 1
    assert result.stdout.splitlines() == ["static: failure", "Full CI skipped: PR #144"]


@pytest.mark.parametrize("plan", ["failure", "cancelled"])
def test_plan_that_did_not_succeed_makes_checks_red(plan: str) -> None:
    # SKIP_FULL is false without a successful plan, and PASSED is false with a failed or cancelled need.
    needs = {"plan": {"result": plan}, "static": {"result": "success"},
             "pytest": {"result": "skipped"}, "smoke": {"result": "skipped"}}
    result = run_gate(NEEDS=json.dumps(needs), SKIP_FULL="false", SKIP_PASSED="false", PASSED="false")
    assert result.returncode == 1
    assert result.stdout.splitlines() == [f"plan: {plan}"]


def test_the_plan_knows_every_full_job_by_its_run_name() -> None:
    # The plan skips only after each of these succeeded; a renamed or new job must change its list.
    jobs = workflow()["jobs"]
    # GitHub names a job's run by its `name:`; the names below assume the job IDs.
    assert [name for name, job in jobs.items() if "name" in job] == []
    names = set().union(*(run_names(name, job) for name, job in jobs.items() if name != "plan"))
    assert len(set(ci_full_needed.FULL_JOBS)) == len(ci_full_needed.FULL_JOBS)
    assert set(ci_full_needed.FULL_JOBS) == names
    assert (ROOT / ".github/workflows" / ci_full_needed.WORKFLOW).is_file()
    assert ci_full_needed.WORKFLOW == "checks.yml"


def test_every_checkout_tests_the_pr_head() -> None:
    # The default on a PR is the test merge with main; the plan compares trees with the head itself.
    for name, job in workflow()["jobs"].items():
        for step in job["steps"]:
            if step.get("uses", "").startswith("actions/checkout@"):
                assert step["with"]["ref"] == "${{ github.event.pull_request.head.sha }}", name


def run_names(name: str, job: dict[str, Any]) -> set[str]:
    """The names GitHub gives the runs of a job: one per matrix value."""
    if "strategy" not in job:
        return {name}
    (axis, values), = job["strategy"]["matrix"].items()
    return {f"{name} ({value})" for value in values}


def head_steps() -> dict[str, Any]:
    """Each full job that checks out code, by job ID, with the step right after its checkout."""
    found = {}
    for name, job in workflow()["jobs"].items():
        uses = [step.get("uses", "") for step in job["steps"]]
        if name != "plan" and any(use.startswith("actions/checkout@") for use in uses):
            at = next(i for i, use in enumerate(uses) if use.startswith("actions/checkout@"))
            found[name] = job["steps"][at + 1]
    return found


def test_every_full_job_that_checks_out_code_proves_it_tested_the_pr_head() -> None:
    steps = head_steps()
    jobs = workflow()["jobs"]
    assert steps.keys() == {"static", "pytest", "smoke"}
    assert set(ci_full_needed.CHECKOUT_JOBS) == set().union(*(run_names(name, jobs[name]) for name in steps))
    assert set(ci_full_needed.CHECKOUT_JOBS) <= set(ci_full_needed.FULL_JOBS)
    for name, step in steps.items():
        # The plan finds the step by this name in each job of a green attempt.
        assert step["name"] == ci_full_needed.HEAD_STEP == "Tested commit is the PR head", name
        assert step["env"] == {"PR_HEAD": "${{ github.event.pull_request.head.sha }}"}, name
        assert "${{" not in step["run"], name
        assert step.keys() == {"name", "env", "run"}, name


@pytest.mark.parametrize(("event", "pr_head", "status"), [
    pytest.param("pull_request", "tested", 0, id="pr-head"),
    pytest.param("pull_request", "f" * 40, 1, id="pr-another-commit"),
    # A PR run whose head SHA is missing proves nothing.
    pytest.param("pull_request", "", 1, id="pr-no-head"),
    pytest.param("push", "", 0, id="push"),
    pytest.param("workflow_dispatch", "", 0, id="manual"),
])
def test_head_step_fails_a_pr_job_that_tested_another_commit(tmp_path: Any, event: str, pr_head: str, status: int) -> None:
    git = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
           "HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, env=git)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-q", "--allow-empty", "-m", "x"], check=True, env=git)
    tested = subprocess.run(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], check=True, capture_output=True,
                            text=True, env=git).stdout.strip()
    steps = head_steps()
    step = steps["smoke"]
    # Each job runs the body tested here; a job whose copy drifts could stop comparing.
    assert {name: each["run"] for name, each in steps.items()} == dict.fromkeys(("static", "pytest", "smoke"), step["run"])
    result = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, capture_output=True, text=True,
                            env={**git, "GITHUB_EVENT_NAME": event, "PR_HEAD": tested if pr_head == "tested" else pr_head})
    assert result.returncode == status, result.stdout
    if status == 0:
        assert result.stdout == f"Tested {tested} ({event})\n"
    else:
        assert result.stdout == f"::error::Tested {tested}, not the PR head {pr_head or '(none)'}\n"
