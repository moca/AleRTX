"""The deployed configuration: the stack settings the schedule sends each Cycle, with the
Requests document the Cycle reads (``alertx.config_store``)."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum
from functools import cached_property
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from alertx.ports import DEFAULT_TENANCY, INSTANCE_PLATFORM, InstanceMatchCriteria
from alertx.validation import stack_tag_errors, validate_request

MANAGED_BY_TAG = ("ManagedBy", "AleRTX")
STACK_TAG = "alertx:stack"
DEFAULT_NOTIFY_COOLDOWN = timedelta(minutes=30)
DEFAULT_PROBE_FREQUENCY = timedelta(minutes=5)
DEFAULT_UNUSED_HOLD_GRACE = timedelta(minutes=60)
DEFAULT_UNUSED_HOLD_REPEAT = timedelta(hours=6)

NOT_YET_ACTIVE: dict[str, Callable[[Mapping[str, Any]], bool]] = {}
"""The contract's features the engine does not act on yet, each with whether a document
Request uses it."""


class Mode(StrEnum):
    NOTIFY = "notify"
    HOLD = "hold"


class HoldEndKind(StrEnum):
    DURATION = "duration"
    DEADLINE = "deadline"
    OPEN = "open"


@dataclass(frozen=True)
class HoldEnd:
    kind: HoldEndKind
    hours: float | None = None
    """For a duration: how long a Hold lasts from its creation."""
    deadline: datetime | None = None
    """For a deadline: timezone-aware."""


OPEN_ENDED = HoldEnd(HoldEndKind.OPEN)


WEEKDAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")


@dataclass(frozen=True)
class SearchSchedule:
    timezone: str
    days: frozenset[str]
    slots: tuple[tuple[str, str], ...]

    @cached_property
    def zone(self) -> ZoneInfo | None:
        try:
            return ZoneInfo(self.timezone)
        except (ValueError, ZoneInfoNotFoundError):
            return None

    def includes(self, now: datetime) -> bool:
        if self.zone is None:
            return False
        local = now.astimezone(self.zone)
        today = WEEKDAYS[local.weekday()] in self.days
        yesterday = WEEKDAYS[local.weekday() - 1] in self.days
        minute = local.strftime("%H:%M")
        for start, end in self.slots:
            if start < end:
                if today and start <= minute < end:
                    return True
            elif start > end and ((today and minute >= start) or (yesterday and minute < end)):
                return True
        return False


@dataclass(frozen=True)
class Request:
    name: str
    instance_type: str
    instance_count: int
    region: str
    availability_zone_ids: tuple[str, ...] | None
    """The AZ IDs to probe, in this order; None: any AZ ID that offers the type. The Request
    as probed, and as a Hold holds it, names the one AZ ID it asked."""
    mode: Mode = Mode.NOTIFY
    hold_end: HoldEnd = OPEN_ENDED
    """Hold mode only."""
    instance_match_criteria: InstanceMatchCriteria = InstanceMatchCriteria.OPEN
    """Hold mode only: notify Probes always use targeted matching."""
    hold_tags: tuple[tuple[str, str], ...] = ()
    """Hold mode only: the Request's Hold tags, as (key, value) pairs in the order written;
    each Hold carries them from its Create (``Config.create_tags``)."""
    groups: tuple[str, ...] = ()
    """Hold mode only: the Capacity Reservation groups, by name or ARN, its Hold joins once
    active, as written; a Hold keeps those its Request had when it was created."""
    partial: bool = False
    """Fewer instances than ``instance_count`` will do: a Probe that finds no capacity is
    retried with the count halved, and a Hold of fewer grows toward the full count."""
    request_candidates: str = field(kw_only=True)
    """The Request that owns this Candidate, whose mode it has. Every document Request runs
    its Candidates this way, one Candidate or several (``candidate_key``)."""
    full_count: int | None = None
    """Set only on the Request as a partial search probed or holds it with another count than
    configured (fewer, or more on a Hold grown by hand): the configured ``instance_count``,
    which is then the count asked for or held. None: ``instance_count`` is the configured
    count."""

    like: str | None = None
    platform: str = INSTANCE_PLATFORM
    tenancy: str = DEFAULT_TENANCY
    placement_group_arn: str | None = None
    copied_tags: tuple[tuple[str, str], ...] = ()
    """The Candidate’s copied tags, applied only to Holds."""
    search_schedule: SearchSchedule | None = None

    @property
    def unresolved_timezone(self) -> str | None:
        schedule = self.search_schedule
        return schedule.timezone if schedule and schedule.zone is None else None

    @property
    def zone_id(self) -> str | None:
        """The one AZ ID this Request names: pinned to it, or as probed; None for any or several."""
        ids = self.availability_zone_ids
        return ids[0] if ids is not None and len(ids) == 1 else None

    def in_zone(self, zone_id: str) -> Request:
        """This Request as a Probe in ``zone_id`` has it."""
        return replace(self, availability_zone_ids=(zone_id,))

    @property
    def wanted(self) -> int:
        """The instance count the Request is configured with."""
        return self.full_count or self.instance_count

    def asking(self, count: int) -> Request:
        """This Request as a Probe or Hold of ``count`` of its instances has it."""
        return replace(
            self, instance_count=count, full_count=self.wanted if count != self.wanted else None
        )

    @property
    def deadline(self) -> datetime | None:
        """A hold Request's deadline, if its Holds end at one."""
        if self.mode is Mode.HOLD and self.hold_end.kind is HoldEndKind.DEADLINE:
            return self.hold_end.deadline
        return None


@dataclass(frozen=True)
class CandidatesConfig:
    """A document Request as its Candidates share it: the name that keys its shared item,
    and its mode."""

    name: str
    mode: Mode
    request_id: int | None = None

    @property
    def key(self) -> str:
        return request_key(self.name, self.request_id)


def request_key(name: str, request_id: Any) -> str:
    return f"{name}~{request_id}" if type(request_id) is int and request_id > 0 else name


def request_id_of(key: str) -> int | None:
    suffix = key_owner(key).partition("~")[2]
    return int(suffix) if suffix.isascii() and suffix.isdecimal() else None


def display_key(key: str) -> str:
    return re.sub(r"~[0-9]+(?=/|$)", "", key, count=1)


def candidate_key(request: str, instance_type: str, region: str) -> str:
    """The name a Candidate's state is kept under: a Candidate is its (instance type, region),
    so adding, removing or reordering its Request's Candidates leaves every other Candidate's
    state where it was."""
    return f"{request}/{instance_type}@{region}"


def key_owner(key: str) -> str:
    """The Request that owns the Candidate key ``key`` (``candidate_key``): a Request name
    never has a ``/``, so the key's first part is it."""
    return key.partition("/")[0]


@dataclass(frozen=True)
class SkippedRequest:
    """A document Request skipped as a whole: its Candidates' state is not retired."""

    name: str
    not_yet_active: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class Config:
    name: str
    requests: tuple[Request, ...]
    skipped_requests: tuple[SkippedRequest, ...] = ()
    candidates: tuple[CandidatesConfig, ...] = ()
    probe_frequency: timedelta = DEFAULT_PROBE_FREQUENCY
    """How often the scheduler starts a cycle."""
    notify_cooldown: timedelta = DEFAULT_NOTIFY_COOLDOWN
    unused_hold_grace: timedelta = DEFAULT_UNUSED_HOLD_GRACE
    """How long a Hold may sit unused before its first unused-Hold Alert."""
    unused_hold_repeat: timedelta = DEFAULT_UNUSED_HOLD_REPEAT
    """How often the unused-Hold Alert repeats while the Hold stays unused."""
    extra_tags: Mapping[str, str] = field(default_factory=dict)
    recovery_only: bool = False
    """The Requests document couldn't be read or parsed: no Request runs, and the Cycle only
    finishes pending work, retiring nothing (fail closed)."""

    def retires(self, name: str) -> bool:
        """Whether the state ``name`` of a Candidate no Request runs is retired once its
        pending work is done: only once a document was read that no longer lists its
        Request, valid or skipped. A Candidate replaced in a listed Request (another type or
        region) is only settled."""
        request = key_owner(name)
        listed = {c.key for c in self.candidates} | {k for s in self.skipped_requests for k in s.keys or (s.name,)}
        return not self.recovery_only and request not in listed

    def create_tags(self, request: Request) -> dict[str, str]:
        """Merge stack, copied Candidate, Request Hold and ownership tags in precedence order.
        Notify uses only stack and ownership tags."""
        tags = dict(self.extra_tags)
        if request.mode is Mode.HOLD:
            tags.update(request.copied_tags)
            tags.update(request.hold_tags)
        key, value = MANAGED_BY_TAG
        return {**tags, key: value, STACK_TAG: self.name}

    def candidates_for(self, request_candidates: CandidatesConfig) -> list[Request]:
        """The list's candidates, in priority (list) order."""
        return [w for w in self.requests if w.request_candidates == request_candidates.key]

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any], document: list[Any] | None) -> Config:
        """The stack settings ``payload`` with the Requests document's Requests, each as
        written; ``document=None``: the document couldn't be read (``recovery_only``)."""
        name = payload.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9-]{0,31}", name):
            raise ValueError("name must start with a letter and contain 1–32 letters, digits or hyphens")
        extra_tags = payload.get("extra_tags", {})
        if errors := stack_tag_errors(extra_tags):
            raise ValueError("; ".join(errors))
        requests, candidates, skipped = _requests(document or [])
        return cls(
            requests=tuple(requests),
            skipped_requests=tuple(skipped),
            candidates=tuple(candidates),
            recovery_only=document is None,
            probe_frequency=(
                timedelta(minutes=payload["probe_frequency_minutes"])
                if "probe_frequency_minutes" in payload
                else DEFAULT_PROBE_FREQUENCY
            ),
            notify_cooldown=(
                timedelta(minutes=payload["notify_cooldown_minutes"])
                if "notify_cooldown_minutes" in payload
                else DEFAULT_NOTIFY_COOLDOWN
            ),
            unused_hold_grace=_positive(
                "unused_hold_grace_minutes",
                timedelta(minutes=payload["unused_hold_grace_minutes"])
                if payload.get("unused_hold_grace_minutes") is not None
                else DEFAULT_UNUSED_HOLD_GRACE,
            ),
            unused_hold_repeat=_positive(
                "unused_hold_repeat_hours",
                timedelta(hours=payload["unused_hold_repeat_hours"])
                if payload.get("unused_hold_repeat_hours") is not None
                else DEFAULT_UNUSED_HOLD_REPEAT,
            ),
            name=name,
            extra_tags=extra_tags,
        )


def _positive(setting: str, value: timedelta) -> timedelta:
    """``value``, a setting that must be some time: one that rounds to nothing (timedelta
    keeps whole microseconds) would make every unused Hold's reminder schedule undefined."""
    if value <= timedelta(0):
        raise ValueError(f"{setting} must be more than 0, and at least a microsecond")
    return value


def skip_reasons(document: list[Any]) -> list[tuple[str, ...]]:
    """Why the Cycle skips each entry of the Requests ``document``, in order: nothing for one
    it runs. Each entry of a duplicated name is skipped, each with the reason."""
    return [tuple(reasons) + tuple(f"Request {label!r} uses {f}, which this version doesn't run yet" for f in features)
            for label, features, reasons, _ in _classified(document, _owners(document))]


def _requests(document: list[Any]) -> tuple[list[Request], list[CandidatesConfig], list[SkippedRequest]]:
    """The document's valid Requests, as their Candidates, and its skipped ones: an invalid
    Request never stops another."""
    requests: list[Request] = []
    candidates: list[CandidatesConfig] = []
    skipped: list[SkippedRequest] = []
    owners = _owners(document)
    for label, features, reasons, built in _classified(document, owners):
        if built is not None:
            candidates.append(built[0])
            requests.extend(built[1])
            continue
        if label in owners and len(owners[label]) > 1 and any(s.name == label for s in skipped):
            continue  # skipped once, with the first
        skipped.append(SkippedRequest(label, features, tuple(reasons), tuple(owners[label])))
    return requests, candidates, skipped


def _owners(document: list[Any]) -> dict[str, list[str]]:
    owners: dict[str, list[str]] = defaultdict(list)
    for raw in document:
        if isinstance(raw, dict) and isinstance(raw.get("name"), str):
            owners[raw["name"]].append(request_key(raw["name"], raw.get("id")))
    return owners


def _classified(
    document: list[Any], owners: dict[str, list[str]],
) -> list[tuple[str, tuple[str, ...], list[str], tuple[CandidatesConfig, list[Request]] | None]]:
    """Each entry of ``document``: its label, the not-yet-active features it uses, why it is
    skipped, and, for one the Cycle runs, its owner and Candidates. ``owners``: ``_owners(document)``."""
    classified: list[tuple[str, tuple[str, ...], list[str], tuple[CandidatesConfig, list[Request]] | None]] = []
    for index, raw in enumerate(document):
        name = raw.get("name") if isinstance(raw, dict) else None
        label = name if isinstance(name, str) else f"<requests[{index}]>"
        features = tuple(f for f, used in NOT_YET_ACTIVE.items() if isinstance(raw, dict) and used(raw))
        reasons: list[str] = []
        if isinstance(name, str) and len(owners[name]) > 1:
            reasons.append(f"Request {name!r} name is duplicated in the document")
        if not features:
            validated = validate_request(raw)
            if isinstance(validated, list):
                reasons.extend(validated)
        built = None
        if not reasons and not features:
            owner = CandidatesConfig(raw["name"], Mode(raw["mode"]), raw.get("id"))
            try:
                built = (owner, [_candidate(raw, candidate, owner) for candidate in raw["candidates"]])
            except (ValueError, OverflowError) as exc:
                reasons.append(f"Request {name!r} {exc}")
        classified.append((label, features, reasons, built))
    return classified


def _candidate(raw: Mapping[str, Any], candidate: Mapping[str, Any], owner: CandidatesConfig) -> Request:
    """The Candidate ``candidate`` of the valid document Request ``raw``, as the engine runs
    it: with its Request's mode, Hold end, matching and search schedule."""
    schedule = raw.get("search_schedule")
    request = Request(
        search_schedule=SearchSchedule(
            schedule["timezone"], frozenset(schedule["days"]),
            tuple((slot[:5], slot[6:]) for slot in schedule["slots"]),
        ) if schedule is not None else None,
        name=candidate_key(owner.key, candidate["instance_type"], candidate["region"]),
        instance_type=candidate["instance_type"],
        instance_count=candidate["instance_count"],
        region=candidate["region"],
        availability_zone_ids=_zone_ids(candidate.get("availability_zone_ids")),
        like=candidate.get("like"), platform=candidate.get("platform", INSTANCE_PLATFORM),
        tenancy=candidate.get("tenancy", DEFAULT_TENANCY), placement_group_arn=candidate.get("placement_group_arn"),
        copied_tags=tuple(candidate.get("tags", {}).items()),
        partial=candidate["partial"],
        request_candidates=owner.key,
    )
    if owner.mode is Mode.NOTIFY:
        return request
    return replace(
        request,
        mode=Mode.HOLD,
        hold_end=hold_end(raw.get("hold_end")),
        instance_match_criteria=InstanceMatchCriteria(
            raw.get("instance_match_criteria") or InstanceMatchCriteria.OPEN
        ),
        hold_tags=tuple((raw.get("tags") or {}).items()),
        groups=tuple(raw.get("groups") or ()),
    )


def _zone_ids(raw: list[str] | None) -> tuple[str, ...] | None:
    """The contract's ``availability_zone_ids``: AZ IDs in the user's order, or null for any."""
    if raw is None:
        return None
    if not raw or len(set(raw)) != len(raw):
        raise ValueError(f"availability_zone_ids {raw!r} must list one or more AZ IDs, each once")
    return tuple(raw)


def hold_end(raw: Mapping[str, Any] | None) -> HoldEnd:
    """A hold_end from the contract; omitted means open."""
    if raw is None:
        return OPEN_ENDED
    kind = HoldEndKind(raw["kind"])
    match kind:
        case HoldEndKind.DURATION:
            return HoldEnd(kind, hours=float(raw["hours"]))
        case HoldEndKind.DEADLINE:
            deadline = datetime.fromisoformat(raw["deadline"])
            if deadline.tzinfo is None:
                raise ValueError(f"hold_end deadline {raw['deadline']!r} has no UTC offset")
            return HoldEnd(kind, deadline=deadline)
        case HoldEndKind.OPEN:
            return OPEN_ENDED
