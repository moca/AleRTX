"""The rule that decides whether a push to main runs the full CI again.

Seam: ``decide`` with its API client injected as a fake (no network). Catches a rule branch that
skips the full CI when it should run (or the reverse), and an API failure that does not fall back
to the full CI. Misses GitHub's real responses (the dry run in the PR covers those) and the workflow
wiring (``tests/test_workflow.py``).
"""

import re
from pathlib import Path
from typing import Any

import pytest

from scripts.ci_full_needed import decide, main

REPO = "moca/AleRTX"
MERGE = "e" * 40
HEAD = "d" * 40
RUN_URL = "https://github.com/moca/AleRTX/actions/runs/1"
PULLS = f"/repos/{REPO}/commits/{MERGE}/pulls?per_page=100"
RUNS = f"/repos/{REPO}/actions/workflows/checks.yml/runs?head_sha={HEAD}&event=pull_request&per_page=100"
# The full CI's jobs, written out here as GitHub names them; the script's list must agree.
GREEN_JOBS = ["pytest (1)", "pytest (2)", "pytest (3)", "pytest (4)", "smoke", "static", "checks"]
# The jobs that check out code, and the step in each that proves the commit it tested.
CHECKOUT_JOBS = {"pytest (1)", "pytest (2)", "pytest (3)", "pytest (4)", "smoke", "static"}
HEAD_STEP = "Tested commit is the PR head"


def merged_pr(number: int = 144, merge: str = MERGE, head: str = HEAD) -> dict[str, Any]:
    return {"number": number, "merged_at": "2026-12-01T09:44:50Z", "merge_commit_sha": merge, "head": {"sha": head}}


def workflow_run(run_id: int = 1, attempts: int = 1, **fields: Any) -> dict[str, Any]:
    return {"id": run_id, "run_attempt": attempts, "path": ".github/workflows/checks.yml", "event": "pull_request",
            "head_sha": HEAD, "status": "completed", "html_url": f"https://github.com/moca/AleRTX/actions/runs/{run_id}",
            **fields}


def jobs(*names: str, **conclusions: str) -> list[dict[str, Any]]:
    """The jobs of one attempt: each of ``names`` succeeded, unless ``conclusions`` says otherwise.
    A job that checks out code proved, in its head step, that it tested the PR head."""
    return [{"name": name, "status": "completed", "conclusion": conclusions.get(re.sub(r"\W+", "_", name).strip("_"), "success"),
             "steps": [{"name": "Set up job", "conclusion": "success"}, {"name": "Run actions/checkout", "conclusion": "success"}]
             + ([{"name": HEAD_STEP, "conclusion": "success"}] if name in CHECKOUT_JOBS else [])}
            for name in names or GREEN_JOBS]


def with_steps(attempt: list[dict[str, Any]], name: str, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``attempt`` with the steps of the job ``name`` replaced."""
    return [{**job, "steps": steps} if job["name"] == name else job for job in attempt]


def jobs_path(run_id: int, attempt: int) -> str:
    return f"/repos/{REPO}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100"


def fake_api(
    pulls: list[dict[str, Any]] | None = None,
    trees: dict[str, str | None] | None = None,
    runs: list[dict[str, Any]] | None = None,
    attempts: dict[tuple[int, int], list[dict[str, Any]]] | None = None,
) -> dict[str, tuple[Any, ...]]:
    """The responses of a merge whose tree equals its PR head's, which passed one run of the full CI."""
    trees = trees or {MERGE: "c" * 40, HEAD: "c" * 40}
    runs = [workflow_run()] if runs is None else runs
    attempts = {(1, 1): jobs()} if attempts is None else attempts
    responses: dict[str, tuple[Any, ...]] = {
        PULLS: (200, [merged_pr()] if pulls is None else pulls),
        RUNS: (200, {"total_count": len(runs), "workflow_runs": runs}),
    }
    for sha, tree in trees.items():
        responses[f"/repos/{REPO}/git/commits/{sha}"] = (200, {"sha": sha, "tree": {"sha": tree}})
    for (run_id, attempt), attempt_jobs in attempts.items():
        responses[jobs_path(run_id, attempt)] = (200, {"total_count": len(attempt_jobs), "jobs": attempt_jobs})
    return responses


def client(responses: dict[str, tuple[Any, ...]]) -> Any:
    """A fake GET: ``(status, body, Link header)``; a response without a Link header has one page."""
    def get(path: str) -> tuple[int, Any, str]:
        status, body, *link = responses.get(path, (404, {"message": "Not Found"}))
        return status, body, "".join(link)
    return get


def test_merge_with_the_tree_of_a_green_pr_head_skips_the_full_ci() -> None:
    full, reason = decide(client(fake_api()), "push", REPO, MERGE)
    assert full is False
    assert reason == f"PR #144 merged as {MERGE} has the tree of its head {HEAD}, which passed every full job in {RUN_URL} (attempt 1)"


def test_merge_whose_tree_differs_from_the_pr_head_runs_the_full_ci() -> None:
    # The PR was behind main: the squash merge combined it with commits its checks never saw.
    full, reason = decide(client(fake_api(trees={MERGE: "a" * 40, HEAD: "b" * 40})), "push", REPO, MERGE)
    assert full is True
    assert reason == f"the tree of {MERGE} differs from the tree of PR #144's head {HEAD}"


def test_direct_push_without_a_pr_runs_the_full_ci() -> None:
    full, reason = decide(client(fake_api(pulls=[])), "push", REPO, MERGE)
    assert full is True
    assert reason == f"{MERGE} is not the merge commit of exactly one merged PR (found 0)"


def test_two_merged_prs_for_one_commit_run_the_full_ci() -> None:
    full, reason = decide(client(fake_api(pulls=[merged_pr(144), merged_pr(145)])), "push", REPO, MERGE)
    assert full is True
    assert reason == f"{MERGE} is not the merge commit of exactly one merged PR (found 2)"


def test_unrelated_prs_beside_the_one_merge_do_not_block_the_skip() -> None:
    # The endpoint also lists open PRs whose branch contains the commit.
    pulls = [{**merged_pr(146), "merged_at": None}, merged_pr(), merged_pr(147, merge="f" * 40)]
    assert decide(client(fake_api(pulls=pulls)), "push", REPO, MERGE)[0] is False


@pytest.mark.parametrize("pr", [
    # The endpoint also lists open PRs whose branch contains the commit; an unmerged PR's
    # merge_commit_sha is its test merge, so it can match.
    pytest.param({**merged_pr(146), "merged_at": None}, id="open"),
    # A merged PR whose branch contained the commit, but was merged as another commit.
    pytest.param(merged_pr(146, merge="f" * 40), id="merged-as-another-commit"),
])
def test_pr_that_only_contains_the_commit_does_not_count_as_its_merge(pr: dict[str, Any]) -> None:
    full, reason = decide(client(fake_api(pulls=[pr])), "push", REPO, MERGE)
    assert full is True
    assert reason == f"{MERGE} is not the merge commit of exactly one merged PR (found 0)"


def no_full_run(pr: int = 144) -> str:
    return f"PR #{pr}'s head {HEAD} has no run of checks.yml in which every full job succeeded"


@pytest.mark.parametrize(("runs", "attempts"), [
    pytest.param([], {}, id="no-run"),
    # The endpoint filters by workflow; the script still checks each run it gets back.
    pytest.param([workflow_run(path=".github/workflows/other.yml")], None, id="another-workflow"),
    pytest.param([workflow_run(event="push")], None, id="push-run"),
    pytest.param([workflow_run(head_sha="f" * 40)], None, id="another-head"),
    pytest.param([workflow_run(status="in_progress")], None, id="in-progress"),
    pytest.param(None, {(1, 1): jobs(pytest_3="failure")}, id="failed-shard"),
    # A PR run without ci:full skips the full jobs, and its checks fails; a skip never counts.
    pytest.param(None, {(1, 1): jobs(pytest_2="skipped")}, id="skipped-shard"),
    pytest.param(None, {(1, 1): jobs(smoke="skipped", checks="success")}, id="skipped-smoke"),
    pytest.param(None, {(1, 1): jobs(*(name for name in GREEN_JOBS if name != "static"))}, id="missing-static"),
    pytest.param(None, {(1, 1): jobs(checks="cancelled")}, id="cancelled-checks"),
])
def test_pr_head_without_a_green_run_of_the_full_ci_runs_the_full_ci(
    runs: list[dict[str, Any]] | None, attempts: dict[tuple[int, int], list[dict[str, Any]]] | None,
) -> None:
    full, reason = decide(client(fake_api(runs=runs, attempts=attempts)), "push", REPO, MERGE)
    assert full is True
    assert reason == no_full_run()


def test_a_job_of_another_name_does_not_stand_in_for_a_full_job() -> None:
    attempt = jobs(*(name for name in GREEN_JOBS if name != "smoke"), "smoke (extra)")
    assert decide(client(fake_api(attempts={(1, 1): attempt})), "push", REPO, MERGE) == (True, no_full_run())


def test_an_attempt_without_the_head_step_in_one_job_runs_the_full_ci() -> None:
    # A workflow revision with the default checkout tested the test merge, not the head.
    attempt = with_steps(jobs(), "smoke", [{"name": "Run actions/checkout", "conclusion": "success"}])
    assert decide(client(fake_api(attempts={(1, 1): attempt})), "push", REPO, MERGE) == (True, no_full_run())


@pytest.mark.parametrize("conclusion", ["failure", "skipped", "cancelled", None])
def test_a_head_step_that_did_not_succeed_runs_the_full_ci(conclusion: str | None) -> None:
    # The job tested another commit; a job of continue-on-error steps could still report success.
    steps: list[dict[str, Any]] = [{"name": "Run actions/checkout", "conclusion": "success"}, {"name": HEAD_STEP, "conclusion": conclusion}]
    attempt = with_steps(jobs(), "pytest (3)", steps)
    assert decide(client(fake_api(attempts={(1, 1): attempt})), "push", REPO, MERGE) == (True, no_full_run())


OLD_STEPS = [{"name": name, "conclusion": "success"} for name in (
    "Set up job", "Run actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683", "Run smoke/tests/run.sh", "Complete job")]


@pytest.mark.parametrize("strip", [
    # The steps of a run from before the head step, from an older workflow revision.
    pytest.param(lambda job: {**job, "steps": OLD_STEPS}, id="old-steps"),
    pytest.param(lambda job: {**job, "steps": []}, id="no-steps"),
    pytest.param(lambda job: {key: value for key, value in job.items() if key != "steps"}, id="no-steps-field"),
])
def test_a_historical_green_run_without_head_steps_runs_the_full_ci(strip: Any) -> None:
    attempt = [strip(job) for job in jobs()]
    assert decide(client(fake_api(attempts={(1, 1): attempt})), "push", REPO, MERGE) == (True, no_full_run())


def test_the_head_step_in_every_job_that_checks_out_code_skips_the_full_ci() -> None:
    # checks checks out nothing, so it needs no head step.
    attempt = with_steps(jobs(), "checks", [{"name": "Run jq", "conclusion": "success"}])
    assert [job["name"] for job in attempt if any(step["name"] == HEAD_STEP for step in job["steps"])] == GREEN_JOBS[:6]
    full, reason = decide(client(fake_api(attempts={(1, 1): attempt})), "push", REPO, MERGE)
    assert full is False
    assert reason.endswith(f"in {RUN_URL} (attempt 1)")


def test_the_green_run_among_red_ones_is_cited() -> None:
    runs = [workflow_run(1), workflow_run(2), workflow_run(3)]
    attempts = {(1, 1): jobs(smoke="failure"), (2, 1): jobs(), (3, 1): jobs(static="failure")}
    full, reason = decide(client(fake_api(runs=runs, attempts=attempts)), "push", REPO, MERGE)
    assert full is False
    assert reason.endswith("which passed every full job in https://github.com/moca/AleRTX/actions/runs/2 (attempt 1)")


def test_a_green_rerun_after_a_failed_attempt_skips_the_full_ci() -> None:
    attempts = {(1, 1): jobs(pytest_1="failure"), (1, 2): jobs()}
    full, reason = decide(client(fake_api(runs=[workflow_run(attempts=2)], attempts=attempts)), "push", REPO, MERGE)
    assert full is False
    assert reason.endswith(f"in {RUN_URL} (attempt 2)")


def test_a_green_attempt_followed_by_a_red_one_still_skips() -> None:
    # Both attempts tested the same head; the green one proves that tree passed the full CI.
    attempts = {(1, 1): jobs(), (1, 2): jobs(smoke="failure")}
    full, reason = decide(client(fake_api(runs=[workflow_run(attempts=2)], attempts=attempts)), "push", REPO, MERGE)
    assert full is False
    assert reason.endswith(f"in {RUN_URL} (attempt 1)")


def test_a_green_attempt_that_is_not_listed_does_not_count() -> None:
    # The run says one attempt; a job list for attempt 2 is never read.
    attempts = {(1, 1): jobs(static="failure"), (1, 2): jobs()}
    assert decide(client(fake_api(attempts=attempts)), "push", REPO, MERGE) == (True, no_full_run())


@pytest.mark.parametrize(("path", "key"), [(RUNS, "workflow_runs"), (jobs_path(1, 1), "jobs")])
def test_more_than_one_page_runs_the_full_ci(path: str, key: str) -> None:
    responses = fake_api()
    status, body = responses[path]
    responses[path] = (status, {**body, "total_count": 101})
    full, reason = decide(client(responses), "push", REPO, MERGE)
    assert full is True
    assert reason == f"GitHub API GET {path.removesuffix('per_page=100')} listed 101 {key}, more than one page"


def test_associated_prs_on_more_than_one_page_run_the_full_ci() -> None:
    # A later page could hold a second merged PR for the commit, so one match on this page proves nothing.
    link = f'<https://api.github.com/repositories/1/commits/{MERGE}/pulls?per_page=100&page=2>; rel="next", ' \
           f'<https://api.github.com/repositories/1/commits/{MERGE}/pulls?per_page=100&page=2>; rel="last"'
    responses = {**fake_api(), PULLS: (200, [merged_pr()], link)}
    full, reason = decide(client(responses), "push", REPO, MERGE)
    assert full is True
    assert reason == f"GitHub API GET {PULLS} has another page"


def test_a_link_header_without_a_next_page_still_skips() -> None:
    link = f'<https://api.github.com/repositories/1/commits/{MERGE}/pulls?per_page=100&page=1>; rel="first"'
    responses = {**fake_api(), PULLS: (200, [merged_pr()], link)}
    assert decide(client(responses), "push", REPO, MERGE)[0] is False


@pytest.mark.parametrize(("run", "reason"), [
    pytest.param(workflow_run(html_url=None), "the run 1 has no URL: None", id="null-url"),
    pytest.param(workflow_run(html_url=""), "the run 1 has no URL: ''", id="empty-url"),
    pytest.param({**workflow_run(), "id": "1"}, "the run '1' has no integer ID or attempt", id="string-id"),
    pytest.param({**workflow_run(), "run_attempt": None}, "the run 1 has no integer ID or attempt", id="null-attempt"),
])
def test_malformed_run_runs_the_full_ci(run: dict[str, Any], reason: str) -> None:
    assert decide(client(fake_api(runs=[run])), "push", REPO, MERGE) == (True, reason)


@pytest.mark.parametrize(("responses", "reason"), [
    # json.load gives None for null: str(None) == str(None) must not count as equal trees.
    pytest.param(fake_api(trees={MERGE: None, HEAD: None}), f"the tree of {MERGE} is not a commit SHA: None", id="null-trees"),
    pytest.param(fake_api(trees={MERGE: "", HEAD: ""}), f"the tree of {MERGE} is not a commit SHA: ''", id="empty-trees"),
    pytest.param(fake_api(trees={MERGE: "C" * 40, HEAD: "C" * 40}), f"the tree of {MERGE} is not a commit SHA: '{'C' * 40}'",
                 id="upper-case-trees"),
    pytest.param(fake_api(pulls=[{**merged_pr(), "head": {"sha": "dbc7173"}}]),
                 "the head of PR #144 is not a commit SHA: 'dbc7173'", id="short-head"),
    pytest.param(fake_api(pulls=[{**merged_pr(), "number": "144"}]), "the PR number is not an integer: '144'",
                 id="string-pr-number"),
])
def test_malformed_evidence_runs_the_full_ci(responses: dict[str, tuple[Any, ...]], reason: str) -> None:
    assert decide(client(responses), "push", REPO, MERGE) == (True, reason)


def test_malformed_pushed_sha_runs_the_full_ci() -> None:
    def no_api(path: str) -> tuple[int, Any, str]:
        raise AssertionError(f"called {path}")
    assert decide(no_api, "push", REPO, "None") == (True, "the pushed commit is not a commit SHA: 'None'")


@pytest.mark.parametrize("path", [
    PULLS,
    f"/repos/{REPO}/git/commits/{MERGE}",
    f"/repos/{REPO}/git/commits/{HEAD}",
    RUNS,
    jobs_path(1, 1),
])
def test_api_error_response_runs_the_full_ci(path: str) -> None:
    responses = {**fake_api(), path: (403, {"message": "Resource not accessible by integration"})}
    full, reason = decide(client(responses), "push", REPO, MERGE)
    assert full is True
    assert reason == f"GitHub API GET {path} returned 403"


def test_api_timeout_runs_the_full_ci() -> None:
    def timeout(path: str) -> tuple[int, Any, str]:
        raise TimeoutError("The read operation timed out")
    full, reason = decide(timeout, "push", REPO, MERGE)
    assert full is True
    assert reason == "GitHub API failed (TimeoutError: The read operation timed out)"


def test_unexpected_response_body_runs_the_full_ci() -> None:
    responses = {**fake_api(), f"/repos/{REPO}/git/commits/{HEAD}": (200, {"sha": HEAD})}
    full, reason = decide(client(responses), "push", REPO, MERGE)
    assert full is True
    assert reason == "GitHub API failed (KeyError: 'tree')"


def test_manual_run_forces_the_full_ci_without_calling_the_api() -> None:
    def no_api(path: str) -> tuple[int, Any, str]:
        raise AssertionError(f"called {path}")
    assert decide(no_api, "workflow_dispatch", REPO, MERGE) == (True, "workflow_dispatch forces the full CI")


def test_a_tag_push_runs_the_full_ci_even_on_a_green_pr_heads_tree() -> None:
    # A release runs everything (the matrix_full rows too), whatever its commit's PR passed.
    def no_api(path: str) -> tuple[int, Any, str]:
        raise AssertionError(f"called {path}")
    assert decide(no_api, "push", REPO, MERGE, "refs/tags/v2.1.0") == (True, "the tag v2.1.0 runs the full CI")
    assert decide(client(fake_api()), "push", REPO, MERGE, "refs/heads/main")[0] is False


def run_main(tmp_path: Path, get: Any, event: str = "push", ref: str = "refs/heads/main") -> tuple[int, str, str]:
    output, summary = tmp_path / "output", tmp_path / "summary"
    env = {"GITHUB_EVENT_NAME": event, "GITHUB_REPOSITORY": REPO, "GITHUB_SHA": MERGE, "GITHUB_REF": ref,
           "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(summary)}
    status = main(env, get)
    return status, output.read_text(), summary.read_text()


def test_main_writes_the_skip_to_the_outputs_and_the_job_summary(tmp_path: Path) -> None:
    status, output, summary = run_main(tmp_path, client(fake_api()))
    reason = f"PR #144 merged as {MERGE} has the tree of its head {HEAD}, which passed every full job in {RUN_URL} (attempt 1)"
    assert status == 0
    assert output == f"full=false\nreason={reason}\n"
    assert summary == f"Full CI skipped: {reason}\n"


def test_main_reads_the_pushed_ref(tmp_path: Path) -> None:
    status, output, _ = run_main(tmp_path, client(fake_api()), ref="refs/tags/v2.1.0")
    assert status == 0
    assert output == "full=true\nreason=the tag v2.1.0 runs the full CI\n"


def test_main_writes_a_full_run_and_keeps_the_reason_on_one_line(tmp_path: Path) -> None:
    # A multi-line reason would let an error message write other step outputs.
    def broken(path: str) -> tuple[int, Any, str]:
        raise OSError("line one\nfull=false")
    status, output, summary = run_main(tmp_path, broken)
    assert status == 0
    assert output == "full=true\nreason=GitHub API failed (OSError: line one full=false)\n"
    assert summary == "Full CI runs: GitHub API failed (OSError: line one full=false)\n"
