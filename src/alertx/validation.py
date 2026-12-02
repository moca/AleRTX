"""Validate a JSON Request independently of its source and of AWS."""

import json
import re
from datetime import UTC, datetime
from collections.abc import Mapping
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from alertx.ports import DEFAULT_TENANCY, INSTANCE_PLATFORM

CANDIDATE_FIELDS = {"instance_type", "instance_count", "region", "partial", "availability_zone_ids", "like", "platform", "tenancy", "placement_group_arn", "tags"}
PLATFORMS = (
    INSTANCE_PLATFORM,
    "Red Hat Enterprise Linux",
    "SUSE Linux",
    "Windows",
    "Windows with SQL Server",
    "Windows with SQL Server Enterprise",
    "Windows with SQL Server Standard",
    "Windows with SQL Server Web",
    "Linux with SQL Server Standard",
    "Linux with SQL Server Web",
    "Linux with SQL Server Enterprise",
    "RHEL with SQL Server Standard",
    "RHEL with SQL Server Enterprise",
    "RHEL with SQL Server Web",
    "RHEL with HA",
    "RHEL with HA and SQL Server Standard",
    "RHEL with HA and SQL Server Enterprise",
    "Ubuntu Pro",
)
RESERVATION_ID = r"cr-(?:[0-9a-f]{8}|[0-9a-f]{17})"
SHARED_FIELDS = ("hold_end", "instance_match_criteria", "search_schedule")
MAX_HOLD_HOURS = 100 * 365 * 24
MAX_STRING = 256
"""The longest free string a Request may hold (docs/configuration.md#size-limits)."""
MAX_TIMEZONE = 64
MAX_SLOTS = 24
MAX_ZONE_IDS = 16
MAX_CANDIDATES = 20
MAX_HOLD_TAGS = 40
"""A Request's most Hold tags: EC2 allows 50 per resource, and AleRTX adds its own."""
MAX_GROUPS = 10
"""A hold Request's most Capacity Reservation groups."""
GROUP_NAME = r"[a-zA-Z0-9_.-]{1,300}"
"""A Resource Groups group name, as CreateGroup takes it."""
GROUP_ARN = (
    r"arn:aws:resource-groups:(?P<region>[a-z]{2}(?:-[a-z]+)+-[0-9]):(?P<account>[0-9]{12}):"
    r"group/(?P<name>[^/]+)"
)
"""A Resource Groups group ARN, in the commercial partition only (as `alertx deploy` is): it
pins the group's region and account."""
MAX_GROUP_ARN = 1600
"""The longest group name or ARN GroupResources takes."""
MAX_RESOURCE_TAGS = 50
"""EC2's most tags on one reservation."""
OWN_TAG_KEYS = ("ManagedBy", "alertx:stack", "alertx:client-token")
"""The tags AleRTX puts on every reservation it creates (``Config.create_tags``, then the token)."""
DEADLINE_YEARS = (2000, 9999)
"""A deadline's first and last year, in UTC: one past datetime's range can't be compared."""
GROW_REMOVED = (
    "growing an existing reservation was removed in v2 (ADR 0011): AleRTX creates its own Hold; "
    "point workloads at it with tags or a Capacity Reservation group"
)
"""Why a Candidate that still sets ``grow_capacity_reservation_id`` is refused."""
REGION_PARTS = dict(
    east="e",
    west="w",
    north="n",
    south="s",
    central="c",
    gov="g",
    northeast="ne",
    northwest="nw",
    southeast="se",
    southwest="sw",
)


def matches(pattern: str, value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= MAX_STRING
        and re.fullmatch(pattern, value, re.ASCII) is not None
    )


def valid_name(value: Any) -> bool:
    return matches(r"[A-Za-z0-9_.-]{1,64}", value)


def unknown(raw: dict[str, Any], fields: set[str]) -> list[str]:
    return [f"{_short(key)}: unknown field" for key in sorted(raw.keys() - fields)]


def _short(text: str) -> str:
    return text if len(text) <= 64 else f"{text[:64]}…"


def _candidate(raw: dict[str, Any]) -> list[str]:
    errors = unknown(raw, CANDIDATE_FIELDS | {"availability_zone_id", "grow_capacity_reservation_id"})
    if "availability_zone_id" in raw:
        replacement = json.dumps([raw["availability_zone_id"]])
        errors.append(f"availability_zone_id was renamed: use availability_zone_ids = {replacement}")
    if "grow_capacity_reservation_id" in raw:
        errors.append(f"grow_capacity_reservation_id: {GROW_REMOVED}")
    if "like" in raw and not matches(RESERVATION_ID, raw["like"]):
        errors.append("like must be a capacity reservation ID")
    if "platform" in raw and raw["platform"] not in PLATFORMS:
        errors.append("platform must be an EC2 reservation platform")
    if "tenancy" in raw and raw["tenancy"] not in (DEFAULT_TENANCY, "dedicated"):
        errors.append("tenancy must be default or dedicated")
    if "placement_group_arn" in raw:
        arn = raw["placement_group_arn"]
        arn_region = re.escape(str(raw.get("region")))
        pattern = rf"arn:aws(?:-[a-z-]+)?:ec2:{arn_region}:[0-9]{{12}}:placement-group/[\x00-\x7f]{{1,255}}"
        if not isinstance(arn, str) or not re.fullmatch(pattern, arn):
            errors.append("placement_group_arn must name a placement group in the Candidate region")
    if "tags" in raw:
        errors.extend(tag_entry_errors(raw["tags"], "tags"))
    instance = raw.get("instance_type")
    if not isinstance(instance, str) or not matches(
        r"[a-z][a-z0-9-]*\.[a-z0-9]+(-[a-z0-9]+)*", instance
    ):
        errors.append("instance_type must be an EC2 instance type")
    elif instance.startswith("mac"):
        errors.append("instance_type cannot be a Mac instance")
    count = raw.get("instance_count")
    if type(count) is not int or count < 1:
        errors.append("instance_count must be a positive integer")
    if type(raw.get("partial")) is not bool:
        errors.append("partial must be a boolean")
    region = raw.get("region")
    if not isinstance(region, str) or not matches(r"[a-z]{2}(-[a-z]+)+-[0-9]+", region):
        errors.append("region must be an AWS region name")
    else:
        prefix = "".join(REGION_PARTS.get(p, p) for p in region.split("-"))
        zones = raw.get("availability_zone_ids")
        if zones is not None and (
            not isinstance(zones, list)
            or not 1 <= len(zones) <= MAX_ZONE_IDS
            or not all(matches(prefix + r"(-[a-z]+[0-9]+)?-az[0-9]+", z) for z in zones)
            or len(set(zones)) != len(zones)
        ):
            errors.append(
                f"availability_zone_ids must list 1 to {MAX_ZONE_IDS} distinct AZ IDs in the Candidate region"
            )
    return errors


def check_hold_tags(tags: Any) -> list[str]:
    """Why ``tags`` can't be put on a Hold: more than ``MAX_HOLD_TAGS``, or an entry
    ``tag_entry_errors`` refuses."""
    errors = tag_entry_errors(tags, "tags")
    if isinstance(tags, dict) and len(tags) > MAX_HOLD_TAGS:
        errors.insert(0, f"tags: at most {MAX_HOLD_TAGS} tags")
    return errors


MAP_OF_STRINGS = "{field}: must map tag keys to string values"


def tag_entry_errors(tags: Any, field: str) -> list[str]:
    """Why the user tags ``tags`` (a Request's Hold tags, or the stack's ``extra_tags``, named
    ``field``) can't go on a reservation: not a map of strings, out of EC2's bounds (any
    characters; docs/configuration.md#hold-tags recommends the cross-service subset), text
    not encodable as UTF-8, a key with ``=`` or a key or value padded with whitespace, or a
    key AWS or AleRTX reserves. Counts are each caller's own."""
    if not isinstance(tags, dict) or not all(isinstance(v, str) for v in [*tags, *tags.values()]):
        return [MAP_OF_STRINGS.format(field=field)]
    errors = []
    if not all(1 <= len(k) <= 128 for k in tags):
        errors.append(f"{field}: keys must be 1–128 characters")
    if not all(len(v) <= MAX_STRING for v in tags.values()):
        errors.append(f"{field}: values must be at most {MAX_STRING} characters")
    if not all(_encodable(t) for t in [*tags, *tags.values()]):
        errors.append(f"{field}: keys and values must be valid Unicode (no lone surrogates)")
    if any("=" in k for k in tags):
        errors.append(f"{field}: a key may not contain =")  # --tag k=v splits at the first =
    if any(t != t.strip() for t in [*tags, *tags.values()]):
        errors.append(f"{field}: keys and values may not start or end with whitespace")
    errors.extend(
        f"{field}: key {_short(k)!r} is reserved: {RESERVED_TAG_RULE}"
        for k in tags
        if reserved_tag_key(k)
    )
    return errors


def _encodable(text: str) -> bool:
    """Whether ``text`` is encodable as UTF-8: JSON's ``"\\ud800"`` decodes to a lone
    surrogate, which EC2 and DynamoDB can't store."""
    try:
        text.encode()
    except UnicodeEncodeError:
        return False
    return True


MAX_STACK_TAGS = MAX_RESOURCE_TAGS - len(OWN_TAG_KEYS)
"""The stack's most ``extra_tags``: a Notify Probe carries them beside AleRTX's own."""


def stack_tag_errors(tags: Any) -> list[str]:
    """Why ``tags`` can't be the stack's ``extra_tags``: more than ``MAX_STACK_TAGS``, or an
    entry ``tag_entry_errors`` refuses (terraform/variables.tf mirrors both)."""
    errors = tag_entry_errors(tags, "extra_tags")
    if isinstance(tags, dict) and len(tags) > MAX_STACK_TAGS:
        errors.insert(0, f"extra_tags: at most {MAX_STACK_TAGS} keys")
    return errors


def candidate_tag_count(
    extra_tags: Mapping[str, str], request_tags: Mapping[str, str], candidate_tags: Mapping[str, str]
) -> int:
    """The distinct tag keys a Candidate's reservation carries: AleRTX's own, the stack's
    ``extra_tags``, copied Candidate tags and Request tags, counting each key once."""
    return len({*OWN_TAG_KEYS, *extra_tags, *candidate_tags, *request_tags})


def tag_budget_error(
    request: str, instance_type: str, region: str, extra_tags: Mapping[str, str], request_tags: Mapping[str, str],
    candidate_tags: Mapping[str, str],
) -> str | None:
    """Why the Candidate ``instance_type`` in ``region`` of the Request ``request`` can't be
    created: more tags than EC2 allows on a reservation (``candidate_tag_count``)."""
    count = candidate_tag_count(extra_tags, request_tags, candidate_tags)
    if count <= MAX_RESOURCE_TAGS:
        return None
    layers = "the Candidate and Request tags" if candidate_tags else "the Request's tags"
    return (
        f"Request {request!r} Candidate {instance_type} in {region} would carry {count} tags; "
        f"EC2 allows {MAX_RESOURCE_TAGS} (AleRTX's own {len(OWN_TAG_KEYS)}, the stack's extra_tags "
        f"and {layers}, each key once)"
    )


RESERVED_TAG_RULE = "aws:*, alertx:* and ManagedBy, in any case, belong to AWS and AleRTX"


def reserved_tag_key(key: str) -> bool:
    """Whether no user tag (a Hold tag or an ``extra_tags`` key) may use ``key``: it starts
    ``aws:`` or ``alertx:``, or is ``ManagedBy``, in any case. IAM compares tag key names
    without case, so a ``managedby`` tag beside AleRTX's ``ManagedBy`` could deny its Create."""
    folded = key.lower()
    return folded.startswith(("aws:", "alertx:")) or folded == "managedby"


def settings_errors(raw: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    mode = raw.get("mode")
    for field in ("hold_end", "instance_match_criteria"):
        if mode == "notify" and raw.get(field) is not None:
            errors.append(f"{field} is only allowed in hold mode")
    if mode == "notify" and "tags" in raw:
        errors.append("Hold tags apply to hold Requests only")
    if raw.get("instance_match_criteria") not in (None, "open", "targeted"):
        errors.append("instance_match_criteria must be open or targeted")
    for field, check in [("hold_end", _hold_end), ("search_schedule", _schedule)]:
        if raw.get(field) is None:
            continue
        if not isinstance(raw[field], dict):
            errors.append(f"{field}: must be an object")
        else:
            errors.extend(f"{field}.{e}" for e in check(raw[field]))
    if mode != "notify" and "tags" in raw:
        errors.extend(check_hold_tags(raw["tags"]))
    if mode == "notify" and "groups" in raw:
        errors.append("Capacity Reservation groups apply to hold Requests only")
    if mode != "notify" and "groups" in raw:
        errors.extend(check_groups(raw["groups"]))
    return errors


def check_groups(groups: Any) -> list[str]:
    """Why ``groups`` can't be a hold Request's Capacity Reservation groups: not a list of 1
    to ``MAX_GROUPS`` group names or group ARNs, or one listed twice. Whether each exists, in
    which account, is checked with the admin's login, not here."""
    if not isinstance(groups, list) or not 1 <= len(groups) <= MAX_GROUPS:
        return [f"groups: must list 1 to {MAX_GROUPS} group names or ARNs"]
    errors = []
    seen: set[str] = set()
    for group in groups:
        if not valid_group(group):
            shown = _short(group) if isinstance(group, str) else group
            errors.append(f"groups: {shown!r} is not a group name or ARN")
        elif group in seen:
            errors.append(f"groups: {group!r} is listed twice")
        seen.add(str(group))
    return errors


def candidate_regions(raw: Any) -> set[str] | None:
    """The regions of the Request ``raw``'s Candidates; None if a Candidate or its region is
    malformed: its own checks say why, and nothing may hash it."""
    candidates = raw.get("candidates") if isinstance(raw, dict) else None
    if not isinstance(candidates, list) or not all(isinstance(c, dict) and isinstance(c.get("region"), str) for c in candidates):
        return None
    return {c["region"] for c in candidates}


def valid_group(group: Any) -> bool:
    """Whether ``group`` is a Resource Groups group name (1 to 300 letters, digits, ``_``,
    ``.`` or ``-``, not starting with ``aws`` in any case) or a group ARN."""
    if not isinstance(group, str) or len(group) > MAX_GROUP_ARN:
        return False
    match = re.fullmatch(GROUP_ARN, group, re.ASCII)
    name = match.group("name") if match else group
    return re.fullmatch(GROUP_NAME, name, re.ASCII) is not None and not name.lower().startswith("aws")


def group_region(group: str) -> str | None:
    """The region a group ARN pins; None for a group name, which each region resolves."""
    match = re.fullmatch(GROUP_ARN, group, re.ASCII)
    return match.group("region") if match else None


def validate_request(raw: Any) -> dict[str, Any] | list[str]:
    """Return the input Request or reasons it cannot run."""
    if not isinstance(raw, dict):
        return ["Request <unnamed>: expected a Request object"]
    name = raw.get("name")
    errors = unknown(raw, {"name", "id", "mode", "candidates", "tags", "groups", *SHARED_FIELDS})
    if "id" in raw and (type(raw["id"]) is not int or raw["id"] <= 0):
        errors.append("id must be a positive integer")
    if not valid_name(name):
        errors.append("name must be 1–64 letters, digits, underscores, dots or hyphens")
    if raw.get("mode") not in ("notify", "hold"):
        errors.append("mode must be notify or hold")
    errors.extend(settings_errors(raw))
    candidates = raw.get("candidates")
    regions = candidate_regions(raw)
    if raw.get("mode") == "hold" and isinstance(raw.get("groups"), list) and regions is not None:
        for group in raw["groups"]:
            pinned = group_region(group) if valid_group(group) else None
            if pinned is not None and regions != {pinned}:
                errors.append(f"groups: {group!r} is in {pinned}, not in every Candidate's region")
    if not isinstance(candidates, list) or not 1 <= len(candidates) <= MAX_CANDIDATES:
        errors.append(f"candidates must list 1 to {MAX_CANDIDATES} Candidates")
    else:
        seen = set()
        for index, candidate in enumerate(candidates):
            path = f"candidates[{index}]"
            if not isinstance(candidate, dict):
                errors.append(f"{path} must be an object")
                continue
            errors.extend(f"{path}.{e}" for e in _candidate(candidate))
            pair = candidate.get("instance_type"), candidate.get("region")
            if all(isinstance(part, str) for part in pair):
                if pair in seen:
                    errors.append(f"{path}: duplicate (instance_type, region) {pair}")
                seen.add(pair)
    return [f"Request {name!r} {e}" for e in errors] if errors else raw


def zone_errors(request: dict[str, Any]) -> list[str]:
    """Why the valid Request ``request`` would never be searched here: a time zone this
    runtime's time zone database can't resolve (the Cycle sends ``schedule_timezone_unresolved``
    and no Probe). Not part of ``validate_request``, whose verdict doesn't depend on the host."""
    zone = (request.get("search_schedule") or {}).get("timezone")
    if zone is None:
        return []
    try:
        ZoneInfo(zone)
    except (ValueError, ZoneInfoNotFoundError):
        return [f"Request {request['name']!r} search_schedule.timezone {zone!r} is not in the time zone database"]
    return []


SINGLE_ZONES = """CET CST6CDT Cuba EET EST EST5EDT Egypt Eire Factory GB GB-Eire GMT GMT+0 GMT-0 GMT0
Greenwich HST Hongkong Iceland Iran Israel Jamaica Japan Kwajalein Libya MET MST MST7MDT
NZ NZ-CHAT Navajo PRC PST8PDT Poland Portugal ROC ROK Singapore Turkey UCT UTC Universal W-SU WET Zulu""".split()
TIME = r"(?:[01][0-9]|2[0-3]):[0-5][0-9]"


def _schedule(raw: Any) -> list[str]:
    errors = unknown(raw, {"timezone", "days", "slots"})
    zone = raw.get("timezone")
    if zone not in SINGLE_ZONES and not (
        matches(r"[A-Za-z][A-Za-z0-9_+-]*(/[A-Za-z][A-Za-z0-9_+-]*)+", zone) and len(zone) <= MAX_TIMEZONE
    ):
        errors.append(f"timezone must be an IANA time zone name of at most {MAX_TIMEZONE} characters")
    days = raw.get("days")
    if (
        not isinstance(days, list)
        or not days
        or any(d not in ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN") for d in days)
        or len(set(days)) != len(days)
    ):
        errors.append("days must list distinct weekdays MON through SUN")
    slots = raw.get("slots")
    if (
        not isinstance(slots, list)
        or not 1 <= len(slots) <= MAX_SLOTS
        or not all(matches(f"{TIME}-{TIME}", s) and s[:5] != s[6:] for s in slots)
    ):
        errors.append(f"slots must list 1 to {MAX_SLOTS} HH:MM-HH:MM intervals with distinct endpoints")
    return errors


def _hold_end(raw: Any) -> list[str]:
    errors = unknown(raw, {"kind", "hours", "deadline"})
    kind, hours, deadline = raw.get("kind"), raw.get("hours"), raw.get("deadline")
    if kind == "duration":
        if (
            not isinstance(hours, (int, float))
            or isinstance(hours, bool)
            or hours <= 0
            or deadline is not None
        ):
            errors.append("duration requires positive hours and no deadline")
        elif not hours <= MAX_HOLD_HOURS:
            errors.append(f"hours must be at most {MAX_HOLD_HOURS}")
    elif kind == "deadline":
        if (
            hours is not None
            or not isinstance(deadline, str)
            or not matches(
                r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)",
                deadline,
            )
        ):
            errors.append("deadline requires an RFC3339 timestamp and no hours")
        else:
            first, last = DEADLINE_YEARS
            try:
                year = datetime.fromisoformat(deadline).astimezone(UTC).year
            except ValueError:
                errors.append("deadline must be a valid calendar timestamp")
            except OverflowError:  # before year 1 or after 9999, in UTC
                errors.append(f"deadline must fall in the years {first} to {last}, in UTC")
            else:
                if not first <= year <= last:
                    errors.append(f"deadline must fall in the years {first} to {last}, in UTC")
    elif kind != "open" or hours is not None or deadline is not None:
        errors.append("kind must be duration, deadline or open (without hours or deadline)")
    return errors
