"""``alertx export`` and ``alertx restore``: the Requests of a stack as a YAML file, and back.

The file starts with a comment header (stack, account, region, Requests version, export
time), then ``requests: [...]``, each Request as the document holds it, without its ``id``: a
restore always makes new Requests. A Request the Cycle skips (``config.skip_reasons``, the
Cycle's own rules) goes under ``skipped:`` instead, as it is, with its reasons; restore never
loads it. The reader is strict: a repeated key, or a YAML 1.1 form that would re-type a value
(``0o17``, ``yes``), is refused, and export quotes such strings.

Numbers are exact both ways: export reads each Request's own JSON text (``ls`` with ``raw``),
a float as the Decimal of its digits, and restore sends each Request back as JSON text it
writes from those, so ``1e400`` or a 30-digit integer is the same JSON number after a
restore. A Request that would not read back as the same JSON value refuses the export.

PyYAML is a CLI-only dependency: the Lambda package never imports this module
(tests/test_module_boundaries.py). ``export`` is a function too: ``alertx teardown`` passes it the texts it reads from the config table.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import boto3
import click
import yaml

from alertx.config import request_key, skip_reasons
from alertx.validation import validate_request

from . import questions, stacks
from .requests import Refused, confirm_reuse, deployed, invoke, stack_option, summary, warn_email

MAX_FILE = 5_000_000
"""The largest restore file read, in bytes: over ten times what a 400 KB document can hold."""


@dataclass(frozen=True)
class Exported:
    path: Path
    count: int
    version: int
    skipped: list[str]
    """Each Request the Cycle skips, written under ``skipped:``: a restore leaves it out."""
    excluded: list[str]
    """Each name left out as ``export`` was asked, in document order."""


def default_path(stack: str, at: datetime | None = None) -> Path:
    """``alertx-requests-<stack>-<YYYY-MM-DD>.yaml`` in the current directory, the date in UTC
    as the header's export time is."""
    day = (at or datetime.now(UTC)).astimezone(UTC).date()
    return Path(f"alertx-requests-{stack}-{day.isoformat()}.yaml")


def counted(count: int, noun: str = "Request") -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


# The safe YAML API, narrowly extended: _Loader and _Dumper subclass SafeLoader and SafeDumper
# and add no constructor or representer for an object, so a !!python/... tag is still refused.
# They only read and write Decimal exactly, refuse what would lose or re-type a value (an
# alias, a repeated key, a YAML 1.1 int or boolean form, a null not written `null`, a timestamp,
# binary or set, a tag on the file or its `requests`, a non-scalar key, any constructor failure),
# and quote a string that would read back as one of those. yaml.safe_load would round a
# 30-digit float.
class _Loader(yaml.SafeLoader):
    """``yaml.safe_load``'s loader, but a float is the exact Decimal of its text, and a
    mapping refuses a key it already has: a hand-edited file must not lose a value. One pass:
    an alias is refused as it is composed, before anything expands."""

    def compose_node(self, parent: yaml.Node | None, index: Any) -> yaml.Node | None:
        if self.check_event(yaml.AliasEvent):  # a few could expand to more than any document
            raise yaml.YAMLError("aliases (*name) aren't supported")
        return super().compose_node(parent, index)

    def construct_object(self, node: yaml.Node, deep: bool = False) -> Any:
        """The value of ``node``, or a YAML error at its line: a standard tag on the wrong kind
        of node (``!!str [x]``), or a value its constructor can't make (``!!bool maybe``)."""
        kind = _KINDS.get(node.tag)
        if kind is not None and not isinstance(node, kind):
            raise yaml.YAMLError(f"line {node.start_mark.line + 1}: {_described(node)} can't be read as {node.tag}")
        try:
            return super().construct_object(node, deep)
        except (yaml.YAMLError, RecursionError):
            raise
        except Exception:  # KeyError, TypeError, ValueError, ...: a constructor's own failure
            raise yaml.YAMLError(f"line {node.start_mark.line + 1}: {_described(node)} can't be read as {node.tag}") from None

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        self.distinct(node)
        return super().construct_mapping(node, deep)

    def distinct(self, node: yaml.MappingNode) -> None:
        """Refuse a key ``node`` repeats, before the later value replaces the earlier."""
        seen: set[Any] = set()
        for key_node, _ in node.value:
            if not isinstance(key_node, yaml.ScalarNode):
                raise yaml.YAMLError(f"line {key_node.start_mark.line + 1}: a key must be a string, not {_described(key_node)}")
            key = self.construct_object(key_node, deep=True)
            try:
                repeated = key in seen
            except TypeError:  # unhashable: the constructor refuses it
                continue
            if repeated:
                raise yaml.YAMLError(f"line {key_node.start_mark.line + 1}: the key {key!r} is repeated")
            seen.add(key)


def _described(node: yaml.Node) -> str:
    """``'maybe'``, ``a sequence`` or ``a mapping``: ``node`` as an error names it."""
    if isinstance(node, yaml.ScalarNode):
        return repr(node.value)
    return "a sequence" if isinstance(node, yaml.SequenceNode) else "a mapping"


_KINDS: dict[str, type[yaml.Node]] = {
    **{f"tag:yaml.org,2002:{t}": yaml.ScalarNode for t in ("null", "bool", "int", "float", "str", "timestamp", "binary")},
    **{f"tag:yaml.org,2002:{t}": yaml.MappingNode for t in ("map", "set")},
    **{f"tag:yaml.org,2002:{t}": yaml.SequenceNode for t in ("seq", "omap", "pairs")},
}
"""The node each standard tag's constructor reads."""


def _exact_float(loader: yaml.SafeLoader, node: yaml.Node) -> Decimal:
    assert isinstance(node, yaml.ScalarNode)
    text = str(loader.construct_scalar(node)).replace("_", "")
    try:
        number = Decimal(text)
    except InvalidOperation:
        number = Decimal("NaN")
    if not number.is_finite():
        raise yaml.constructor.ConstructorError(None, None, f"{text!r} is not a JSON number", node.start_mark)
    return number


_Loader.add_constructor("tag:yaml.org,2002:float", _exact_float)

_AMBIGUOUS_WORDS = frozenset({"yes", "no", "on", "off", "y", "n"})
"""Plain words some YAML 1.1 reader takes as a boolean: only true and false are one here."""


_AMBIGUOUS_NUMBER = re.compile(
    r"[-+]?(?:0b[01_]+|0o[0-7_]+|0x[0-9a-f_]+|0[0-9_]+|[0-9][0-9_]*(?::[0-5]?[0-9])+(?:\.[0-9_]*)?)", re.IGNORECASE)
"""The whole of a YAML 1.1 int with a leading 0 or in base 2, 8 (``0o`` too), 16 or 60, or a
base-60 float: ``0backup`` and ``0xray`` are plain strings."""


def _ambiguous(text: str) -> bool:
    """Whether the plain scalar ``text`` is a form YAML 1.1 re-types: an int with a leading 0
    or written in base 2, 8, 16 or 60, or a boolean word other than true and false."""
    return _AMBIGUOUS_NUMBER.fullmatch(text) is not None or text.lower() in _AMBIGUOUS_WORDS


def _refuse_ambiguous(loader: yaml.SafeLoader, node: yaml.ScalarNode) -> None:
    if node.style is None and _ambiguous(node.value):
        raise yaml.YAMLError(f"line {node.start_mark.line + 1}: {node.value!r} is ambiguous in YAML: "
                             "write a decimal number, true or false, or quote it")


def _strict(construct: Any) -> Any:
    def constructor(loader: yaml.SafeLoader, node: yaml.Node) -> Any:
        assert isinstance(node, yaml.ScalarNode)
        _refuse_ambiguous(loader, node)
        return construct(loader, node)
    return constructor


def _no_json_form(kind: str) -> Any:
    def constructor(loader: yaml.SafeLoader, node: yaml.Node) -> None:
        raise yaml.YAMLError(f"line {node.start_mark.line + 1}: a YAML {kind} has no JSON form: quote it")
    return constructor


for _kind in ("timestamp", "binary", "set", "omap", "pairs"):
    _Loader.add_constructor(f"tag:yaml.org,2002:{_kind}", _no_json_form(_kind))

for _tag, _construct in [("int", yaml.SafeLoader.construct_yaml_int), ("bool", yaml.SafeLoader.construct_yaml_bool),
                         ("str", yaml.SafeLoader.construct_yaml_str)]:
    _Loader.add_constructor(f"tag:yaml.org,2002:{_tag}", _strict(_construct))


def _null(loader: yaml.SafeLoader, node: yaml.Node) -> None:
    """JSON null, written only as bare ``null``, as export writes it: ``~``, ``Null``, ``NULL``
    or nothing at all is refused, as a typo could be."""
    assert isinstance(node, yaml.ScalarNode)
    if node.value != "null":
        raise yaml.YAMLError(f"line {node.start_mark.line + 1}: {node.value!r} is ambiguous in YAML: write null, or quote it")


_Loader.add_constructor("tag:yaml.org,2002:null", _null)


class _Dumper(yaml.SafeDumper):
    """``yaml.safe_dump``'s dumper, writing a Decimal as the float scalar of its exact text,
    and quoting a string the strict reader would refuse plain."""

    def ignore_aliases(self, data: Any) -> bool:
        return True


def _decimal(dumper: yaml.SafeDumper, number: Decimal) -> yaml.ScalarNode:
    text = str(number)
    if "." not in text:  # YAML 1.1 reads a float only with a dot: 1E+400 as 1.0E+400
        mantissa, _, exponent = text.partition("E")
        text = f"{mantissa}.0E{exponent}" if exponent else f"{mantissa}.0"
    return dumper.represent_scalar("tag:yaml.org,2002:float", text)


_Dumper.add_representer(Decimal, _decimal)


def _text(dumper: yaml.SafeDumper, text: str) -> yaml.ScalarNode:
    """A string, quoted where the reader would refuse it plain (``y``, ``0o17``)."""
    return dumper.represent_scalar("tag:yaml.org,2002:str", text, style="'" if _ambiguous(text) else None)


_Dumper.add_representer(str, _text)


def load(text: str) -> Any:
    """The whole export file's text, ``skipped:`` too, as the strict reader reads it: to
    inspect a file; restore never loads ``skipped:``. Raises yaml.YAMLError."""
    return yaml.load(text, Loader=_Loader)  # noqa: S506  (a SafeLoader)


def read(text: str) -> list[Any]:
    """The ``requests`` of an export file's text, floats as exact Decimals; raises yaml.YAMLError."""
    return parse(text)[0]


_MAP, _SEQ = "tag:yaml.org,2002:map", "tag:yaml.org,2002:seq"


def parse(text: str) -> tuple[list[Any], list[str]]:
    """The ``requests`` of an export file's text, floats as exact Decimals, and the label of
    each entry under ``skipped:``, which is never loaded; raises yaml.YAMLError."""
    loader = _Loader(text)
    try:
        root = loader.get_single_node()
        if isinstance(root, yaml.MappingNode):
            if root.tag != _MAP:
                raise yaml.YAMLError(f"line {root.start_mark.line + 1}: the file must be a plain mapping, not tagged {root.tag!r}")
            loader.distinct(root)
        top = {loader.construct_object(k, deep=True): v for k, v in root.value} if isinstance(root, yaml.MappingNode) else {}
        listed, skipped = top.get("requests"), top.get("skipped", yaml.SequenceNode("", []))
        if not set(top) - {"skipped"} == {"requests"} or not all(
                isinstance(n, yaml.SequenceNode) for n in (listed, skipped)):
            raise yaml.YAMLError("the file must hold `requests: [...]`, then optionally `skipped: [...]`, and nothing else")
        assert isinstance(listed, yaml.SequenceNode)
        if listed.tag != _SEQ:
            raise yaml.YAMLError(f"line {listed.start_mark.line + 1}: requests must be a plain sequence, not tagged {listed.tag!r}")
        requests: list[Any] = []
        for index, node in enumerate(listed.value):
            try:
                requests.append(loader.construct_object(node, deep=True))
            except (yaml.YAMLError, ValueError) as exc:  # ValueError: a constructor's own check
                raise yaml.YAMLError(f"{_node_label(node, index)}: {exc}") from None
        return requests, [_node_label(_skipped_request(n), i, "skipped") for i, n in enumerate(skipped.value)]
    finally:
        loader.dispose()


def _skipped_request(node: yaml.Node) -> yaml.Node:
    """The ``request`` of the ``skipped:`` entry ``node``, if it has one."""
    if isinstance(node, yaml.MappingNode):
        return next((v for k, v in node.value if isinstance(k, yaml.ScalarNode) and k.value == "request"), node)
    return node


def _node_label(node: yaml.Node, index: int, field: str = "requests") -> str:
    """``requests[<index>]``, and the name the Request ``node`` gives first, as written."""
    names = [v.value for k, v in node.value if isinstance(k, yaml.ScalarNode) and k.value == "name"
             and isinstance(v, yaml.ScalarNode)] if isinstance(node, yaml.MappingNode) else []
    return f"{field}[{index}] {names[0]!r}" if names else f"{field}[{index}]"


def to_json(value: Any, *, canonical: bool = False) -> str:
    """The JSON text of a value as ``read`` gives it, a Decimal as its exact number; raises
    ValueError for anything JSON has no form for (a YAML timestamp, binary, a non-string key).

    ``canonical``: each number in one form, to compare two values: 1.0E+400 and 1E+400 alike,
    -0.0 still apart from 0.0. Exact, with no Decimal context: the digits without trailing
    zeros, and the exponent, as integers."""
    if value is None or isinstance(value, (bool, str)):
        return json.dumps(value)
    if isinstance(value, int):
        return str(int(value))
    if isinstance(value, Decimal):
        if not canonical:
            return str(value)
        sign, digits, exponent = value.as_tuple()
        assert isinstance(exponent, int)  # finite: the reader refuses the rest
        text = "".join(map(str, digits)).rstrip("0")
        exponent += len(digits) - len(text)
        return f"{'-' if sign else ''}{text or '0'}e{exponent if text else 0}"
    if isinstance(value, list):
        return "[" + ", ".join(to_json(v, canonical=canonical) for v in value) + "]"
    if isinstance(value, dict):
        for key in value:
            if not isinstance(key, str):
                raise ValueError(f"the key {key!r} is not a string: quote it")
        return "{" + ", ".join(f"{json.dumps(k)}: {to_json(v, canonical=canonical)}" for k, v in value.items()) + "}"
    raise ValueError(f"the {type(value).__name__} value {value!r} is not JSON: quote it")


def export(texts: list[str], *, stack: stacks.Stack, version: int, path: Path, force: bool = False,
           exclude: Collection[str] = frozenset()) -> Exported:
    """Write the Requests ``texts`` of ``stack``'s document at ``version`` (JSON, as the document
    holds them: ``ls`` with ``raw``, or the config table read directly) but those whose owner
    key (``config.request_key``: the name and the id) is in ``exclude`` to ``path``; refuse to
    overwrite it unless ``force`` (``publish``)."""
    rendered = render(texts, stack=stack, version=version, at=datetime.now(UTC), exclude=exclude)
    return Exported(publish(path, rendered, force=force), rendered.count, version, rendered.skipped, rendered.excluded)


def publish(path: Path, rendered: Rendered, *, force: bool = False) -> Path:
    """Put the export file ``rendered`` at ``path``, whole or not at all, once it has read back
    from disk as exactly the bytes rendered; refuse a file already there (a dangling symlink
    too) unless ``force``. Its absolute path."""
    path = path.absolute().parent.resolve() / path.name  # the name itself as given: a symlink is a file there
    exists = f"{path} already exists: choose another file, or overwrite it with --force."
    if os.path.lexists(path) and not force:
        raise click.ClickException(exists)
    try:
        _write_whole(path, rendered.text, force=force, expect=(len(rendered.restored), len(rendered.skipped)))
    except FileExistsError:
        raise click.ClickException(exists) from None
    except OSError as exc:
        raise click.ClickException(f"Could not write {path}: {exc}") from exc
    return path


def _name(raw: Any) -> Any:
    return raw.get("name") if isinstance(raw, dict) else None


class _TooLarge(Exception):
    """A file over ``MAX_FILE``: restore won't read it."""


def _limited(path: Path) -> bytes:
    """The bytes of ``path`` as restore reads them, at most ``MAX_FILE``; raises _TooLarge."""
    with path.open("rb") as handle:
        data = handle.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise _TooLarge(path)
    return data


def _write_whole(path: Path, text: str, *, force: bool, expect: tuple[int, int]) -> None:
    """Write ``text`` to a temporary file beside ``path``, fsync it, read it back, and only if it
    is exactly ``text`` and the restore parser finds ``expect`` (Requests, skipped) in it put it
    at ``path``."""
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        try:
            data = _limited(Path(temporary))
        except _TooLarge:
            raise click.ClickException(
                f"The export would be {Path(temporary).stat().st_size / 1_000_000:.1f} MB; restore reads at most "
                f"{MAX_FILE // 1_000_000} MB: nothing was exported.") from None
        if data != text.encode("utf-8"):
            raise click.ClickException(f"{path} did not read back as the bytes written: nothing was exported.")
        try:
            requests, skipped = parse(data.decode("utf-8"))
            held = (len(requests), len(skipped))
        except (yaml.YAMLError, RecursionError, UnicodeDecodeError):
            held = None
        if held != expect:
            raise click.ClickException(
                f"{path} did not read back as the {sum(expect)} Request(s) written: nothing was exported.")
        if force:
            os.replace(temporary, path)
        else:
            os.link(temporary, path)  # FileExistsError if another write got there first
    finally:
        Path(temporary).unlink(missing_ok=True)


@dataclass(frozen=True)
class Rendered:
    """An export file, and what it holds."""

    text: str
    restored: list[str]
    """The name of each Request under ``requests:``."""
    skipped: list[str]
    """The label of each the Cycle skips, under ``skipped:``."""
    excluded: list[str]
    """The name of each left out, in document order."""

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.text.encode()).hexdigest()

    @property
    def count(self) -> int:
        return len(self.restored) + len(self.skipped)


def render(texts: list[str], *, stack: stacks.Stack, version: int, at: datetime,
           exclude: Collection[str] = ()) -> Rendered:
    """The export file of the Requests ``texts`` (JSON, as the document holds them) but those
    whose owner key (``config.request_key``: the name and the id) is in ``exclude``. One the
    Cycle skips, judged in the whole document as the Cycle reads it, goes under ``skipped:`` as
    written, with its reasons, never under ``requests:``; an entry with no name of its own
    (``7``) is never left out. Refused, naming the Request, if one would not read back as the
    same JSON value."""
    values = [json.loads(text) for text in texts]
    reasons = skip_reasons(values)
    out = {i for i, raw in enumerate(values)
           if isinstance(_name(raw), str) and request_key(raw["name"], raw.get("id")) in exclude}
    excluded = [values[i]["name"] for i in sorted(out)]
    kept = [i for i in range(len(texts)) if i not in out]
    lines = [
        "# AleRTX Requests export",
        f"# Stack: {stack.name}",
        f"# Account: {stack.account}",
        f"# Region: {stack.region}",
        f"# Requests version: {version}",
        f"# Exported at: {at.isoformat(timespec='seconds')}",
        "# Restore it onto a stack with no Requests: alertx restore <file>",
    ]
    skipped = [_skipped_label(values[i], i) for i in kept if reasons[i]]
    restored = [str(values[i]["name"]) for i in kept if not reasons[i]]
    if excluded:
        lines.append(f"# {len(excluded)} Request(s) left out of this export: {', '.join(map(repr, excluded))}")
    if skipped:
        lines.append(f"# {len(skipped)} Request(s) under `skipped:` are not restored.")
    sections: dict[str, list[str]] = {"requests": [], "skipped": []}
    for index in kept:
        text = texts[index]
        raw: Any = values[index]  # for its name, until the exact read
        try:
            raw = json.loads(text, parse_float=_json_number)
            if reasons[index]:
                section, entry = "skipped", {"request": raw, "reasons": _first_reasons(reasons[index])}
            else:
                section, entry = "requests", {k: v for k, v in raw.items() if k != "id"}
            dumped = yaml.dump([entry], Dumper=_Dumper, sort_keys=False)
            same = to_json(read(f"requests:\n{dumped}")[0], canonical=True) == to_json(entry, canonical=True)
        except (yaml.YAMLError, RecursionError, ValueError, ArithmeticError) as exc:
            raise click.ClickException(f"{_label(raw, index)} can't be written as YAML ({exc}): nothing was exported.") from exc
        if not same:
            raise click.ClickException(
                f"{_label(raw, index)} holds a value YAML can't write so that it reads back the same: nothing was exported."
            )
        sections[section].append(dumped.rstrip("\n"))
    lines.extend(["requests:", *sections["requests"]] if sections["requests"] else ["requests: []"])
    if sections["skipped"]:
        lines.extend(["skipped:", *sections["skipped"]])
    return Rendered("\n".join([*lines, ""]), restored, skipped, excluded)


MAX_REASONS = 5
"""The reasons written for each skipped entry, then a count of the rest: the file stays small."""


def _first_reasons(reasons: tuple[str, ...]) -> list[str]:
    if len(reasons) <= MAX_REASONS:
        return list(reasons)
    return [*reasons[:MAX_REASONS], f"… and {len(reasons) - MAX_REASONS} more"]


def _json_number(text: str) -> Decimal:
    try:
        return Decimal(text)
    except ArithmeticError:
        raise ValueError(f"the number {text[:40]} has an exponent too large to hold exactly") from None


def _skipped_label(raw: Any, index: int) -> str:
    name = raw.get("name") if isinstance(raw, dict) else None
    return f"Request {name!r}" if isinstance(name, str) else f"Request requests[{index}]"


def _label(raw: Any, index: int) -> str:
    name = raw.get("name") if isinstance(raw, dict) else None
    return f"Request requests[{index}] {name!r}" if isinstance(name, str) else f"Request requests[{index}]"


@click.command(name="export")
@stack_option
@click.argument("file", required=False, type=click.Path(dir_okay=False, path_type=Path))
@click.option("--force", is_flag=True, help="Overwrite the file if it exists.")
def export_command(stack: str | None, file: Path | None, force: bool) -> None:
    """Write every Request to a YAML file (default alertx-requests-<stack>-<date>.yaml)."""
    session = boto3.Session()
    found, alias = deployed(session, stack)
    path = file or default_path(found.name)
    document = invoke(session, found, alias, "ls", raw=True)
    if not isinstance(document.get("texts"), list):  # an earlier Lambda ignores raw: its numbers aren't exact
        raise click.ClickException("This stack's settings Lambda predates `alertx export`; run `alertx deploy` first.")
    done = export(document["texts"], stack=found, version=document["version"], path=path, force=force)
    for label in done.skipped:
        click.secho(f"WARNING: {label} is skipped by the Cycle: written under `skipped:`, not restored.", err=True)
    click.echo(f"Exported {counted(done.count)} (Requests version {done.version}) to {done.path}.")


def restorable(text: str) -> tuple[list[str], list[str]]:
    """Each Request of the export file ``text`` as the JSON text a restore sends, and the
    warnings for it (an ``id`` in the file, dropped); refused, every problem named, unless
    every Request is valid and the names are distinct."""
    try:
        requests, skipped = parse(text)
    except (yaml.YAMLError, RecursionError) as exc:
        raise Refused([f"The file is not an AleRTX export: {exc}"]) from None
    warnings = [f"{label} is not restored: the Cycle skipped it." for label in skipped]
    errors: list[str] = []
    texts: list[str] = []
    names: set[str] = set()
    for index, raw in enumerate(requests):
        try:
            sent = to_json(raw)
        except (ValueError, RecursionError) as exc:
            errors.append(f"requests[{index}]: {exc}")
            continue
        if isinstance(raw, dict) and "id" in raw:
            warnings.append(f"requests[{index}] {raw.get('name')!r} carries an id ({to_json(raw['id'])}): "
                            "ignored, a restore gives each Request a new one.")
            raw = {k: v for k, v in raw.items() if k != "id"}
            sent = to_json(raw)
        checked = validate_request(json.loads(sent))
        if isinstance(checked, list):
            errors.extend(f"requests[{index}]: {e}" for e in checked)
            continue
        if checked["name"] in names:
            errors.append(f"requests[{index}]: the name {checked['name']!r} is listed twice")
        names.add(checked["name"])
        texts.append(sent)
    if errors:
        raise Refused(errors)
    return texts, warnings


@click.command(name="restore")
@stack_option
@click.argument("file", type=click.Path(dir_okay=False, exists=True, path_type=Path))
@click.option("--yes", is_flag=True, help="Skip the confirmation prompts.")
@click.option("--op-id", type=click.UUID, help="Resend the restore with this ID, as an earlier one whose outcome was unknown asks.")
@click.option("--based-on", type=click.IntRange(min=0), help="With --op-id: the Requests version the earlier restore read.")
def restore_command(stack: str | None, file: Path, yes: bool, op_id: uuid.UUID | None, based_on: int | None) -> None:
    """Add every Request of an export file to a stack that has no Requests."""
    try:
        data = _limited(file)
    except OSError as exc:
        raise click.ClickException(f"Could not read {file}: {exc}") from exc
    except _TooLarge:
        raise Refused([f"{file} is over {MAX_FILE // 1_000_000} MB: no Requests document is that large."]) from None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise Refused([f"{file} is not UTF-8 text: {exc}"]) from None
    if based_on is not None and op_id is None:
        raise click.UsageError("--based-on resends an earlier restore: give its --op-id too.")
    if op_id is not None and based_on is None:  # without it, the Requests it wrote look like another's
        raise click.UsageError("--op-id resends an earlier restore: give its --based-on too.")
    texts, warnings = restorable(text)
    for warning in warnings:
        click.secho(f"WARNING: {warning}", err=True)
    requests = [json.loads(t) for t in texts]
    modes = {r["name"]: r.get("mode", "notify") for r in requests}
    session = boto3.Session()
    found, alias = deployed(session, stack)
    if based_on is None or not texts:  # a resend sends the basis it read: its Requests may be the ones listed now
        current = invoke(session, found, alias, "ls")
        if current["requests"]:
            raise Refused([
                f"The stack {found.name} already lists {len(current['requests'])} Request(s): "
                "restore works only onto a stack with no Requests.",
                "Remove them with `alertx request rm` first, or restore into a fresh stack.",
            ])
        based_on = current["version"]
    if not texts:  # an export of an empty stack: restored, it is one already
        click.echo(f"Nothing to restore: the file lists no Requests, and {found.name} lists none.")
        return
    click.echo(f"Restore {counted(len(texts))} to {found.name}:")
    for index, request in enumerate(requests):
        click.echo(f"  {summary(request, index)}")
    if not yes:
        click.confirm("Restore these Requests?", abort=True)
    sent = str(op_id or uuid.uuid4())
    answer = invoke(session, found, alias, "restore", sent, based_on=based_on, requests=texts)
    while "confirm_version" in answer:
        confirm_reuse(answer, modes, "the restored Request", yes=yes, can_prompt=questions.interactive())
        answer = invoke(session, found, alias, "restore", sent, based_on=based_on, requests=texts,
                        confirm_version=answer["confirm_version"])
    they = "It's" if len(texts) == 1 else "They're"
    click.echo(f"Restored {counted(len(texts))} (Requests version {answer['version']}): {', '.join(modes)}. "
               f"{they} searched from the next Cycle.")
    resend = f"Run the same command again with `--op-id {sent} --based-on {based_on}` to send it."
    warn_email(answer, resend)
