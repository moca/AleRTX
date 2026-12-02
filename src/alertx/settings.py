"""The settings Lambda: the CLI writer of the Requests document (``alertx.config_store``).

The admin's ``alertx`` CLI invokes it directly (``RequestResponse``) through its ``live``
alias, with the admin's own login; nothing of it listens on a network. The event is
``{"api": 1, "op": "add" | "ls" | "edit" | "rm" | "restore" | "lookup" | "receipt" | "status" | "release", "op_id": "<uuid>", ...}``: ``api`` the integer 1, and a fresh
UUID per op, which a resend repeats. The response is ``{"api": 1, "ok": true, ...}``; a
write response says whether its change email went out (``emailed``: true, false or ``"unknown"``,
and ``email_error`` if not true). A refusal (the validator's messages, a duplicate name, an
unreadable document, an op_id reused for another request, a document too large) is
``{"api": 1, "ok": false, "errors": [...]}``. A write that may have committed unseen is
``{"api": 1, "ok": false, "unknown": true, "op_id": "<uuid>", "error": "..."}``: a resend of
that op_id settles it. A write with ``"expect_committed": true`` (a resend whose checks the
CLI skipped on its receipt) is only ever answered from that receipt: if a later write (a
replaced document) has cleared it, it is refused, never written afresh. Anything else that went wrong, such as an unknown ``api``, is
``{"api": 1, "ok": false, "error": "..."}``. It never raises to Lambda.

``lookup`` reads Candidate facts, account AZ names and the regional family quota.
``status`` and ``release`` read the state and write no document (``alertx.holds``): ``release``
cancels a Hold through the engine's own Hold end, under the Lease
(docs/adr/0013-release-cancels-through-the-settings-lambda.md).

``restore`` (``based_on``, ``requests``) writes a whole list of Requests as one version, each
with that version as its new ``id``, only onto a document that lists no Requests; it is
validated here in full, and a name an earlier generation still holds with asks to confirm
(``confirm_version``) as ``add`` does. Like ``release`` and ``status``, it refuses a field it
doesn't know (``alertx.holds.known``).

The environment gives the stack name (``ALERTX_STACK``), the config table
(``ALERTX_CONFIG_TABLE``), the state table (``ALERTX_STATE_TABLE``), the alert topic (``ALERTX_TOPIC_ARN``)
and the stack tags (``ALERTX_EXTRA_TAGS``). The Probe frequency sets a release's Lease (``ALERTX_PROBE_FREQUENCY_MINUTES``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, TypeGuard

import boto3
from botocore.exceptions import ConnectionError as BotoConnectionError
from botocore.exceptions import ClientError, ConnectTimeoutError, EndpointConnectionError, HTTPClientError

from alertx import holds, status
from alertx.aws import CLIENT_CONFIG
from alertx.config import key_owner, request_key
from alertx.engine import REQUEST_LEASE
from alertx.timing import CALL_SECONDS, RETURN_SECONDS
from alertx.status import candidate_keys
from alertx.store import DynamoStateStore
from alertx.config_store import (
    CONFIG_KEY,
    SCHEMA,
    ConfigUnavailable,
    no_constant,
    requests_of,
    write_transaction,
)
from alertx.config_store import entries as _entries
from alertx.notifier import requests_changed
from alertx.validation import tag_budget_error, validate_request, zone_errors

REMOVAL_WINDOW = REQUEST_LEASE + timedelta(seconds=CALL_SECONDS)

API = 1
TRIES = 3
"""Maximum write attempts while settling uncertain replies or racing for the next version."""
RECENT_OPS = 50
"""How many of the latest writes the current item remembers by op_id, for resends."""
OWNER_METADATA_BYTES = 32 * 1024
TOO_LARGE = "the Requests document would exceed DynamoDB's 400 KB item limit"
UNSENT = (ConnectTimeoutError, EndpointConnectionError)
"""The transport errors of an HTTP attempt that sent nothing: no connection, or no endpoint
(botocore/httpsession.py); any other, such as a read timeout, may follow a committed write."""
EMAILED_KEY = "emailed"
"""``emailed#<op_id>#v<n>``: the item that records that the change email of op ``op_id``'s
commit of version ``n`` went out."""
EMAILED_DAYS = 30
"""How long an ``emailed#`` item lives (DynamoDB TTL on ``expires_at``): a resend after that
emails again."""


class Refused(Exception):
    """The op can't be done as asked: the reasons go back to the admin."""

    def __init__(self, *errors: str) -> None:
        super().__init__(*errors)
        self.errors = list(errors)


class ConfirmHold(Exception):
    """Reusing this name needs confirmation because earlier work remains active."""

    def __init__(self, version: int, holds: list[dict[str, str]], pending: list[str], recently_removed: dict[str, set[str]]) -> None:
        self.recently_removed = recently_removed
        self.version = version
        self.holds = holds
        self.pending = pending
        """Each name an earlier generation of still has pending work, in order."""


class Stale(Exception):
    """The current Requests version differs from the version the operator read."""

    def __init__(self, version: int) -> None:
        self.version = version


NOT_ON_RECORD = ("The earlier write is no longer on record (the document was replaced); "
                 "re-run without `--op-id` to {op} it again.")
"""The refusal of a resend that expected its receipt, which a later write cleared."""


class Unknown(Exception):
    """Whether op ``op_id`` committed can't be established: a resend of it settles that."""

    def __init__(self, op_id: str, error: str) -> None:
        super().__init__(error)
        self.op_id = op_id


def handler(event: Any, context: Any, now: datetime | None = None) -> dict[str, Any]:
    """``now`` is a test seam, as the Cycle handler's is."""
    # The invocation's own end, from its start: a release's work and its handoff fit in it.
    remaining = context.get_remaining_time_in_millis() / 1000 if context is not None else TIMEOUT_SECONDS
    deadline = time.monotonic() + remaining - RETURN_SECONDS
    if not isinstance(event, dict):
        return {"api": API, "ok": False, "error": "the event must be a JSON object"}
    try:
        return {"api": API, "ok": True, **_handle(event, lambda: now or datetime.now(UTC), deadline)}
    except ConfirmHold as prompt:
        reply = {"api": API, "ok": False, "confirm_version": prompt.version, "holds": prompt.holds,
                 "pending": bool(prompt.pending), "pending_names": prompt.pending}
        if prompt.recently_removed:
            reply.update(recently_removed=list(prompt.recently_removed), window_minutes=REMOVAL_WINDOW.total_seconds() / 60,
                         removed_modes={name: sorted(modes) for name, modes in prompt.recently_removed.items()})
        return reply
    except Stale as stale:
        return {"api": API, "ok": False, "stale": True, "version": stale.version}
    except (Refused, holds.Refused, status.Refused) as refused:
        return {"api": API, "ok": False, "errors": refused.errors}
    except Unknown as unknown:
        return {"api": API, "ok": False, "unknown": True, "op_id": unknown.op_id, "error": str(unknown)}
    except Exception as exc:  # the CLI reports it; a raise would only say "Unhandled"
        print(json.dumps({"settings_error": {"op": str(event.get("op")), "error": repr(exc)}}))
        return {"api": API, "ok": False, "error": str(exc) or repr(exc)}


def _handle(event: dict[str, Any], clock: Callable[[], datetime], deadline: float) -> dict[str, Any]:
    if type(event.get("api")) is not int or event["api"] != API:  # True == 1, but isn't api 1
        raise ValueError(
            f"this settings Lambda speaks api {API}, not {event.get('api')}: "
            "upgrade alertx or re-run `alertx deploy`"
        )
    op = event.get("op")
    if op not in ("ls", "lookup", "receipt", *_STATE_OPERATIONS) and (not isinstance(op, str) or op not in _OPERATIONS):
        raise ValueError(f"unknown op {op!r}")
    op_id = event.get("op_id")
    if not _is_uuid(op_id):
        raise ValueError(f"op_id must be a UUID, not {op_id!r}")
    if op == "lookup":
        holds.known(event, "lookup", "instance_type", "region", "like", "references")
        return status.lookup(holds._aws(), event)
    dynamodb = boto3.client("dynamodb", config=CLIENT_CONFIG if op in _OPERATIONS else None)
    table = os.environ["ALERTX_CONFIG_TABLE"]
    if op == "receipt":
        holds.known(event, "receipt", "based_on", "edit_name")
        if "edit_name" in event:
            return _edit_receipt(dynamodb, table, op_id, event.get("based_on"), event["edit_name"])
        return {"committed": _has_receipt(dynamodb, table, op_id, event.get("based_on"))}
    if op == "ls":
        item = _current(dynamodb, table)
        version, requests = _read(item)
        if "version" in event and version != event["version"]:
            previous = event["version"]
            if type(previous) is not int or previous <= 0 or (item := _history(dynamodb, table, previous)) is None:
                raise Refused("That Requests version is unavailable.")
            version, requests = _read(item)
        if event.get("raw") is True:  # each Request's text as written, numbers exact
            return {"version": version, "texts": _entries(item)}
        return {"version": version, "requests": requests}
    if op in _STATE_OPERATIONS:
        # Read on the Cycle's transport, as the Holds are: no call starts without time for it.
        reader = holds.Admitted(boto3.client("dynamodb", config=CLIENT_CONFIG), deadline)
        try:
            return _STATE_OPERATIONS[op](dynamodb, _document(reader, table, clock()), event, clock(), deadline)
        except holds.OutOfTime as exc:
            raise RuntimeError(holds.OUT_OF_TIME[op]) from exc
    if op == "restore":  # strict, as release and status are: a later CLI's field is never ignored
        holds.known(event, "restore", "based_on", "requests", "confirm_version")
    return _write(dynamodb, table, op_id, event, clock)


def _write(dynamodb: Any, table: str, op_id: str, event: dict[str, Any], clock: Callable[[], datetime]) -> dict[str, Any]:
    """Commit a settings change once per op_id, then deliver its change email."""
    unsettled: list[int] = []
    try:
        receipt = _commit(dynamodb, table, op_id, event, unsettled, clock)
    except Exception as exc:  # a refusal too: the name a lost write added is "already" there
        if not unsettled or isinstance(exc, Unknown):
            raise
        raise Unknown(op_id, f"{_lost(unsettled)}: {exc}") from exc
    return _emailed(dynamodb, table, op_id, receipt)


def _lost(unsettled: list[int]) -> str:
    versions = ", ".join(f"v{v}" for v in sorted(set(unsettled)))  # each retry of one version too
    return f"a write's reply was lost, and whether it committed Requests version {versions} is unknown"


def _commit(dynamodb: Any, table: str, op_id: str, event: dict[str, Any], unsettled: list[int],
            clock: Callable[[], datetime]) -> dict[str, Any]:
    """The receipt of the settings change identified by ``op_id``, by this invocation or an
    earlier one. Each version an attempt may have committed unseen goes in ``unsettled``."""
    op = event["op"]
    operation = _OPERATIONS[op]
    expected = event.get("expect_committed") is True
    digest = _digest(op, operation.payload({k: v for k, v in event.items() if k != "expect_committed"}))
    raced, unreached = False, None
    tried = _attempts(dynamodb)
    # A versioned write can lose its last attempt. Re-read once to settle its receipt
    # or report the winning version through the same based_on check.
    reads = TRIES + 1 if operation.versioned else TRIES
    for attempt in range(reads):
        try:
            item = _current(dynamodb, table)
            version, requests = _read(item)  # fail closed, even for a resend
            recent = _recent(item)
            if (committed := _committed(recent, op_id, digest)) is not None:
                return committed  # by an earlier invocation, or by this one, whose reply was lost
            if operation.versioned and (type(event.get("based_on")) is not int or version != event["based_on"]):
                based_on = event.get("based_on")
                if type(based_on) is int and 0 <= based_on < version:
                    written = _history(dynamodb, table, based_on + 1)
                    if (committed := _committed(_recent(written), op_id, digest)) is not None:
                        return committed
                    if written is not None:
                        unsettled.clear()
                raise Stale(version)
            if expected:
                # A resend whose checks the CLI skipped on its receipt: never a fresh write.
                raise Refused(NOT_ON_RECORD.format(op=op))
            if attempt == TRIES:
                break
            entries = _entries(item)
            changed = operation.transform(entries, event, version + 1)
            doc = _appended('{"requests": [', changed)
            try:  # as the Cycle will read it
                requests_of({"schema": {"N": str(SCHEMA)}, "doc": {"S": doc}})
            except ConfigUnavailable as exc:
                raise Refused(
                    f"The new Requests document would not be readable by the Cycle ({exc.reason}).",
                    "Nothing was written.",
                ) from exc
            removed = _owner_lists(item, "removed")
            retained = _owner_lists(item, "removed_keys")
            removed_at = _removal_times(item)
            flags = _owner_lists(item, "removal_flags")
            context = _WriteContext(dynamodb, event, entries, version, removed, retained, removed_at, flags, clock)
            name, activity = operation.details(context)
            receipt = {"version": version + 1, "digest": digest, "op": op, "name": name,
                       "requests": len(changed), "before": len(requests), **activity}
            _trim_owner_metadata(context)
            if op == "rm":
                owner, _ = context.entry()
                if owner in removed_at:
                    removed_at[owner] = clock().isoformat()  # after any state reads needed to trim
            recent = dict(list(recent.items())[-(RECENT_OPS - 1):]) | {op_id: receipt}
            extra = {"recent_ops": {"S": json.dumps(recent)}}
            if removed:
                extra["removed"] = {"S": json.dumps(removed)}
            if removed_at:
                extra["removed_at"] = {"S": json.dumps(removed_at)}
            if flags:
                extra["removal_flags"] = {"S": json.dumps(flags)}
            if retained:
                extra["removed_keys"] = {"S": json.dumps(retained)}
            tried.clear()
            try:
                dynamodb.transact_write_items(
                    **write_transaction(table, doc, current=version, at=datetime.now(UTC), extra=extra)
                )
            except dynamodb.exceptions.TransactionCanceledException as exc:
                _check_conflict(exc, version)
                raced = True
                continue  # another writer took this version, or this write did: read, check again
            except dynamodb.exceptions.ClientError as exc:
                if _too_large(exc.response["Error"]):
                    raise Refused(TOO_LARGE) from exc
                raise
            except (BotoConnectionError, HTTPClientError) as exc:
                if not _maybe_sent(exc, tried):
                    unreached = exc
                    continue
                # Sent, maybe, and no reply: the history item the same transaction writes tells.
                unsettled.append(version + 1)
                if (written := _history(dynamodb, table, version + 1)) is not None:
                    if (committed := _committed(_recent(written), op_id, digest)) is not None:
                        return committed
                    unsettled.pop()  # another writer's
                    raced = True
                continue
            return receipt
        except ClientError as exc:
            if not _throttled(exc):
                raise
            if attempt >= TRIES - 1:
                if unsettled:
                    raise Unknown(op_id, _lost(unsettled)) from exc
                raise Refused("DynamoDB throttled the request.", "Nothing was written. Try again.") from exc
            # Retry from the consistent config read, including a new removal timestamp.
    if unsettled:  # it may yet land: a read now can't say it won't
        raise Unknown(op_id, _lost(unsettled))
    if unreached is not None and not raced:
        raise RuntimeError(f"could not reach DynamoDB: {type(unreached).__name__} ({unreached})")
    raise RuntimeError(f"the Requests document changed {TRIES} times during {op}: try again")


def _throttled(exc: ClientError) -> bool:
    return exc.response["Error"]["Code"] in {
        "ThrottlingException", "ProvisionedThroughputExceededException", "RequestLimitExceeded",
    }


def _trim_owner_metadata(ctx: _WriteContext) -> None:
    removed = ctx.removed
    metadata = (ctx.removed_at, ctx.flags, ctx.retained)
    total = sum(len(json.dumps(field)) for field in (removed, *metadata) if field)
    if len(removed) <= RECENT_OPS and total <= OWNER_METADATA_BYTES:
        return
    known = {owner for owners in removed.values() for owner in owners}
    for field in (ctx.removed_at, ctx.flags):
        for owner in field.keys() - known:
            total -= len(json.dumps({owner: field.pop(owner)}))
    now = ctx.clock()

    expired = {owner: set(ctx.retained.get(owner, [])) for owner in known
               if "idle" in ctx.flags.get(owner, []) and not _recent_removal(ctx.removed_at.get(owner), now)}
    if expired:
        store = DynamoStateStore(ctx.dynamodb, os.environ["ALERTX_STATE_TABLE"])
        for owner, (_, states, lease) in store.peek_activities(expired).items():
            if (lease is not None and now < lease) or any(state.has_pending_work for state in states.values()):
                ctx.flags[owner].remove("idle")
        total = sum(len(json.dumps(field)) for field in (removed, *metadata) if field)

    def priority(entry: tuple[str, str]) -> int:
        _, owner = entry
        if "idle" not in ctx.flags.get(owner, []):
            return 2  # Includes older records with unknown activity.
        return int(_recent_removal(ctx.removed_at.get(owner), now))

    # Stable within each priority: oldest names first, then their oldest generations.
    entries = [(name, owner) for name, owners in removed.items() for owner in owners]
    for name, owner in sorted(entries, key=priority):
        if len(removed) <= RECENT_OPS and total <= OWNER_METADATA_BYTES:
            return
        owners = removed[name]
        if len(owners) == 1:
            total -= len(json.dumps({name: removed.pop(name)}))
        else:
            owners.remove(owner)
            total -= len(json.dumps(owner)) + 2  # list entry and separator
        # The two braces of a singleton cost the same as a dict entry's separator.
        for field in metadata:
            if owner in field:
                total -= len(json.dumps({owner: field.pop(owner)}))
    for owner in list(ctx.retained):  # detached Candidate keys of still-configured owners
        if total <= OWNER_METADATA_BYTES:
            break
        total -= len(json.dumps({owner: ctx.retained.pop(owner)}))


def _removal_times(item: dict[str, Any] | None) -> dict[str, str]:
    if not item or "removed_at" not in item:
        return {}
    logger = logging.getLogger(__name__)
    try:
        values = json.loads(item["removed_at"]["S"])
        if not isinstance(values, dict):
            raise ValueError("expected an object")
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        logger.warning("settings_removed_at_unreadable: %s", exc)
        return {}
    times = {}
    for owner, value in values.items():
        try:
            if datetime.fromisoformat(value).tzinfo is None:
                raise ValueError("timestamp needs a time zone")
        except (ValueError, TypeError) as exc:
            logger.warning("settings_removed_at_unreadable: %s: %s", owner, exc)
            continue
        times[owner] = value
    return times


def _owner_lists(item: dict[str, Any] | None, field: str) -> dict[str, list[str]]:
    if item is None or field not in item:
        return {}
    try:
        value = json.loads(item[field]["S"])
        if not isinstance(value, dict):
            raise ValueError("expected an object")
        groups = {}
        for name, keys in value.items():
            if field == "removed" and isinstance(keys, str):  # previous single-owner format
                keys = [keys]
            if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
                raise ValueError("expected a list of keys")
            if field == "removed" and any(not re.fullmatch(re.escape(name) + r"(?:~[1-9][0-9]*)?", k) for k in keys):
                raise ValueError("invalid removed owner")
            if field == "removed_keys" and any(key_owner(k) != name for k in keys):
                raise ValueError("invalid retained Candidate")
            if keys or field != "removed":
                groups[name] = keys
        return groups
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        logging.getLogger(__name__).warning("settings_%s_unreadable: %s", field, exc)
        return {}


def _activity(dynamodb: Any, owner: str, candidates: Any, retained: Iterable[str], now: datetime, op: str) -> dict[str, Any]:
    store = DynamoStateStore(dynamodb, os.environ["ALERTX_STATE_TABLE"])
    keys = candidate_keys(owner, candidates).union(retained)
    shared, states, lease_until = store.peek_activity(owner, keys)
    holds = []
    active_keys = set()
    # A Cycle holding the list Lease can still write the Candidate's intent after rm (ADR 0008).
    # Once the Lease ends, Recovery can settle the Candidate without clearing in_flight.
    live_lease = lease_until is not None and now < lease_until
    trust_in_flight = live_lease or op in ("edit", "rm")
    lease_blocks = live_lease and not shared.finished and op != "edit"
    in_flight = shared.in_flight if trust_in_flight else None
    pending = in_flight is not None or lease_blocks
    if in_flight and key_owner(in_flight.candidate) == owner:
        active_keys.add(in_flight.candidate)
    for key, state in sorted(states.items()):
        if state.has_pending_work:
            active_keys.add(key)
        pending |= bool(state.probe_intent or state.pending_release or state.pending_alerts)
        if hold := state.hold:
            holds.append({"reservation": hold.reservation_id,
                          "end": hold.end_date.isoformat() if hold.end_date else "released (open-ended)"})
    return {"holds": holds, "pending": pending, "active_keys": sorted(active_keys),
            "finished": shared.finished, "reservation": shared.reservation_id}


def _named_entry(entries: list[str], name: Any) -> tuple[int, dict[str, Any]]:
    matches = [(i, r) for i, text in enumerate(entries) if isinstance(r := json.loads(text), dict)
               and r.get("name") == name]
    if not isinstance(name, str) or len(matches) != 1:
        raise Refused(f"Expected one Request named {name!r}, found {len(matches)}.")
    return matches[0]


def _add_entry(entries: list[str], event: dict[str, Any], version: int) -> list[str]:
    added = _addable(event.get("request"), [json.loads(text) for text in entries])
    return [*entries, json.dumps(added | {"id": version})]


def _restore_entries(entries: list[str], event: dict[str, Any], version: int) -> list[str]:
    if entries:
        raise Refused(
            f"The stack already lists {len(entries)} Request(s): restore works only onto a stack with no Requests.",
            "Remove them with `alertx request rm` first, or restore into a fresh stack.",
        )
    raw = event.get("requests")
    if not isinstance(raw, list) or not raw or not all(isinstance(t, str) for t in raw):
        raise Refused("A restore needs a non-empty list of Requests, each its JSON text.")
    restored: list[dict[str, Any]] = []
    texts: list[str] = []
    for index, text in enumerate(raw):
        try:
            request = json.loads(text, parse_constant=no_constant)
        except (ValueError, RecursionError) as exc:
            raise Refused(f"requests[{index}]: not a JSON object: {exc}") from None
        if isinstance(request, dict) and "id" in request:
            raise Refused(f"requests[{index}]: Request {request.get('name')!r} carries an id: "
                          "a restore gives each Request a new one")
        try:
            restored.append(_addable(request, restored))
        except Refused as refused:
            raise Refused(*(f"requests[{index}]: {e}" for e in refused.errors)) from None
        texts.append(_with_id(text, version))  # its own text: decoding it again could change a number
    return texts


def _with_id(text: str, version: int) -> str:
    """The JSON text of a non-empty object ``text`` with the member ``"id": version`` added last."""
    body = text.strip()
    return f'{body[:-1].rstrip()}, "id": {version}}}'


def _remove_entry(entries: list[str], event: dict[str, Any], version: int) -> list[str]:
    index, _ = _named_entry(entries, event.get("name"))
    return entries[:index] + entries[index + 1:]


def _edit_entry(entries: list[str], event: dict[str, Any], version: int) -> list[str]:
    name, raw = event.get("name"), event.get("request")
    index, previous = _named_entry(entries, name)
    if not isinstance(raw, dict) or raw.get("name") != name:
        raise Refused("An edit must keep the Request name.")
    if "id" in raw:
        raise Refused("An edit must keep the Request identity.")
    if "id" in previous:
        raw = raw | {"id": previous["id"]}
    checked = _addable(raw, [])
    if checked == previous:
        raise Refused("The edit changes nothing.")
    return [*entries[:index], json.dumps(checked), *entries[index + 1:]]


@dataclass
class _WriteContext:
    dynamodb: Any
    event: dict[str, Any]
    entries: list[str]
    version: int
    removed: dict[str, list[str]]
    retained: dict[str, list[str]]
    removed_at: dict[str, str]
    flags: dict[str, list[str]]
    clock: Callable[[], datetime]

    def entry(self) -> tuple[str, dict[str, Any]]:
        _, entry = _named_entry(self.entries, self.event["name"])
        return request_key(entry["name"], entry.get("id")), entry

    def activity(self, name: str, owner: str, candidates: Any) -> dict[str, Any]:
        try:
            return _activity(self.dynamodb, owner, candidates, self.retained.get(owner, []), self.clock(), self.event["op"])
        except Exception as exc:
            if isinstance(exc, ClientError) and _throttled(exc):
                raise
            verb = "removed" if self.event["op"] == "rm" else "changed"
            raise Refused(f"Couldn't read Request {name}'s state ({exc}); nothing was {verb}. Try again.") from exc


def _recent_removal(timestamp: str | None, now: datetime) -> bool:
    return timestamp is not None and now - datetime.fromisoformat(timestamp) < REMOVAL_WINDOW


def _reuse(ctx: _WriteContext, names: list[str]) -> None:
    """Confirm reuse after a recent removal or while an earlier search has visible activity."""
    holds: list[dict[str, str]] = []
    pending: list[str] = []
    recently_removed: dict[str, set[str]] = {}
    live: dict[str, list[str]] = {}
    for name in names:
        for owner in ctx.removed.get(name, []):
            activity = ctx.activity(name, owner, [])
            removed_at = ctx.removed_at.get(owner)
            recent = _recent_removal(removed_at, ctx.clock())
            if recent:
                modes = set(ctx.flags.get(owner, [])) & {"notify", "hold"}
                recently_removed.setdefault(name, set()).update(modes or {"notify", "hold"})
            if recent or activity["holds"] or activity["pending"]:
                live.setdefault(name, []).append(owner)
                holds.extend({**h, "name": name} for h in activity["holds"])
                if activity["pending"] and name not in pending:
                    pending.append(name)
                if not recent:
                    ctx.retained[owner] = activity["active_keys"]
            else:
                ctx.flags.pop(owner, None)
                ctx.removed_at.pop(owner, None)
                ctx.retained.pop(owner, None)
    if live and ctx.event.get("confirm_version") != ctx.version:
        raise ConfirmHold(ctx.version, holds, pending, recently_removed)
    for name in names:
        if name in live:
            ctx.removed[name] = live[name]
        else:
            ctx.removed.pop(name, None)


def _add_details(ctx: _WriteContext) -> tuple[str, dict[str, Any]]:
    name = ctx.event["request"]["name"]
    _reuse(ctx, [name])
    return name, {}


def _restore_details(ctx: _WriteContext) -> tuple[str | None, dict[str, Any]]:
    names = [json.loads(text)["name"] for text in ctx.event["requests"]]  # valid: transformed first
    _reuse(ctx, names)
    return None, {"restored": len(names)}  # no one Request's name: the email counts them


def _remove_details(ctx: _WriteContext) -> tuple[str, dict[str, Any]]:
    owner, entry = ctx.entry()
    name = entry["name"]
    activity = ctx.activity(name, owner, entry.get("candidates"))
    owners = ctx.removed.pop(name, [])
    if owner not in owners:
        owners.append(owner)
    ctx.removed[name] = owners
    mode = entry.get("mode")
    ctx.flags[owner] = [mode] if mode in ("notify", "hold") else []
    if not activity["holds"] and not activity["pending"]:
        ctx.flags[owner].append("idle")
    ctx.removed_at[owner] = ctx.clock().isoformat()
    # A Cycle may still claim any Candidate it read before rm.
    ctx.retained[owner] = sorted(candidate_keys(owner, entry.get("candidates")).union(activity["active_keys"]))
    return name, {k: activity[k] for k in ("holds", "pending")}


def _edit_details(ctx: _WriteContext) -> tuple[str, dict[str, Any]]:
    owner, entry = ctx.entry()
    activity = ctx.activity(entry["name"], owner, entry.get("candidates"))
    previous_keys = candidate_keys(owner, entry.get("candidates"))
    current_keys = candidate_keys(owner, ctx.event["request"].get("candidates"))
    detached = set(activity.pop("active_keys")) - current_keys
    activity["removed_work"] = bool(previous_keys.intersection(detached))
    if detached:
        ctx.retained[owner] = sorted(detached)
    else:
        ctx.retained.pop(owner, None)
    return entry["name"], activity


@dataclass(frozen=True)
class _Operation:
    transform: Callable[[list[str], dict[str, Any], int], list[str]]
    details: Callable[[_WriteContext], tuple[str | None, dict[str, Any]]]
    versioned: bool
    op: str

    def payload(self, event: dict[str, Any]) -> Any:
        if self.op == "restore":  # confirm_version only answers a prompt: a resend may carry it or not
            return {k: v for k, v in event.items() if k not in ("api", "op_id", "confirm_version")}
        if self.versioned:  # edit and rm: as before restore, so their earlier receipts still match
            return {k: v for k, v in event.items() if k not in ("api", "op_id")}
        return event.get("request")  # retain compatibility with earlier add receipts


_OPERATIONS = {
    "add": _Operation(_add_entry, _add_details, versioned=False, op="add"),
    "edit": _Operation(_edit_entry, _edit_details, versioned=True, op="edit"),
    "rm": _Operation(_remove_entry, _remove_details, versioned=True, op="rm"),
    "restore": _Operation(_restore_entries, _restore_details, versioned=True, op="restore"),
}


def _recent(item: dict[str, Any] | None) -> dict[str, Any]:
    """The receipts of the current document item ``item``, by op_id."""
    recent: dict[str, Any] = json.loads(item["recent_ops"]["S"]) if item and "recent_ops" in item else {}
    return recent


def _edit_receipt(dynamodb: Any, table: str, op_id: str, base: Any, name: Any) -> dict[str, Any]:
    """The edit's immutable version holds its original Request with the generation ID added.
    Check the receipt's digest before returning the payload to the CLI for replay."""
    current = _recent(_current(dynamodb, table)).get(op_id)
    if base is None:
        if current is None:
            return {"committed": False}
        base = current["version"] - 1
    if type(base) is not int or base < 1:
        raise Refused("An edit receipt needs its original version.")
    written = _history(dynamodb, table, base + 1)
    recent = _recent(written)
    receipt = recent.get(op_id)
    if receipt and receipt["version"] == base + 1:
        if receipt.get("op") != "edit" or receipt.get("name") != name:
            raise Refused("op_id reused for a different request")
        _, request = _named_entry(_entries(written), name)
        request.pop("id", None)
        payload = {"op": "edit", "based_on": base, "name": name, "request": request}
        _committed(recent, op_id, _digest("edit", payload))
        return {"committed": True, "based_on": base, "request": request}
    if receipt or current:
        raise Refused("op_id reused for a different request")
    return {"committed": False}


def _has_receipt(dynamodb: Any, table: str, op_id: str, based_on: Any) -> bool:
    """Whether a write committed with ``op_id``: a resend, not a fresh op. Its receipt is in
    the current item's, or, for an edit or rm read at ``based_on``, the next version's."""
    if op_id in _recent(_current(dynamodb, table)):
        return True
    return type(based_on) is int and based_on >= 0 and op_id in _recent(_history(dynamodb, table, based_on + 1))


def _committed(recent: dict[str, Any], op_id: str, digest: str) -> dict[str, Any] | None:
    """The receipt in ``recent`` of op ``op_id``, if it committed; refused if it answered another request."""
    if op_id not in recent:
        return None
    if recent[op_id].get("digest") != digest:
        raise Refused("op_id reused for a different request")
    receipt: dict[str, Any] = recent[op_id]
    return receipt


def _attempts(client: Any) -> list[Exception]:
    """The list that the error of each failed HTTP attempt of ``client``'s calls goes into, as
    the SDK decides whether to retry it."""
    errors: list[Exception] = []

    def record(caught_exception: Exception | None = None, **_: Any) -> None:
        if caught_exception is not None:
            errors.append(caught_exception)

    client.meta.events.register("needs-retry", record)
    return errors


def _maybe_sent(exc: Exception, tried: list[Exception]) -> bool:
    """An HTTP attempt of the call that failed with ``exc`` may have reached AWS unanswered:
    its last, or one it retried (``tried``), as a lost reply may precede a retry that can't
    connect, or a refusal."""
    return any(
        isinstance(e, (BotoConnectionError, HTTPClientError)) and not isinstance(e, UNSENT) for e in [exc, *tried]
    )


def _history(dynamodb: Any, table: str, version: int) -> dict[str, Any] | None:
    """The history item of ``version``, if any, read consistently: immutable, it keeps the
    receipts its write added, though a later write cleared the current item's."""
    item: dict[str, Any] | None = dynamodb.get_item(
        TableName=table, Key={"pk": {"S": f"{CONFIG_KEY}#v{version}"}}, ConsistentRead=True
    ).get("Item")
    return item


def _check_conflict(exc: Any, version: int) -> None:
    """Return if the cancelled write ``exc`` lost the race for version ``version + 1`` (each
    failed Put's reason is ConditionalCheckFailed); raise anything else."""
    reasons = [r.get("Code") for r in exc.response.get("CancellationReasons", [])]
    if any(_too_large(r) for r in exc.response.get("CancellationReasons", [])):
        raise Refused(TOO_LARGE) from exc
    if reasons == ["None", "ConditionalCheckFailed"]:  # the current item passed, the history didn't
        current = "missing" if version == 0 else f"at version {version}"
        raise Refused(
            f"The current Requests document is {current}, but its history already has version {version + 1}.",
            "Nothing was written. Restore the latest version from the history first (docs/configuration.md).",
        ) from exc
    if "ConditionalCheckFailed" not in reasons or any(r not in ("None", "ConditionalCheckFailed") for r in reasons):
        raise RuntimeError(
            f"the write was cancelled ({', '.join(map(str, reasons)) or 'no reasons'}): nothing was written; try again"
        ) from exc


def _too_large(error: dict[str, Any]) -> bool:
    """``error`` (an error or a cancellation reason) is DynamoDB's item size limit."""
    return error.get("Code") in ("ValidationException", "ValidationError") and "size" in str(error.get("Message"))


def _is_uuid(value: Any) -> TypeGuard[str]:
    try:
        return isinstance(value, str) and bool(uuid.UUID(value))
    except ValueError:
        return False


def _digest(op: str, request: Any) -> str:
    """What a receipt remembers of the op it answered, to tell a resend from a reused op_id."""
    canonical = json.dumps({"op": op, "request": request}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _current(dynamodb: Any, table: str) -> dict[str, Any] | None:
    """The current document item, if any, read consistently."""
    item: dict[str, Any] | None = dynamodb.get_item(
        TableName=table, Key={"pk": {"S": CONFIG_KEY}}, ConsistentRead=True
    ).get("Item")
    return item


def _read(item: dict[str, Any] | None) -> tuple[int, list[Any]]:
    """The current document item's version (0: none written yet) and Requests."""
    if item is None:
        return 0, []
    try:
        return int(item["version"]["N"]), requests_of(item)
    except ConfigUnavailable as exc:  # fail closed: never write over a document no Cycle can read
        raise Refused(
            f"The Requests document can't be read ({exc.reason}).",
            "Nothing was written. Restore a good version from its history first.",
        ) from exc


def _appended(prefix: str, entries: list[str]) -> str:
    """Assemble the new document without re-encoding any entry."""
    return prefix + ", ".join(entries) + "]}"


def _tag_budget_errors(request: dict[str, Any]) -> list[str]:
    """Each Candidate of the valid ``request`` whose Create would carry more tags than EC2
    allows, with the stack's ``extra_tags`` (``ALERTX_EXTRA_TAGS``, as JSON). A Notify Probe
    carries no Request tags: AleRTX's own and the stack's alone."""
    extra = json.loads(os.environ.get("ALERTX_EXTRA_TAGS") or "{}")
    own = request.get("tags") or {} if request["mode"] == "hold" else {}
    found = (
        tag_budget_error(request["name"], c["instance_type"], c["region"], extra, own,
                         c.get("tags", {}) if request["mode"] == "hold" else {})
        for c in request["candidates"]
    )
    return [error for error in found if error]


def _addable(raw: Any, requests: list[Any]) -> dict[str, Any]:
    """The Request ``raw``, if it is valid and its name is not in ``requests``."""
    validated = validate_request(raw)
    if isinstance(validated, list):
        raise Refused(*validated)
    if errors := zone_errors(validated):  # this runtime is the Cycle's
        raise Refused(*errors)
    if errors := _tag_budget_errors(validated):
        raise Refused(*errors)
    name = validated["name"]
    if any(isinstance(r, dict) and r.get("name") == name for r in requests):
        raise Refused(f"Request {name!r} already exists: pick another name")
    return validated


def _emailed(dynamodb: Any, table: str, op_id: str, receipt: dict[str, Any]) -> dict[str, Any]:
    """The answer to the committed op ``op_id``, once its change email is out: sent now,
    unless its ``emailed#<op_id>#v<n>`` item says it went out before. A failed email doesn't undo
    the write; the answer says so, and a resend tries again."""
    answer = {k: receipt[k] for k in ("version", "holds", "pending", "finished", "reservation", "removed_work") if k in receipt}
    key = {"pk": {"S": f"{EMAILED_KEY}#{op_id}#v{receipt['version']}"}}
    for attempt in range(2):
        try:
            if dynamodb.get_item(TableName=table, Key=key, ConsistentRead=True).get("Item"):
                return answer | {"emailed": True}
            break
        except Exception as exc:
            print(json.dumps({"settings_emailed_unread": {"op_id": op_id, "error": repr(exc)}}))
            if attempt:  # unknown: sending it again could email it twice
                return answer | {"emailed": "unknown", "email_error": (
                    f"whether the change email went out couldn't be read ({exc}), so it wasn't sent again: "
                    "a resend of this op settles it"
                )}
    sns = boto3.client("sns")
    tried = _attempts(sns)
    try:
        requests_changed(
            sns, os.environ["ALERTX_TOPIC_ARN"], os.environ["ALERTX_STACK"],
            op=receipt.get("op", "add"), name=receipt["name"], restored=receipt.get("restored"),
            version=receipt["version"],
            before=receipt.get("before", receipt["requests"] - 1), after=receipt["requests"],
        )
    except Exception as exc:
        print(json.dumps({"settings_email_failed": {"version": receipt["version"], "error": repr(exc)}}))
        if _maybe_sent(exc, tried):
            return answer | {"emailed": "unknown", "email_error": (  # SNS may have taken it
                f"whether the change email went out is unknown ({exc}): a resend of this op sends it, perhaps again"
            )}
        return answer | {"emailed": False, "email_error": str(exc) or repr(exc)}
    try:
        dynamodb.put_item(
            TableName=table,
            Item={**key, "expires_at": {"N": str(int(time.time()) + EMAILED_DAYS * 86400)}},
            ConditionExpression="attribute_not_exists(pk)",
        )
    except Exception as exc:  # sent, but unrecorded: a resend sends it again
        print(json.dumps({"settings_emailed_unrecorded": {"op_id": op_id, "error": repr(exc)}}))
    return answer | {"emailed": True}


TIMEOUT_SECONDS = 30.0
"""The settings Lambda's timeout (terraform/settings.tf), shorter than any Lease
(``alertx.engine._lease``): the time an invocation without a context has."""


def _document(dynamodb: Any, table: str, now: datetime) -> holds.Document:
    """The Requests document as the state ops read it: an unreadable one never stops them,
    nor a failed read: the state's index still finds the known Holds."""
    try:
        item = _current(dynamodb, table)
    except holds.OutOfTime:
        raise
    except Exception as exc:
        print(json.dumps({"settings_document_unread": {"error": repr(exc)}}))
        return holds.Document(None, "unavailable", {}, {})
    unread = "missing" if item is None else None
    try:
        requests: list[Any] | None = _read(item)[1] if item is not None else None
    except Refused:
        requests, unread = None, "unavailable"
    removed = _owner_lists(item, "removed")
    flags = _owner_lists(item, "removal_flags")
    timestamps = _removal_times(item)
    for name, owners in removed.items():
        removed[name] = [owner for owner in owners if "idle" not in flags.get(owner, [])
                         or _recent_removal(timestamps.get(owner), now)]
    return holds.Document(requests, unread, removed, _owner_lists(item, "removed_keys"))


_STATE_OPERATIONS: dict[str, Callable[[Any, holds.Document, dict[str, Any], datetime, float], dict[str, Any]]] = {
    "release": holds.release,
    "status": holds.status,
}
