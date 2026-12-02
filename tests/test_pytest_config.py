"""The repo's own pytest configuration caps the xdist workers, so a bare ``uv run pytest`` needs no
environment variable to stay within the shared machine's budget.

The probe starts no workers. xdist resolves ``-n`` (``auto`` included) to a number in its
``pytest_cmdline_main``, and only starts workers at session start. So a probe plugin reads the
resolved count in ``pytest_configure`` and ends the child pytest there, before collection."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from checkout import ROOT

PROBE = """\
import json, os, pathlib, pytest

def pytest_configure(config):
    pathlib.Path({out!r}).write_text(json.dumps({{
        "numprocesses": config.option.numprocesses,
        "in_worker": "PYTEST_XDIST_WORKER" in os.environ,
    }}))
    pytest.exit("probe read the worker count", returncode=0)
"""


def worker_count(tmp_path: Path, *args: str) -> str:
    """Runs pytest with the repo's configuration and a probe plugin, and returns the worker count
    xdist resolved (``"none"`` for no distribution). Fails if a worker or a test ever ran."""
    out = tmp_path / "count.json"
    ran = tmp_path / "ran"
    (tmp_path / "count_probe.py").write_text(PROBE.format(out=str(out)))
    (tmp_path / "test_probe.py").write_text(
        f"def test_probe():\n    open({str(ran)!r}, 'w').close()\n"
    )
    env = {
        k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS" and not k.startswith("PYTEST_XDIST")
    }
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(tmp_path), env.get("PYTHONPATH")]))
    child = subprocess.run(
        [sys.executable, "-m", "pytest", "-c", str(ROOT / "pyproject.toml"), "-p", "no:cacheprovider",
         "-p", "count_probe", "-q", *args, "test_probe.py"],
        cwd=tmp_path, env=env, text=True, capture_output=True,
    )
    assert child.returncode == 0, f"child pytest exited {child.returncode}\n{child.stdout}\n{child.stderr}"
    seen = json.loads(out.read_text())
    assert not seen["in_worker"] and not ran.exists(), "the probe started a worker or ran a test"
    return str(seen["numprocesses"] or "none")


def test_a_bare_run_uses_4_workers(tmp_path: Path) -> None:
    assert worker_count(tmp_path) == "4"


@pytest.mark.parametrize(("option", "expected"), [("-n 2", "2"), ("-n 0", "none")])
def test_an_explicit_n_overrides_the_default(tmp_path: Path, option: str, expected: str) -> None:
    assert worker_count(tmp_path, *option.split()) == expected
