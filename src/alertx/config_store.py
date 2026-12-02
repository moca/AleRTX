"""The Requests document: one versioned item in the stack's config table, read once per Cycle.

Table: on-demand, partition key ``pk`` (S). The current document is ``pk = "config"``:
``version`` (N, the optimistic-lock counter of its writer), ``schema`` (N, ``SCHEMA``), ``doc``
(S, JSON ``{"requests": [<Request>, ...]}``, each Request as ``alertx.validation`` checks it)
and ``updated_at`` (S). Each write also adds an append-only history item
``pk = "config#v<version>"`` with the same attributes (plus any of the writer's own, such as
the settings Lambda's ``recent_ops``), in the same transaction
(``write_transaction``: every writer uses it). The Cycle only ever reads the current
item, with a consistent read: its role may not write the table (docs/configuration.md).
"""

from __future__ import annotations

import json
import re
import sys
from datetime import UTC, datetime
from typing import Any

CONFIG_KEY = "config"
SCHEMA = 2
DOCUMENT_FIELDS = {"requests"}


class ConfigUnavailable(Exception):
    """No Requests document the Cycle can trust: it runs Recovery only and retires nothing
    (fail closed), rather than read the document as zero Requests."""

    def __init__(self, reason: str, *, missing: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.missing = missing
        """The item does not exist: a stack with no Requests written yet."""


def read_requests(dynamodb: Any, table_name: str) -> list[Any]:
    """The document's Requests, each as written; raises ConfigUnavailable."""
    try:
        item = dynamodb.get_item(
            TableName=table_name, Key={"pk": {"S": CONFIG_KEY}}, ConsistentRead=True
        ).get("Item")
    except Exception as exc:
        raise ConfigUnavailable(f"unreadable: {exc}") from exc
    return requests_of(item)


def requests_of(item: dict[str, Any] | None) -> list[Any]:
    """The Requests of the current document ``item`` (DynamoDB's attribute form)."""
    if item is None:
        raise ConfigUnavailable("no Requests document has been written yet", missing=True)
    schema = item.get("schema", {}).get("N")
    if schema != str(SCHEMA):
        raise ConfigUnavailable(f"unknown schema {schema!r}: this Cycle reads schema {SCHEMA}")
    doc = item.get("doc", {}).get("S")
    if doc is None:
        raise ConfigUnavailable("malformed: doc is not a string")
    try:
        parsed = json.loads(doc, parse_constant=no_constant)
    except (ValueError, RecursionError) as exc:  # RecursionError: nested too deep to decode
        raise ConfigUnavailable(f"malformed JSON: {exc}") from exc
    if not isinstance(parsed, dict) or not isinstance(parsed.get("requests"), list):
        raise ConfigUnavailable("malformed: doc must be an object with a requests list")
    if extra := sorted(parsed.keys() - DOCUMENT_FIELDS):
        raise ConfigUnavailable(f"malformed: unknown fields {extra}")
    requests: list[Any] = parsed["requests"]
    return requests


_SPACE = re.compile(r"[ \t\n\r]*")
"""JSON's whitespace."""


def entries(item: dict[str, Any] | None) -> list[str]:
    """The text of each Request of the readable document ``item``, as written: decoding
    ``1e400`` and encoding it again would make it ``Infinity``, which no Cycle can read
    (``main``), and an encoder can recurse deeper than the reader."""
    if item is None:
        return []
    doc, decoder = item["doc"]["S"], json.JSONDecoder()

    def space(at: int) -> int:
        return _SPACE.match(doc, at).end()  # type: ignore[union-attr]  # it matches the empty string

    def comma(at: int) -> int:
        at = space(at)
        return space(at + 1) if doc[at] == "," else at

    found: list[str] = []
    at = space(space(0) + 1)  # past the "{"
    while doc[at] != "}":  # each key is "requests" (DOCUMENT_FIELDS); the last counts, as json.loads reads it
        _, at = decoder.raw_decode(doc, at)  # the key
        at = space(space(at) + 1)  # past the ":"
        if doc[at] != "[":  # not the last
            at = comma(decoder.raw_decode(doc, at)[1])
            continue
        found, at = [], space(at + 1)
        while doc[at] != "]":
            _, end = decoder.raw_decode(doc, at)
            found.append(doc[at:end])
            at = comma(end)
        at = comma(at + 1)
    return found


def write_transaction(
    table_name: str,
    doc: str,
    *,
    current: int,
    at: datetime,
    schema: int = SCHEMA,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The one ``TransactWriteItems`` that writes the document text ``doc`` as the version
    after ``current`` (0: no item yet): the current item only if it still has ``current``,
    and the history item only if that version has none, both from ``doc``, ``at`` and the
    writer's own ``extra`` attributes (DynamoDB's attribute form). A writer that lost the race
    to another writes neither."""
    version = current + 1
    attributes = {
        **(extra or {}),
        "version": {"N": str(version)},
        "schema": {"N": str(schema)},
        "doc": {"S": doc},
        "updated_at": {"S": at.isoformat()},
    }
    if current:
        expected: dict[str, Any] = {
            "ConditionExpression": "version = :current",
            "ExpressionAttributeValues": {":current": {"N": str(current)}},
        }
    else:
        expected = {"ConditionExpression": "attribute_not_exists(pk)"}
    return {"TransactItems": [
        {"Put": {"TableName": table_name, "Item": {"pk": {"S": CONFIG_KEY}, **attributes}, **expected}},
        {"Put": {
            "TableName": table_name,
            "Item": {"pk": {"S": f"{CONFIG_KEY}#v{version}"}, **attributes},
            "ConditionExpression": "attribute_not_exists(pk)",
        }},
    ]}


def no_constant(name: str) -> Any:
    """``NaN``, ``Infinity`` and ``-Infinity`` are not JSON, though Python's decoder takes them."""
    raise ValueError(f"{name} is not a JSON value")


def main(argv: list[str]) -> None:
    """``python -m alertx.config_store <table> <current version>``, with the Requests list on
    stdin: prints the ``write_transaction`` for ``aws dynamodb transact-write-items
    --cli-input-json``, as smoke/common.sh writes the document. The list is checked as the
    Cycle reads it, then written as its own text: decoding and encoding it again would make a
    number too large for a float (``1e400``) ``Infinity``, which no Cycle could read."""
    table_name, current = argv
    text = sys.stdin.read().strip()
    try:
        parsed = json.loads(text, parse_constant=no_constant)
    except (ValueError, RecursionError) as exc:  # as requests_of decodes it
        raise SystemExit(f"not valid JSON: {exc}") from exc
    if not isinstance(parsed, list):
        raise SystemExit("the Requests must be a JSON list")
    doc = f'{{"requests": {text}}}'
    print(json.dumps(write_transaction(table_name, doc, current=int(current), at=datetime.now(UTC))))


if __name__ == "__main__":
    main(sys.argv[1:])
