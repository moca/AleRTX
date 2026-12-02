import subprocess
from pathlib import Path
from zipfile import ZipFile

from checkout import ROOT, tracked_files


def test_installed_terraform_files_match_checkout(tmp_path: Path) -> None:
    tracked = tracked_files("terraform", "deploy/default")
    subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(tmp_path)], cwd=ROOT, check=True
    )
    with ZipFile(next(tmp_path.glob("*.whl"))) as wheel:
        prefix = "alertx/cli/data/"
        assert {
            p.removeprefix(prefix) for p in wheel.namelist() if p.startswith(prefix)
        } == {p for p in tracked if "tests" not in Path(p).parts}
        assert "alertx/aws_faults.py" not in wheel.namelist()


def test_the_wheel_carries_the_mit_licence(tmp_path: Path) -> None:
    subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(tmp_path)], cwd=ROOT, check=True
    )
    with ZipFile(next(tmp_path.glob("*.whl"))) as wheel:
        names = wheel.namelist()
        (metadata,) = [n for n in names if n.endswith(".dist-info/METADATA")]
        headers = wheel.read(metadata).decode()
        assert "License-Expression: MIT" in headers.splitlines()
        assert "License-File: LICENSE" in headers.splitlines()
        (licence,) = [n for n in names if n.endswith(".dist-info/licenses/LICENSE")]
        text = wheel.read(licence).decode()
    assert text == (ROOT / "LICENSE").read_text()
    assert text.startswith("MIT License\n\nCopyright (c) 2026 Arturo Mondragon\n")


def test_the_readme_names_the_licence() -> None:
    assert "## Licence\n\nMIT. See [LICENSE](LICENSE)." in (ROOT / "README.md").read_text()
