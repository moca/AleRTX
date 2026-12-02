"""``tracked_files`` skips only when the project root has no ``.git`` entry; any other git problem
fails the test, with git's error."""

import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from checkout import tracked_files


def test_a_root_without_git_skips(tmp_path: Path) -> None:
    with pytest.raises(pytest.skip.Exception, match="needs a git checkout"):
        tracked_files(root=tmp_path)


def gitdir_gone(root: Path) -> None:
    (root / ".git").write_text("gitdir: /nonexistent\n")  # a linked worktree whose repo is gone


def dangling_link(root: Path) -> None:
    (root / ".git").symlink_to(root / "gone")  # a .git entry, whose target is gone


@pytest.mark.parametrize("broken", [gitdir_gone, dangling_link], ids=["gitdir-gone", "dangling-link"])
def test_a_broken_git_in_a_checkout_fails_with_gits_error(
    broken: Callable[[Path], None], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    broken(tmp_path)
    git = subprocess.run(["git", "ls-files"], cwd=tmp_path, text=True, capture_output=True)
    assert git.returncode == 128 and git.stderr.strip()
    try:
        with pytest.raises(RuntimeError, match="git ls-files exited 128") as error:
            tracked_files(root=tmp_path)
    except pytest.skip.Exception:
        pytest.fail("a checkout with a broken git skipped instead of failing")
    assert git.stderr in str(error.value)


def test_a_dangling_git_link_inside_another_checkout_fails_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LC_ALL", "C")  # git's message in English
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "copy").mkdir()
    (tmp_path / "copy" / ".git").symlink_to(tmp_path / "gone")  # not tmp_path's repo: git must not find that
    try:
        with pytest.raises(RuntimeError, match="git ls-files exited 128"):
            tracked_files(root=tmp_path / "copy")
    except pytest.skip.Exception:
        pytest.fail("a checkout with a broken git skipped instead of failing")


def test_the_project_checkout_lists_its_tracked_files() -> None:
    assert "tests/checkout.py" in tracked_files("tests")
