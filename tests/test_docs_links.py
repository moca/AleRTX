"""Every human docs page is linked, has a way back, and no relative link or anchor is broken.

Seam: the tracked Markdown files as GitHub renders them: relative links (inline and
reference-style), heading anchors (GitHub's slug rules) and explicit ``<a id>`` anchors outside
code. Catches a page no link reaches, a page without its navigation line, a link to a moved,
renamed or untracked file, and an anchor that no heading makes. Misses external URLs (no
network), links inside code, and whether a link's text fits.
"""

from __future__ import annotations

import os
import re
from functools import cache
from pathlib import Path
from urllib.parse import unquote

import pytest
from checkout import ROOT, tracked_files

AGENT_FILES = ("AGENTS.md", "docs/agents/")
"""Instructions for coding agents, read by path: no navigation line. CLAUDE.md links to AGENTS.md."""
INDEX = "docs/README.md"

LINK = re.compile(r"!?\[[^\]]*\]\(<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\)")
DEFINITION = re.compile(r"^ {0,3}\[[^\]]+\]:\s*<?([^\s>]+)>?")
"""The target of a reference-style link (``[text][label]``, ``[label]``): its ``[label]: target`` line."""
HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*#*\s*$")
ANCHOR = re.compile(r"<a\s+(?:id|name)=\"([^\"]+)\"")


def human_pages() -> list[str]:
    """The pages written for people: every Markdown page in docs/ but the agent files, the
    glossary and the contributing guide."""
    pages = [path for path in tracked_files("docs/") if path.endswith(".md") and not path.startswith(AGENT_FILES)]
    return sorted({*pages, "GLOSSARY.md", "CONTRIBUTING.md", INDEX})


def covered() -> list[str]:
    """Every Markdown file whose links are checked: the README, the human pages and the agent files."""
    agents = [path for path in tracked_files(*AGENT_FILES) if path.endswith(".md")]
    return sorted({"README.md", *human_pages(), *agents})


def without_code(text: str) -> list[str]:
    """The lines of ``text`` with fenced code blanked and inline code removed."""
    lines, fenced = [], False
    for line in text.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
            lines.append("")
            continue
        lines.append("" if fenced else re.sub(r"`[^`]*`", "", line))
    return lines


def slug(heading: str) -> str:
    """GitHub's anchor for a heading: its text, lowercase, without punctuation but ``-`` and
    ``_``, spaces as ``-``."""
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", heading)  # a link counts as its text
    text = text.replace("`", "")  # code keeps its text: `<name>` gives "name"
    return re.sub(r"[^\w\- ]", "", text.lower()).replace(" ", "-")


def anchors(path: str) -> set[str]:
    """The anchors a link to ``path`` may name."""
    return anchors_in((ROOT / path).read_text())


def anchors_in(text: str) -> set[str]:
    """The anchors of a page with ``text``: each heading's slug (a taken one gets the next unused
    ``-1``, ``-2``…, as GitHub does) and each explicit ``<a id>``."""
    found: set[str] = set()
    seen: dict[str, int] = {}  # each heading anchor so far, and the last suffix tried on it
    raw, lines = text.splitlines(), without_code(text)
    for original, line in zip(raw, lines, strict=True):
        if line and (heading := HEADING.match(original)):
            base = anchor = slug(heading.group(1))
            while anchor in seen:
                seen[base] += 1
                anchor = f"{base}-{seen[base]}"
            seen[anchor] = 0
            found.add(anchor)
        found.update(ANCHOR.findall(line))  # code shows an anchor, it does not make one
    return found


def links(path: str) -> list[tuple[int, str]]:
    """Each relative link target in ``path``, with its line number."""
    return links_in((ROOT / path).read_text())


def links_in(text: str) -> list[tuple[int, str]]:
    """Each relative link target in a page with ``text``, with its line number."""
    return [
        (number, target)
        for number, line in enumerate(without_code(text), 1)
        for target in [*LINK.findall(line), *DEFINITION.findall(line)]
        if not re.match(r"[a-z][a-z0-9+.-]*:", target, re.I)  # https:, mailto: and the like
    ]


def resolve(page: str, target: str) -> tuple[str, str]:
    """The repository path ``target`` names from ``page``, and its fragment."""
    path, _, fragment = target.partition("#")
    if not path:
        return page, unquote(fragment)
    return os.path.normpath(os.path.join(os.path.dirname(page), unquote(path))), unquote(fragment)


def nav_line(page: str) -> str:
    """The navigation line a human page carries under its title."""
    up = os.path.relpath(".", os.path.dirname(page) or ".")
    readme = f"[README]({up}/README.md)" if up != "." else "[README](README.md)"
    if page == INDEX:
        return f"← {readme}"
    index = os.path.relpath(INDEX, os.path.dirname(page) or ".")
    return f"← {readme} · [Docs index]({index})"


def line_after_title(path: str) -> str:
    """The first non-empty line after the page's ``# `` title (front matter is skipped)."""
    lines = (ROOT / path).read_text().splitlines()
    title = next(number for number, line in enumerate(lines) if line.startswith("# "))
    return next((line for line in lines[title + 1 :] if line.strip()), "")


@cache
def destinations() -> frozenset[str]:
    """What a link may name, as GitHub shows the repository: each tracked file and each folder
    that holds one (``.`` for the root). A file only in this checkout is not there."""
    files = tracked_files()
    return frozenset({*files, *(str(parent) for path in files for parent in Path(path).parents)})


def broken_links(page: str, text: str) -> list[str]:
    """Each link in ``page``, a page with ``text``, that names no tracked file or folder, or no
    anchor in it."""
    broken = []
    for number, target in links_in(text):
        path, fragment = resolve(page, target)
        if path not in destinations():
            broken.append(f"{page}:{number}: {target} (not tracked)")
        elif fragment and path.endswith(".md") and fragment not in anchors(path):
            broken.append(f"{page}:{number}: {target} (no such anchor)")
    return broken


def test_every_relative_link_and_anchor_resolves() -> None:
    broken = [link for page in covered() for link in broken_links(page, (ROOT / page).read_text())]
    assert broken == []


def test_every_human_page_is_reachable_from_the_readme() -> None:
    pages = set(human_pages())
    reached, todo = {"README.md"}, ["README.md"]
    while todo:
        page = todo.pop()
        for _, target in links(page):
            path, _ = resolve(page, target)
            if path in pages and path not in reached:
                reached.add(path)
                todo.append(path)
    assert pages - reached == set()


def test_every_human_page_has_the_navigation_line_under_its_title() -> None:
    missing = [page for page in human_pages() if line_after_title(page) != nav_line(page)]
    assert missing == []


def test_the_agent_files_have_no_navigation_line() -> None:
    for path in [path for path in covered() if path.startswith(AGENT_FILES)]:
        assert "← [README]" not in (ROOT / path).read_text(), path


@pytest.mark.parametrize(
    ("heading", "anchor"),
    [
        ("`alertx release <name>`", "alertx-release-name"),
        ("Rolling back from v2", "rolling-back-from-v2"),
        ("v1 parity map (v1 spec stories)", "v1-parity-map-v1-spec-stories"),
        ("Am I being charged now?", "am-i-being-charged-now"),
        ("A v1 stack — and `teardown_v1`", "a-v1-stack--and-teardown_v1"),
        ("See [the policy](policy.json)", "see-the-policy"),
    ],
)
def test_anchors_follow_githubs_heading_slugs(heading: str, anchor: str) -> None:
    assert slug(heading) == anchor


def test_an_explicit_anchor_counts_only_outside_code() -> None:
    text = '<a id="kept"></a>\n\n```html\n<a id="fenced"></a>\n```\n\nSee `<a id="inline">`.\n'
    assert anchors_in(text) == {"kept"}


def test_a_repeated_heading_gets_the_next_unused_suffix() -> None:
    assert anchors_in("## Foo\n\n## Foo\n\n## Foo-1\n") == {"foo", "foo-1", "foo-1-1"}


def test_a_reference_style_link_is_read_through_its_definition() -> None:
    text = 'See [Quota][quota] and [costs].\n\n[quota]: missing.md#limits\n[costs]: <costs.md> "Costs"\n'
    assert links_in(text) == [(3, "missing.md#limits"), (4, "costs.md")]


def test_a_link_must_name_a_file_or_folder_that_git_tracks() -> None:
    text = "[Costs](costs.md), [ADRs](adr/), [the repository](../) and [git](../.git).\n"
    assert broken_links("docs/quota.md", text) == ["docs/quota.md:1: ../.git (not tracked)"]
