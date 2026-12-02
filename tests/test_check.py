"""Exercise the check command against fixture trees with suite tools on PATH."""

import os
import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path

from checkout import ROOT, tracked_files


_EXEC_WITH_DEFAULT_INTERRUPTS = (
    "import os, signal, sys\n"
    "for sig in (signal.SIGINT, signal.SIGQUIT):\n"
    "    signal.signal(sig, signal.SIG_DFL)\n"
    "os.execv(sys.argv[1], sys.argv[1:])\n"
)


def run_check(
    tree: Path,
    *args: str,
    fail: str = "",
    tmpdir: Path | None = None,
    interrupt: bool = False,
    hook: str = "",
    emulator: str = "aws-emulator",
) -> subprocess.CompletedProcess[str]:
    scripts = tree / "scripts"
    scripts.mkdir(exist_ok=True)
    shutil.copy2(ROOT / "scripts/check.sh", scripts)
    for tool in ["uv", "terraform", "aws-emulator", "smoke/tests/run.sh"]:
        path = tree / tool
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            '#!/bin/sh\necho "$PWD $0 $*" >> "$TMPDIR/calls"\n[ "$*" != "$FAIL" ]\n'
        )
        if interrupt and tool == "uv":
            path.write_text(
                path.read_text()
                + '\nif [ "$*" = "run pytest" ]; then kill -INT 0; exit 2; fi\n'
            )
        path.chmod(0o755)
    return subprocess.run(
        # Fresh exec resets ignored SIGINT/SIGQUIT; preexec_fn can deadlock in xdist.
        [
            sys.executable,
            "-c",
            _EXEC_WITH_DEFAULT_INTERRUPTS,
            str(scripts / "check.sh"),
            *args,
        ],
        cwd=tree,
        start_new_session=True,
        text=True,
        capture_output=True,
        env={
            **os.environ,
            "TMPDIR": str(tmpdir or tree),
            "PATH": f"{tree}:{os.environ['PATH']}",
            "CHECK_PRE_HOOK": hook,
            "ALERTX_EMULATOR_BIN": emulator,
            "PYTEST_ADDOPTS": "",
            "FAIL": fail or "unused",
        },
    )


def test_full_pass(tmp_path: Path) -> None:
    result = run_check(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    for suite in ["pytest", "mypy", "smoke", "overall"]:
        assert re.search(rf"^{suite} PASS \d+s$", result.stdout, re.M)
    # No -m: the full check runs every test, the fault matrices' matrix_full rows too.
    calls = (tmp_path / "calls").read_text().splitlines()
    assert [call.split(" ", 2)[2] for call in calls if call.split(" ", 2)[2].startswith("run pytest")] == ["run pytest"]


def test_failure_still_runs_later_suites(tmp_path: Path) -> None:
    result = run_check(tmp_path, fail="run pytest")
    assert result.returncode != 0
    assert "pytest FAIL" in result.stdout and "smoke PASS" in result.stdout
    assert re.search(r"^overall FAIL \d+s$", result.stdout, re.M)


def test_new_terraform_root(tmp_path: Path) -> None:
    tests = tmp_path / "new root/tests"
    tests.mkdir(parents=True)
    (tests / "first.tftest.hcl").touch()
    result = run_check(tmp_path)
    assert result.returncode == 0
    assert "terraform new root PASS" in result.stdout
    calls = (tmp_path / "calls").read_text()
    assert (
        f"{tests.parent} {tmp_path}/terraform init -backend=false -input=false" in calls
    )
    assert f"{tests.parent} {tmp_path}/terraform test" in calls


def test_fast_mode_in_checkout(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    for root in ["tracked", "untracked"]:
        (tmp_path / root).mkdir()
        (tmp_path / root / "example.tftest.hcl").touch()
    subprocess.run(["git", "add", "tracked"], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=test",
            "-c",
            "user.email=t@example.org",
            "commit",
            "-qm",
            "fixture",
        ],
        cwd=tmp_path,
        check=True,
    )
    tree = subprocess.check_output(
        ["git", "rev-parse", "HEAD^{tree}"], cwd=tmp_path, text=True
    ).strip()
    result = run_check(tmp_path, "--fast")
    assert result.returncode == 0, result.stdout + result.stderr
    calls = (tmp_path / "calls").read_text()
    assert "run pytest -m not emulator" in calls and "terraform validate" in calls
    assert "smoke/tests/run.sh" not in calls and "untracked" not in calls
    latest = tmp_path / f"check-{tree}-fast.latest.log"
    first = latest.resolve(strict=True)
    log = first.read_text()
    again = run_check(tmp_path, "--fast")
    second = latest.resolve(strict=True)
    assert first != second and first.read_text() == log
    assert str(second) in again.stdout.splitlines()[0]
    assert str(second) in again.stdout.splitlines()[-1]
    assert "dirty" in log and "terraform tracked PASS" in log


def test_missing_emulator_reports_installation(tmp_path: Path) -> None:
    result = run_check(tmp_path, emulator="missing-fixture-emulator")
    assert result.returncode != 0
    assert "aws-emulator" in result.stdout and "https://" in result.stdout
    assert "pytest FAIL" in result.stdout and "smoke PASS" in result.stdout


def test_rejected_hook_starts_no_suite(tmp_path: Path) -> None:
    result = run_check(tmp_path, hook="exit 3")
    assert result.returncode != 0
    assert re.search(
        r"^pre-hook FAIL \d+s \(queue, not in overall\)$", result.stdout, re.M
    )
    calls = (tmp_path / "calls").read_text()
    assert "run pytest" not in calls and "smoke/tests/run.sh" not in calls


def test_second_hook_rejection_reports_overall_failure(tmp_path: Path) -> None:
    result = run_check(tmp_path, hook='! grep -q "run pytest" "$TMPDIR/calls"')
    assert result.returncode == 1
    assert re.search(r"^overall FAIL \d+s$", result.stdout, re.M)


def test_each_pytest_suite_gets_admission(tmp_path: Path) -> None:
    for mode, expected in [("full", 2), ("fast", 1)]:
        tree = tmp_path / mode
        tree.mkdir()
        result = run_check(
            tree,
            *(["--fast"] if mode == "fast" else []),
            hook='echo admitted >> "$TMPDIR/calls"; echo queued >&2; sleep 2',
        )
        assert result.returncode == 0
        calls = (tree / "calls").read_text().splitlines()
        assert calls.count("admitted") == expected
        pytest_index = next(i for i, call in enumerate(calls) if "run pytest" in call)
        assert pytest_index > 0 and calls[pytest_index - 1] == "admitted"
        assert calls.index(
            next(line for line in calls if "run mypy" in line)
        ) < calls.index(next(line for line in calls if "run pytest" in line))
        if mode == "full":
            assert calls[-2] == "admitted"
        assert result.stderr.count("pre-hook: waiting…\nqueued\n") == expected
        waits = re.findall(
            r"^pre-hook PASS (\d+)s \(queue, not in overall\)$", result.stdout, re.M
        )
        assert len(waits) == expected and all(int(wait) >= 2 for wait in waits)
        total = re.search(r"^overall PASS (\d+)s$", result.stdout, re.M)
        assert total and int(total[1]) < 2


def test_interrupt_during_hook_excludes_queue_time(tmp_path: Path) -> None:
    result = run_check(tmp_path, hook="sleep 2; kill -INT 0")
    total = re.search(r"^overall INTERRUPTED (\d+)s$", result.stdout, re.M)
    assert total and int(total[1]) < 2
    assert result.returncode == 130


def test_interrupt_stops_before_smoke(tmp_path: Path) -> None:
    # A terminal sends Ctrl-C to the foreground process group. The pytest stub
    # delivers that signal, then returns 2 as pytest does after KeyboardInterrupt.
    result = run_check(tmp_path, interrupt=True)
    assert result.returncode == 130
    assert "mypy PASS" in result.stdout
    assert re.search(
        r"^pytest INTERRUPTED \d+s\noverall INTERRUPTED \d+s$", result.stdout, re.M
    )
    assert "smoke/tests/run.sh" not in (tmp_path / "calls").read_text()


def test_interrupt_works_when_sigint_is_inherited_ignored(tmp_path: Path) -> None:
    # A background job of a non-interactive shell starts with SIGINT ignored.
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        result = run_check(tmp_path, interrupt=True)
    finally:
        signal.signal(signal.SIGINT, previous)
    assert result.returncode == 130, result.stdout + result.stderr
    assert re.search(r"^pytest INTERRUPTED \d+s$", result.stdout, re.M)


def test_clean_tree(tmp_path: Path) -> None:
    tree = tmp_path / "checkout"
    tree.mkdir()
    run_check(tree, tmpdir=tmp_path)
    subprocess.run(["git", "init", "-q"], cwd=tree, check=True)
    subprocess.run(["git", "add", "."], cwd=tree, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=test",
            "-c",
            "user.email=t@example.org",
            "commit",
            "-qm",
            "fixture",
        ],
        cwd=tree,
        check=True,
    )
    result = run_check(tree, tmpdir=tmp_path)
    assert result.returncode == 0 and "(dirty)" not in result.stdout


def test_failed_discovery_is_reported(tmp_path: Path) -> None:
    git = tmp_path / "git"
    git.write_text(
        '#!/bin/sh\n[ "$1" != ls-files ] || exit 1\nexec "'
        + str(shutil.which("git"))
        + '" "$@"\n'
    )
    git.chmod(0o755)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=test",
            "-c",
            "user.email=t@example.org",
            "commit",
            "--allow-empty",
            "-qm",
            "fixture",
        ],
        cwd=tmp_path,
        check=True,
    )
    result = run_check(tmp_path)
    assert result.returncode != 0
    assert "terraform discovery FAIL" in result.stdout and "smoke PASS" in result.stdout


def test_startup_failures_explain_the_cause(tmp_path: Path) -> None:
    result = run_check(tmp_path, tmpdir=tmp_path / "missing")
    assert result.returncode != 0 and "Cannot create check log" in result.stderr
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    result = run_check(tmp_path)
    assert result.returncode != 0 and "Cannot identify committed tree" in result.stderr


def test_terraform_only(tmp_path: Path) -> None:
    roots = set()
    for name in tracked_files("*.tftest.hcl"):
        test = tmp_path / "roots" / name
        test.parent.mkdir(parents=True, exist_ok=True)
        test.touch()
        roots.add(test.parent.parent if test.parent.name == "tests" else test.parent)
    result = run_check(tmp_path, "--terraform")
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "calls").read_text().splitlines()
    assert sorted(calls) == sorted(
        f"{root} {tmp_path}/terraform {command}"
        for root in roots
        for command in ("init -backend=false -input=false", "test")
    )
