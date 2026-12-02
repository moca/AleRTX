"""``alertx request``: add and list Requests through the stack's settings Lambda.

The CLI invokes the Lambda's live alias with the admin's own login (``RequestResponse``), in
the stack's account only; it never writes the config table itself. It checks a Request with
the same validator first, for fast feedback; the Lambda's check, with the Cycle's time zone
database, is the one that counts.
Exit 2: the settings Lambda (or the CLI's own check) refused, with the reasons: an invalid
Request, a name already used, a document it can't read, or a lookup input (a type with no
offering, a reservation it can't copy). Exit 1: anything else went wrong,
or whether an add was saved is unknown: the same command with its ``--op-id`` settles that.
"""

import json
import re
import shlex
import uuid
from typing import Any
from zoneinfo import available_timezones

import boto3
import click
from botocore.exceptions import BotoCoreError, ClientError

from alertx.config import request_key
from alertx.validation import validate_request, zone_errors

from . import questions, stacks
from .groups import Unchecked, group_errors
from .fields import (
    REFERENCE_FIELDS, by_candidate, candidate, copy_reference, hold_end, hold_end_text,
    reference_options, set_schedule, tag_flags, tags_text,
)

API = 1
"""The settings Lambda's invoke contract (alertx.settings)."""


class Refused(click.ClickException):
    """The Request was refused: its reasons, one per line, and exit 2."""

    exit_code = 2

    def __init__(self, errors: list[str]) -> None:
        super().__init__("\n".join(errors))
        self.errors = errors

    def format_message(self) -> str:
        return "Refused:\n" + "\n".join(f"  {e}" for e in self.errors)


class LookupRefused(Refused):
    """An input the lookup refused, such as a type with no offering: no Request was refused,
    so only its reasons, still with exit 2."""

    def format_message(self) -> str:
        return "\n".join(self.errors)


@click.group()
def request() -> None:
    """Manage capacity Requests."""


stack_option = click.option("--stack", help="The stack's name (default: this account's only stack).")


def deployed(session: Any, name: str | None) -> tuple[stacks.Stack, str]:
    """The stack ``name`` in the current account, and its settings Lambda's alias ARN."""
    name = name or stacks.default_name(session, None)
    stack = stacks.resolve_stack(session, name, None, None, deployed=True)
    alias = stack.outputs.get("settings_alias_arn")
    if not alias:
        raise click.ClickException(
            f"The record of stack {name} has no settings Lambda: re-run `alertx deploy`."
        )
    return stack, alias


def invoke(
    session: Any, stack: stacks.Stack, alias: str, op: str, op_id: str | None = None, **fields: Any
) -> dict[str, Any]:
    """The settings Lambda's answer to ``op`` (``op_id``: a fresh one, unless this resends
    one); raises Refused or ClickException otherwise."""
    event = {"api": API, "op": op, "op_id": op_id or str(uuid.uuid4()), **fields}
    try:
        response = session.client("lambda", region_name=stack.region).invoke(
            FunctionName=alias, InvocationType="RequestResponse", Payload=json.dumps(event).encode()
        )
        payload = response["Payload"].read()
    except (BotoCoreError, ClientError) as exc:
        raise click.ClickException(f"Could not invoke the settings Lambda {alias}: {exc}") from exc
    if response.get("FunctionError"):
        raise click.ClickException(
            f"The settings Lambda {alias} failed ({response['FunctionError']}): "
            f"{payload.decode(errors='replace')}"
        )
    try:
        answer = json.loads(payload)
    except ValueError:
        answer = None
    if not isinstance(answer, dict) or answer.get("api") != API:
        raise click.ClickException(
            f"The settings Lambda {alias} answered outside api {API}: "
            "upgrade alertx or re-run `alertx deploy`."
        )
    if answer.get("ok") is True or (op in ("add", "restore") and "confirm_version" in answer):
        return answer
    if answer.get("stale"):
        raise Refused([f"The Requests changed since you read them (now v{answer['version']}). "
                       "Run the command again to apply your change to the current Requests."])
    if isinstance(answer.get("errors"), list):
        if op == "lookup":
            raise LookupRefused([str(e) for e in answer["errors"]])
        raise Refused([str(e) for e in answer["errors"]])
    if answer.get("unknown") is True:
        basis = f" --based-on {fields['based_on']}" if op in ("edit", "rm", "restore") else ""
        what = "the Requests were restored" if op == "restore" else "the Request was saved"
        raise click.ClickException(
            f"Whether {what} is unknown ({answer.get('error')}). "
            f"Run the same command again with `--op-id {answer.get('op_id')}{basis}` to settle it."
        )
    raise click.ClickException(f"The settings Lambda {alias} failed: {answer.get('error')}")


@request.command()
@stack_option
@click.option("--name", help="The Request's name: 1–64 letters, digits, _ . or -.")
@click.option("--mode", type=click.Choice(["notify", "hold"]), default=None)
@click.option("--ends", help="Hold only: open (default), a duration (8h, 90m, 2d) or an RFC 3339 deadline with Z or an offset.")
@click.option("--matching", type=click.Choice(["open", "targeted"]), help="Hold only: instance matching (default open).")
@click.option("--partial/--no-partial", default=None, help="Accept fewer instances than asked, for every Candidate.")
@click.option("--schedule", "search_schedule", help="Search only then: 'MON-FRI 09:00-18:00 Europe/Madrid'.")
@click.option(
    "--candidate", "candidates", multiple=True,
    help="type:count:region[:azid,azid][:partial|full], in priority order; repeat for more.",
)
@click.option("--tag", "tags", multiple=True, help="Hold only: key=value to tag each Hold with; repeat for more.")
@click.option("--group", "groups", multiple=True,
              help="Hold only: a Capacity Reservation group name or ARN each Hold joins; repeat for more.")
@click.option("--yes", is_flag=True, help="Confirm a separate search beside an earlier Hold.")
@click.option("--op-id", type=click.UUID, help="Resend the add with this ID, as an earlier one whose outcome was unknown asks.")
@reference_options
def add(
    stack: str | None,
    name: str | None,
    mode: str | None,
    ends: str | None,
    matching: str | None,
    partial: bool | None,
    search_schedule: str | None,
    candidates: tuple[str, ...],
    tags: tuple[str, ...],
    groups: tuple[str, ...],
    yes: bool,
    op_id: uuid.UUID | None,
    **options: tuple[str, ...],
) -> None:
    """Add a Request: it's searched from the next Cycle, within its schedule."""
    guided = questions.interactive() and not yes and op_id is None
    hold_tags = tag_flags(tags) if tags else None
    if guided:
        session = boto3.Session()
        found, alias = deployed(session, stack)
        values = dict(name=name, mode=mode, ends=ends, matching=matching, partial=partial,
                      search_schedule=search_schedule, candidates=candidates, tags=hold_tags,
                      groups=list(groups) or None, reference_options=by_candidate(options))
        while True:
            entries = invoke(session, found, alias, "ls")["requests"]
            increases: questions.Increases = {}
            raw = questions.collect(session, found, alias, entries, values, invoke=invoke, increases=increases)
            checked = check(raw)
            review_groups(session, found, checked, guided=True)
            questions.offer_increases(session, increases)  # the Request passed: groups too
            click.echo(summary(checked, 0, guided=True))
            if click.prompt("Save this Request? Type yes to save", default="no") != "yes":
                return
            token = op_id or uuid.uuid4()
            try:
                email_failed = save_add(session, found, alias, checked, yes, token)
            except Refused:
                raise
            except click.ClickException:
                click.echo(answered_command(found.name, checked, str(token)), err=True)
                raise
            if email_failed:
                click.echo(answered_command(found.name, checked, str(token)), err=True)
            if not click.confirm("Add another Request?", default=False):
                return
            values = {}
            op_id = None
    if not name or not candidates:
        raise click.UsageError("Supply --name and --candidate when running without questions.")
    raw = dict(name=name, mode=mode or "notify", candidates=[candidate(c, bool(partial), replay=op_id is not None) for c in candidates])
    if ends is not None:
        raw["hold_end"] = hold_end(ends)
    if matching is not None:
        raw["instance_match_criteria"] = matching
    if search_schedule is not None:
        set_schedule(raw, search_schedule)
    if hold_tags:
        raw["tags"] = hold_tags
    if groups:
        raw["groups"] = list(groups)
    if not any(options.values()):
        check(raw)
    session = boto3.Session()
    found, alias = deployed(session, stack)
    apply_reference_options(raw, options, session, found, alias)
    checked = check(raw)
    expect_committed = False
    if not resend(session, found, alias, op_id):
        review_groups(session, found, checked, guided=False)
        questions.review_fields(session, found, alias, checked, invoke=invoke)
        click.echo(summary(checked, 0))
    else:
        expect_committed = True
    token = op_id or uuid.uuid4()
    try:
        email_failed = save_add(session, found, alias, checked, yes, token, expect_committed=expect_committed)
    except Refused:
        raise
    except click.ClickException:
        if options.get("like"):
            click.echo(answered_command(found.name, checked, str(token)), err=True)
        raise
    if email_failed and options.get("like"):
        click.echo(answered_command(found.name, checked, str(token)), err=True)


def resend(session: Any, found: stacks.Stack, alias: str, op_id: uuid.UUID | None, based_on: int | None = None) -> bool:
    """Whether ``op_id`` is a resend of a write that committed: only then are the checks
    against AWS skipped, as its receipt answers it. A fresh ``op_id`` is a fresh op."""
    if op_id is None:
        return False
    fields = {"based_on": based_on} if based_on is not None else {}
    return bool(invoke(session, found, alias, "receipt", str(op_id), **fields).get("committed"))


def review_groups(session: Any, found: stacks.Stack, checked: dict[str, Any], *, guided: bool) -> None:
    """Refuse a hold Request whose groups some Candidate's region can't join, as the admin's
    own login reads them. A login that may not read them: flag mode says so and saves,
    guided mode refuses."""
    if not checked.get("groups"):
        return
    try:
        errors = group_errors(session, checked, found.account)
    except Unchecked as exc:
        if guided:
            raise Refused([f"Groups not checked: {exc}. Use a login that may read Resource Groups, "
                           "or save them unchecked with --yes (the flag form, without questions)."]) from exc
        click.secho(f"WARNING: Groups not checked: {exc}", err=True)
        return
    if errors:
        raise Refused(errors)


def apply_reference_options(raw: dict[str, Any], options: dict[str, tuple[str, ...]], session: Any,
                            found: Any, alias: str, *, committed: dict[str, Any] | None = None) -> None:
    """Apply explicit snapshot options to each selected Candidate."""
    for number, fields in by_candidate(options).items():
        if number > len(raw["candidates"]):
            raise click.UsageError("Reference option names a missing Candidate")
        item = raw["candidates"][number - 1].copy()
        raw["candidates"][number - 1] = item
        if committed is not None:
            if "like" in fields:
                # A reference can change or disappear after the edit. Use its saved snapshot.
                if number > len(committed["candidates"]):
                    raise Refused(["op_id reused for a different request"])
                snapshot = committed["candidates"][number - 1]
                if snapshot.get("like") != fields["like"]:
                    raise Refused(["op_id reused for a different request"])
                item.pop("placement_group_arn", None)
                for key in (*REFERENCE_FIELDS, "instance_type", "availability_zone_ids"):
                    if key in snapshot:
                        item[key] = snapshot[key]
            item.update(fields)
            continue
        copy_reference(raw, item, fields,
                                 lambda **kw: invoke(session, found, alias, "lookup", **kw))


def answered_command(stack: str, raw: dict[str, Any], op_id: str, version: int | None = None) -> str:
    """A shell command that resends the answers after an uncertain guided write."""
    args = ["alertx", "request"]
    if version is None:
        args.extend(["add", "--name", raw["name"]])
    else:
        args.extend(["edit", raw["name"], "--based-on", str(version), "--yes"])
    args.extend(["--stack", stack, "--mode", raw["mode"], "--op-id", op_id])
    if end := raw.get("hold_end"):
        args.extend(["--ends", hold_end_text(end)])
    if matching := raw.get("instance_match_criteria"):
        args.extend(["--matching", matching])
    if version is not None:
        args.extend(["--clear-tags", "--clear-groups"])
    for key, value in (raw.get("tags") or {}).items():
        args.extend(["--tag", f"{key}={value}"])
    for group in raw.get("groups") or []:
        args.extend(["--group", group])
    args.extend(["--schedule", questions.schedule_text(raw.get("search_schedule"))])
    for item in raw["candidates"]:
        if any(key in item for key in REFERENCE_FIELDS):
            args.extend(["--candidate", json.dumps(item, sort_keys=True)])
            continue
        parts = [item["instance_type"], str(item["instance_count"]), item["region"]]
        if zones := item.get("availability_zone_ids"):
            parts.append(",".join(zones))
        parts.append("partial" if item["partial"] else "full")
        args.extend(["--candidate", ":".join(parts)])
    return shlex.join(args)


def check(raw: dict[str, Any]) -> dict[str, Any]:
    checked = validate_request(raw)
    if isinstance(checked, list):
        raise Refused(checked)
    if available_timezones() and (errors := zone_errors(checked)):  # else the Lambda checks it
        raise Refused(errors)
    return checked


def save_add(session: Any, found: stacks.Stack, alias: str, checked: dict[str, Any], yes: bool,
             op_id: uuid.UUID | None, *, expect_committed: bool = False) -> bool:
    """Add ``checked``; ``expect_committed``: its checks were skipped on a receipt, so the
    Lambda answers it from that receipt or refuses, never writing it afresh."""
    name = checked["name"]
    sent = str(op_id or uuid.uuid4())
    expected = {"expect_committed": True} if expect_committed else {}
    answer = invoke(session, found, alias, "add", sent, request=checked, **expected)
    while "confirm_version" in answer:
        confirm_reuse(answer, {name: checked["mode"]}, "this new Request", yes=yes, can_prompt=questions.interactive())
        answer = invoke(session, found, alias, "add", sent, request=checked, confirm_version=answer["confirm_version"],
                        **expected)
    click.echo(
        f"Added Request {name} (Requests version {answer['version']}). "
        "It's searched from the next Cycle, within its schedule."
    )
    resend = f"Run the same command again with `--op-id {sent}` to send it."
    warn_email(answer, resend)

    return bool(answer.get("email_error"))


@request.command(name="ls")
@stack_option
@click.option("--json", "as_json", is_flag=True, help="Print the Requests as the document holds them.")
def ls(stack: str | None, as_json: bool) -> None:
    """List the Requests, one per line, with their Candidates in order and what each is doing now."""
    session = boto3.Session()
    found, alias = deployed(session, stack)
    requests = invoke(session, found, alias, "ls")["requests"]
    if as_json:
        click.echo(json.dumps(requests, indent=2))
    else:
        try:
            rows = invoke(session, found, alias, "status", brief=True)["requests"]
        except click.ClickException as exc:  # e.g. a settings Lambda deployed before status
            click.secho(f"WARNING: what each Request is doing now is unknown: {exc.format_message()}", err=True)
            rows = []
        # A Request the Cycle skips already says so.
        now = {row["owner"]: row["activity"] for row in rows if row["current"] and row["activity"] != "skipped"}

        def doing(raw: Any) -> str:
            owner = request_key(raw["name"], raw.get("id")) if isinstance(raw, dict) and isinstance(raw.get("name"), str) else None
            return f"  now: {now[owner]}" if owner in now else ""

        lines = [summary(raw, index) + doing(raw) for index, raw in enumerate(requests)]
        for row in rows:
            if row.get("retained_holds"):
                lines.append(f"{row['owner']} (removed): holding {', '.join(row['retained_holds'])}")
        click.echo("\n".join(lines) or "No Requests. Add one with: alertx request add")


def summary(raw: Any, index: int, *, guided: bool = False) -> str:
    """The document's Request ``index`` as one line: name, mode, Hold end, matching, schedule
    and its Candidates in order; or, for one the Cycle skips, its name and the reasons."""
    checked = validate_request(raw)
    if isinstance(checked, list):
        name = raw.get("name") if isinstance(raw, dict) else None
        label = name if isinstance(name, str) else f"<requests[{index}]>"
        return f"{label}  skipped by the Cycle: {'; '.join(checked)}"
    words = [checked["name"], checked["mode"]]
    if checked["mode"] == "hold":
        end = checked.get("hold_end") or {"kind": "open"}
        if end["kind"] == "duration":
            words.append(f"holds {end['hours']}h")
        elif end["kind"] == "deadline":
            words.append(f"holds until {end['deadline']}")
        else:
            words.append("holds open-ended")
        words.append(f"{checked.get('instance_match_criteria') or 'open'} matching")
        if tags := checked.get("tags"):
            words.append(f"tags {tags_text(tags)}")
        if groups := checked.get("groups"):
            words.append(f"groups {', '.join(groups)}")
    if (when := checked.get("search_schedule")) is not None:
        words.append(f"searches {','.join(when['days'])} {','.join(when['slots'])} {when['timezone']}")
    # The guided preview of a Notify Request leaves out the copied tags: it asks nothing about them.
    hidden = {"tags"} if guided and checked["mode"] == "notify" else set()
    shown = []
    for number, c in enumerate(checked["candidates"], 1):
        where = ",".join(c.get("availability_zone_ids") or []) or "any AZ"
        partial = ", partial" if c["partial"] else ""
        attributes = ", ".join(f"{key}={c[key]}" for key in REFERENCE_FIELDS if key in c and key not in hidden)
        if attributes:
            partial += ", " + attributes
        shown.append(f"{number}. {c['instance_type']} × {c['instance_count']} {c['region']}, {where}{partial}")
    return "  ".join([*words, "; ".join(shown)])


def read_named(stack: str | None, name: str, based_on: int | None) -> tuple[Any, stacks.Stack, str, int, dict[str, Any]]:
    session = boto3.Session()
    found, alias = deployed(session, stack)
    version, entry = named_at(session, found, alias, name, based_on)
    return session, found, alias, version, entry


def named_at(session: Any, found: stacks.Stack, alias: str, name: str, based_on: int | None) -> tuple[int, dict[str, Any]]:
    document = invoke(session, found, alias, "ls", None, **({"version": based_on} if based_on is not None else {}))
    matches = [r for r in document["requests"] if isinstance(r, dict) and r.get("name") == name]
    if len(matches) != 1:
        raise Refused([f"Expected one Request named {name!r}, found {len(matches)}."])
    entry = matches[0].copy()
    entry.pop("id", None)
    return document["version"], entry


def edit_candidates(original: list[Any], replacements: tuple[str, ...], add_spec: str | None,
                    at: int | None, remove: str | None, move: str | None, partial: bool | None, *,
                    as_json: bool) -> list[Any]:
    """The Candidates once the flags are applied. ``as_json``: a Candidate may be given as the
    JSON an uncertain write's resend command names."""
    if sum(map(bool, (replacements, add_spec, remove, move))) > 1:
        raise Refused(["Choose one Candidate operation per edit."])
    if at is not None and not add_spec:
        raise Refused(["--at requires --add-candidate."])
    inherited = bool(original) and all(isinstance(c, dict) and c.get("partial") is True for c in original)
    new_partial = inherited if partial is None else partial
    result = original.copy()
    if replacements:
        result = [candidate(spec, new_partial, replay=as_json) for spec in replacements]
    if partial is not None and not replacements:
        result = [c | {"partial": partial} for c in result]
    if remove or move:
        key = remove or ""
        if move:
            key, _, position = move.rpartition(":")
            if not re.fullmatch(r"[0-9]{1,3}", position):
                raise Refused(["Use --move-candidate TYPE@REGION:N."])
            at = int(position)
        index = next((i for i, c in enumerate(result) if f"{c['instance_type']}@{c['region']}" == key), None)
        if index is None:
            raise Refused([f"No Candidate matches {key!r}."])
        moved = result.pop(index)
    if add_spec or move:
        at = len(result) + 1 if at is None else at
        if not 1 <= at <= len(result) + 1:
            raise Refused([f"Position must be between 1 and {len(result) + 1}."])
        result.insert(at - 1, candidate(add_spec, new_partial, "--add-candidate") if add_spec else moved)
    return result


def warn_dropped_references(before: list[Any], after: list[dict[str, Any]]) -> None:
    positions = {(item.get("instance_type"), item.get("region")): i for i, item in enumerate(after, 1)}
    for old_number, old in enumerate(before, 1):
        if not isinstance(old, dict) or not (ref := old.get("like")):
            continue
        number = positions.get((old.get("instance_type"), old.get("region")))
        if number is not None and after[number - 1].get("like") == ref:
            continue
        warning = f"Candidate {number or old_number} no longer copies {ref}"
        if number is not None and not after[number - 1].get("like"):
            warning += (f": platform, tenancy, placement group and copied tags go back to defaults; "
                        f"add `--like {number}={ref}` to keep them")
        click.echo(warning, err=True)


def edit_tags(original: Any, set_tags: dict[str, str], untag: tuple[str, ...], clear: bool) -> dict[str, str]:
    """The Hold tags ``original`` after ``--clear-tags``, then ``--untag``, then ``--tag``."""
    result = {} if clear or not isinstance(original, dict) else original.copy()
    for key in untag:
        if key not in result:
            raise Refused([f"No tag {key!r} to remove."])
        del result[key]
    return result | set_tags


def edit_groups(original: Any, add: tuple[str, ...], ungroup: tuple[str, ...], clear: bool) -> list[str]:
    """The groups ``original`` after ``--clear-groups``, then ``--ungroup``, then ``--group``:
    the Request's list only; no group is changed."""
    result = [] if clear or not isinstance(original, list) else list(original)
    for group in ungroup:
        if group not in result:
            raise Refused([f"No group {group!r} to remove."])
        result.remove(group)
    return result + [g for g in add if g not in result]


@request.command()
@stack_option
@click.argument("name")
@click.option("--mode", type=click.Choice(["notify", "hold"]), help="Set the Request mode.")
@click.option("--ends", help="Set the Hold end to open, a duration, or an RFC 3339 deadline.")
@click.option("--matching", type=click.Choice(["open", "targeted"]), help="Set instance matching for a Hold.")
@click.option("--partial/--no-partial", default=None, help="Set partial capacity acceptance for all Candidates.")
@click.option("--schedule", "when", help="Set the search days, time slots and time zone.")
@click.option("--no-schedule", is_flag=True, help="Remove the search schedule.")
@click.option("--candidate", multiple=True, help="Replace the list with type:count:region[:azid,azid]. Repeat in priority order.")
@click.option("--add-candidate", help="Insert type:count:region[:azid,azid]. The default position is last.")
@click.option("--at", type=int, help="Insert the new Candidate at this position, starting at 1.")
@click.option("--remove-candidate", help="Remove TYPE@REGION.")
@click.option("--move-candidate", help="Move TYPE@REGION:N to position N, starting at 1.")
@click.option("--tag", "tags", multiple=True, help="Set the Hold tag key=value; repeat for more.")
@click.option("--untag", multiple=True, help="Remove the Hold tag with this key; repeat for more.")
@click.option("--clear-tags", is_flag=True, help="Remove every Hold tag, before any --tag.")
@click.option("--group", "groups", multiple=True, help="Add a Capacity Reservation group name or ARN; repeat for more.")
@click.option("--ungroup", multiple=True,
              help="Remove this group from the Request; Holds that joined it stay in it. Repeat for more.")
@click.option("--clear-groups", is_flag=True, help="Remove every group from the Request, before any --group.")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.option("--op-id", type=click.UUID, help="Resend an earlier edit.")
@click.option("--based-on", type=click.IntRange(min=1), help="Version shown by an uncertain edit.")
@reference_options
def edit(stack: str | None, name: str, mode: str | None, ends: str | None, matching: str | None,
         partial: bool | None, when: str | None, no_schedule: bool, candidate: tuple[str, ...],
         add_candidate: str | None, at: int | None, remove_candidate: str | None,
         move_candidate: str | None, tags: tuple[str, ...], untag: tuple[str, ...], clear_tags: bool,
         groups: tuple[str, ...], ungroup: tuple[str, ...], clear_groups: bool, yes: bool, op_id: uuid.UUID | None, based_on: int | None, **options: tuple[str, ...]) -> None:
    """Edit a Request and its ordered Candidates."""
    session = boto3.Session()
    found, alias = deployed(session, stack)
    receipt = invoke(session, found, alias, "receipt", str(op_id), based_on=based_on, edit_name=name) if op_id else {}
    resent = receipt.get("committed") is True
    version, before = named_at(session, found, alias, name, receipt["based_on"] if resent else based_on)
    after = before.copy()
    if mode:
        after["mode"] = mode
        if mode == "notify":
            after.pop("hold_end", None)
            after.pop("instance_match_criteria", None)
            after.pop("tags", None)
            after.pop("groups", None)
    if groups or ungroup or clear_groups:
        after["groups"] = edit_groups(after.get("groups"), groups, ungroup, clear_groups)
        if not after["groups"]:
            after.pop("groups")
    if tags or untag or clear_tags:
        after["tags"] = edit_tags(after.get("tags"), tag_flags(tags), untag, clear_tags)
        if not after["tags"]:
            after.pop("tags")
    if ends:
        after["hold_end"] = hold_end(ends)
    if matching:
        after["instance_match_criteria"] = matching
    if when and no_schedule:
        raise Refused(["Choose either --schedule or --no-schedule."])
    if when is not None or no_schedule:
        set_schedule(after, "continuous" if no_schedule else str(when))
    after["candidates"] = edit_candidates(before.get("candidates", []), candidate, add_candidate, at,
                                          remove_candidate, move_candidate, partial,
                                          as_json=op_id is not None)
    if resent:
        # Compact replacement syntax omits snapshot fields. JSON replacements are complete.
        for spec, item, saved in zip(candidate, after["candidates"], receipt["request"]["candidates"]):
            if not spec.startswith("{"):
                item.update({key: saved[key] for key in REFERENCE_FIELDS if key in saved})
    apply_reference_options(after, options, session, found, alias, committed=receipt.get("request"))
    if candidate and not resent:
        warn_dropped_references(before["candidates"], after["candidates"])
    if resent:
        if json.dumps(after, sort_keys=True) != json.dumps(receipt["request"], sort_keys=True):
            raise Refused(["op_id reused for a different request"])
        after = receipt["request"]
        guided = False
    else:
        guided = not any(options.values()) and questions.interactive() and not yes and op_id is None and not any((mode, ends, matching, partial is not None,
                 when, no_schedule, candidate, add_candidate, at, remove_candidate, move_candidate, tags, untag, clear_tags,
                 groups, ungroup, clear_groups))
        increases: questions.Increases = {}
        if guided:
            entries = invoke(session, found, alias, "ls", version=version)["requests"]
            after = questions.collect(session, found, alias, entries, {"name": name}, before, invoke=invoke,
                                      increases=increases)
        checked = check(after)
        if before == after:
            raise Refused(["The edit changes nothing."])
        review_groups(session, found, checked, guided=guided)
        questions.offer_increases(session, increases)  # the edit passed: groups too
        if not guided:
            questions.review_fields(session, found, alias, checked, invoke=invoke)
    click.echo(f"Before: {summary(before, 0)}\nAfter:  {summary(after, 0)}")
    if not yes:
        if not questions.interactive():
            raise click.UsageError("Supply --yes to save this edit without a terminal.")
        if click.prompt("Save this edit? Type yes to save", default="no") != "yes":
            return
    sent = str(op_id or uuid.uuid4())
    try:
        answer = invoke(session, found, alias, "edit", sent, based_on=version, name=name, request=after,
                        **({"expect_committed": True} if resent else {}))
    except Refused:
        raise
    except click.ClickException:
        if guided or options.get("like"):
            click.echo(answered_command(found.name, after, sent, version), err=True)
        raise
    click.echo(f"Edited {name} (v{answer['version']}).")
    if answer.get("finished"):
        reservation = answer.get("reservation")
        detail = next((f" (until {h['end']})" for h in answer.get("holds", []) if h["reservation"] == reservation), "")
        reference = f" {reservation}{detail}" if reservation else ""
        click.echo(f"Request {name} is finished by its Hold{reference}: this edit changes nothing "
                   "the Cycle does; to search again, `rm` and `add` it.")
    else:
        click.echo("Applies from the next Cycle.")
    if answer.get("removed_work"):
        click.echo("The removed Candidate finishes its retained work first.")
    if answer.get("holds"):
        click.echo("A Hold the Request already has keeps its own terms.")
    change_email(answer, sent, version)
    if (guided or options.get("like")) and answer.get("email_error"):
        click.echo(answered_command(found.name, after, sent, version), err=True)


@request.command()
@stack_option
@click.argument("name")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.option("--op-id", type=click.UUID, help="Resend an earlier removal.")
@click.option("--based-on", type=click.IntRange(min=1), help="Version shown by an uncertain removal.")
def rm(stack: str | None, name: str, yes: bool, op_id: uuid.UUID | None, based_on: int | None) -> None:
    """Remove a Request. Its Hold keeps running."""
    # holds imports requests, so load its preview helpers when rm runs.
    from .holds import asked, capacity, owned_by

    session, found, alias, version, before = read_named(stack, name, based_on)

    try:
        preview = asked(session, found, alias, "release", name=name, preview=True)
    except click.ClickException:
        preview = {}
        lookup_failed = True
        click.echo(f"Could not check for Holds: AWS may still bill a Hold of {name}. Check with `alertx status`.")
    else:
        lookup_failed = False
        if "pending_hold_probes" not in preview:
            click.echo("This stack runs an older version: run `alertx deploy` to also check Probes that may still make a Hold.")
    holds = preview.get("holds", [])
    pending = preview.get("pending_hold_probes", [])
    prompt = f"Remove {summary(before, 0)}?"
    if holds:
        for hold in holds:
            label = hold["reservation"] if len(holds) == 1 else f"alertx release --reservation {hold['reservation']}"
            click.echo(f"{owned_by(hold)}: {capacity(hold)}, Hold end: {hold['end'] or 'open-ended'}  {label}")
        if len(holds) == 1:
            click.echo(f"AWS bills it until it ends. Removing the Request does not end it. To end it: alertx release {name}")
        else:
            click.echo("AWS bills each Hold until it ends. Removing the Request does not end these Holds.")
    for work in pending:
        detail = work.get("reservation") or "a Probe to settle"
        click.echo(f"AWS may already bill a reservation for {name} ({work['candidate']}: {detail}). "
                   "A Cycle can still save it as a Hold. Check `alertx status` after removal and release any Hold.")
    if holds or pending or lookup_failed:
        prompt = f"{summary(before, 0)}\nRemove the Request and keep the Hold?"
    if not yes:
        click.confirm(prompt, abort=True)
    sent = str(op_id or uuid.uuid4())
    answer = invoke(session, found, alias, "rm", sent, based_on=version, name=name)
    click.echo(f"Removed {name} (v{answer['version']}).")
    if answer.get("pending"):
        click.echo("Pending work still completes.")
    previewed = {hold["reservation"] for hold in holds}
    for hold in answer.get("holds", []):
        if hold["reservation"] not in previewed:
            click.echo(f"A Hold keeps running. To end it: alertx release --reservation {hold['reservation']}")
    change_email(answer, sent, version)


def confirm_reuse(prompt: dict[str, Any], new_modes: dict[str, str], searcher: str, *, yes: bool,
                  can_prompt: bool) -> None:
    """Name each earlier Hold and each name with pending work a settings ``prompt`` reports,
    then ask (unless ``yes``) to search separately."""
    names = list(new_modes)
    for name in prompt.get("recently_removed", []):
        modes = prompt.get("removed_modes", {}).get(name, [])
        if modes == ["notify"]:
            risk = "probe it and send an Alert."
        elif modes == ["hold"]:
            risk = "make a Hold."
        else:
            risk = "send an Alert or make a Hold."
        if modes != ["notify"] and new_modes.get(name) == "hold":
            risk += " A separate search may make a second Hold."
        seconds = round(prompt["window_minutes"] * 60)
        click.echo(f"Request {name!r} was removed less than {seconds} seconds ago. "
                   f"A Cycle that started before removal may still {risk}")
    for hold in prompt["holds"]:
        click.echo(f"Request '{hold.get('name', names[0])}' removed earlier still holds {hold['reservation']} until "
                   f"{hold['end']}; {searcher} searches separately and may make a second Hold.")
    for name in prompt.get("pending_names", names if prompt.get("pending") else []):  # an earlier Lambda: add only
        click.echo(f"An earlier Request named {name!r} still has pending work.")
    if not yes:
        if not can_prompt:
            raise click.UsageError("Supply --yes to confirm a separate search.")
        click.confirm("Start separate searches?" if len(names) > 1 else "Start a separate search?", abort=True)


def warn_email(answer: dict[str, Any], resend: str) -> None:
    """Warn if the change email of a committed write may not have gone out; ``resend`` says how."""
    if answer.get("emailed") == "unknown":
        click.secho(f"WARNING: the change email may not have gone out: {answer['email_error']}. {resend}", err=True)
    elif answer.get("email_error"):
        click.secho(f"WARNING: the change email wasn't sent: {answer['email_error']}. {resend}", err=True)


def change_email(answer: dict[str, Any], sent: str, version: int) -> None:
    if answer.get("email_error"):
        click.echo(f"WARNING: change email: {answer['email_error']}. Run the same command again "
                   f"with `--op-id {sent} --based-on {version}` to resend it.", err=True)
