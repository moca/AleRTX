"""AGENTS.md, the map every agent loads, points at things that exist and stays short.

Seam: the text of AGENTS.md and docs/agents/*.md. Catches a path (backticked, also inside a
command, or a Markdown link resolved from its own doc) that a rename or a removal left dead, a
pointer, section or rule the map must keep that went missing, a planning sub-block that lost its
pointer, and a map grown past its line limit. Misses whether a line still describes its target
correctly, and paths in plain text.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MAP = ROOT / "AGENTS.md"
LIMIT = 80

# Each place the map must point at: CONTRIBUTING, the harness and its fixtures, the smoke folder,
# the permissions doc, its test and the smoke policy renderer, the check command, ADRs, glossary.
REQUIRED = [
    "CONTRIBUTING.md",
    "tests/emulator.py",
    "tests/conftest.py",
    "tests/harness.py",
    "src/alertx/aws_faults.py",
    "tests/fake_terraform.py",
    "tests/request_cases.json",
    "terraform/tests/settings_cases.json",
    "smoke/",
    "smoke/tests/",
    "docs/admin-permissions.md",
    "tests/test_admin_permissions.py",
    "smoke/policy.py",
    "scripts/check.sh",
    "tests/test_no_real_aws.py",
    "docs/adr/",
    "GLOSSARY.md",
    "tests/test_module_boundaries.py",
    "smoke/tests/run.sh",
]

# The map's sections, and a token each rule section must keep.
MAP_SECTIONS = [
    "## Where things are",
    "## Agreed test seams",
    "## Rules for headless runs",
    "## The check command",
    "## The permissions rule",
]
RULE_TOKENS = {
    "## Rules for headless runs": "`PYTEST_ADDOPTS`",
    "## The permissions rule": "`docs/admin-permissions.md`",
}

BACKTICKED = re.compile(r"`([^`]+)`")
LINK = re.compile(r"\]\(([^)\s#]+)(?:#[^)]*)?\)")
PATHLIKE = re.compile(r"[\w.-]+(?:/[\w.-]+)*/?")
EXTENSIONS = (".md", ".py", ".sh", ".json", ".hcl", ".toml")
# Backticked tokens shaped like a path that aren't one: GitHub repo slugs.
NOT_PATHS = {"moca/AleRTX", "mattpocock/skills"}


def backticked_paths(text: str) -> set[str]:
    """Backticked tokens shaped like a repo path (with a `/` or a file extension). A backticked
    command is split on whitespace, so a path inside it counts too."""
    return {
        t
        for span in BACKTICKED.findall(text)
        for t in span.split()
        if t not in NOT_PATHS and PATHLIKE.fullmatch(t) and ("/" in t or t.endswith(EXTENSIONS))
    }


def link_paths(text: str) -> set[str]:
    """Every local Markdown link destination: anything without a URL scheme."""
    return {t for t in LINK.findall(text) if not re.match(r"[a-zA-Z][\w+.-]*:", t)}


def named_paths(text: str) -> set[str]:
    """Every repo path a doc names: a backticked path or a local Markdown link destination."""
    return backticked_paths(text) | link_paths(text)


def dead_paths(text: str, base: Path) -> list[str]:
    """The named paths that don't exist. A link resolves from the doc's folder `base` only; a
    backticked path in prose may also be written from the repo root."""
    dead = [p for p in link_paths(text) if not (base / p).exists()]
    dead += [p for p in backticked_paths(text) if not ((ROOT / p).exists() or (base / p).exists())]
    return sorted(set(dead))


def test_the_map_names_every_required_pointer() -> None:
    missing = [p for p in REQUIRED if p not in named_paths(MAP.read_text())]
    assert not missing


@pytest.mark.parametrize("doc", [MAP, *sorted((ROOT / "docs/agents").glob("*.md"))], ids=lambda p: p.name)
def test_every_path_a_map_doc_names_exists(doc: Path) -> None:
    base = ROOT if doc == MAP else doc.parent
    assert dead_paths(doc.read_text(), base) == []


@pytest.mark.parametrize(
    "text",
    ["[Glossary](GLOSSARY.md)", "[License](MISSING_LICENSE)", "[Repo](mattpocock/skills)"],
)
def test_a_markdown_link_resolves_from_the_doc_that_holds_it(text: str) -> None:
    # GLOSSARY.md exists at the root, not next to docs/agents/*.md, so the link is dead there.
    assert dead_paths(text, ROOT / "docs/agents") == [text[text.index("(") + 1 : -1]]


def test_the_map_keeps_its_sections() -> None:
    lines = MAP.read_text().splitlines()
    assert [s for s in MAP_SECTIONS if s not in lines] == []


@pytest.mark.parametrize("heading", RULE_TOKENS)
def test_each_rule_section_keeps_its_rule(heading: str) -> None:
    assert RULE_TOKENS[heading] in section(MAP.read_text(), heading)


def test_a_path_inside_a_backticked_command_is_checked() -> None:
    assert dead_paths("Run `smoke/tests/runx.sh -q`.", ROOT) == ["smoke/tests/runx.sh"]


def test_the_map_stays_under_its_line_limit() -> None:
    assert len(MAP.read_text().splitlines()) <= LIMIT


# The planning skills the maintainers run (to-spec, to-tickets, triage, wayfinder, setup) read these
# files and the `## Agent skills` block as their configuration. Nothing in the repo code uses them,
# so they look unused; these tests stop a cleanup from removing them.
SKILL_CONFIG = ["issue-tracker.md", "triage-labels.md", "domain.md"]
SKILL_BLOCKS = ["## Agent skills", "### Issue tracker", "### Triage labels", "### Domain docs"]
TRIAGE_LABELS = ["needs-triage", "needs-info", "ready-for-agent", "ready-for-human", "wontfix"]


def test_the_planning_skill_config_files_exist() -> None:
    missing = [f for f in SKILL_CONFIG if not (ROOT / "docs/agents" / f).is_file()]
    assert not missing


def test_the_map_keeps_the_agent_skills_block() -> None:
    lines = MAP.read_text().splitlines()
    assert [b for b in SKILL_BLOCKS if b not in lines] == []


def section(text: str, heading: str) -> str:
    """The body under `heading`, up to the next heading of the same or a higher level."""
    level = heading.split(" ")[0]
    lines = text.splitlines()
    if heading not in lines:
        return ""
    body = []
    for line in lines[lines.index(heading) + 1 :]:
        hashes = line.split(" ")[0]
        if set(hashes) == {"#"} and len(hashes) <= len(level):
            break
        body.append(line)
    return "\n".join(body)


SKILL_POINTERS = {
    "### Issue tracker": "docs/agents/issue-tracker.md",
    "### Triage labels": "docs/agents/triage-labels.md",
    "### Domain docs": "docs/agents/domain.md",
}
DO_NOT_REMOVE = (
    "The planning skills (`to-spec`, `to-tickets`, `triage`, `wayfinder`) read this block and "
    "`docs/agents/*.md` as their configuration. Don't remove them as unused."
)


@pytest.mark.parametrize("heading", SKILL_POINTERS)
def test_each_agent_skills_sub_block_keeps_its_pointer(heading: str) -> None:
    block = section(section(MAP.read_text(), "## Agent skills"), heading)
    assert f"See `{SKILL_POINTERS[heading]}`." in block


def test_the_agent_skills_block_says_not_to_remove_it() -> None:
    assert DO_NOT_REMOVE in section(MAP.read_text(), "## Agent skills").splitlines()


def test_triage_labels_lists_the_five_labels() -> None:
    doc = ROOT / "docs/agents/triage-labels.md"
    text = doc.read_text() if doc.is_file() else ""
    assert [label for label in TRIAGE_LABELS if f"`{label}`" not in text] == []


def test_claude_md_is_a_symlink_to_the_map() -> None:
    assert (ROOT / "CLAUDE.md").is_symlink()
    assert (ROOT / "CLAUDE.md").resolve() == MAP
