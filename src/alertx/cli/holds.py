"""``alertx release`` and ``alertx status``, through the stack's settings Lambda.

``release`` ends a Hold now: the settings Lambda cancels the reservation through the Cycle's
own Hold end, under the Request's Lease (docs/adr/0013-release-cancels-through-the-settings-lambda.md).
It first shows the Hold and asks for an exact ``yes``. Exit 2: refused (several Holds match
and none was chosen, or the reservation isn't this stack's). Exit 1: cancelled at the
prompt, or anything else went wrong.
"""

import json
from datetime import UTC, datetime
from collections.abc import Mapping
from typing import Any, cast

import boto3
import click

from alertx.holds import DescribedHold

from . import alert_email, stacks
from .requests import Refused, deployed, invoke, stack_option

CONFIRM = "Are you really sure you want to release? Only 'yes' will be accepted"


def owned_by(hold: Mapping[str, Any]) -> str:
    """The Request a Hold or row belongs to, telling generations of one name apart."""
    request_id = f"Request id {hold['request_id']}" if hold.get("request_id") is not None else None
    if hold["current"] is None:  # the Requests document couldn't be read
        return f"{hold['request']} ({request_id + '; ' if request_id else ''}current or removed: unknown)"
    if hold["current"]:
        return f"{hold['request']} ({request_id})" if request_id else hold["request"]
    return f"earlier {hold['request']} (removed{', ' + request_id if request_id else ''})"


def unread_document(answer: dict[str, Any]) -> list[str]:
    """What to say of a Requests document the settings Lambda couldn't read, if it found
    Requests in the state all the same."""
    if answer.get("document") == "unavailable":
        return ["Requests document unavailable: whether each Request is current or removed is unknown."]
    if answer.get("document") == "missing" and (answer.get("requests") or answer.get("holds")):
        return ["No Requests document has been written yet: whether each Request is current or removed is unknown."]
    return []


def in_use(hold: DescribedHold) -> str:
    if hold.get("used") is None:
        return "unknown (AWS couldn't be read)"
    if hold["used"] == 0:
        return f"no instances (0 of {hold['total']})"
    return f"{hold['used']} of {hold['total']} instances"


def asked(session: Any, found: stacks.Stack, alias: str, op: str, **fields: Any) -> dict[str, Any]:
    """The settings Lambda's answer to ``op``, its Holds as it answers them now (``DescribedHold``).
    One deployed before the count was observed answers the saved count, without
    ``count_observed``: AWS's ``total`` is the count when it was read."""
    answer = invoke(session, found, alias, op, **fields)
    if "holds" in answer:
        answer["holds"] = [current(hold) for hold in answer["holds"]]
    return answer


def current(hold: dict[str, Any]) -> DescribedHold:
    if "count_observed" not in hold:
        observed = isinstance(hold.get("total"), int)
        hold = hold | {"count_observed": observed} | ({"instance_count": hold["total"]} if observed else {})
    return cast(DescribedHold, hold)


def capacity(hold: DescribedHold) -> str:
    saved = "" if hold["count_observed"] else " (as saved: AWS couldn't be read)"
    return f"{hold['instance_type']} × {hold['instance_count']}{saved}, {hold['region']}, {hold['availability_zone_id']}"


@click.command()
@stack_option
@click.argument("name", required=False)
@click.option("--reservation", help="The Hold's reservation ID (cr-…), to choose one of several.")
@click.option("--yes", is_flag=True,
              help="Release without asking, as Terraform's -auto-approve applies: the reservation is cancelled at once.")
def release(stack: str | None, name: str | None, reservation: str | None, yes: bool) -> None:
    """End a Request's Hold now: cancel its reservation, verify it and email the Hold ended Alert."""
    if name is None and reservation is None:
        raise click.UsageError("Name a Request, or give --reservation cr-….")
    session = boto3.Session()
    found, alias = deployed(session, stack)
    target = {k: v for k, v in (("name", name), ("reservation", reservation)) if v is not None}
    preview = asked(session, found, alias, "release", **target, preview=True)
    holds: list[DescribedHold] = preview["holds"]
    if unread := unread_document(preview):  # whatever matched, before what matched
        click.echo("\n".join(unread))
    if not holds:
        no_hold(name, reservation)
        return
    if len(holds) > 1:
        raise Refused([
            f"More than one Hold matches {name!r}:",
            *(f"  {h['reservation']}  {owned_by(h)}: {capacity(h)}" for h in holds),
            "Nothing was released: choose one with --reservation cr-….",
        ])
    [hold] = holds
    click.echo("\n".join([
        f"Request:      {owned_by(hold)}",
        f"Reservation:  {hold['reservation']}",
        f"Capacity:     {capacity(hold)}",
        f"Started:      {hold['started']}",
        f"Hold end:     {hold['end'] or 'open-ended'}",
        f"In use:       {in_use(hold)}",
        *([f"Its release started at {hold['released_at']}: this sends the Cancel again."] if hold["released_at"] else []),
        "",
        f"Cancelling {hold['reservation']} ends the reservation now. Instances running in it keep running "
        "as On-Demand and are billed at On-Demand rates.",
    ]))
    if not yes:
        try:
            typed = click.prompt(CONFIRM, default="", show_default=False)
        except click.Abort:  # end of input, or an interrupt
            typed = None
            click.echo()
        if typed != "yes":
            click.echo("Release cancelled. Nothing changed.")
            raise click.exceptions.Exit(1)
    answer = asked(session, found, alias, "release", **target, expected_reservation=hold["reservation"])
    if answer.get("released") == "verified":
        how = {"expired": "AWS reports it expired", "failed": "AWS reports it failed",
                "gone": "AWS no longer reports it"}.get(
            answer.get("ended", ""), "AWS reports it cancelled")
        click.echo(f"Released {hold['reservation']}: Hold ended ({how}). The Hold ended email is on its way.")
    elif answer.get("released") == "started":
        click.echo("Release started; the next Cycle verifies it and emails you.")
    elif answer.get("changed") or answer["holds"]:  # not the Hold confirmed
        raise Refused([f"The Holds of {name or reservation} changed since you confirmed:",
                       *(f"  {h['reservation']}  {owned_by(h)}: {capacity(h)}" for h in answer["holds"]),
                       *([] if answer["holds"] else ["  none now"]),
                       "Nothing was released: run the command again, or choose one with --reservation cr-…."])
    else:
        no_hold(name, reservation)


def no_hold(name: str | None, reservation: str | None) -> None:
    if reservation is not None:
        click.echo(f"Nothing to release: {reservation} is not a Hold of this stack"
                   + (f"'s Request {name}." if name is not None else "."))
    else:
        click.echo(f"Nothing to release: no Request named {name}, current or removed, has a Hold. "
                   "To release a reservation by its ID: alertx release --reservation cr-…")


def _group_line(group: dict[str, Any]) -> str:
    if group["joined"]:
        return f"\n    group {group['group']}: joined"
    if group.get("stopped"):
        return f"\n    group {group['group']}: not joined, and never will be: the Hold is ending"
    if "command" not in group:
        return f"\n    group {group['group']}: not joined yet (its ARN wasn't read; the next Cycle tries again)"
    return f"\n    group {group['group']}: not joined yet; to join it now: {group['command']}"


def _doing(row: dict[str, Any], holds: list[DescribedHold], stack: str) -> str:
    """What a current Request does now. A finished hold Request says whether its Hold may still
    bill, from the Holds this status read: "finished" alone hid a Hold that bills. ``stack``:
    the ``--stack`` option the release command needs, if any."""
    if row["mode"] != "hold" or not row.get("finished"):  # a settings Lambda before 2.1.1 sends no "finished"
        return str(row["activity"])
    skipped = "skipped, " if str(row["activity"]).startswith("skipped") else ""
    own = [h for h in holds if h["owner"] == row["owner"] and h["state"] not in ENDED]
    if not own:
        return f"{skipped}finished, Hold ended"
    several = sum(h["request"] == row["name"] for h in holds) > 1  # then the name alone releases nothing

    def command(hold: DescribedHold) -> str:
        return f"alertx release{stack} " + (f"--reservation {hold['reservation']}" if several else row["name"])

    return skipped + "finished, " + "; ".join(f"Hold {h['reservation']} {_billed(h, command(h))}" for h in own)


ENDED = ("cancelled", "expired", "failed")
"""The states in which EC2 reports a reservation no longer billed."""


def _billed(hold: DescribedHold, release: str) -> str:
    """Whether the Hold may still bill, and until when. Its end is the scheduled Hold end: AWS
    ends the reservation, and its billing, only after it (about an hour at most, with an AWS end
    date). ``release``: the command that releases it."""
    if hold["released_at"]:
        return "release started: may still bill until AWS ends it"
    if hold["state"] is None:
        what = "may still bill (AWS state not read)"
    else:
        grows = f" ({hold['instance_count']} of {hold['full_count']} instances, may grow)" if hold.get("full_count") else ""
        what = f"{hold['state']}{grows}"
    if hold["end"]:
        end = datetime.fromisoformat(hold["end"]).astimezone(UTC).isoformat()
        return f"{what}: scheduled to end {end}; AWS bills until it ends the reservation"
    # A release only asks AWS to end it: billing ends when AWS does, not when the command runs.
    if hold["state"] is None:
        return f"{what}. To end it: {release}"
    return f"{what}: open-ended; AWS bills until it ends the reservation. To end it: {release}"


@click.command()
@stack_option
@click.option("--json", "as_json", is_flag=True, help="Print the settings Lambda's status as it answers it.")
def status(stack: str | None, as_json: bool) -> None:
    """The stack on one screen: Requests, Holds, pending work and free vCPU quota."""
    session = boto3.Session()
    found, alias = deployed(session, stack)
    answer = asked(session, found, alias, "status")
    answer = {k: v for k, v in answer.items() if k not in ("api", "ok")}
    configured, why = alert_email.configured(session, found)
    email = alert_email.unknown(why) if why else alert_email.read(session, found, configured)
    if as_json:
        answer["alert_email"] = email.to_json()
        click.echo(json.dumps(answer, indent=2))
        return
    about = answer["stack"]
    selector = stacks.selector(found.account, found.name)
    probed = any(c["last_probe"] for row in answer["requests"] for c in row["candidates"])
    last = (f", last Probe {about['last_probe']}" if about["last_probe"]
            else ", last Probe time unknown" if probed else ", no Probe yet")
    lines = [f"Stack {about['name']}: account {about['account']}, {about['region']}, "
             f"Probe every {about['probe_frequency_minutes']} min{last}",
             *filter(None, [email.line(f"alertx deploy{selector}")]),
             *([f"Other subscriptions on the topic: {email.others}"] if email.others and email.state != "unknown"
               else []),
             *unread_document(answer), ""]
    if answer["requests"]:
        lines.append("Requests:")
        for row in answer["requests"]:
            if row["current"]:
                mode = f"{row['mode']}, Request id {row['request_id']}" if row["request_id"] is not None else row["mode"]
                lines.append(f"  {row['name']} ({mode}): {_doing(row, answer['holds'], selector)}")
            elif row["current"] is None:
                lines.append(f"  {owned_by(row | {'request': row['name']})}: {row['activity']}")
            else:
                lines.append(f"  {owned_by(row | {'request': row['name']})}")
            for number, c in enumerate(row["candidates"], 1):
                if c["last_probe"]:
                    result = c["last_probe"] + (f" at {c['probed_at']}" if c["probed_at"] else " (time unknown)")
                elif c["probed_at"]:  # an earlier version cleared the outcome, and kept no other
                    result = f"last Probe at {c['probed_at']}: result unknown"
                else:
                    result = "not probed yet"
                blocked = f", quota-blocked ({c['quota_blocked']})" if c["quota_blocked"] else ""
                lines.append(f"    {number}. {c['candidate']}: {result}{blocked}")
    elif answer.get("document") == "unavailable":
        lines.append("No Requests found in the state.")
    else:
        lines.append("No Requests. Add one with: alertx request add")
    lines.append("")
    if answer["holds"]:
        lines.append("Holds:")
        lines.extend(
            f"  {h['reservation']}  {owned_by(h)}: {capacity(h)}, "
            f"in use: {in_use(h)}, started {h['started']}, ends {h['end'] or 'never (open-ended)'}"
            + (", being released" if h["released_at"] else "")
            + "".join(_group_line(g) for g in h.get("groups", []))
            for h in answer["holds"]
        )
    else:
        lines.append("No Holds.")
    # A hold Probe's Create may have made a reservation the state does not name yet (a lost
    # reply). Its mode is the one saved with its intent; a settings Lambda before 2.1.1 sends
    # none, so its Probe may be a hold one.
    lines.extend(
        f"A hold Probe is not settled yet: AWS may already bill a reservation for {name}. "
        "Run alertx status again after the next Cycle."
        for name in dict.fromkeys(w["request"] for w in answer["pending"]
                                  if w["kind"] == "probe_intent" and w.get("mode", "hold") == "hold"))
    lines.append("")
    if answer["pending"]:
        lines.append("Pending work:")
        for work in answer["pending"]:
            detail = {
                "probe_intent": "a Probe to settle",
                "pending_release": f"reservation {work.get('reservation')} to release",
                "alert": f"a {work.get('alert')} Alert to send",
            }[work["kind"]]
            lines.append(f"  {work['candidate']} ({owned_by(work)}): {detail}")
    else:
        lines.append("No pending work.")
    lines.append("")
    if answer["quota"]:
        lines.append("Free On-Demand vCPU quota:")
        lines.extend(
            f"  {q['region']}: {q['error']}" if "error" in q
            else f"  {q['region']} {q['quota']} ({q['code']}): {q['free']} of {q['value']} free"
            for q in answer["quota"]
        )
    click.echo("\n".join(lines))
