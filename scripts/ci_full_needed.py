#!/usr/bin/env python3
"""Decide whether a push to main runs the full CI again; a tag's push always does.
Stdlib only."""

import json
import os
import re
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

Get = Callable[[str], tuple[int, Any, str]]
WORKFLOW = "checks.yml"
# The jobs that check out code; each proves in the step HEAD_STEP that it tested the PR head.
CHECKOUT_JOBS = ("pytest (1)", "pytest (2)", "pytest (3)", "pytest (4)", "smoke", "static")
# Every job of the full CI, as GitHub names it in a run (tests/test_workflow.py checks it against the workflow).
FULL_JOBS = (*CHECKOUT_JOBS, "checks")
HEAD_STEP = "Tested commit is the PR head"
PAGE = 100


class ApiError(Exception):
    """A response that cannot be trusted as evidence; its message is the reason for the full CI."""


def checked_sha(value: Any, what: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
        raise ApiError(f"{what} is not a commit SHA: {value!r}")
    return value


def fetch(get: Get, path: str) -> Any:
    status, body, link = get(path)
    if status != 200:
        raise ApiError(f"GitHub API GET {path} returned {status}")
    # A later page could change the answer (another merged PR for the commit), so it is a doubt.
    if re.search(r'rel="next"', link):
        raise ApiError(f"GitHub API GET {path} has another page")
    return body


def page(get: Get, path: str, key: str) -> list[Any]:
    """One page of a list endpoint. A longer list is a doubt, not a reason to read on."""
    body = fetch(get, f"{path}per_page={PAGE}")
    items = body[key]
    if body["total_count"] != len(items):
        raise ApiError(f"GitHub API GET {path} listed {body['total_count']} {key}, more than one page")
    return list(items)


def tested_the_head(job: dict[str, Any]) -> bool:
    """The job ran HEAD_STEP and it succeeded. Without it (an older workflow revision, an old run
    re-run), nothing shows which tree the job tested."""
    return job["name"] not in CHECKOUT_JOBS or any(
        step["name"] == HEAD_STEP and step["conclusion"] == "success" for step in job.get("steps") or [])


def passed_full_ci(jobs: list[dict[str, Any]]) -> bool:
    """Every full job ran in this attempt and succeeded, and each job that checks out code proved it
    tested the PR head; a skipped or missing job or step does not count."""
    return all(named and all(job["conclusion"] == "success" and tested_the_head(job) for job in named)
               for named in ([job for job in jobs if job["name"] == name] for name in FULL_JOBS))


def green_attempt(get: Get, repo: str, head: str) -> tuple[str, int] | None:
    """The URL and attempt of the first run of this workflow on the PR head that passed every full job."""
    runs = page(get, f"/repos/{repo}/actions/workflows/{WORKFLOW}/runs?head_sha={head}&event=pull_request&", "workflow_runs")
    for run in runs:
        if (run["path"] != f".github/workflows/{WORKFLOW}" or run["event"] != "pull_request"
                or run["head_sha"] != head or run["status"] != "completed"):
            continue
        if type(run["id"]) is not int or type(run["run_attempt"]) is not int:
            raise ApiError(f"the run {run['id']!r} has no integer ID or attempt")
        for attempt in range(1, run["run_attempt"] + 1):
            if passed_full_ci(page(get, f"/repos/{repo}/actions/runs/{run['id']}/attempts/{attempt}/jobs?", "jobs")):
                if not isinstance(run["html_url"], str) or not run["html_url"]:
                    raise ApiError(f"the run {run['id']} has no URL: {run['html_url']!r}")
                return run["html_url"], attempt
    return None


def tree(get: Get, repo: str, commit: str) -> str:
    return checked_sha(fetch(get, f"/repos/{repo}/git/commits/{commit}")["tree"]["sha"], f"the tree of {commit}")


def decide(get: Get, event: str, repo: str, pushed: str, ref: str = "refs/heads/main") -> tuple[bool, str]:
    """``(full, reason)``: ``full`` is False only when a push to a branch repeats a green PR head.
    Any error or doubt gives True: the full CI runs. A tag's push always runs it."""
    if event != "push":
        return True, f"{event} forces the full CI"
    if ref.startswith("refs/tags/"):
        return True, f"the tag {ref.removeprefix('refs/tags/')} runs the full CI"
    try:
        return rule(get, repo, checked_sha(pushed, "the pushed commit"))
    except ApiError as error:
        return True, str(error)
    except Exception as error:
        return True, f"GitHub API failed ({type(error).__name__}: {error})"


def rule(get: Get, repo: str, sha: str) -> tuple[bool, str]:
    pulls = fetch(get, f"/repos/{repo}/commits/{sha}/pulls?per_page={PAGE}")
    merged = [pr for pr in pulls if pr.get("merged_at") and pr.get("merge_commit_sha") == sha]
    if len(merged) != 1:
        return True, f"{sha} is not the merge commit of exactly one merged PR (found {len(merged)})"
    pr, = merged
    if type(pr["number"]) is not int:
        raise ApiError(f"the PR number is not an integer: {pr['number']!r}")
    head = checked_sha(pr["head"]["sha"], f"the head of PR #{pr['number']}")
    if tree(get, repo, sha) != tree(get, repo, head):
        return True, f"the tree of {sha} differs from the tree of PR #{pr['number']}'s head {head}"
    green = green_attempt(get, repo, head)
    if green is None:
        return True, f"PR #{pr['number']}'s head {head} has no run of {WORKFLOW} in which every full job succeeded"
    url, attempt = green
    return False, (f"PR #{pr['number']} merged as {sha} has the tree of its head {head}, "
                   f"which passed every full job in {url} (attempt {attempt})")


def github_client(token: str, api: str = "https://api.github.com", timeout: float = 20) -> Get:
    """A read-only GET against the GitHub REST API: ``(status, parsed JSON body, Link header)``."""
    def get(path: str) -> tuple[int, Any, str]:
        request = urllib.request.Request(api + path, headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, json.load(response), response.headers.get("Link", "")
        except urllib.error.HTTPError as error:
            return error.code, None, ""
    return get


def main(env: Mapping[str, str], get: Get) -> int:
    """Write ``full`` and a one-line ``reason`` to the step outputs, and the decision to the job summary."""
    full, reason = decide(get, env["GITHUB_EVENT_NAME"], env["GITHUB_REPOSITORY"], env["GITHUB_SHA"], env["GITHUB_REF"])
    reason = " ".join(reason.split())
    with open(env["GITHUB_OUTPUT"], "a") as output:
        output.write(f"full={str(full).lower()}\nreason={reason}\n")
    with open(env["GITHUB_STEP_SUMMARY"], "a") as summary:
        summary.write(f"Full CI {'runs' if full else 'skipped'}: {reason}\n")
    print(f"full={str(full).lower()}: {reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main(os.environ, github_client(os.environ["GITHUB_TOKEN"])))
