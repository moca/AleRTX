"""The README and the user pages written for it keep to the plain-English limits.

Seam: the Markdown files as a reader sees their prose: fenced code, inline code, tables and
link targets are not prose. GLOSSARY.md counts up to its internal terms, which keep their
wording for now. Catches a sentence over 25 words and a phrase from the avoid-list.
Misses everything a script can't judge: idioms not on the list, passive voice, a term used
before it is defined. Those need a human reader.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PAGES = [
    "README.md", "docs/README.md", "docs/examples.md", "docs/deploy.md", "docs/operating.md", "docs/costs.md",
    "GLOSSARY.md", "docs/quota.md", "docs/admin-permissions.md", "docs/consumers.md",
    "docs/safety.md", "docs/how-it-works.md", "docs/configuration.md",
]
INTERNAL = "\n## Internal terms\n"
"""Where the user part of a page ends: the glossary's internal terms are not checked yet."""
MAX_WORDS = 25
AVOID = [
    "set aside", "at once", "goes on billing", "go on billing", "backstop", "hand it over", "hand over",
    "don't", "doesn't", "isn't", "can't", "won't", "it's", "you're", "there's",
]
"""Phrases a reader with intermediate English may not know, and contractions: write "do not"."""

LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+")
SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def prose(line: str) -> str:
    """``line`` without its Markdown: inline code counts as one word, a link as its text."""
    line = re.sub(r"`[^`]*`", "CODE", line)
    line = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", line)
    line = re.sub(r"<[^>]+>", " ", line)
    line = re.sub(r"^\s*>\s?(\[![A-Z]+\])?", "", line)
    line = re.sub(r"^\s*#+\s*", "", line)
    return line.replace("**", "").replace("_", " ").strip()


def units(text: str) -> list[list[tuple[int, str]]]:
    """The prose of ``text`` as units of (line, text) parts: a paragraph, a list item, or the
    text of a line that ends with the colon opening a list. Fenced code and tables are skipped."""
    found: list[list[tuple[int, str]]] = []
    current: list[tuple[int, str]] = []
    fenced = False

    def close() -> None:
        if current:
            found.append(current.copy())
            current.clear()

    for number, raw in enumerate(text.splitlines(), 1):
        if raw.strip().startswith("```"):
            close()
            fenced = not fenced
            continue
        if fenced or raw.lstrip().startswith("|"):
            close()
            continue
        line = prose(raw)
        if not line:
            close()
            continue
        if LIST_ITEM.match(raw) or raw.lstrip().startswith("#"):
            close()
        current.append((number, LIST_ITEM.sub("", line)))
        if line.endswith(":"):
            close()
    close()
    return found


def sentences(text: str) -> list[tuple[int, str]]:
    """Each sentence of the prose, with the line it starts on."""
    found = []
    for unit in units(text):
        joined, starts = "", []
        for number, part in unit:
            starts.append((len(joined), number))
            joined += part + " "
        offset = 0
        for sentence in SENTENCE_END.split(joined):
            at = joined.index(sentence, offset)
            offset = at + len(sentence)
            if sentence.strip():
                found.append((max(n for start, n in starts if start <= at), sentence.strip()))
    return found


def long_sentences(text: str) -> list[str]:
    return [f"line {line}: {len(s.split())} words: {s}"
            for line, s in sentences(text) if len(s.split()) > MAX_WORDS]


def avoided(text: str) -> list[str]:
    found = []
    for line, s in sentences(text):
        plain = s.replace("’", "'").lower()
        for phrase in AVOID:
            if re.search(rf"(?<![\w']){re.escape(phrase)}(?![\w'])", plain):
                found.append(f"line {line}: {phrase!r} in: {s}")
    return found


def user_text(page: str) -> str:
    """The part of ``page`` written for users: all of it, or what comes before its internal terms."""
    return (ROOT / page).read_text().split(INTERNAL, 1)[0]


def test_the_glossary_has_its_user_part_before_its_internal_terms() -> None:
    text = (ROOT / "GLOSSARY.md").read_text()
    assert INTERNAL in text and "\n## Terms you need\n" in text.split(INTERNAL, 1)[0]


@pytest.mark.parametrize("page", PAGES)
def test_no_sentence_is_over_25_words(page: str) -> None:
    problems = long_sentences(user_text(page))
    assert not problems, f"{page}:\n" + "\n".join(problems)


@pytest.mark.parametrize("page", PAGES)
def test_no_phrase_from_the_avoid_list(page: str) -> None:
    problems = avoided(user_text(page))
    assert not problems, f"{page}:\n" + "\n".join(problems)


def test_the_checks_find_a_long_sentence_and_an_avoided_phrase_outside_code() -> None:
    text = "\n".join([
        "# Title",
        "",
        "This sentence has exactly twenty-six words in it, which is one more than the limit that the test allows for one description here on this page.",
        "Short, and it doesn't pass.",
        "",
        "```sh",
        "alertx deploy  # it's code, so don't count it, even if this line is very long and has far more than twenty-five words in it",
        "```",
        "",
        "| a table that's long and has many many many many many many many many many many many many many many many words |",
        "",
        "- One item:",
        "- Another item, with `inline code that isn't prose` and a [link](https://example.com/don't).",
    ])
    assert [p.split(":")[0] for p in long_sentences(text)] == ["line 3"]
    assert avoided(text) == ["line 4: \"doesn't\" in: Short, and it doesn't pass."]
    assert [s for _, s in sentences(text)][-2:] == ["One item:", "Another item, with CODE and a link."]
