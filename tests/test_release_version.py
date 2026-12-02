"""Release 2.1.0: the CLI reports it, and the files that name the release agree with it."""

from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_version_prints_the_release() -> None:
    assert subprocess.check_output(["alertx", "--version"], text=True) == "alertx, version 2.1.0\n"


def test_release_files_agree_on_the_version() -> None:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    assert version == "2.1.0"
    readme, deploy = ((ROOT / name).read_text() for name in ["README.md", "docs/deploy.md"])
    assert readme.count("@v2.1.0'") == 1  # one install line, over HTTPS
    assert deploy.count("@v2.1.0'") == 1
