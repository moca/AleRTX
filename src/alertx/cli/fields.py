"""Request field conversions shared by flags and questions."""

import json
import re
from datetime import datetime
from collections.abc import Callable
from typing import Any

import click

MAX_COUNT = 999_999_999
"""The largest instance count ``--candidate`` takes."""
WEEKDAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")


def candidate(text: str, partial: bool, option: str = "--candidate", *, replay: bool = False) -> dict[str, Any]:
    """``type:count:region[:azid,azid]`` as a Candidate."""
    if replay and text.startswith("{"):
        try:
            result = json.loads(text)
        except ValueError as exc:
            raise click.BadParameter("Invalid Candidate JSON", param_hint=option) from exc
        if isinstance(result, dict):
            return result
        raise click.BadParameter("Expected a Candidate object", param_hint=option)
    parts = text.split(":")
    if len(parts) >= 4 and parts[-1] in ("partial", "full"):
        partial = parts.pop() == "partial"
    if len(parts) not in (3, 4):
        raise click.BadParameter(f"{text!r}: use type:count:region or type:count:region:azid,azid", param_hint=option)
    result = candidate_fields(parts[0], parts[1], parts[2], partial, option)
    if len(parts) == 4:
        result["availability_zone_ids"] = zone_ids(parts[3], option)
    return result


def zone_ids(text: str, option: str = "--candidate") -> list[str]:
    zones = text.split(",")
    if "" in zones:
        raise click.BadParameter(f"{text!r}: an AZ ID is empty", param_hint=option)
    return zones


def candidate_fields(kind: str, count: str, region: str, partial: bool, option: str = "--candidate") -> dict[str, Any]:
    return dict(
        instance_type=instance_type(kind, option),
        instance_count=instance_count(count, option),
        region=region,
        partial=partial,
    )


def instance_type(kind: str, option: str = "Instance type") -> str:
    if kind.startswith("ml."):
        raise click.BadParameter(
            "SageMaker doesn't use EC2 reservations. Choose an EC2 instance type.", param_hint=option
        )
    return kind


def instance_count(count: str, option: str = "Instance count") -> int:
    if not re.fullmatch(r"[0-9]+", count):
        hint = (
            "use type:count:region or type:count:region:azid,azid"
            if option.startswith("--")
            else "the count must be a positive integer"
        )
        raise click.BadParameter(f"{count!r}: {hint}", param_hint=option)
    digits = count.lstrip("0")  # Bound the input before int() converts it.
    if not digits or len(digits) > len(str(MAX_COUNT)):
        raise click.BadParameter(f"{count!r}: the count must be 1 to {MAX_COUNT}", param_hint=option)
    return int(digits)


def hold_end(text: str) -> dict[str, Any]:
    """``open``, a duration such as ``8h``, ``90m`` or ``2d``, or an RFC 3339 deadline."""
    if text.lower() == "open":
        return {"kind": "open"}
    if match := re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([mhd])", text.lower()):
        hours = float(match[1]) * {"m": 1 / 60, "h": 1, "d": 24}[match[2]]
        if hours < 1 / 60:
            raise click.BadParameter(f"{text!r}: a Hold lasts at least 1 minute", param_hint="--ends")
        return {"kind": "duration", "hours": int(hours) if hours.is_integer() else hours}
    try:
        datetime.fromisoformat(text)
    except ValueError:
        raise click.BadParameter(
            f"{text!r}: use open, a duration such as 8h, 90m or 2d, or a deadline with Z or an "
            "offset, such as 2027-01-31T18:00:00Z",
            param_hint="--ends",
        ) from None
    return {"kind": "deadline", "deadline": text}


def schedule(text: str) -> dict[str, Any]:
    """``DAYS SLOTS TIMEZONE``, e.g. ``MON-FRI 09:00-12:00,14:00-18:00 Europe/Madrid``: days as
    a comma list of days and ranges (``FRI-MON`` runs past Sunday), slots as a comma list."""
    parts = text.split()
    if len(parts) != 3:
        raise click.BadParameter(
            f"{text!r}: use DAYS SLOTS TIMEZONE, e.g. 'MON-FRI 09:00-18:00 Europe/Madrid'",
            param_hint="--schedule",
        )
    days: list[str] = []
    for day in parts[0].upper().split(","):
        first, _, last = day.partition("-")
        if last and first in WEEKDAYS and last in WEEKDAYS:
            start, length = WEEKDAYS.index(first), (WEEKDAYS.index(last) - WEEKDAYS.index(first)) % 7 + 1
            days.extend(WEEKDAYS[(start + n) % 7] for n in range(length))
        else:
            days.append(day)
    return {"timezone": parts[2], "days": days, "slots": parts[1].split(",")}


def set_schedule(raw: dict[str, Any], text: str) -> None:
    if text == "continuous":
        raw.pop("search_schedule", None)
    else:
        raw["search_schedule"] = schedule(text)


def hold_end_text(end: dict[str, Any]) -> str:
    return end.get("deadline") or (f"{end['hours']}h" if "hours" in end else "open")


def tag(text: str, option: str = "--tag") -> tuple[str, str]:
    """``key=value`` as a Hold tag; the value may be empty or hold ``=``."""
    key, sep, value = text.partition("=")
    if not sep:
        raise click.BadParameter(f"{text!r}: use key=value", param_hint=option)
    return key, value


def tag_flags(texts: tuple[str, ...], option: str = "--tag") -> dict[str, str]:
    """Repeated ``--tag key=value`` flags as Hold tags, each key once."""
    return _tags([tag(text, option) for text in texts], option)


def _tags(pairs: list[tuple[str, str]], option: str) -> dict[str, str]:
    tags: dict[str, str] = {}
    for key, value in pairs:
        if key in tags:
            raise click.BadParameter(f"{key!r} is given twice", param_hint=option)
        tags[key] = value
    return tags


def tags_text(tags: dict[str, str] | None) -> str:
    """Hold tags as shown, never parsed back: a value may hold ``=``, ``,`` or ``;``."""
    return "; ".join(f"{k}={v}" for k, v in (tags or {}).items())


REFERENCE_FIELDS = ("like", "platform", "tenancy", "placement_group_arn", "tags")


def reference_options(command: Any) -> Any:
    """Register per-Candidate snapshot overrides on add and edit."""
    for field in reversed(REFERENCE_FIELDS):
        flag = "--like-tags" if field == "tags" else "--" + field.replace("_", "-")
        name = "candidate_tags" if field == "tags" else field
        command = click.option(
            flag,
            name,
            multiple=True,
            help=("Copied tags as [N=]{json}." if field == "tags" else
                  f"Candidate {field}. Use VALUE for the first Candidate or N=VALUE."),
        )(command)
    return command


def by_candidate(options: dict[str, tuple[str, ...]]) -> dict[int, dict[str, Any]]:
    """Group flag values by their one-based Candidate positions."""
    result: dict[int, dict[str, Any]] = {}
    for field, values in options.items():
        field = "tags" if field == "candidate_tags" else field
        for text in values:
            match = re.fullmatch(r"([1-9][0-9]{0,3})=(.*)", text, re.DOTALL)
            number, value = (int(match[1]), match[2]) if match else (1, text)
            try:
                result.setdefault(number, {})[field] = json.loads(value) if field == "tags" else value
            except ValueError as exc:
                raise click.BadParameter("Use a JSON object for tags", param_hint="--like-tags") from exc
    return result


def copy_reference(
    raw: dict[str, Any],
    item: dict[str, Any],
    options: dict[str, Any],
    read: Callable[..., dict[str, Any]],
    *,
    confirm_matching: Callable[[str, str], bool] | None = None,
) -> None:
    """Read the reference snapshot and resolve any Request-level matching difference."""
    if like := options.get("like"):
        answer = read(region=item["region"], like=like)
        item.pop("placement_group_arn", None)
        item.update(answer["reference"])
        match = answer["matching"]
        hold = raw["mode"] == "hold"
        effective = raw.get("instance_match_criteria") or ("open" if hold else "targeted")
        if effective != match:
            if confirm_matching is not None and hold:
                if confirm_matching(like, match):
                    raw["instance_match_criteria"] = match
            else:
                click.echo(f"{like} uses {match} matching. This Request uses {effective}.", err=True)
    item.update(options)
