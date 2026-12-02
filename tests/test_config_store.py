"""The Requests document item: what the Cycle reads as Requests, and what it refuses (fail
closed). tests/test_config_document.py runs the refusals through whole Cycles."""

import json
import subprocess
import sys
from datetime import datetime
from typing import Any

import pytest

from alertx.config_store import ConfigUnavailable, requests_of, write_transaction


def item(doc: Any = None, *, schema: str | None = "2", raw: str | None = None) -> dict[str, Any]:
    attributes: dict[str, Any] = {"pk": {"S": "config"}, "version": {"N": "3"}}
    if schema is not None:
        attributes["schema"] = {"N": schema}
    if raw is not None or doc is not None:
        attributes["doc"] = {"S": raw if raw is not None else json.dumps(doc)}
    return attributes


def test_a_document_gives_its_requests_as_written() -> None:
    requests = [{"name": "training", "mode": "notify", "candidates": [{"bad": True}]}, "junk"]
    assert requests_of(item({"requests": requests})) == requests


def test_a_missing_item_is_missing_not_malformed() -> None:
    with pytest.raises(ConfigUnavailable) as raised:
        requests_of(None)
    assert raised.value.missing


@pytest.mark.parametrize(
    ("document", "reason"),
    [
        (item({"requests": []}, schema="1"), "unknown schema '1'"),
        (item({"requests": []}, schema="3"), "unknown schema '3'"),
        (item({"requests": []}, schema=None), "unknown schema None"),
        (item(), "doc is not a string"),
        (item(raw='{"requests": ['), "malformed JSON"),
        (item(raw='{"requests": [NaN]}'), "malformed JSON: NaN is not a JSON value"),
        (item(raw='{"requests": [-Infinity]}'), "malformed JSON: -Infinity is not a JSON value"),
        (item(raw="[]"), "an object with a requests list"),
        (item({"requests": {}}), "an object with a requests list"),
        (item({}), "an object with a requests list"),
        (item({"requests": [], "version": 2}), "unknown fields"),
    ],
)
def test_a_document_the_cycle_cannot_trust_is_refused_whole(document: dict[str, Any], reason: str) -> None:
    with pytest.raises(ConfigUnavailable, match=reason) as raised:
        requests_of(document)
    assert not raised.value.missing


@pytest.mark.parametrize("text", ['{"requests": []}', "[Infinity]", "[NaN]", "[" * 100_000 + "]" * 100_000, "[1,"])
def test_the_command_line_writer_refuses_what_no_cycle_could_read_as_a_requests_list(text: str) -> None:
    run = subprocess.run(
        [sys.executable, "-m", "alertx.config_store", "alertx-config", "2"],
        input=text, capture_output=True, text=True,
    )

    assert run.returncode != 0 and run.stdout == ""


def test_the_command_line_writer_prints_the_one_transaction_for_the_next_version() -> None:
    requests = [{"name": "a", "mode": "notify", "candidates": []}]
    printed = subprocess.run(
        [sys.executable, "-m", "alertx.config_store", "alertx-config", "2"],
        input=json.dumps(requests), capture_output=True, text=True, check=True,
    ).stdout

    transaction = json.loads(printed)
    at = datetime.fromisoformat(transaction["TransactItems"][0]["Put"]["Item"]["updated_at"]["S"])
    assert transaction == write_transaction("alertx-config", json.dumps({"requests": requests}), current=2, at=at)
