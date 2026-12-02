"""The project root and its git tracked-file list. In an exported copy (``git archive``) the root has
no ``.git``, so ``tracked_files`` skips the calling test with the reason instead of failing it. It
lists tracked files and checks ignore rules; a test that needs another git command extends this module."""

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def tracked_files(*pathspecs: str, root: Path = ROOT) -> list[str]:
    """The files git tracks under ``pathspecs`` (all of them by default), relative to ``root``.
    Skips the calling test if and only if ``root`` has no ``.git`` entry (a linked worktree's is a
    file; a dangling link counts). Any git failure in a checkout raises, with git's stderr."""
    if not os.path.lexists(root / ".git"):  # a dangling link is an entry: git says what is wrong
        pytest.skip("needs a git checkout (tracked-file list)")
    # Only root's own .git: a broken one inside another checkout must not list that one's files.
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(root.parent)}
    git = subprocess.run(["git", "ls-files", *pathspecs], cwd=root, env=env, text=True, capture_output=True)
    if git.returncode != 0:
        raise RuntimeError(f"git ls-files exited {git.returncode} in {root}:\n{git.stderr}")
    return git.stdout.splitlines()


def ignored(*paths: str, root: Path = ROOT) -> set[str]:
    """Which of ``paths`` (relative to ``root``, existing or not) the ignore rules match, as
    ``git check-ignore --no-index`` reports them. Skips like ``tracked_files`` without ``.git``."""
    tracked_files("--", ".gitignore", root=root)  # the same skip, and the same failure on a broken git
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(root.parent)}
    git = subprocess.run(
        ["git", "check-ignore", "--no-index", "--", *paths], cwd=root, env=env, text=True, capture_output=True
    )
    if git.returncode not in (0, 1):  # 1: none of them is ignored
        raise RuntimeError(f"git check-ignore exited {git.returncode} in {root}:\n{git.stderr}")
    return set(git.stdout.splitlines())
