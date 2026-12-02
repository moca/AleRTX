"""v2 has no Bash wizard or teardown: the CLI's ``alertx teardown`` replaces them, and the docs
point to it."""

from checkout import ROOT, tracked_files

HISTORY = ("docs/adr/", "docs/research/", "docs/history/grilling-notes.md", "docs/history/v2-grilling-notes.md")
"""Records of what was decided and found: they keep the names of their time."""


def test_no_bash_wizard_or_teardown_is_left() -> None:
    assert not (ROOT / "wizard").exists()
    assert not [path for path in tracked_files() if path.startswith("wizard/")]


def test_the_docs_point_to_the_cli_and_never_to_a_wizard() -> None:
    for path in tracked_files():
        if not path.endswith(".md") or path.startswith(HISTORY):
            continue
        text = (ROOT / path).read_text()
        assert "wizard/" not in text and "alertx-wizard" not in text, path
    assert "alertx teardown" in (ROOT / "README.md").read_text()
