"""The Hold tags docs show a Karpenter setup that uses the example's Holds.

Seam: docs/configuration.md#hold-tags, parsed. Catches a snippet that stops parsing, stops
selecting the example `--tag`, or no longer allows `reserved`. Misses Karpenter itself.
"""

import re
from pathlib import Path

import yaml

DOC = Path(__file__).parent.parent / "docs" / "configuration.md"


def hold_tags_section() -> str:
    text = DOC.read_text()
    return text[text.index('<a id="hold-tags"></a>') : text.index("### Writing the document by hand")]


def test_the_karpenter_snippet_selects_the_examples_hold_tags_and_allows_reserved() -> None:
    section = hold_tags_section()
    key, value = re.search(r"--tag (\S+)=(\S+)", section).groups()  # type: ignore[union-attr]
    snippet = re.search(r"```yaml\n(.*?)```", section, re.S).group(1)  # type: ignore[union-attr]
    docs = {d["kind"]: d for d in yaml.safe_load_all(snippet)}

    terms = docs["EC2NodeClass"]["spec"]["capacityReservationSelectorTerms"]
    assert {"tags": {key: value}} in terms
    pool = docs["NodePool"]["spec"]["template"]["spec"]
    assert pool["nodeClassRef"]["name"] == docs["EC2NodeClass"]["metadata"]["name"]
    capacity = next(r for r in pool["requirements"] if r["key"] == "karpenter.sh/capacity-type")
    assert capacity["operator"] == "In" and "reserved" in capacity["values"]


SAFETY = Path(__file__).parent.parent / "docs" / "safety.md"


def iam_gaps() -> tuple[str, list[str]]:
    """safety.md's account of the reserved-key Deny, and its list of what still passes IAM."""
    text = SAFETY.read_text()
    start = text.index("The gate on tag keys")
    intro, rest = text[start:].split("What still passes IAM", 1)
    return intro, re.findall(r"^- (.+)$", rest.split("\n\n", 2)[1], re.M)


def test_the_safety_guide_describes_the_reserved_key_deny_as_its_filter() -> None:
    intro, _ = iam_gaps()
    # The Deny goes by prefix and length: it doesn't deny "every" other alertx: key.
    assert "every `alertx:` key except" not in intro
    assert "lower-case `alertx:`" in intro and "5 or 12 characters" in intro


def test_the_safety_guide_lists_each_gap_with_its_alertx_probe_exception() -> None:
    _, gaps = iam_gaps()
    same_length, other_case, variant = gaps
    assert "`alertx:probe`" in same_length
    # The Allows' Null condition names aws:RequestTag/alertx:probe, compared without case.
    assert "`ALERTX:team`" in other_case and "`alertx:probe` in any case" in other_case
    assert "value pins" in variant


def test_reference_tables_cover_candidate_fields_and_flags() -> None:
    for guide in (DOC, DOC.parent / "history" / "v2-cli-commands.md"):
        rows = [line for line in guide.read_text().splitlines() if line.startswith("|")]
        for flag, field in [("--like-tags", "tags"), ("--like", "like"), ("--platform", "platform"),
                            ("--tenancy", "tenancy"), ("--placement-group-arn", "placement_group_arn")]:
            assert any(f"`{flag} " in row for row in rows), (guide, flag)
            assert any(f"`{field}`" in row for row in rows), (guide, field)


def test_rollback_is_named_once_and_unsupported() -> None:
    root = DOC.parent.parent
    rollback = re.compile(r"\broll(?:ing)?[ -]?back\b", re.I)
    matches = []
    for path in [root / "README.md", *sorted(DOC.parent.rglob("*.md"))]:
        for line in path.read_text().splitlines():
            # These refer to a proposed CLI command and recovery from a failed teardown.
            line = line.replace("`rollback`", "").replace("Report rollback failures", "")
            if rollback.search(line):
                matches.append((path, line))
    assert matches == [(DOC, '<a id="rolling-back-hold-tags"></a>Rolling back to an older AleRTX build is '
                             "unsupported. An older build may be unable to read state written by a newer one.")]
    assert not (root / "UPGRADING.md").exists() and not (DOC.parent / "changes-since-v1.md").exists()
