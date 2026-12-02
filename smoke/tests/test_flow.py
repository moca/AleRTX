import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from smoke.inputs import placeholders

ROOT = Path(__file__).resolve().parents[2]
SHORT_POLL_SECONDS = "0.1"
SHORT_FIS_QUIET_SECONDS = "2"
"""The offline flow's timings: the live run polls every 5 s and waits 120 s for FIS to list an
experiment (test_live_timings_are_5_second_polls_and_a_120_second_fis_window)."""
PLACEHOLDERS = placeholders()
ACCOUNT = PLACEHOLDERS["SMOKE_ACCOUNT_ID"]


@pytest.fixture
def sandbox(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    checkout = tmp_path / "checkout"
    shutil.copytree(
        ROOT / "smoke", checkout / "smoke", ignore=shutil.ignore_patterns(".terraform", "__pycache__", "local.env")
    )
    (checkout / "docs").mkdir()
    shutil.copy(ROOT / "smoke/tests/fixtures/admin.md", checkout / "docs/admin-permissions.md")
    tools = checkout / "smoke/tests/bin"
    for name in ("bash", "dirname", "python", "python3"):
        binary = shutil.which(name)
        assert binary is not None
        if name.startswith("python"):
            (tools / name).write_text(f'#!/bin/bash\nexec "{sys.executable}" "$@"\n')
            (tools / name).chmod(0o755)
        else:
            (tools / name).symlink_to(binary)
    return checkout, {k: v for k, v in os.environ.items() if not k.startswith("AWS_")} | {
        "PATH": str(tools),
        "AWS_ACCESS_KEY_ID": "fixture",
        "AWS_SECRET_ACCESS_KEY": "fake",
        "AWS_SESSION_TOKEN": "fake-session",
        "AWS_ENDPOINT_URL": "https://127.0.0.1:9",
        "AWS_EC2_METADATA_DISABLED": "true",
        "TMPDIR": str(tmp_path),
        "SMOKE_LEDGER_DIR": str(tmp_path),
        "SMOKE_CREDENTIALS_EXPIRE_AT": "2099-01-01T00:00:00Z",
        "FAKE_STATE": str(tmp_path / "world.json"),
        "EMAIL": "owner@example.org",
        "SMOKE_TEST_TIMINGS": "1",
        "SMOKE_POLL_SECONDS": SHORT_POLL_SECONDS,
        "SMOKE_FIS_QUIET_SECONDS": SHORT_FIS_QUIET_SECONDS,
    } | PLACEHOLDERS


def test_live_smoke_against_fakes(sandbox: tuple[Path, dict[str, str]]) -> None:
    checkout, env = sandbox
    result = subprocess.run(
        [checkout / "smoke/run.sh"], cwd=checkout, env=env, capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr + result.stdout
    (report,) = Path(env["TMPDIR"]).glob("alertx-smoke-*/results.json")
    data = json.loads(report.read_text())
    assert data["partial_observation"] == "Accepted one of two instances"
    assert (report.parent / "requests.yaml").read_text() != (report.parent / "notify-only.yaml").read_text()
    assert data["subject"] == "AleRTX: notify available"
    assert "then click Confirm subscription on the page" in result.stdout
    assert "Timings: a check every 0.1 s, a 2 s FIS window\n" in result.stdout  # the sandbox's, not live's
    assert len(data["reservations"]) == 7
    assert data["reservations"]["cr-partial"]["count"] == 2
    assert all(row["cancel_observed"] for row in data["reservations"].values())
    world = json.loads(Path(env["FAKE_STATE"]).read_text())
    assert not any(world.get(k) for k in ("fixture", "subscription", "stack"))
    assert world["restored"] == ["notify", "notify", "notify"]
    # Restore redeploys under the same name and default bucket: the CLI waits out S3's release.
    assert world["redeploy"] == {"state_bucket": None, "conflicts": 2, "head_404_first": True}
    assert result.stderr.count("S3 is still releasing the name of the recently deleted state bucket") == 1


@pytest.mark.parametrize(
    "phase",
    [
        "preflight",
        "fixture",
        "deploy",
        "notify",
        "partial",
        "like",
        "release",
        "export",
        "handover",
        "restore",
        "teardown",
        "leak scan",
        "cost",
        "timeout",
        "lost-subscribe",
    ],
)
def test_abort_cleans_owned_resources(sandbox: tuple[Path, dict[str, str]], phase: str) -> None:
    checkout, env = sandbox
    result = subprocess.run(
        [checkout / "smoke/run.sh"],
        cwd=checkout,
        env=env | {"SCENARIO": phase, "SMOKE_EMAIL_TIMEOUT_SECONDS": "1"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode != 0
    world = json.loads(Path(env["FAKE_STATE"]).read_text())
    if phase == "cost":
        assert "$10 reservation cost limit" in result.stderr
    elif phase == "timeout":
        assert "SNS email confirmation timed out" in result.stderr
    else:
        assert world["failed"] == phase
    assert all(r["State"] == "cancelled" for r in world["rows"].values())
    assert not any(world.get(k) for k in ("fixture", "subscription", "stack"))


def test_cleanup_retries_a_lost_fixture_destroy_reply(sandbox: tuple[Path, dict[str, str]]) -> None:
    checkout, env = sandbox
    result = subprocess.run(
        [checkout / "smoke/run.sh"],
        cwd=checkout,
        env=env | {"SCENARIO": "destroy-reply"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    world = json.loads(Path(env["FAKE_STATE"]).read_text())
    assert world["failed"] == "destroy-reply" and not world["fixture"]


def test_stack_fallback_cleans_a_partial_deploy(sandbox: tuple[Path, dict[str, str]]) -> None:
    checkout, env = sandbox
    result = subprocess.run(
        [checkout / "smoke/run.sh"],
        cwd=checkout,
        env=env | {"SCENARIO": "fallback"},
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode != 0
    world = json.loads(Path(env["FAKE_STATE"]).read_text())
    assert world["fallback_destroyed"] and not world["fixture"] and not world["stack"]
    assert world["rows"]["cr-reference"]["State"] == "cancelled"


@pytest.mark.parametrize("mode", ["single-region", "multi-region"])
def test_teardown_needs_the_deleted_roles_readable_by_name(sandbox: tuple[Path, dict[str, str]], mode: str) -> None:
    # Run 2 of the v2 live smoke: the fixture's admin got the policies without ReadStackRolesByName.
    checkout, env = sandbox
    result = subprocess.run(
        [checkout / "smoke/run.sh"], cwd=checkout, env=env | {"SCENARIO": "without-reads-by-name", "SMOKE_MODE": mode},
        capture_output=True, text=True, timeout=90,
    )
    assert result.returncode != 0
    (run,) = Path(env["TMPDIR"]).glob("alertx-smoke-*/results.json")
    name = run.parent.name
    assert f"IAM role {name}-cycle (unreadable: AccessDenied)" in result.stderr
    assert f"IAM policy {name}-scheduler/invoke-cycle (unreadable: AccessDenied)" in result.stderr
    assert "still exist: the bucket is kept" in result.stderr
    world = json.loads(Path(env["FAKE_STATE"]).read_text())
    assert world["fallback_destroyed"] and not world["fixture"] and not world["stack"]


def test_retained_cancelled_reservation_tags_are_accounted_for(sandbox: tuple[Path, dict[str, str]]) -> None:
    checkout, env = sandbox
    result = subprocess.run(
        [checkout / "smoke/run.sh"],
        cwd=checkout,
        env=env | {"SCENARIO": "retained-tags"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr


def test_existing_observer_name_stops_before_fixture_creation(sandbox: tuple[Path, dict[str, str]]) -> None:
    checkout, env = sandbox
    result = subprocess.run(
        [checkout / "smoke/run.sh"],
        cwd=checkout,
        env=env | {"SCENARIO": "existing-queue"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0 and "Run name already in use" in result.stderr
    assert not json.loads(Path(env["FAKE_STATE"]).read_text()).get("name")


@pytest.mark.parametrize(
    "phase",
    [
        "preflight",
        "fixture",
        "deploy",
        "notify",
        "partial",
        "like",
        "release",
        "export",
        "handover",
        "restore",
        "teardown",
        "leak scan",
    ],
)
def test_recover_killed_run(sandbox: tuple[Path, dict[str, str]], phase: str) -> None:
    checkout, env = sandbox
    entry = checkout / "smoke/run.sh"
    ledgers = Path(env["TMPDIR"]) / "persistent"
    env |= {"SMOKE_LEDGER_DIR": str(ledgers)}
    killed = subprocess.run(
        [entry],
        env=env | {"SCENARIO": phase, "KILL_PHASE": "1"},
        start_new_session=True,
        capture_output=True,
        timeout=40,
    )
    assert killed.returncode == -9
    (ledger,) = ledgers.glob("*.json")
    refused = subprocess.run([entry], env=env, capture_output=True, text=True, timeout=30)
    assert f"--cleanup {ledger}" in refused.stderr
    for _ in range(2):
        recovered = subprocess.run(
            [entry, "--cleanup", ledger], env=env, capture_output=True, text=True, timeout=30
        )
        assert recovered.returncode == 0, recovered.stderr
    assert json.loads(ledger.read_text())["cleanup_verified"]
    world = json.loads(Path(env["FAKE_STATE"]).read_text())
    assert not any(world.get(k) for k in ("fixture", "stack", "subscription"))
    assert all(r["State"] == "cancelled" for r in world["rows"].values())


CREDENTIALS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")


@pytest.mark.parametrize("entry", ["smoke/run.sh", "smoke/live.py"])
@pytest.mark.parametrize("missing", CREDENTIALS)
@pytest.mark.parametrize("cleanup", [False, True], ids=["run", "cleanup"])
def test_a_missing_session_credential_is_named_before_any_aws_call(
    sandbox: tuple[Path, dict[str, str]], entry: str, missing: str, cleanup: bool
) -> None:
    checkout, env = sandbox
    ledger = Path(env["TMPDIR"]) / "elsewhere/alertx-smoke-00000000.json"
    ledger.parent.mkdir()
    ledger.write_text("{}")
    command = [checkout / entry] if entry.endswith(".sh") else ["python3", checkout / entry]
    result = subprocess.run(
        [*command, *(["--cleanup", str(ledger)] if cleanup else [])],
        env={k: v for k, v in env.items() if k != missing}, cwd=checkout, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode
    assert missing in result.stderr and "session credentials" in result.stderr, result.stderr
    assert "Traceback" not in result.stderr
    assert not Path(env["FAKE_STATE"]).exists()


SANDBOX_FIELDS = (
    "SMOKE_ACCOUNT_ID", "SMOKE_PROJECT_ROLE_ARN", "SMOKE_PERMISSIONS_BOUNDARY_ARN", "SMOKE_IAM_PATH",
    "SMOKE_PROJECT_TAG",
)


def killed_run(sandbox: tuple[Path, dict[str, str]]) -> tuple[Path, Path, dict[str, str]]:
    """A run killed after deploy, with its stack and fixture still in the fake world."""
    checkout, env = sandbox
    entry = checkout / "smoke/run.sh"
    killed = subprocess.run(
        [entry], env=env | {"SCENARIO": "deploy", "KILL_PHASE": "1"},
        start_new_session=True, capture_output=True, timeout=40,
    )
    assert killed.returncode == -9
    (ledger,) = Path(env["TMPDIR"]).glob("alertx-smoke-*.json")
    return entry, ledger, env


def test_the_ledger_records_the_sandbox_and_a_matching_cleanup_proceeds(
    sandbox: tuple[Path, dict[str, str]],
) -> None:
    entry, ledger, env = killed_run(sandbox)
    assert json.loads(ledger.read_text())["sandbox"] == {k: PLACEHOLDERS[k] for k in SANDBOX_FIELDS}
    result = subprocess.run([entry, "--cleanup", ledger], env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(ledger.read_text())["cleanup_verified"]


@pytest.mark.parametrize(
    "changed",
    [
        {"SMOKE_ACCOUNT_ID": "444455556666"},
        {"SMOKE_PROJECT_ROLE_ARN": "arn:aws:iam::111122223333:role/OtherProjectRole"},
        {"SMOKE_PERMISSIONS_BOUNDARY_ARN": "arn:aws:iam::111122223333:policy/OtherBoundary"},
        {"SMOKE_IAM_PATH": "/other/"},
        # Not another sandbox, but cleanup finds the run's FIS experiment by this tag.
        {"SMOKE_PROJECT_TAG": "other-project"},
    ],
    ids=["account", "role", "boundary", "path", "tag"],
)
def test_cleanup_in_another_sandbox_is_refused_before_any_aws_call(
    sandbox: tuple[Path, dict[str, str]], changed: dict[str, str]
) -> None:
    # The credentials switched along with the inputs: the fake answers as the new sandbox.
    entry, ledger, env = killed_run(sandbox)
    state = Path(env["FAKE_STATE"])
    before = state.read_text()
    result = subprocess.run(
        [entry, "--cleanup", ledger], env=env | changed, capture_output=True, text=True, timeout=30
    )
    (field,) = changed
    assert result.returncode
    assert f"{field} differs from the run's ledger" in result.stderr
    assert changed[field] not in result.stderr and PLACEHOLDERS[field] not in result.stderr
    assert "Traceback" not in result.stderr
    assert state.read_text() == before
    assert not json.loads(ledger.read_text())["cleanup_verified"]


def test_a_ledger_without_the_sandbox_needs_the_operators_word(sandbox: tuple[Path, dict[str, str]]) -> None:
    entry, ledger, env = killed_run(sandbox)
    legacy = json.loads(ledger.read_text())
    del legacy["sandbox"]
    ledger.write_text(json.dumps(legacy))
    state = Path(env["FAKE_STATE"])
    before = state.read_text()
    refused = subprocess.run([entry, "--cleanup", ledger], env=env, capture_output=True, text=True, timeout=30)
    assert refused.returncode and "--assume-same-sandbox" in refused.stderr
    assert "does not record the sandbox" in refused.stderr and "Traceback" not in refused.stderr
    assert state.read_text() == before
    accepted = subprocess.run(
        [entry, "--cleanup", ledger, "--assume-same-sandbox"], env=env, capture_output=True, text=True, timeout=30
    )
    assert accepted.returncode == 0, accepted.stderr
    saved = json.loads(ledger.read_text())
    assert saved["cleanup_verified"] and saved["sandbox"] == {k: PLACEHOLDERS[k] for k in SANDBOX_FIELDS}


def test_a_legacy_cleanup_with_wrong_inputs_records_nothing_and_a_corrected_rerun_proceeds(
    sandbox: tuple[Path, dict[str, str]],
) -> None:
    # A stale local.env names another account; the credentials are still the run's sandbox.
    entry, ledger, env = killed_run(sandbox)
    legacy = json.loads(ledger.read_text())
    del legacy["sandbox"]
    ledger.write_text(json.dumps(legacy))
    stale = env | {"SMOKE_ACCOUNT_ID": "444455556666", "FAKE_CALLER_ACCOUNT": PLACEHOLDERS["SMOKE_ACCOUNT_ID"]}
    wrong = subprocess.run(
        [entry, "--cleanup", ledger, "--assume-same-sandbox"], env=stale, capture_output=True, text=True, timeout=30
    )
    assert wrong.returncode and "Expected sandbox project role" in wrong.stderr
    assert "sandbox" not in json.loads(ledger.read_text())
    right = subprocess.run(
        [entry, "--cleanup", ledger, "--assume-same-sandbox"], env=env, capture_output=True, text=True, timeout=30
    )
    assert right.returncode == 0, right.stderr
    saved = json.loads(ledger.read_text())
    assert saved["cleanup_verified"] and saved["sandbox"] == {k: PLACEHOLDERS[k] for k in SANDBOX_FIELDS}


@pytest.mark.parametrize("expiry", ["", "invalid", "2001-01-01T00:00:00Z"])
def test_credentials_must_cover_cleanup(sandbox: tuple[Path, dict[str, str]], expiry: str) -> None:
    checkout, env = sandbox
    result = subprocess.run(
        [checkout / "smoke/run.sh"],
        env=env | {"SMOKE_CREDENTIALS_EXPIRE_AT": expiry},
        capture_output=True,
        text=True,
    )
    assert result.returncode and "SMOKE_CREDENTIALS_EXPIRE_AT" in result.stderr
    assert not Path(env["FAKE_STATE"]).exists()


def test_left_behind_stack_has_a_final_cycle_deadline(sandbox: tuple[Path, dict[str, str]]) -> None:
    from datetime import datetime, timedelta

    checkout, env = sandbox
    result = subprocess.run([checkout / "smoke/run.sh"], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    world = json.loads(Path(env["FAKE_STATE"]).read_text())
    (ledger,) = Path(env["TMPDIR"]).glob("alertx-smoke-*.json")
    start = datetime.fromisoformat(json.loads(ledger.read_text())["started_at"])
    limit = start + timedelta(hours=3)
    assert start < datetime.fromisoformat(world["schedule_end"]) <= limit
    for request in world["exported"]:
        window = request["search_schedule"]
        assert window["timezone"] == "UTC" and window["days"] == [start.strftime("%a").upper()]
        begin, end = window["slots"][0].split("-")
        assert begin == start.strftime("%H:%M")
        end_time = datetime.fromisoformat(f"{start.date()}T{end}:00+00:00")
        if end_time <= start:
            end_time += timedelta(days=1)
        assert end_time <= limit
        if request["mode"] == "hold":
            assert start < datetime.fromisoformat(request["hold_end"]["deadline"]) <= limit


@pytest.mark.parametrize("signum", ["SIGINT", "SIGTERM", "SIGHUP", "SIGALRM"])
def test_interrupted_run_verifies_cleanup(sandbox: tuple[Path, dict[str, str]], signum: str) -> None:
    checkout, env = sandbox
    run = subprocess.run(
        [checkout / "smoke/run.sh"],
        env=env | {"SIGNAL_PHASE": signum},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert run.returncode and "Interrupted by signal" in run.stderr
    (report,) = Path(env["TMPDIR"]).glob("alertx-smoke-*/results.json")
    assert json.loads(report.read_text())["cleanup_verified"]


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("invalid-restored-token", "invalid Probe client token"),
        ("wrong-request", "Unexpected Probe Request"),
        ("quota-16", "20 vCPUs"),
        ("like-zone", "Reference Candidate"),
        ("restore-hold", "Restored stack has a Hold"),
        ("restore-reservation", "Unexpected restored reservation"),
    ],
)
def test_detects_incorrect_stack_behavior(
    sandbox: tuple[Path, dict[str, str]], fault: str, message: str
) -> None:
    checkout, env = sandbox
    result = subprocess.run(
        [checkout / "smoke/run.sh"], env=env | {"SCENARIO": fault}, capture_output=True, text=True, timeout=40
    )
    assert result.returncode and message in result.stderr


def test_fallback_unlocks_recorded_terraform_lock(sandbox: tuple[Path, dict[str, str]]) -> None:
    checkout, env = sandbox
    result = subprocess.run(
        [checkout / "smoke/run.sh"],
        env=env | {"SCENARIO": "own-lock"},
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert result.returncode
    world = json.loads(Path(env["FAKE_STATE"]).read_text())
    assert world.get("unlocked") and not world.get("stack")


@pytest.mark.parametrize("resource", ["logs", "roles", "schedule"])
def test_preflight_detects_untagged_names(sandbox: tuple[Path, dict[str, str]], resource: str) -> None:
    checkout, env = sandbox
    result = subprocess.run(
        [checkout / "smoke/run.sh"],
        env=env | {"SCENARIO": "existing-" + resource},
        capture_output=True,
        text=True,
    )
    assert result.returncode and "Run name already in use" in result.stderr


def test_admin_retry_after_iam_propagation(sandbox: tuple[Path, dict[str, str]]) -> None:
    checkout, env = sandbox
    run = subprocess.run(
        [checkout / "smoke/run.sh"],
        env=env | {"SCENARIO": "iam-propagation"},
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert run.returncode == 0, run.stderr
    world = json.loads(Path(env["FAKE_STATE"]).read_text())
    assert world["failed"] == "iam-propagation"


def test_cleanup_still_tears_down_after_unsubscribe_failure(sandbox: tuple[Path, dict[str, str]]) -> None:
    checkout, env = sandbox
    result = subprocess.run(
        [checkout / "smoke/run.sh"],
        env=env | {"SCENARIO": "unsubscribe-failure"},
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert result.returncode
    assert json.loads(Path(env["FAKE_STATE"]).read_text())["cli_teardown"]
    (ledger,) = Path(env["TMPDIR"]).glob("alertx-smoke-*.json")
    assert json.loads(ledger.read_text())["cleanup_verified"]


@pytest.mark.parametrize(
    "fault",
    [
        "pricing-timeout",
        "monitor-transient",
        "signal-at-disarm",
        "signal-at-cleanup",
        "monitor-failure",
        "child-grace",
    ],
)
def test_driver_runtime_fault(sandbox: tuple[Path, dict[str, str]], fault: str) -> None:
    checkout, env = sandbox
    # Inject timing faults at the Python runtime boundary without a two-minute teardown.
    (checkout / "sitecustomize.py").write_text("""
import os, signal, subprocess, threading
from pathlib import Path
marker = Path(os.environ['TMPDIR']) / 'fault-injected'
fault = os.environ['RUNTIME_FAULT']
communicate = subprocess.Popen.communicate
def injected(self, *args, **kwargs):
    if isinstance(self.args, tuple) and not marker.exists():
        if fault == 'pricing-timeout' and self.args[:2] == ('aws', 'pricing'):
            marker.touch()
            raise subprocess.TimeoutExpired(self.args, 60)
        if fault == 'monitor-failure' and threading.current_thread() != threading.main_thread():
            blocked = signal.pthread_sigmask(signal.SIG_BLOCK, [])
            if signal.SIGTERM in blocked:
                marker.touch()
            raise ValueError('monitor guard tripped')
        if fault == 'monitor-transient' and threading.current_thread() != threading.main_thread():
            marker.touch()
            raise subprocess.TimeoutExpired(self.args, 60)
        if fault == 'child-grace' and self.args[:2] == ('alertx', 'deploy'):
            if kwargs.get('timeout', 0) >= 3600:
                raise KeyboardInterrupt('simulated stop')
            assert 119 <= kwargs['timeout'] <= 120
            marker.touch()
    return communicate(self, *args, **kwargs)
subprocess.Popen.communicate = injected
install = signal.signal
def inject_at_cleanup(sig, handler):
    if (fault == 'signal-at-cleanup' and sig == signal.SIGINT
            and getattr(signal.getsignal(sig), '__name__', None) == 'interrupted'):
        marker.touch()
        # A process signal becomes pending just before the first handler is replaced.
        signal.raise_signal(signal.SIGTERM)
    return install(sig, handler)
signal.signal = inject_at_cleanup
alarm = signal.alarm
def inject_alarm(seconds):
    if fault == 'signal-at-disarm' and seconds == 0:
        marker.touch()
        os.kill(os.getpid(), signal.SIGALRM)
    return alarm(seconds)
signal.alarm = inject_alarm
wait = threading.Event.wait
def fast_monitor(self, timeout=None):
    if fault in ('monitor-transient', 'monitor-failure') and timeout == 10 and not marker.exists():
        return False
    return wait(self, timeout)
threading.Event.wait = fast_monitor
""")
    run = subprocess.run(
        [checkout / "smoke/run.sh"],
        env=env | {"RUNTIME_FAULT": fault, "PYTHONPATH": str(checkout)},
        capture_output=True,
        text=True,
        timeout=45,
    )
    if fault == "monitor-failure":
        assert "monitor guard tripped" in run.stderr and "SmokeInterrupted" not in run.stderr
    assert (Path(env["TMPDIR"]) / "fault-injected").exists(), run.stderr
    assert (run.returncode != 0) == (fault in ("child-grace", "monitor-failure")), run.stderr
    (ledger,) = Path(env["TMPDIR"]).glob("alertx-smoke-*.json")
    assert json.loads(ledger.read_text())["cleanup_verified"]


def test_fallback_preserves_foreign_lock_and_recovery_fixture(sandbox: tuple[Path, dict[str, str]]) -> None:
    checkout, env = sandbox
    run = subprocess.run(
        [checkout / "smoke/run.sh"],
        env=env | {"SCENARIO": "foreign-lock"},
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert run.returncode and "does not belong to this run" in run.stderr
    world = json.loads(Path(env["FAKE_STATE"]).read_text())
    assert not world.get("unlocked") and world["fixture"]


def test_fixture_checkpoints_each_created_resource(sandbox: tuple[Path, dict[str, str]]) -> None:
    checkout, env = sandbox
    env |= {"SMOKE_LEDGER_DIR": str(Path(env["TMPDIR"]) / "ledgers")}
    run = subprocess.run([checkout / "smoke/run.sh"], env=env, capture_output=True, text=True, timeout=45)
    assert run.returncode == 0, run.stderr
    (ledger,) = Path(env["SMOKE_LEDGER_DIR"]).glob("*.json")
    data = json.loads(ledger.read_text())
    assert set(data["fixture_resources"]) == {
        "aws_iam_role.admin",
        'aws_iam_policy.admin["stack"]',
        'aws_iam_policy.admin["admin"]',
        'aws_iam_role_policy_attachment.admin["stack"]',
        'aws_iam_role_policy_attachment.admin["admin"]',
        "aws_resourcegroups_group.pool",
        "aws_sqs_queue.alerts",
        "aws_sqs_queue_policy.alerts",
        "aws_ec2_capacity_reservation.reference",
    }
    assert data["partial"] == "cr-partial" and data["kept"] == "cr-like"
    assert data["reference"] == "cr-reference"


def test_reference_uses_nonfirst_offering_zone_id(sandbox: tuple[Path, dict[str, str]]) -> None:
    checkout, env = sandbox
    result = subprocess.run(
        [checkout / "smoke/run.sh"],
        env=env | {"SCENARIO": "reordered-az-names"},
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert result.returncode == 0, result.stderr
    world = json.loads(Path(env["FAKE_STATE"]).read_text())
    assert world["zone"] == "us-east-2a"  # This account maps the second zone ID to 2a.


def test_fake_process_environment(sandbox: tuple[Path, dict[str, str]]) -> None:
    checkout, env = sandbox
    assert env["AWS_ENDPOINT_URL"] == "https://127.0.0.1:9"
    assert "AWS_SECURITY_TOKEN" not in env
    for tool in ("aws", "terraform"):
        assert shutil.which(tool, path=env["PATH"]) == str(checkout / "smoke/tests/bin" / tool)
        (checkout / "smoke/tests/bin" / tool).unlink()
        assert shutil.which(tool, path=env["PATH"]) is None


def test_persistent_ledger_directory_required(sandbox: tuple[Path, dict[str, str]]) -> None:
    checkout, env = sandbox
    env.pop("SMOKE_LEDGER_DIR", None)
    result = subprocess.run([checkout / "smoke/run.sh"], env=env, capture_output=True, text=True)
    assert result.returncode and "set SMOKE_LEDGER_DIR to persistent storage" in result.stderr
    assert not Path(env["FAKE_STATE"]).exists()


def test_three_interrupts_wait_for_child(sandbox: tuple[Path, dict[str, str]]) -> None:
    checkout, env = sandbox
    cli = checkout / "smoke/tests/bin/alertx"
    implementation = cli.read_text().replace(
        "import yaml",
        """import yaml
if sys.argv[1] == 'deploy':
    import time
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    for _ in range(3):
        os.kill(os.getppid(), signal.SIGINT)
        time.sleep(0.15)
    Path(os.environ['TMPDIR'], 'deploy-ended').touch()
    sys.exit(0)
if sys.argv[1] == 'teardown' and not Path(os.environ['TMPDIR'], 'deploy-ended').exists():
    Path(os.environ['TMPDIR'], 'overlap').touch()
""",
    )
    cli.write_text(implementation)
    result = subprocess.run([checkout / "smoke/run.sh"], env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode and "Interrupted by signal" in result.stderr
    assert not Path(env["TMPDIR"], "overlap").exists()
    (ledger,) = Path(env["TMPDIR"]).glob("alertx-smoke-*.json")
    assert json.loads(ledger.read_text())["cleanup_verified"]


def test_cleanup_reports_held_runner_lock(sandbox: tuple[Path, dict[str, str]]) -> None:
    import fcntl

    checkout, env = sandbox
    entry = checkout / "smoke/run.sh"
    subprocess.run([entry], env=env | {"SCENARIO": "preflight"}, capture_output=True)
    (ledger,) = Path(env["TMPDIR"]).glob("alertx-smoke-*.json")
    with (ledger.with_suffix("") / "runner.lock").open() as owner:
        fcntl.flock(owner, fcntl.LOCK_EX)
        result = subprocess.run([entry, "--cleanup", ledger], env=env, capture_output=True, text=True)
    assert result.returncode and "wait and retry" in result.stderr and "Traceback" not in result.stderr


def test_cleanup_after_schedule_end(sandbox: tuple[Path, dict[str, str]]) -> None:
    checkout, env = sandbox
    entry = checkout / "smoke/run.sh"
    stopped = subprocess.run(
        [entry],
        env=env | {"SCENARIO": "notify", "KILL_PHASE": "1"},
        start_new_session=True,
        capture_output=True,
        timeout=30,
    )
    assert stopped.returncode == -9
    state = Path(env["FAKE_STATE"])
    world = json.loads(state.read_text())
    world["schedule_end"] = "2000-01-01T00:00:00+00:00"
    state.write_text(json.dumps(world))
    (ledger,) = Path(env["TMPDIR"]).glob("alertx-smoke-*.json")
    result = subprocess.run([entry, "--cleanup", ledger], env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(state.read_text()).get("fallback_destroyed")
    assert json.loads(ledger.read_text())["cleanup_verified"]


def test_fake_test_runner_scrubs_aws_before_pytest(tmp_path: Path) -> None:
    launcher = tmp_path / "uv"
    launcher.write_text("""#!/bin/bash
[[ -z ${AWS_SECURITY_TOKEN+x} && -z ${AWS_ENDPOINT_URL_EC2+x} &&
   $AWS_ENDPOINT_URL == https://127.0.0.1:9 && $AWS_ACCESS_KEY_ID == fixture &&
   $AWS_SECRET_ACCESS_KEY == fake && $AWS_EC2_METADATA_DISABLED == true ]]
""")
    launcher.chmod(0o755)
    env = os.environ | {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "AWS_SECURITY_TOKEN": "sentinel",
        "AWS_ENDPOINT_URL_EC2": "https://example.invalid",
    }
    assert subprocess.run([ROOT / "smoke/tests/run.sh"], env=env).returncode == 0


def test_live_timings_are_5_second_polls_and_a_120_second_fis_window(monkeypatch: pytest.MonkeyPatch) -> None:
    from smoke import live

    monkeypatch.setenv("SMOKE_TEST_TIMINGS", "1")
    monkeypatch.delenv("SMOKE_POLL_SECONDS", raising=False)
    monkeypatch.delenv("SMOKE_FIS_QUIET_SECONDS", raising=False)
    assert live.poll_seconds() == 5
    assert live.fis_quiet_seconds() == 120


def test_inherited_short_timings_without_the_test_flag_leave_the_live_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    from smoke import live

    monkeypatch.delenv("SMOKE_TEST_TIMINGS", raising=False)
    monkeypatch.setenv("SMOKE_POLL_SECONDS", SHORT_POLL_SECONDS)
    monkeypatch.setenv("SMOKE_FIS_QUIET_SECONDS", SHORT_FIS_QUIET_SECONDS)
    assert live.poll_seconds() == 5
    assert live.fis_quiet_seconds() == 120


def test_a_wait_polls_at_the_interval_the_environment_sets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from smoke import live

    monkeypatch.setenv("SMOKE_CREDENTIALS_EXPIRE_AT", "2099-01-01T00:00:00Z")
    monkeypatch.setenv("SMOKE_LEDGER_DIR", str(tmp_path))
    monkeypatch.setenv("EMAIL", "owner@example.org")
    monkeypatch.setenv("SMOKE_TEST_TIMINGS", "1")
    monkeypatch.setenv("SMOKE_POLL_SECONDS", SHORT_POLL_SECONDS)
    slept: list[float] = []
    monkeypatch.setattr(live.time, "sleep", slept.append)
    checks = iter([None, None, "seen"])
    assert live.Run().wait("never seen", lambda: next(checks)) == "seen"
    assert slept == [float(SHORT_POLL_SECONDS)] * 2


def test_interrupted_grace_still_kills_process_group(monkeypatch: pytest.MonkeyPatch) -> None:
    from smoke import live
    from unittest.mock import MagicMock

    proc = MagicMock(pid=1234)
    proc.__enter__.return_value = proc
    proc.poll.return_value = None
    proc.communicate.side_effect = [
        live.SmokeInterrupted("first"),
        live.SmokeInterrupted("second"),
        subprocess.TimeoutExpired("child", 119),
    ]
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: proc)
    monkeypatch.setattr(live.time, "monotonic", iter([0, 0, 1]).__next__)
    sent = []
    monkeypatch.setattr(os, "killpg", lambda pid, sig: sent.append((pid, sig)))
    with pytest.raises(live.SmokeInterrupted, match="first"):
        live.command("fake-child")
    assert sent == [(1234, live.signal.SIGTERM), (1234, live.signal.SIGKILL)]


@pytest.mark.parametrize(
    ("pattern", "matches"),
    [
        # A selector that points to an array or object never matches (v2 live smoke, run 1).
        ("{ $.cycle.probes = * }", 0),
        ("{ $.cycle = * }", 0),
        ("{ $.cycle.probes[*] = * }", 0),
        ("{ $.cycle.probes[*].outcome = * }", 1),
        ("{ $.cycle.probes[0].outcome = available }", 1),
        ('{ $.cycle.probes[0].outcome = "avail*" }', 1),
        ("{ $.cycle.probes[1].outcome = * }", 0),
        ("{ $.cycle.probes[*].outcome = unavailable }", 0),
    ],
)
def test_fake_filter_log_events_follows_the_json_selector_rule(
    sandbox: tuple[Path, dict[str, str]], pattern: str, matches: int
) -> None:
    # https://docs.aws.amazon.com/AmazonCloudWatch/latest/logs/FilterAndPatternSyntax.html
    checkout, env = sandbox
    Path(env["FAKE_STATE"]).write_text(json.dumps({"name": "s", "rows": {}, "requests": [{"name": "notify"}]}))
    result = subprocess.run(
        [checkout / "smoke/tests/bin/aws", "logs", "filter-log-events", "--log-group-name",
         "/aws/lambda/s-cycle", "--start-time", "0", "--filter-pattern", pattern, "--output", "json"],
        env=env, capture_output=True, text=True, check=True,
    )
    events = json.loads(result.stdout)["events"]
    assert len(events) == matches
    assert all(json.loads(e["message"])["cycle"]["probes"] for e in events)


def test_fake_filter_log_events_allows_one_wildcard_selector(sandbox: tuple[Path, dict[str, str]]) -> None:
    checkout, env = sandbox
    Path(env["FAKE_STATE"]).write_text(json.dumps({"name": "s", "rows": {}, "requests": []}))
    result = subprocess.run(
        [checkout / "smoke/tests/bin/aws", "logs", "filter-log-events", "--log-group-name",
         "/aws/lambda/s-cycle", "--filter-pattern", "{ $.cycle.*[*].outcome = * }"],
        env=env, capture_output=True, text=True,
    )
    assert result.returncode and "one wildcard" in result.stderr


def fake_aws(checkout: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [checkout / "smoke/tests/bin/aws", *args, "--output", "json"], env=env, capture_output=True, text=True
    )


@pytest.mark.parametrize(
    ("change", "error"),
    [
        (lambda s: s, None),
        (lambda s: {k: v for k, v in s.items() if k != "Target"}, "Missing required parameter"),
        (lambda s: {k: v for k, v in s.items() if k != "FlexibleTimeWindow"}, "Missing required parameter"),
        (lambda s: s | {"Arn": "arn"}, "Unknown parameter"),
    ],
)
def test_fake_update_schedule_takes_the_whole_schedule(
    sandbox: tuple[Path, dict[str, str]], change: Any, error: str | None
) -> None:
    # UpdateSchedule replaces the schedule: each required field is resent, and only its own
    # input fields are accepted. https://docs.aws.amazon.com/cli/latest/reference/scheduler/update-schedule.html
    checkout, env = sandbox
    Path(env["FAKE_STATE"]).write_text(json.dumps({"name": "s", "rows": {}, "requests": []}))
    schedule = json.loads(fake_aws(checkout, env, "scheduler", "get-schedule", "--group-name", "s",
                                   "--name", "s-cycle").stdout)
    for field in ("Arn", "CreationDate", "LastModificationDate"):
        schedule.pop(field)
    result = fake_aws(checkout, env, "scheduler", "update-schedule", "--cli-input-json",
                      json.dumps(change(schedule | {"EndDate": "2099-01-01T00:00:00+00:00"})))
    if error:
        assert result.returncode and error in result.stderr
    else:
        assert result.returncode == 0, result.stderr


def test_fake_queue_delivers_the_alert_once_after_the_probe(sandbox: tuple[Path, dict[str, str]]) -> None:
    # A received message is hidden for the visibility timeout, and gone once deleted.
    # https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-visibility-timeout.html
    checkout, env = sandbox
    Path(env["FAKE_STATE"]).write_text(json.dumps({"name": "s", "rows": {}, "requests": []}))

    def receive() -> list[dict[str, Any]]:
        result = fake_aws(checkout, env, "sqs", "receive-message", "--queue-url", "fixture-queue",
                          "--wait-time-seconds", "10", "--max-number-of-messages", "10")
        assert result.returncode == 0, result.stderr
        messages: list[dict[str, Any]] = json.loads(result.stdout or "{}").get("Messages", [])
        return messages

    assert receive() == []
    subprocess.run(
        [checkout / "smoke/tests/bin/alertx", "request", "add", "--name", "notify", "--mode", "notify",
         "--schedule", "MON 00:00-01:00 UTC", "--candidate", "g4dn.xlarge:1:us-east-2", "--stack", "s"],
        env=env | {"AWS_ACCESS_KEY_ID": "admin"}, check=True, capture_output=True,
    )
    (message,) = receive()
    assert receive() == []  # in flight: hidden until its visibility timeout ends
    fake_aws(checkout, env, "sqs", "delete-message", "--queue-url", "fixture-queue",
             "--receipt-handle", message["ReceiptHandle"]).check_returncode()
    assert receive() == []


@pytest.mark.parametrize("tool", ["aws", "terraform"])
def test_fake_driver_rejects_external_binary(sandbox: tuple[Path, dict[str, str]], tool: str) -> None:
    checkout, env = sandbox
    external = Path(env["TMPDIR"]) / tool
    external.write_text("#!/bin/bash\nexit 42\n")
    external.chmod(0o755)
    script = checkout / "try-external.py"
    script.write_text(f"import subprocess\nsubprocess.run([{str(external)!r}], check=True)\n")
    result = subprocess.run(
        ["uv", "run", "--project", checkout, "python", script], env=env, capture_output=True, text=True
    )
    assert result.returncode and "refused external binary" in result.stderr


def test_a_hold_seen_in_its_group_only_after_a_delay_is_verified(sandbox: tuple[Path, dict[str, str]]) -> None:
    # EC2 is eventually consistent: a joined Hold can be missing from its group on the first read.
    # https://docs.aws.amazon.com/ec2/latest/devguide/eventual-consistency.html
    checkout, env = sandbox
    result = subprocess.run(
        [checkout / "smoke/run.sh"], env=env | {"MEMBERSHIP_DELAY": "1"}, capture_output=True, text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    world = json.loads(Path(env["FAKE_STATE"]).read_text())
    assert set(world["members"]) == {"cr-partial", "cr-like"}


def test_a_hold_never_seen_in_its_group_fails_naming_it(sandbox: tuple[Path, dict[str, str]]) -> None:
    checkout, env = sandbox
    result = subprocess.run(
        [checkout / "smoke/run.sh"],
        env=env | {"SCENARIO": "absent-member", "SMOKE_HOLD_TIMEOUT_SECONDS": "1"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode
    assert "partial Hold cr-partial is not active in its group" in result.stderr
    (ledger,) = Path(env["TMPDIR"]).glob("alertx-smoke-*.json")
    assert json.loads(ledger.read_text())["cleanup_verified"]


def test_fake_ec2_reports_membership_only_for_a_grouped_reservation(sandbox: tuple[Path, dict[str, str]]) -> None:
    checkout, env = sandbox
    group = f"arn:aws:resource-groups:us-east-2:{ACCOUNT}:group/s"
    Path(env["FAKE_STATE"]).write_text(json.dumps({"name": "s", "rows": {}, "requests": []}))
    for name, mode in (("held", "hold"), ("notify", "notify")):
        subprocess.run(
            [checkout / "smoke/tests/bin/alertx", "request", "add", "--name", name, "--mode", mode,
             "--schedule", "MON 00:00-01:00 UTC", "--candidate", "g4dn.xlarge:1:us-east-2", "--stack", "s",
             *(("--group", group, "--ends", "2099-01-01T00:00:00+00:00") if mode == "hold" else ())],
            env=env | {"AWS_ACCESS_KEY_ID": "admin", "MEMBERSHIP_DELAY": "1"}, check=True, capture_output=True,
        )

    def groups(rid: str) -> subprocess.CompletedProcess[str]:
        return fake_aws(checkout, env, "ec2", "get-groups-for-capacity-reservation",
                        "--capacity-reservation-id", rid)

    assert json.loads(groups("cr-held").stdout)["CapacityReservationGroups"] == []
    assert json.loads(groups("cr-held").stdout)["CapacityReservationGroups"] == [{"GroupArn": group}]
    assert json.loads(groups("cr-notify").stdout)["CapacityReservationGroups"] == []
    missing = groups("cr-nonexistent")
    assert missing.returncode and "InvalidCapacityReservationId.NotFound" in missing.stderr
    found = fake_aws(checkout, env, "ec2", "describe-capacity-reservations", "--capacity-reservation-ids", "cr-held")
    assert [r["CapacityReservationId"] for r in json.loads(found.stdout)["CapacityReservations"]] == ["cr-held"]
    missing = fake_aws(checkout, env, "ec2", "describe-capacity-reservations", "--capacity-reservation-ids", "cr-x")
    assert missing.returncode and "InvalidCapacityReservationId.NotFound" in missing.stderr


def test_reads_that_lag_a_change_are_polled_for_the_specific_row(sandbox: tuple[Path, dict[str, str]]) -> None:
    # Each EC2 read right after a change can still show the row as it was.
    checkout, env = sandbox
    result = subprocess.run(
        [checkout / "smoke/run.sh"], env=env | {"STALE_SECONDS": "3"}, capture_output=True, text=True, timeout=90
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(Path(env["FAKE_STATE"]).read_text())["stale_served"]


def test_fake_s3_lists_a_deleted_bucket_for_a_while_but_heads_it_missing(
    sandbox: tuple[Path, dict[str, str]]
) -> None:
    # "If you delete a bucket and immediately list all buckets, the deleted bucket might still appear"
    # https://docs.aws.amazon.com/AmazonS3/latest/userguide/Welcome.html#ConsistencyModel
    checkout, env = sandbox
    bucket = f"s-tfstate-{ACCOUNT}"
    Path(env["FAKE_STATE"]).write_text(json.dumps({"name": "s", "rows": {}, "requests": [], "stack": True,
                                                   "fallback_destroyed": True}))
    owner = ("--bucket", bucket, "--expected-bucket-owner", ACCOUNT)
    assert fake_aws(checkout, env, "s3api", "head-bucket", *owner).returncode == 0
    fake_aws(checkout, env, "s3api", "delete-bucket", *owner).check_returncode()
    listed = json.loads(fake_aws(checkout, env, "s3api", "list-buckets", "--prefix", bucket).stdout)
    assert listed["Buckets"] == [{"Name": bucket}]
    missing = fake_aws(checkout, env, "s3api", "head-bucket", *owner)
    assert missing.returncode and "(404)" in missing.stderr


def test_fake_get_schedule_reads_back_the_update(sandbox: tuple[Path, dict[str, str]]) -> None:
    # EndDate is optional, and a get answers what the update set; the module writes rate(1 minute).
    checkout, env = sandbox
    Path(env["FAKE_STATE"]).write_text(json.dumps({"name": "s", "rows": {}, "requests": []}))

    def get() -> dict[str, Any]:
        result = fake_aws(checkout, env, "scheduler", "get-schedule", "--group-name", "s", "--name", "s-cycle")
        schedule: dict[str, Any] = json.loads(result.stdout)
        return schedule

    first = get()
    assert first["ScheduleExpression"] == "rate(1 minute)"
    update = {k: v for k, v in first.items() if k not in ("Arn", "CreationDate", "LastModificationDate")}
    fake_aws(checkout, env, "scheduler", "update-schedule", "--cli-input-json",
             json.dumps(update | {"State": "DISABLED"})).check_returncode()
    fake_aws(checkout, env, "scheduler", "update-schedule", "--cli-input-json",
             json.dumps(update | {"EndDate": "2099-01-01T00:00:00+00:00"})).check_returncode()
    after = get()
    assert after["EndDate"] == "2099-01-01T00:00:00+00:00" and after["State"] == "ENABLED"
    assert after["Arn"] == first["Arn"] and after["ScheduleExpression"] == "rate(1 minute)"


def test_fake_filter_log_events_returns_only_events_from_the_start_time(
    sandbox: tuple[Path, dict[str, str]]
) -> None:
    # https://docs.aws.amazon.com/AmazonCloudWatchLogs/latest/APIReference/API_FilterLogEvents.html
    checkout, env = sandbox
    Path(env["FAKE_STATE"]).write_text(json.dumps({"name": "s", "rows": {}, "requests": []}))
    subprocess.run(
        [checkout / "smoke/tests/bin/alertx", "request", "add", "--name", "notify", "--mode", "notify",
         "--schedule", "MON 00:00-01:00 UTC", "--candidate", "g4dn.xlarge:1:us-east-2", "--stack", "s"],
        env=env | {"AWS_ACCESS_KEY_ID": "admin"}, check=True, capture_output=True,
    )

    def events(start: int) -> list[dict[str, Any]]:
        result = fake_aws(checkout, env, "logs", "filter-log-events", "--log-group-name", "/aws/lambda/s-cycle",
                          "--start-time", str(start), "--filter-pattern", "{ $.cycle.probes[*].outcome = * }")
        found: list[dict[str, Any]] = json.loads(result.stdout)["events"]
        return found

    assert len(events(0)) == 1 and events(0)[0]["timestamp"] > 0
    assert events(4102444800000) == []  # 2100-01-01


@pytest.mark.parametrize("hours", [3.25, 50])
def test_the_run_budget_covers_the_restore_deploys_s3_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hours: float
) -> None:
    # Two hours of phases, plus up to 15 minutes for S3 to release the deleted state bucket's name
    # on restore; still before the 2h30 Hold deadline, and an hour of credentials left for cleanup.
    from datetime import UTC, datetime, timedelta

    from smoke import live

    expiry = datetime.now(UTC) + timedelta(hours=hours, minutes=1)
    monkeypatch.setenv("SMOKE_CREDENTIALS_EXPIRE_AT", expiry.isoformat())
    monkeypatch.setenv("SMOKE_LEDGER_DIR", str(tmp_path))
    monkeypatch.setenv("EMAIL", "owner@example.org")
    run = live.Run()
    assert run.alarm_seconds == 8100
    assert run.started + timedelta(seconds=run.alarm_seconds) < run.deadline


@pytest.mark.parametrize("region", ["eu-west-1", "us-east-1", "ap-northeast-1", "us-west-2"])
@pytest.mark.parametrize("shortage", ["short-", "no-offerings-"])
def test_multi_region_preflight_refuses_short_quota(sandbox, region, shortage):
    checkout, env = sandbox
    result = subprocess.run(
        [checkout / "smoke/run.sh"],
        cwd=checkout,
        env=env | {"SMOKE_MODE": "multi-region", "SCENARIO": shortage + region},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode and f"quota and two offering AZs in {region}" in result.stderr
    assert not json.loads(Path(env["FAKE_STATE"]).read_text()).get("fixture")


def test_multi_region_cleanup_prices_reservations_where_created(sandbox):
    checkout, env = sandbox
    result = subprocess.run(
        [checkout / "smoke/run.sh"],
        cwd=checkout,
        env=env | {"SMOKE_MODE": "multi-region", "SCENARIO": "deploy"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    (report,) = Path(env["TMPDIR"]).glob("alertx-smoke-*/results.json")
    data = json.loads(report.read_text())
    assert result.returncode and data["cleanup_verified"]
    assert data["hourly_usd_by_region"]["ap-northeast-1"] == 1.2
    ref = data["reservations"]["cr-reference"]
    assert ref["region"] == "ap-northeast-1" and ref["estimated_usd"] == pytest.approx(0.02)


@pytest.mark.parametrize("notify_scenario", ["notify-east-first", "notify-reordered"])
def test_multi_region_smoke(sandbox, notify_scenario):
    checkout, env = sandbox
    result = subprocess.run(
        [checkout / "smoke/run.sh"],
        cwd=checkout,
        env=env
        | {
            "SMOKE_MODE": "multi-region",
            "SCENARIO": notify_scenario,
            "MEMBERSHIP_DELAY": "1",
            "STALE_SECONDS": "2",
            "FIS_READ_DELAY": "1",
            "HOME_READ_LAG": "1",
        },
        capture_output=True,
        text=True,
        timeout=100,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    (report,) = Path(env["TMPDIR"]).glob("alertx-smoke-*/results.json")
    data = json.loads(report.read_text())
    assert data["reservations"]["cr-fallback"]["region"] == "us-west-2"
    assert data["reservations"]["cr-like"]["region"] == "ap-northeast-1"
    world = json.loads(Path(env["FAKE_STATE"]).read_text())
    assert data["notify_alert_regions"] == ["us-east-1", "ap-northeast-1"]
    assert data["subject"] == "AleRTX: notify available"
    assert world["notify_cooldown"] == 30
    times = data["fallback_timestamps"]
    assert times["inject"] <= times["joined"] <= times["member"]
    assert world["members"]["cr-fallback"]["reads"] >= 2
    assert world["redeploy"] == {"state_bucket": None, "conflicts": 2, "head_404_first": True}
    assert world["stale_served"] and world["fis_read_delayed"]
    assert set(world["groups_scanned"]) == {"us-east-1", "us-west-2"}
    assert set(data["final_scan"]) == {
        "us-east-1",
        "eu-west-1",
        "us-west-2",
        "ap-northeast-1",
        "us-east-2",
        "eu-central-1",
        "ap-south-1",
    }


@pytest.mark.parametrize("phase", ["home stack", "wrong group", "inject", "fallback", "stop injection"])
def test_multi_region_phase_cleanup(sandbox, phase):
    checkout, env = sandbox
    result = subprocess.run(
        [checkout / "smoke/run.sh"],
        cwd=checkout,
        env=env | {"SMOKE_MODE": "multi-region", "SCENARIO": phase},
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert result.returncode
    world = json.loads(Path(env["FAKE_STATE"]).read_text())
    assert world["failed"] == phase and world.get("experiment") != "running"
    assert not world["fixture"] and not world["stack"]
    assert all(r["State"] == "cancelled" for r in world["rows"].values())


def test_multi_region_sigkill_cleanup(sandbox):
    checkout, env = sandbox
    entry = checkout / "smoke/run.sh"
    stopped = subprocess.run(
        [entry],
        env=env | {"SMOKE_MODE": "multi-region", "SCENARIO": "three-regions", "KILL_PHASE": "1"},
        start_new_session=True,
        capture_output=True,
        timeout=90,
    )
    assert stopped.returncode == -9
    state = Path(env["FAKE_STATE"])
    before = json.loads(state.read_text())
    assert len({r["AvailabilityZone"][:-1] for r in before["rows"].values() if r["State"] == "active"}) >= 3
    (ledger,) = Path(env["TMPDIR"]).glob("alertx-smoke-*.json")
    result = subprocess.run([entry, "--cleanup", ledger], env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert all(r["State"] == "cancelled" for r in json.loads(state.read_text())["rows"].values())
    assert json.loads(ledger.read_text())["cleanup_verified"]


def test_cost_guard_combines_regions(sandbox):
    checkout, env = sandbox
    result = subprocess.run(
        [checkout / "smoke/run.sh"],
        cwd=checkout,
        env=env | {"SMOKE_MODE": "multi-region", "SCENARIO": "regional-cost"},
        capture_output=True,
        text=True,
        timeout=80,
    )
    assert result.returncode and "$10 reservation cost limit" in result.stderr
    (report,) = Path(env["TMPDIR"]).glob("alertx-smoke-*/results.json")
    data = json.loads(report.read_text())
    totals = data["estimated_usd_by_region"]
    assert max(totals.values()) < 10 <= sum(totals.values())
    assert data["cleanup_verified"]


@pytest.mark.parametrize("phase", ["before inject", "inject"])
def test_recovery_discovers_experiment_without_starting_one(sandbox, phase):
    checkout, env = sandbox
    entry = checkout / "smoke/run.sh"
    killed = subprocess.run(
        [entry],
        env=env | {"SMOKE_MODE": "multi-region", "SCENARIO": phase, "KILL_PHASE": "1"},
        start_new_session=True,
        capture_output=True,
        timeout=90,
    )
    assert killed.returncode == -9
    (ledger,) = Path(env["TMPDIR"]).glob("alertx-smoke-*.json")
    saved = json.loads(ledger.read_text())
    assert saved["injecting"] and not saved["experiment"]
    recovered = subprocess.run(
        [entry, "--cleanup", ledger],
        env=env | {"FIS_LIST_LAG": "3", "FIS_RETAINED": "1"},
        capture_output=True,
        text=True,
        timeout=60,  # well short of the live 120 s window: the short one is the one waited for
    )
    assert recovered.returncode == 0, recovered.stderr
    world = json.loads(Path(env["FAKE_STATE"]).read_text())
    if phase == "before inject":
        assert world["last_listed_at"] - world["first_listed_at"] >= float(SHORT_FIS_QUIET_SECONDS)
    assert world.get("starts", 0) == int(phase == "inject")
    assert world.get("experiment") == ("stopped" if phase == "inject" else None)


@pytest.mark.parametrize(
    ("scenario", "message", "status"),
    [
        ("fis-overrun", "FIS ended before fallback verification", "completed"),
        ("action-failure", "injection denied", "failed"),
    ],
)
def test_fallback_must_finish_during_injection(sandbox, scenario, message, status):
    checkout, env = sandbox
    run = subprocess.run(
        [checkout / "smoke/run.sh"],
        env=env | {"SMOKE_MODE": "multi-region", "SCENARIO": scenario},
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert run.returncode and message in run.stderr
    assert json.loads(Path(env["FAKE_STATE"]).read_text())["experiment"] == status


def test_final_scan_reports_all_regions_on_error(sandbox):
    checkout, env = sandbox
    run = subprocess.run(
        [checkout / "smoke/run.sh"],
        env=env | {"SMOKE_MODE": "multi-region", "SCENARIO": "scan-denied"},
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert run.returncode
    (report,) = Path(env["TMPDIR"]).glob("alertx-smoke-*/results.json")
    scan = json.loads(report.read_text())["final_scan"]
    assert len(scan) == 7 and scan["us-east-2"] == "clean"
    assert all("AccessDenied" in scan[region] for region in ("eu-central-1", "ap-south-1"))


def test_cost_guard_interrupts_confirmation_wait(sandbox):
    checkout, env = sandbox
    run = subprocess.run(
        [checkout / "smoke/run.sh"],
        env=env | {"SCENARIO": "cost-in-wait", "SMOKE_EMAIL_TIMEOUT_SECONDS": "25"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode and "$10 reservation cost limit reached" in run.stderr
    (ledger,) = Path(env["TMPDIR"]).glob("alertx-smoke-*.json")
    assert json.loads(ledger.read_text())["cleanup_verified"]


def test_regional_pricing_preserves_default_rate(sandbox, monkeypatch):
    from smoke.live import Run

    _, env = sandbox
    for key, value in (env | {"SMOKE_MODE": "multi-region"}).items():
        monkeypatch.setenv(key, value)
    run = Run()
    run.check_region("ap-northeast-1")
    assert run.price == 0.526


def test_missing_regional_price_refuses_fixture(sandbox):
    checkout, env = sandbox
    result = subprocess.run(
        [checkout / "smoke/run.sh"],
        env=env | {"SMOKE_MODE": "multi-region", "SCENARIO": "missing-price"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode and "Missing On-Demand price for ap-northeast-1" in result.stderr
    assert not json.loads(Path(env["FAKE_STATE"]).read_text()).get("fixture")
