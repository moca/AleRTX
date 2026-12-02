"""The cycle engine: all of AleRTX's policy behind one entry point, ``run_cycle``.

Given the configured Requests and the current time, it sends the Probes that are due through
the AWS adapter, persists each Request's state through the state store and sends Alerts
through the notifier. It sees all three only through the interfaces below and in
``alertx.ports``, so it never imports boto3.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum
from functools import partial
from typing import Any, NamedTuple, Protocol

from alertx.quota import Quota, RegionalQuota
from alertx.validation import tag_budget_error
from alertx.config import STACK_TAG, Config, CandidatesConfig, HoldEndKind, Mode, Request, display_key, key_owner, request_id_of
from alertx.ports import (
    CLIENT_TOKEN_TAG,
    Aws,
    CreatedReservation,
    CreateReadTimeout,
    CreateRejected,
    InstanceMatchCriteria,
    ProbeOutcome,
    QuotaLimit,
    Retryable,
    UncertainCreate,
    ReservationReading,
    CreateReservationParameters,
    ReservationState,
)
from alertx.probe_match import TERMINAL_STATES, check_token, created_by
from alertx.timing import CALL_SECONDS, CREATE_CALL_SECONDS, MAX_WORKERS

PROBE_END_BACKSTOP = timedelta(hours=1)
"""A notify Probe's reservation ends by itself this long after the cycle starts (AWS ends it
within an hour after that), so even one AleRTX loses track of stops billing."""
ENDED_STATES = frozenset({ReservationState.CANCELLED, ReservationState.EXPIRED})
"""Terminal states that say nothing about capacity now: a reservation that held capacity and
was ended. A failed one never got capacity, so it is a miss like any other."""
LIMITED_EXPIRY_GRACE = timedelta(hours=1)
"""AWS expires a limited reservation at most this long after its EndDate."""
UNFOUND_CREATE_SPAN = timedelta(minutes=60)
UNFOUND_CREATE_LOOKUPS = 3
"""A Create only looked up, never sent again (one of a removed or skipped Request in Recovery,
or in an AZ ID or region its Request no longer lists, or a notify one past its EndDate), is
given up only once at least this many tag lookups, spanning at least this long, found
nothing: EC2's Describe can lag a Create by minutes (docs/adr/0004-hold-mode.md)."""
RELEASE_CHECK_DELAYS_S = (1.0, 2.0)
"""Waits between the checks that a cancelled reservation reads as released: three checks
over about three seconds, because AWS may not report the new state at once."""


REQUEST_BUDGET_SECONDS = 27.0
"""Maximum Request work budget. Budget + drain + diagnostic and return reserve + startup ≤ timeout < lease."""

RELEASE_CLEANUP_SECONDS = 2 * CALL_SECONDS
"""What a release keeps of its invocation's time, past its work, for the read and the
conditional write that end its Lease when its work is cut short."""

REQUEST_LEASE = timedelta(minutes=2)
"""How long a cycle's claim on a Request lasts at most, from the claim, if the cycle dies
before it ends the lease. It must exceed the Lambda timeout."""
LEASE_SLACK = timedelta(seconds=10)
"""How much shorter than the Probe frequency a lease is, so that it can't hold up the next
cycle: that cycle may start a little early, or claim the Request sooner after its start."""


type QuotaBlockKey = tuple[str, int | None]


class AlertKind(StrEnum):
    TAG_LIMIT = "tag_limit"
    QUOTA_BLOCKED = "quota_blocked"
    AVAILABLE = "available"
    GONE = "gone"
    HOLD = "hold"
    """A hold Probe succeeded: AleRTX keeps its reservation as a Hold."""
    HOLD_GROWN = "hold_grown"
    """A partial Hold grew toward its Request's full count."""
    HOLD_ENDED = "hold_ended"
    UNUSED_HOLD = "unused_hold"
    """No instance has used a Hold for the unused-Hold grace, or for another repeat interval."""
    SCHEDULE_TIMEZONE_UNRESOLVED = "schedule_timezone_unresolved"
    DEADLINE_PASSED = "deadline_passed"
    """A deadline Request found no capacity before its deadline, and is no longer probed."""
    GROUP_JOIN_FAILED = "group_join_failed"
    """A Hold did not join one of its Request's Capacity Reservation groups: it is kept, and
    the join is tried again each Cycle; the Alert gives the command to join it by hand."""
    CREATE_NOT_FOUND = "create_not_found"
    """The tag lookups of an interrupted Create only looked up (its Request removed or
    skipped, or no longer listing its AZ ID or region) never found its reservation: AleRTX
    gives it up and never replays it. A configured, valid Request then probes afresh."""


class HoldEndReason(StrEnum):
    """How a Hold ended."""

    ENDED = "ended"
    """AleRTX cancelled it once its end time passed."""
    EXPIRED = "expired"
    """AWS expired it: at its EndDate, or earlier."""
    CANCELLED = "cancelled"
    """It was cancelled outside AleRTX."""
    FAILED = "failed"
    """AWS reports it failed."""
    GONE = "gone"
    """AWS no longer knows it."""
    RELEASED = "released"
    """AleRTX cancelled it because the admin released it (``alertx release``)."""


@dataclass(frozen=True)
class Hold:
    """A hold Probe's reservation, kept for the user until it ends."""

    reservation_id: str
    request: Request
    """The Request as it was probed: the reservation is in its region, and its end applies.
    Its instance count is the count held (``Request.asking``), which a partial Hold grows."""
    created_at: datetime
    """When it was created: the start of the cycle whose Probe created it, or, for one a
    replay found, its StartDate as EC2 reports it."""
    end_date: datetime | None
    """When it ends, the EndDate its Create asked for; None: open-ended."""
    ending: bool = False
    """AleRTX has sent, or is about to send, its Cancel: a cancelled state is AleRTX's."""
    missing_since: datetime | None = None
    """The start of the Cycle that first read it not found, since it last read otherwise."""
    in_use: bool = False
    """The last check that read its counts found an instance using it."""
    unused_since: datetime | None = None
    """The start of the Cycle that found it unused again after it was in use; None: unused
    since ``created_at``, or in use. Its unused-Hold grace counts from then."""
    reminded_at: datetime | None = None
    """When its last unused-Hold Alert in this unused stretch was due: the grace's end, or
    a whole number of repeat intervals after it; None: none yet."""
    modify_floor: int | None = None
    """A partial Hold's grow intent: the largest instance count a Modify was, or is about to
    be, sent for that may have taken, saved before it. No Modify ever asks for fewer, so the
    Hold never shrinks; only its definite refusal on a first send, or a read of at least
    that count, ends it. None: no such count above the held one."""
    released_at: datetime | None = None
    """When the admin released it (``alertx release``, ``release_hold``): from then on it ends
    as one past its end time does, whatever its end time, and a later Cycle sends the Cancel
    again until it reads released."""
    joined: tuple[str, ...] = ()
    """Its Request's Capacity Reservation groups it has joined, as the Request names them."""
    join_error: str = ""
    """Why it has not joined the rest yet, as the last try that AWS answered found."""
    join_alerted: bool = False
    """Its join-failed Alert is queued or sent: the latch that keeps it to one per unresolved
    Hold, whatever a later try finds (an unknown one clears ``join_error``, never this). Only
    joining every group clears it, and drops the Alert if it is still queued."""
    join_unknown: str = ""
    """The groups the last try could not read (throttled, timed out, out of budget), and why:
    tried again next Cycle, without an Alert."""

    @property
    def unjoined(self) -> tuple[str, ...]:
        return tuple(g for g in self.request.groups if g not in self.joined)

    def reminder_due(self, now: datetime, grace: timedelta, repeat: timedelta) -> datetime | None:
        """The latest unused-Hold Alert due at ``now`` and not yet queued, for a Hold read
        unused then; None: none is due."""
        first = (self.unused_since or self.created_at) + grace
        if now < first:
            return None
        due = first + repeat * ((now - first) // repeat)
        return due if self.reminded_at is None or due > self.reminded_at else None


def join_command(group: str, arn: str, region: str) -> str:
    """The AWS CLI command that joins the reservation ``arn`` to the Capacity Reservation group
    ``group`` by hand: as the join-failed Alert and ``alertx status`` give it. ``--group=``
    keeps a name that starts with ``-`` a value: the AWS CLI reads ``--group -pool`` as an option."""
    return f"aws resource-groups group-resources --group={group} --resource-arns {arn} --region {region}"


@dataclass(frozen=True)
class Alert:
    kind: AlertKind
    request: Request
    hold: Hold | None = None
    """For Hold Alerts: the Hold they are about."""
    reason: HoldEndReason | None = None
    """For a Hold ended Alert: how it ended."""
    unresolved_timezone: str | None = None
    tag_error: str = ""
    quota_message: str = ""
    zone_name: str | None = None
    """The AZ name of its AZ ID in this account, read as it is sent; never saved."""
    client_token: str = ""
    """For a Create not found Alert: the client token its reservation, if any, is tagged with."""
    reservation_arn: str = ""
    """For a group join failed Alert: the Hold's ARN, which its join commands name."""

    @property
    def reported(self) -> Request:
        """The Request it reports on: as its Hold holds it, if it has one, else as probed."""
        return self.hold.request if self.hold is not None else self.request


@dataclass(frozen=True)
class ProbeIntent:
    """A Probe about to be sent, recorded when its cycle claims the Request: everything needed
    to send exactly the same Create again."""

    client_token: str
    """New for each Probe; every retry of that Probe reuses it, so AWS returns the
    reservation the first attempt created instead of creating another."""
    request: Request
    end_date: datetime | None
    """The reservation's EndDate; None: unlimited (an open-ended Hold)."""
    tags: Mapping[str, str]
    """The reservation tags as configured when the Probe was first sent."""
    searching: bool = False
    """One attempt of a search over offering AZ IDs or halved counts: a definite miss
    settles only this attempt, and the search goes on; its last miss settles the Request."""
    unseen_since: datetime | None = None
    """For a hold Probe: the start of the Cycle whose replay found no capacity and whose
    client-token lookup found nothing. EC2 reads are eventually consistent, so the intent
    is dropped only once a lookup at least one Probe frequency later finds nothing too."""
    unseen_lookups: int = 0
    """For a Create only looked up (its AZ ID no longer listed): how many tag lookups since
    ``unseen_since`` found nothing."""


@dataclass(frozen=True)
class PendingRelease:
    reservation_id: str
    request: Request
    """The Request as it was probed: the reservation is in its region."""
    probed_at: datetime
    """The start of the cycle whose Probe created the reservation."""
    outcome: ProbeOutcome | None = None
    """What that Probe found, once known; it takes effect, with its Alert and cooldown, when
    the reservation is released."""
    searching: bool = False
    """Its Probe was one attempt of a search (``ProbeIntent.searching``): a miss settles
    nothing about the Request."""
    provisioning: bool = False
    """AWS was still provisioning the reservation when it was recorded. With no outcome, the
    check of how provisioning ended was cut short: the state a later cycle reads decides."""
    end_date: datetime | None = None
    """The EndDate its Create asked for: a hold Probe's reservation that finishes
    provisioning active becomes a Hold that ends then."""
    created_at: datetime | None = None
    """When EC2 created it (its StartDate), if a replay found it; such a reservation that
    becomes a Hold was created then, not when it was probed."""
    missing_since: datetime | None = None
    """The start of the Cycle that first read it not found."""


@dataclass(frozen=True)
class RequestState:
    last_outcome: ProbeOutcome | None = None
    """What the last Probe found, as the baseline of the next Probe's Alert: cleared when a
    Hold ends, so that a Request edited to notify Alerts afresh."""
    last_probe: ProbeOutcome | None = None
    """What the last Probe found, as ``alertx status`` reports it: never cleared."""
    probed_at: datetime | None = None
    """When the Probe that found ``last_probe`` was sent: the start of its Cycle."""
    cooldown_until: datetime | None = None
    probe_intent: ProbeIntent | None = None
    """A Probe whose outcome is not saved yet; cleared with it. A later cycle that finds it
    set sends the same Create again, in case the first one created a reservation, unless
    its EndDate has passed: a notify Probe's is then dropped, and a hold Probe's is looked
    up by its client-token tag instead; in Recovery it is only ever looked up. A configured
    notify Request's no-capacity replay retains the token until expiry; a hold Probe's is dropped
    once two lookups a Probe frequency apart find nothing, or once AWS would have
    expired it."""
    pending_release: PendingRelease | None = None
    """A Probe's reservation, recorded before cancelling it and cleared once AWS reports it
    released. While set, the reservation may still be active and billing."""
    pending_alerts: tuple[Alert, ...] = ()
    """Alerts this Request has earned but not yet published, oldest first; each is saved with
    the outcome that earned it, so a failed publish is retried without probing again, and
    they are published in order (a standard SNS topic may deliver them in another). Each
    describes the Request as it was probed. Only a Hold's check and end go on while they
    wait, so a Hold's end can queue behind its creation."""
    hold: Hold | None = None
    """The Request's active Hold. While set, the Request is not probed, and each Cycle checks
    the Hold and ends it on time, even once the Request no longer runs."""
    quota_blocked: QuotaBlockKey | None = None
    passed_deadline: datetime | None = None
    """The deadline that has passed for this Request: while it is the configured one, the
    Request is not probed again and its deadline passed Alert, if any, has been earned."""
    won_request_candidates: str | None = None
    """The hold list this Request's Hold finished, saved in the same write as the Hold and
    kept after it ends: the list never probes again, even if its own item missed that."""

    unresolved_timezone: str | None = None
    schedule_open: bool | None = None
    """Last observed local search window, or None for continuous search."""

    tag_error: str | None = None
    """The terminal tag-budget refusal already reported for this Candidate."""

    def after_probe(self, outcome: ProbeOutcome, probed_at: datetime) -> RequestState:
        """Clear the previous Probe's work while preserving Request and Candidate history."""
        return RequestState(
            last_outcome=outcome,
            last_probe=outcome,
            probed_at=probed_at,
            schedule_open=self.schedule_open,
            unresolved_timezone=self.unresolved_timezone,
            won_request_candidates=self.won_request_candidates,
        )

    @property
    def has_pending_work(self) -> bool:
        """Work a Cycle must finish even if the Request no longer runs."""
        return bool(self.pending_alerts) or any(
            work is not None for work in (self.probe_intent, self.pending_release, self.hold)
        )


@dataclass(frozen=True)
class InFlight:
    """A candidate that may have sent a Create for its list, recorded on the list's
    item, under its lease, before the candidate sends it or writes its own intent."""

    candidate: str
    region: str
    instance_type: str
    availability_zone_id: str | None
    """The AZ ID asked for; None: one of the Request's offered AZ IDs, until a Create picks one."""
    client_token: str | None = None
    """The Create's client token, once known: the candidate's item has it too."""

    @classmethod
    def of(cls, request: Request, client_token: str | None = None) -> InFlight:
        return cls(request.name, request.region, request.instance_type, request.zone_id, client_token)


@dataclass(frozen=True)
class CandidatesState:
    """State shared by a Request’s Candidates, in its own item. Each Candidate also keeps its own state."""

    finished: bool = False
    """A hold list's first Hold has finished it: no candidate probes again, ever."""
    winner: str | None = None
    """The candidate whose Hold finished it."""
    reservation_id: str | None = None
    """That Hold's reservation, if it was still held when the list saw it finish."""
    in_flight: InFlight | None = None
    """The candidate whose Create may not be resolved yet, whatever the document says now:
    the list settles it first and probes no other candidate until it is. Cleared only once
    that candidate's item shows no work the list sent (a definite miss, or a notify Probe
    released), whatever work of its own it has since, or the win is saved here."""


@dataclass(frozen=True)
class Probe:
    request: str
    availability_zone_id: str
    instance_count: int
    outcome: ProbeOutcome
    reservation_id: str | None


@dataclass(frozen=True)
class CycleResult:
    probes: list[Probe]
    alerts: list[Alert]
    transient_requests: list[str] = field(default_factory=list)
    recovered_requests: list[str] = field(default_factory=list)
    """Requests that no longer run (removed, or skipped as not yet active) whose pending work
    this Cycle finished or advanced."""
    transient_candidates: list[str] = field(default_factory=list)
    """Requests with multiple Candidates whose own item couldn't be read or written this Cycle."""


class _RequestRun(NamedTuple):
    probe: Probe | None
    alerts: list[Alert]
    """The Alerts this Cycle published, in order."""
    worked: bool
    """The Cycle claimed the Request and worked on it."""
    state: RequestState | None = None
    """The Request's state as the Cycle left it."""


class StateConflict(RuntimeError):
    """Another Cycle changed the Request since this Cycle read it."""


class CandidatesReadError(RuntimeError):
    """AWS could not read the Request's shared item."""


class StateStore(Protocol):
    def record_error(self, name: str, message: str, at: datetime) -> None: ...

    def load(self, request_name: str) -> RequestState: ...

    def claim(
        self, request_name: str, now: datetime, until: datetime, intent: ProbeIntent | None
    ) -> bool:
        """Lease the loaded Request to this cycle, recording ``intent`` if set; False if another
        invocation has it."""
        ...

    def save(self, request_name: str, state: RequestState, *, end_lease: bool = False) -> None: ...

    def outstanding_page(self, start: Any = None) -> tuple[list[str], Any]:
        """One page of the names of the Requests whose state has pending work, configured
        or not, from ``start`` (None: the first page), and where the next page starts
        (None: this was the last)."""
        ...

    def retire(self, request_name: str) -> None:
        """Mark the claimed state of a Request that is no longer configured retired: no state,
        no pending work, and writes from anyone who read it before still fail."""
        ...

    def peek(self, request_name: str) -> RequestState:
        """The Request's state as saved now, without taking the read as this Cycle's own: its
        own run keeps its version and lease."""
        ...

    def load_request_candidates(self, request_candidates_name: str) -> CandidatesState: ...

    def peek_request_candidates(self, request_candidates_name: str) -> CandidatesState:
        """The list's state as saved now, read as ``peek`` reads a Request."""
        ...

    def claim_request_candidates(self, request_candidates_name: str, now: datetime, until: datetime) -> bool:
        """Lease the loaded list to this cycle, as ``claim`` leases a Request; False if
        another invocation has it."""
        ...

    def save_request_candidates(self, request_candidates_name: str, state: CandidatesState, *, end_lease: bool = False) -> None: ...


class Notifier(Protocol):
    def send(self, alert: Alert) -> None: ...


class ReleaseNotVerified(RuntimeError):
    """A notify Probe's reservation was cancelled but AWS does not report it released."""


def run_cycle(
    config: Config,
    now: datetime,
    aws: Aws,
    store: StateStore,
    notifier: Notifier,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], datetime] | None = None,
    *,
    cycle_budget_seconds: float | None = None,
) -> CycleResult:
    """Run one cycle that started at ``now``. ``clock`` tells the time during the cycle;
    by default, ``now`` plus the time elapsed since the call."""
    if clock is None:
        started = time.monotonic()

        def clock() -> datetime:
            return now + timedelta(seconds=time.monotonic() - started)

    cycle_started = time.monotonic()
    for region in dict.fromkeys(request.region for request in config.requests):
        aws.prepare_region(region)
    deadline = cycle_started + cycle_budget_seconds if cycle_budget_seconds is not None else None
    lease = _lease(config)
    budget = min(
        REQUEST_BUDGET_SECONDS, lease.total_seconds() - CREATE_CALL_SECONDS - LEASE_SLACK.total_seconds()
    )
    work_until = time.monotonic() + budget
    recovery_seconds = CREATE_CALL_SECONDS + CALL_SECONDS
    if deadline is not None:
        work_until = min(work_until, deadline - recovery_seconds)
    # Threads start only as calls need them, and each Request runs one call at a time.
    pool = ThreadPoolExecutor(max_workers=MAX_WORKERS)
    io = _RequestIO(pool, work_until, sleep)
    recovery = _RequestIO(pool, work_until + recovery_seconds, sleep)
    request_clock = clock
    # A search schedule is the Request's: every Candidate of it has the same one, evaluated
    # once per Request.
    schedules = {w.request_candidates: w.search_schedule for w in config.requests}
    schedule_open_by_request = {name: s.includes(now) for name, s in schedules.items() if s}
    configured = {request.name for request in config.requests}
    transient_candidates: list[str] = []

    async def failed(name: str, exc: Exception) -> None:
        """Log a Request's failure, and record it on the Request unless another Cycle has it."""
        logging.getLogger(__name__).error("Request %s failed", display_key(name), exc_info=exc)
        if not isinstance(exc, StateConflict):
            try:
                message = str(exc) or type(exc).__name__
                await recovery.call(store.record_error, name, message, request_clock())
            except Exception:
                logging.getLogger(__name__).exception("Could not record failure for %s", display_key(name))

    recovery_loaded: dict[str, RequestState] = {}

    async def peek_outside(name: str) -> RequestState:
        # Recovery may settle this Candidate before or during the Request's read.
        if name not in recovery_loaded:
            observed = await io.call(store.peek, name)
            # Check again because Recovery may have loaded the Candidate during the peek.
            return recovery_loaded.get(name, observed)
        return recovery_loaded[name]

    async def recover(name: str) -> _RequestRun | None:
        """Finish the pending work of the Candidate ``name``, which no Request runs."""
        try:
            async with asyncio.timeout(max(0, work_until - time.monotonic())):
                loaded = await io.call(store.load, name)
                recovery_loaded[name] = loaded
                return await _run_request(
                    config, name, None, now, aws, store, notifier, sleep, request_clock, io,
                    retire=config.retires(name), loaded=loaded,
                )
        except Exception as exc:
            await failed(name, exc)
            return None

    async def run_candidates(request_candidates: CandidatesConfig) -> list[tuple[str, _RequestRun | None]]:
        """Run a list as a whole, its candidates one after another; a candidate it never reached
        is idle, unless the list failed (then it is transient, with the list's failure
        recorded on it)."""
        runs: dict[str, _RequestRun | None] = {}
        candidates = config.candidates_for(request_candidates)
        recorded: set[str] = set()

        async def candidate_failed(name: str, exc: Exception) -> None:
            recorded.add(name)
            await failed(name, exc)

        try:
            async with asyncio.timeout(max(0, work_until - time.monotonic())):
                await _run_request_candidates(
                    config, request_candidates, now, aws, store, notifier, sleep, request_clock, io, runs,
                    candidate_failed, peek_outside, schedule_open_by_request.get(request_candidates.key),
                )
        except Exception as exc:
            logging.getLogger(__name__).exception("Request %s failed", request_candidates.name)
            transient_candidates.append(request_candidates.key)
            # The budget's own cut-off is a bare TimeoutError.
            reason = str(exc) or ("timed out" if isinstance(exc, TimeoutError) else type(exc).__name__)
            for request in candidates:
                if runs.get(request.name) is None and request.name not in recorded:
                    try:
                        await recovery.call(store.load, request.name)  # its version, to record on
                    except Exception:
                        logging.getLogger(__name__).exception("Could not read %s", display_key(request.name))
                    await failed(request.name, RuntimeError(f"Request {request_candidates.name}: {reason}"))
            return [(w.name, runs.get(w.name)) for w in candidates]
        idle = _RequestRun(None, [], worked=False)
        return [(w.name, runs.get(w.name, idle)) for w in candidates]

    async def recover_unconfigured_with_pending_work(
        recoveries: dict[str, asyncio.Task[_RequestRun | None]],
    ) -> None:
        """Start recovery, and only recovery, for the removed and skipped Requests whose state
        has pending work, as each index page returns them: a slow index delays none of the
        work already found. Each page is its own admitted call, so discovery starts no page
        it can't finish within the budget; the names found before it ran out still run."""

        def start(page: list[str]) -> None:
            for name in page:
                if name not in configured and name not in recoveries:
                    recoveries[name] = asyncio.ensure_future(recover(name))

        try:
            async with asyncio.timeout(max(0, work_until - time.monotonic())):
                page, after = await io.call(store.outstanding_page)
                start(page)
                while after is not None:
                    page, after = await io.call(store.outstanding_page, after)
                    start(page)
        except Exception:
            logging.getLogger(__name__).exception("Could not look up all pending work")

    async def collect() -> CycleResult:
        # Requests run in parallel; a Request's Candidates run in turn.
        runs = [asyncio.ensure_future(run_candidates(g)) for g in config.candidates if config.candidates_for(g)]
        recoveries: dict[str, asyncio.Task[_RequestRun | None]] = {}
        await recover_unconfigured_with_pending_work(recoveries)
        configured_runs = [pair for pairs in await asyncio.gather(*runs) for pair in pairs]
        names = sorted(recoveries)
        recovered = await asyncio.gather(*(recoveries[name] for name in names))
        report = CycleResult([], [], transient_candidates=sorted(transient_candidates))
        for name, result in [*configured_runs, *zip(names, recovered, strict=True)]:
            if result is None:
                report.transient_requests.append(name)
                continue
            if result.worked and name not in configured:
                report.recovered_requests.append(name)
            if result.probe:
                report.probes.append(result.probe)
            report.alerts.extend(result.alerts)
        return report

    try:
        return asyncio.run(collect())
    finally:
        # Deliberate backstop: join every worker before Lambda can freeze the invocation.
        pool.shutdown(wait=True, cancel_futures=True)


def _lease(config: Config) -> timedelta:
    """How long a Cycle's claim on a Request or a list lasts at most."""
    return min(REQUEST_LEASE, config.probe_frequency - LEASE_SLACK)


class ReleaseOutcome(StrEnum):
    """What ``release_hold`` did."""

    VERIFIED = "verified"
    """AWS reports the Hold released, and its Hold ended Alert is sent."""
    STARTED = "started"
    """Released, but not yet seen released, or its Alert not yet sent: the next Cycle
    finishes it, as it finishes any Hold's end."""
    BUSY = "busy"
    """A Cycle holds the Candidate's Lease: nothing was done."""
    NOT_HELD = "not_held"
    """The Candidate holds no such reservation (any more)."""
    NOT_FOUND = "not_found"
    """AWS doesn't report the reservation now: nothing was done. If it is gone, the Cycles
    end the Hold."""
    NOT_OURS = "not_ours"
    """The reservation doesn't carry this stack's ``alertx:stack`` tag: nothing was done."""


class ReleaseResult(NamedTuple):
    """What ``release_hold`` did, and, once ``VERIFIED``, why its Hold ended Alert says the
    Hold ended."""

    outcome: ReleaseOutcome
    ended: HoldEndReason | None = None


class LeaseUnknown(RuntimeError):
    """A release's claim got no reply: whether the release holds the Candidate's Lease, until
    it runs out, is unknown. Nothing was cancelled, as the claim precedes the Cancel."""


class _ClaimTracking:
    """``store``, recording whether this invocation sent its claim on the Candidate, and
    whether the claim answered that it holds the Lease."""

    def __init__(self, store: StateStore) -> None:
        self._store = store
        self.sent = False
        self.claimed = False

    def claim(self, request_name: str, now: datetime, until: datetime, intent: ProbeIntent | None) -> bool:
        self.sent = True
        self.claimed = self._store.claim(request_name, now, until, intent)
        return self.claimed

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)


def release_hold(
    config: Config,
    name: str,
    reservation_id: str,
    now: datetime,
    aws: Aws,
    store: StateStore,
    notifier: Notifier,
    sleep: Callable[[float], None] = time.sleep,
    *,
    deadline: float,
) -> ReleaseResult:
    """End the Hold ``reservation_id`` of the Candidate ``name`` now, for the admin, by the
    Cycle's own path: under the Candidate's Lease, as Recovery finishes pending work, its
    Hold check cancels it, verifies it and sends its Hold ended Alert, and a Hold that isn't
    seen released stays released for the next Cycle to finish. A Cycle never works on the
    Candidate meanwhile, so the Cancel is sent once, and the Alert once under the Lease (at
    least once, as every Alert: ``alertx.store``). A reservation without this stack's tag is
    never cancelled (IAM denies it too).

    ``deadline`` (``time.monotonic``) is when the invocation must stop: the work stops
    ``RELEASE_CLEANUP_SECONDS`` before it, so a release cut short still ends its Lease."""
    started = time.monotonic()

    def clock() -> datetime:
        return now + timedelta(seconds=time.monotonic() - started)

    pool = ThreadPoolExecutor(max_workers=1)
    io = _RequestIO(pool, deadline - RELEASE_CLEANUP_SECONDS, sleep)
    cleanup = _RequestIO(pool, deadline, sleep)
    tracked = _ClaimTracking(store)

    async def release() -> ReleaseOutcome | ReleaseResult:
        state = await io.call(store.load, name)
        hold = state.hold
        if hold is None or hold.reservation_id != reservation_id:
            return ReleaseOutcome.NOT_HELD
        aws.prepare_region(hold.request.region)
        reading = await io.call(aws.capacity_reservation, hold.request.region, reservation_id)
        if reading is None:
            return ReleaseOutcome.NOT_FOUND
        if reading.tags.get(STACK_TAG) != config.name:
            return ReleaseOutcome.NOT_OURS
        try:
            run = await _run_request(
                config, name, None, now, aws, tracked, notifier, sleep, clock, io,
                retire=config.retires(name), loaded=state, release=True,
            )
        except Exception as exc:
            logging.getLogger(__name__).exception("Release of %s left unfinished", reservation_id)
            if tracked.sent and not tracked.claimed:
                raise LeaseUnknown(str(exc) or type(exc).__name__) from exc
            if not tracked.claimed:
                raise
            after = await cleanup.call(store.peek, name)
            try:
                # Unlike a failed Cycle's, its Lease ends now, so the next Cycle finishes it
                # even if it starts within the Lease.
                await cleanup.call(store.save, name, after, end_lease=True)
            except StateConflict:
                pass  # a Cycle has it since, or this release's last write is unknown
            ending = after.hold is not None and after.hold.released_at is not None
            if ending or any(a.kind is AlertKind.HOLD_ENDED for a in after.pending_alerts):
                return ReleaseOutcome.STARTED
            raise
        if not run.worked:
            return ReleaseOutcome.BUSY
        assert run.state is not None
        if run.state.hold is not None:
            return ReleaseOutcome.STARTED
        return ReleaseResult(ReleaseOutcome.VERIFIED, next(
            (a.reason for a in run.alerts if a.kind is AlertKind.HOLD_ENDED), None
        ))

    try:
        found = asyncio.run(release())
        return found if isinstance(found, ReleaseResult) else ReleaseResult(found)
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


class _RequestIO:
    """Run one blocking port call at a time for each cancellable Request coroutine."""

    def __init__(self, pool: ThreadPoolExecutor, deadline: float, sleep: Callable[[float], None]) -> None:
        self.sleep = sleep
        self.pool = pool
        self.deadline = deadline
        self.quotas: dict[str, RegionalQuota] = {}
        self.cache: dict[tuple[Any, ...], Any] = {}
        self.locks: dict[tuple[Any, ...], asyncio.Lock] = {}
        self.announce: Callable[[ProbeIntent], Awaitable[None]] | None = None
        """Called before each fresh Create (not a replay's): a candidate's
        records it on its list's item first."""

    def announcing(self, announce: Callable[[ProbeIntent], Awaitable[None]]) -> _RequestIO:
        """This IO, with the same budget, quotas and cache, calling ``announce`` before each
        fresh Create."""
        io = copy.copy(self)
        io.announce = announce
        return io

    async def quota(self, request: Request, aws: Aws) -> Quota | None:
        return await self.regional_quota(request.region).check(request, aws, self.cached)

    def regional_quota(self, region: str) -> RegionalQuota:
        return self.quotas.setdefault(region, RegionalQuota())

    async def retry[**P, T](
        self, allowance: float, fn: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
    ) -> T:
        for delay in (0.1, 0.2, 0.4):
            try:
                return await self.call_with_allowance(allowance, fn, *args, **kwargs)
            except CreateReadTimeout:
                raise
            except Retryable:
                if self.deadline - time.monotonic() < delay + allowance:
                    raise
                await self.call_with_allowance(delay, self.sleep, delay)
        return await self.call_with_allowance(allowance, fn, *args, **kwargs)

    async def cached(self, fn: Callable[..., Any], *args: Any) -> Any:
        key = (fn, *args)
        async with self.locks.setdefault(key, asyncio.Lock()):
            if key not in self.cache:
                self.cache[key] = await self.retry(CALL_SECONDS, fn, *args)
            return self.cache[key]

    async def best_effort(self, fn: Callable[..., Any], *args: Any, reserve: float) -> Any:
        """``fn(*args)`` sent at most once per Cycle, never retried, and only while it leaves
        ``reserve`` seconds of budget for what must follow, checked again as a worker starts
        it, so one queued behind busy workers is skipped; None if it is skipped or fails.
        A failure is kept for the Cycle like a result."""
        key = (fn, *args)
        async with self.locks.setdefault(key, asyncio.Lock()):
            if key in self.cache:
                return self.cache[key]
            if self.deadline - time.monotonic() < CALL_SECONDS + reserve:
                return None
            try:
                self.cache[key] = await self.call_with_allowance(CALL_SECONDS + reserve, fn, *args)
            except Exception:
                logging.getLogger(__name__).warning("Best-effort %s%r failed", fn.__name__, args, exc_info=True)
                self.cache[key] = None
            return self.cache[key]

    async def call[**P, T](self, fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
        return await self.call_with_allowance(CALL_SECONDS, fn, *args, **kwargs)

    async def call_with_allowance[**P, T](
        self, allowance: float, fn: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
    ) -> T:
        call = partial(fn, *args, **kwargs)

        def start() -> T:
            if self.deadline - time.monotonic() < allowance:
                raise TimeoutError("Insufficient Request budget for a port call")
            return call()

        future = asyncio.get_running_loop().run_in_executor(self.pool, start)
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            # Wait for a started store call before inspecting its version for diagnostics.
            await future
            raise


async def _run_request(
    config: Config,
    name: str,
    request: Request | None,
    now: datetime,
    aws: Aws,
    store: StateStore,
    notifier: Notifier,
    sleep: Callable[[float], None],
    clock: Callable[[], datetime],
    io: _RequestIO,
    *,
    schedule_open: bool | None = None,
    retire: bool = False,
    loaded: RequestState | None = None,
    probing: bool = True,
    request_candidates_finished: bool = False,
    release: bool = False,
) -> _RequestRun:
    """Run the Request ``name`` as configured (``request``), or, with ``request=None``, only
    finish its pending work from the Request as it was saved: replay, release, check or end
    its Hold, Alert. Recovery never sends a fresh Probe and never replays a Create: it looks
    a saved Create up by its client-token tag, even for a notify intent past its EndDate.
    With ``retire``, the Request was removed, and its state is retired once nothing is
    pending.

    ``loaded`` is the Request's state if the caller has just loaded it. A candidate that
    may not probe this Cycle (``probing=False``) only finishes its pending work, as
    configured; one of a Request its first Hold finished (``request_candidates_finished``)
    never probes again. With ``release``, the admin releases its Hold now (``release_hold``)."""
    state = loaded if loaded is not None else await io.call(store.load, name)
    request_candidates = _request_candidates_of(state)
    idle = _RequestRun(None, [], worked=False, state=state)
    had_pending_work = state.has_pending_work
    stale = state.probe_intent
    overdue_notify = (
        stale is not None and stale.request.mode is Mode.NOTIFY and _ended(stale.end_date, now)
    )
    if (
        overdue_notify and stale is not None and stale.end_date is not None
        and now >= stale.end_date + LIMITED_EXPIRY_GRACE
        and request is not None and not _unlisted(request, stale)
    ):
        # AWS has expired any reservation its Create made: there is nothing to look up.
        # Within the expiry grace it may still be live, so it is only looked up (below),
        # as a hold Probe's intent is (docs/adr/0004-hold-mode.md).
        state = replace(state, probe_intent=None)
    # Pending work can belong to a region removed from the deployed configuration.
    for pending_work in (state.probe_intent, state.pending_release, state.hold):
        if pending_work is not None and (request is None or pending_work.request.region != request.region):
            aws.prepare_region(pending_work.request.region)
    transition = request is not None and schedule_open != state.schedule_open
    zone_changed = request is not None and request.unresolved_timezone != state.unresolved_timezone
    deadline_due = (
        request is not None and not request_candidates_finished and (probing or schedule_open is False)
        and _deadline_due(state, request, now)
    )
    probing = probing and schedule_open is not False and not request_candidates_finished
    budget_error = (
        tag_budget_error(display_key(request.request_candidates), request.instance_type, request.region,
                         config.extra_tags, dict(request.hold_tags) if request.mode is Mode.HOLD else {},
                         dict(request.copied_tags) if request.mode is Mode.HOLD else {})
        if request is not None and (probing or state.tag_error)
        else None
    )
    clear_tag_error = request is not None and bool(state.tag_error) and budget_error is None
    if request is None or not probing:
        if not had_pending_work and not deadline_due and not transition and not zone_changed and not clear_tag_error:
            return idle  # finished since the Cycle looked it up, or nothing to finish
    elif not _due(state, request, now):
        if not transition and not zone_changed and not clear_tag_error:
            return idle
        probing = False
    already_reported = budget_error is not None and budget_error == (state.tag_error or "").removesuffix(
        "; its saved Create was not resent"
    )
    if already_reported and not state.has_pending_work and not (deadline_due or transition or zone_changed):
        return idle
    fresh = (
        ProbeIntent(
            uuid.uuid4().hex, request, _end_date(request, now), config.create_tags(request),
            searching=request.partial,
        )
        if request is not None and probing and not _past_deadline(request, now) and budget_error is None
        else None
    )
    intent = None if state.has_pending_work else fresh
    gate = None
    if intent:
        asked, gate = await _fitting(intent.request, aws, io)
        intent = replace(intent, request=asked) if asked else None
    claimed_at = clock()
    lease = _lease(config)
    claim_intent = intent if intent and intent.request.zone_id else None
    if not await io.call(
        store.claim,
        name,
        claimed_at,
        claimed_at + lease,
        claim_intent,
    ):
        return idle
    if transition:
        previously_open = state.schedule_open
        state = replace(state, schedule_open=schedule_open)
        # A lost Create reply can end the Cycle before its final state write.
        await io.call(store.save, name, replace(state, probe_intent=state.probe_intent or claim_intent))
        if schedule_open is not None or previously_open is False:
            print(json.dumps({"search_schedule": {"request": display_key(name), "open": schedule_open is not False}}))
    probe = None
    check_error: Exception | None = None
    offering_error: CreateRejected | None = None
    loaded = state
    if clear_tag_error:
        state = replace(state, tag_error=None)
    if gate and gate.free < gate.needed and request:
        state = _quota_blocked(state, request, gate)
    elif intent and state.quota_blocked:
        state = replace(state, quota_blocked=None)
        persisted = replace(state, probe_intent=claim_intent)
        await io.call(store.save, name, persisted)
    if state.probe_intent is not None and not state.pending_alerts:
        # An earlier cycle's Probe may have created a reservation it never recorded: the
        # same Create returns it (or, for a hold Probe, its tag finds it), and it is
        # released below, or kept as its Hold.
        saved = state.probe_intent
        # Recovery (a removed or skipped Request), an unlisted AZ ID or region, or a notify
        # EndDate passed makes the saved Create lookup-only: it is never sent again.
        unlisted = _unlisted(request, saved)
        if oversized := _oversized(saved):
            # EC2 refuses every send of a Create over its tag limit, so none made a
            # reservation: the intent ends unsent and the Request probes afresh next Cycle.
            state = replace(state, probe_intent=None)
            if not _past_deadline(request or saved.request, now):
                alert = Alert(AlertKind.TAG_LIMIT, saved.request, tag_error=oversized)
                state = replace(state, tag_error=oversized, pending_alerts=(alert,))
        else:
            state, replay_outcome = await _replayed(
                config, name, state, saved, now, aws, store, sleep, io,
                lookup_only=request is None or unlisted or overdue_notify,
            )
            if replay_outcome is ProbeOutcome.QUOTA_BLOCKED:
                probe = _failed_probe(saved.request, replay_outcome)
        # A rejected Create is dropped: the Request probes as configured now from the next Cycle.
    if state.pending_release is not None and not state.pending_alerts:
        # A reservation an earlier cycle (or this one's replay) could not confirm released
        # or provisioned: release it, then apply what its Probe found, or keep it as its
        # Hold. This Request probes again next cycle at the earliest.
        pending = state.pending_release
        reservation_state = await io.call(
            aws.capacity_reservation_state, pending.request.region, pending.reservation_id
        )
        state = await _settled(config, name, state, pending, reservation_state, now, aws, store, sleep, io)
    if state.hold is not None:
        # A Hold bills until it ends: it is checked, and ended on time, every Cycle, even
        # the one that just found it; that never waits for Alert delivery, and a failed
        # check doesn't hold up the Alerts already queued.
        state, check_error = await _checked_or_error(
            name, state, request, now, config, aws, store, sleep, io, allow_grow=schedule_open is not False,
            release=release,
        )
        if check_error is not None and not state.pending_alerts:
            raise check_error
    elif state.pending_alerts:
        if (
            state.pending_alerts[-1].kind is AlertKind.CREATE_NOT_FOUND
            and not loaded.pending_alerts
            and request is not None
            and deadline_due
        ):
            # Giving up a lost Create ends reconciliation: a deadline already due is sent
            # with it, in the same Cycle (docs/adr/0004-hold-mode.md).
            state = replace(
                state,
                passed_deadline=request.deadline,
                pending_alerts=(*state.pending_alerts, Alert(AlertKind.DEADLINE_PASSED, request)),
            )
    elif state.pending_release is not None:
        pass  # not known released yet: checked again next Cycle
    elif state.probe_intent is not None:
        pass  # a hold Probe's reservation not found yet: looked up again next Cycle
    elif intent is not None:
        probe, state, offering_error = await _probe_offerings(
            config, name, intent, state, now, aws, store, sleep, io, loaded.quota_blocked
        )
        if state.hold is not None and state.hold.unjoined:
            # Created active: saved as it settled (``_settled``), before this first join.
            state = await _joined(state, aws, io)
    elif request is not None and deadline_due:
        state = replace(
            state,
            passed_deadline=request.deadline,
            pending_alerts=(Alert(AlertKind.DEADLINE_PASSED, request),),
        )
    if (budget_error and request and probing and not _past_deadline(request, now)
            and not loaded.has_pending_work and not already_reported):
        alert = Alert(AlertKind.TAG_LIMIT, request, tag_error=budget_error)
        state = replace(state, tag_error=budget_error, pending_alerts=(*state.pending_alerts, alert))
    if zone_changed and request is not None:
        zone = request.unresolved_timezone
        state = replace(state, unresolved_timezone=zone)
        if zone:
            alert = Alert(AlertKind.SCHEDULE_TIMEZONE_UNRESOLVED, request, unresolved_timezone=zone)
            state = replace(state, pending_alerts=(*state.pending_alerts, alert))
    if state.pending_alerts and state == loaded:
        pass  # nothing new to save before publishing
    # Nothing to publish yet: a failed read is retried.
    elif retire and await _can_retire(store, name, state, request_candidates, io):
        await io.call(store.retire, name)
    else:
        await io.call(store.save, name, state, end_lease=not state.pending_alerts)
    sent: list[Alert] = []
    while state.pending_alerts:
        alert, *rest = state.pending_alerts
        after_send = replace(state, pending_alerts=tuple(rest))
        try:
            retire_after_send = not rest and retire and await _can_retire(store, name, after_send, request_candidates, io)
        except CandidatesReadError:
            # A failed read must not hold back the Alert: publish, then keep a plain item.
            logging.getLogger(__name__).exception("Could not check %s for retirement", display_key(name))
            retire_after_send = False
        await io.call(notifier.send, await _named(alert, aws, io))
        sent.append(alert)
        state = after_send
        if retire_after_send:
            await io.call(store.retire, name)
        else:
            await io.call(store.save, name, state, end_lease=not rest)
    if check_error is not None:
        raise check_error
    if offering_error is not None:
        await io.call(store.record_error, name, str(offering_error), clock())
    return _RequestRun(probe, sent, worked=True, state=state)


async def _named(alert: Alert, aws: Aws, io: _RequestIO) -> Alert:
    """``alert`` with the AZ name of its one AZ ID, read at most once per Cycle and region,
    and only while the budget leaves the Publish its allowance; as it is if that read fails
    or is skipped: an Alert never waits on the name."""
    request = alert.reported
    if request.zone_id is None:
        return alert
    names = await io.best_effort(aws.zone_names, request.region, reserve=CALL_SECONDS)
    return alert if names is None else replace(alert, zone_name=names.get(request.zone_id))


_CANDIDATES_QUOTA: ContextVar[set[QuotaBlockKey] | None] = ContextVar(
    "request_candidates_quota", default=None
)
"""While a list's candidates probe: the quota blocks the list has already alerted about, as
its candidates' saved states show them, so only a block saved with its Alert queued counts. A
candidate blocked by one of them saves it without an Alert of its own, so a list sends one
"fix your quota" Alert per quota and need, not one per candidate. Each list runs in its own
task, so the set is the list's alone."""


async def _run_request_candidates(
    config: Config,
    request_candidates: CandidatesConfig,
    now: datetime,
    aws: Aws,
    store: StateStore,
    notifier: Notifier,
    sleep: Callable[[float], None],
    clock: Callable[[], datetime],
    io: _RequestIO,
    runs: dict[str, _RequestRun | None],
    failed: Callable[[str, Exception], Awaitable[None]],
    peek_outside: Callable[[str], Awaitable[RequestState]],
    schedule_open: bool | None,
) -> None:
    """Run the Request ``request_candidates`` as one unit, its Candidates in turn
    (docs/adr/0008-candidates.md), recording each candidate's run in ``runs`` (None: it
    failed) and its failure through ``failed``. ``schedule_open``: whether the Request's
    search schedule is open now; None: it has none.

    The Cycle claims the list's own item first, so overlapping invocations never probe two
    candidates of one list. Then:

    - A hold list finished by its first Hold never probes again: its candidates only finish
      their pending work, the winner first (its Hold is checked, grown, reminded about and
      ended), each sibling read on its own, so none can hold the winner up.
    - Otherwise every candidate's state is read, and the candidate the list records in flight
      (``CandidatesState.in_flight``) too, whatever the document says now. Any unresolved work (a
      Probe intent, a Pending release, a Hold, an Alert not yet sent) is
      finished first, and no candidate probes this Cycle. Recovery finishes the work of an in-flight candidate no longer in the
      list. The list uses Recovery's pre-write state when available and otherwise uses a
      consistent read. If that state shows work the list sent (``_in_flight_for``), no
      candidate probes this Cycle, but the candidates' own work goes on.
    - Otherwise the candidates probe in list order, each recorded in flight on the list's item
      before it runs and before each Create it sends. The first that finds
      capacity, leaves work unresolved, or fails after a write of its own took ends the list's
      Cycle. A candidate not due (in its Cooldown, past its deadline) is passed over.

    A hold list is finished, with its winner, before the lease ends, and before any other
    candidate could probe: the winner's own item records the win in the same write as its
    Hold (``RequestState.won_request_candidates``), and the list keeps it in flight until its own item
    records the win, so a list item that missed it is corrected next Cycle."""
    candidates = config.candidates_for(request_candidates)
    saved = await io.call(store.load_request_candidates, request_candidates.key)
    claimed_at = clock()
    if not await io.call(store.claim_request_candidates, request_candidates.key, claimed_at, claimed_at + _lease(config)):
        return  # another Cycle has the list
    states: dict[str, RequestState] = {}
    unknown: set[str] = set()
    """Candidates whose item couldn't be read again after they failed."""
    changed: set[str] = set()
    """Candidates that failed after a write of theirs took: they may have found capacity."""
    outside = None
    if not saved.finished:
        # Any candidate's unresolved work blocks the list, so it reads them all before any probes.
        states = {w.name: await io.call(store.load, w.name) for w in candidates}
        outside = saved.in_flight.candidate if saved.in_flight else None
        if outside in states:
            outside = None
        elif outside is not None:
            # Use Recovery’s pre-write state if it loaded this Candidate during the Cycle.
            # Otherwise peek_outside returns a consistent read.
            states[outside] = await peek_outside(outside)

    async def announce(intent: ProbeIntent) -> None:
        """Record the candidate's Create on the list before it is sent. Only a fresh Create
        is announced, and its intent is always the candidate as this list configures it."""
        nonlocal saved
        saved = replace(saved, in_flight=InFlight.of(intent.request, intent.client_token))
        await io.call(store.save_request_candidates, request_candidates.key, saved)

    candidate_io = io.announcing(announce)

    async def run(request: Request, *, probing: bool) -> RequestState:
        before = states[request.name]
        runs[request.name] = None
        try:
            async with asyncio.timeout(max(0, io.deadline - time.monotonic())):
                result = await _run_request(
                    config, request.name, request, now, aws, store, notifier, sleep, clock, candidate_io,
                    loaded=states[request.name], schedule_open=schedule_open,
                    probing=probing, request_candidates_finished=saved.finished,
                )
        except Exception as exc:
            await failed(request.name, exc)
            # What it left decides whether the list goes on.
            try:
                states[request.name] = await io.call(store.load, request.name)
            except Exception:
                logging.getLogger(__name__).exception("Could not read %s again", display_key(request.name))
                unknown.add(request.name)
            if states[request.name] != before:
                changed.add(request.name)
        else:
            runs[request.name] = result
            assert result.state is not None
            states[request.name] = result.state
        if (block := states[request.name].quota_blocked) and (alerted := _CANDIDATES_QUOTA.get()) is not None:
            alerted.add(block)  # saved, with its Alert queued if it earned one
        return states[request.name]

    if not saved.finished:
        won = _request_candidates_won(saved, request_candidates, states)
        if won.finished:
            saved = won
            await io.call(store.save_request_candidates, request_candidates.key, saved)
    alerted = _CANDIDATES_QUOTA.set({s.quota_blocked for s in states.values() if s.quota_blocked})
    try:
        if saved.finished:
            # The winner's Hold first: its end and reminders never wait on a sibling, and a
            # sibling that can't be read only misses this Cycle.
            for request in sorted(candidates, key=lambda w: w.name != saved.winner):
                if request.name not in states:
                    try:
                        states[request.name] = await io.call(store.load, request.name)
                    except Exception as exc:
                        runs[request.name] = None
                        await failed(request.name, exc)
                        continue
                await run(request, probing=False)
        elif (unresolved := [w for w in candidates if states[w.name].has_pending_work]) or (
            outside is not None and _in_flight_for(states[outside], request_candidates.key)
        ):
            # Work pending at the start of this Cycle blocks a fresh probe even if Recovery
            # has since settled it. Work settled in an earlier Cycle permits probing.
            for request in unresolved:
                await run(request, probing=False)
        else:
            for request in candidates:
                if (schedule_open is not False and _due(states[request.name], request, now)
                        and not _past_deadline(request, now)):
                    # Before the candidate writes its own intent: whatever it sends is the list's.
                    saved = replace(saved, in_flight=InFlight.of(request))
                    await io.call(store.save_request_candidates, request_candidates.key, saved)
                after = await run(request, probing=True)
                result = runs[request.name]
                found = result is not None and result.probe is not None and (
                    result.probe.outcome is ProbeOutcome.AVAILABLE
                )
                ambiguous = request.name in unknown or request.name in changed
                if found or ambiguous or after.has_pending_work or after.won_request_candidates == request_candidates.key:
                    break
        for request in candidates:
            if request.name not in runs and request.name in states:
                state = states[request.name]
                if (
                    request.unresolved_timezone != state.unresolved_timezone
                    or schedule_open != state.schedule_open
                    or state.tag_error
                    or (schedule_open is False and _deadline_due(state, request, now))
                ):
                    await run(request, probing=False)
    finally:
        _CANDIDATES_QUOTA.reset(alerted)
    if not saved.finished:
        saved = _request_candidates_won(saved, request_candidates, states)
    if (
        saved.in_flight is not None
        and saved.in_flight.candidate not in unknown
        and (left := states.get(saved.in_flight.candidate)) is not None
        and not _in_flight_for(left, request_candidates.key)
    ):
        saved = replace(saved, in_flight=None)  # settled: a definite miss, or released
    await io.call(store.save_request_candidates, request_candidates.key, saved, end_lease=True)


def _in_flight_for(state: RequestState, request_candidates: str) -> bool:
    """Whether the candidate's saved ``state`` still has unresolved work its list ``request_candidates``
    sent, the operation the list records in flight: a Probe intent, a Pending release or a
    Hold whose Request, as probed, was the list's."""
    return any(
        work is not None and work.request.request_candidates == request_candidates
        for work in (state.probe_intent, state.pending_release, state.hold)
    )


def _log_foreign_win(key: str, expected_owner: str) -> None:
    logging.getLogger(__name__).error(
        "Refused the win %s records for Request %r: the Candidate is Request %r's "
        "(expected Request id %s, Candidate owner id %s)",
        display_key(key), display_key(expected_owner), display_key(key_owner(key)),
        request_id_of(expected_owner), request_id_of(key),
    )


def _request_candidates_won(saved: CandidatesState, request_candidates: CandidatesConfig, states: Mapping[str, RequestState]) -> CandidatesState:
    """The list's state once its candidates' ``states`` are taken in: finished, with its
    winner, if one of them made a Hold for it, whatever the list's mode says now. Only a
    Candidate the Request owns (``key_owner``) can win it: any other's win is refused."""
    for name, state in states.items():
        if state.won_request_candidates == request_candidates.key:
            if key_owner(name) != request_candidates.key:
                _log_foreign_win(name, request_candidates.key)
                continue
            hold = state.hold
            return CandidatesState(True, name, hold.reservation_id if hold is not None else None)
    return saved


async def _can_retire(
    store: StateStore,
    name: str,
    state: RequestState,
    request_candidates: str | None,
    io: _RequestIO,
) -> bool:
    """Whether the removed Candidate is done and its list no longer needs its state."""
    if state.has_pending_work:
        return False
    if request_candidates is not None:
        saved = await io.call(store.peek_request_candidates, request_candidates)
        in_flight = saved.in_flight is not None and saved.in_flight.candidate == name
        if in_flight or (state.won_request_candidates == request_candidates and not saved.finished):
            return False
    return True


def _request_candidates_of(state: RequestState) -> str | None:
    """The Request identified by the Candidate's saved operation, win or pending Alerts."""
    for work in (state.probe_intent, state.pending_release, state.hold):
        if work is not None:
            return work.request.request_candidates
    # When only Alerts remain, any one identifies the Candidate's list item:
    # every Alert queued under this key shares its Request.
    if state.won_request_candidates is None and state.pending_alerts:
        return state.pending_alerts[0].request.request_candidates
    return state.won_request_candidates


def _unlisted(request: Request | None, intent: ProbeIntent) -> bool:
    """Whether ``intent``'s Create is in an AZ ID or region the configured ``request`` no
    longer lists."""
    return request is not None and (
        intent.request.region != request.region or not _lists(request, intent.request.zone_id)
    )


def _due(state: RequestState, request: Request, now: datetime) -> bool:
    if state.has_pending_work:
        return True
    if _past_deadline(request, now):
        return state.passed_deadline != request.deadline
    return state.cooldown_until is None or now >= state.cooldown_until


def _deadline_due(state: RequestState, request: Request, now: datetime) -> bool:
    return _past_deadline(request, now) and state.passed_deadline != request.deadline


def _past_deadline(request: Request, now: datetime) -> bool:
    return _ended(request.deadline, now)


def _ended(end_date: datetime | None, now: datetime) -> bool:
    return end_date is not None and now >= end_date


def _is_released(
    reservation_state: ReservationState | None,
    missing_since: datetime | None,
    now: datetime,
    frequency: timedelta,
) -> bool:
    """Whether a reservation AleRTX made, read as ``reservation_state`` in the Cycle that
    started at ``now``, holds no capacity: a terminal state, or not found (None) both now
    and in a Cycle at least one Probe frequency earlier (``missing_since``). EC2 reads are
    eventually consistent, so one not found alone may be a reservation not visible yet."""
    if reservation_state in TERMINAL_STATES:
        return True
    return reservation_state is None and missing_since is not None and missing_since + frequency <= now


def _missing_since(
    reservation_state: ReservationState | None, missing_since: datetime | None, now: datetime
) -> datetime | None:
    """When a reservation read as ``reservation_state`` at ``now`` was first read not found
    since it last read otherwise; None: it was found."""
    return (missing_since or now) if reservation_state is None else None


def _end_date(request: Request, now: datetime) -> datetime | None:
    """The EndDate of a Probe of ``request`` sent at ``now``: a notify Probe's backstop, or
    the end its Hold would have; None: unlimited."""
    if request.mode is Mode.NOTIFY:
        return now + PROBE_END_BACKSTOP
    match request.hold_end.kind:
        case HoldEndKind.DURATION:
            assert request.hold_end.hours is not None
            # Whole seconds, as EC2 documents EndDate: the Hold ends exactly when AWS reports.
            return (now + timedelta(hours=request.hold_end.hours)).replace(microsecond=0)
        case HoldEndKind.DEADLINE:
            return request.hold_end.deadline
        case HoldEndKind.OPEN:
            return None


async def _checked(
    name: str,
    state: RequestState,
    request: Request | None,
    now: datetime,
    config: Config,
    aws: Aws,
    store: StateStore,
    sleep: Callable[[float], None],
    io: _RequestIO,
    *,
    allow_grow: bool,
    release: bool = False,
) -> RequestState:
    """The Request's state after this Cycle's check of its Hold: kept while active, or ended,
    with its Alert, once AWS reports it released or its end time has passed. The end time
    is the saved Hold's, whatever the Request's configuration (``request``, None if the
    Request no longer runs) says now. A Hold kept active is also checked for use, from the same describe, and earns its
    unused-Hold Alerts (``_usage_checked``); one past its end earns none. With ``release``,
    the admin releases it now: it ends as one past its end time does, and stays released
    (``Hold.released_at``)."""
    frequency = config.probe_frequency
    hold = state.hold
    assert hold is not None
    alerts_waiting = bool(state.pending_alerts)
    region = hold.request.region
    reading = await io.call(aws.capacity_reservation, region, hold.reservation_id)
    reservation_state = reading.state if reading is not None else None
    released = _is_released(reservation_state, hold.missing_since, now, frequency)
    saved = hold
    hold = replace(hold, missing_since=_missing_since(reservation_state, hold.missing_since, now))
    if release and hold.released_at is None:
        hold = replace(hold, released_at=now)
    state = replace(state, hold=hold)
    cancelled = False
    if not released:
        if _ended(hold.end_date, now) or hold.released_at is not None:
            hold = replace(hold, ending=True)
            queue = tuple(a for a in state.pending_alerts if not _is_join_failed_for(a, hold.reservation_id))
            if hold != saved or queue != state.pending_alerts:
                # Saved first, so that a later Cycle reads a cancelled state as AleRTX's, and
                # a failed Cancel doesn't lose what this check read.
                state = replace(state, hold=hold, pending_alerts=queue)
                await io.call(store.save, name, state)
            try:
                reservation_state = await _release(aws, region, hold.reservation_id, sleep, io)
            except ReleaseNotVerified as exc:
                if hold.missing_since is not None:
                    # Read found since: a later miss starts afresh.
                    state = replace(state, hold=replace(hold, missing_since=None))
                    await io.call(store.save, name, state)
                raise _CheckFailed(state) from exc
            except Exception as exc:
                raise _CheckFailed(state) from exc
            cancelled = True
        if not _is_released(reservation_state, hold.missing_since, now, frequency):
            # Active, or not found once: kept, and checked again next Cycle.
            missing = _missing_since(reservation_state, hold.missing_since, now)
            state = replace(state, hold=replace(hold, missing_since=missing))
            if not cancelled and reading is not None and reading.state is ReservationState.ACTIVE:
                if hold.request.partial:
                    # Its reminder gives the count this read found.
                    state = _reconciled(state, reading)
                state = _usage_checked(state, reading, now, config)
                state = await _joined(state, aws, io)
                key, value = STACK_TAG, config.name
                if hold.request.partial and allow_grow and reading.tags.get(key) != value:
                    # AleRTX never changes a reservation that doesn't carry its tag, even its
                    # own Hold: no Modify, fresh or sent again, and the Hold and any saved
                    # floor stay (docs/adr/0011-holds-reach-workloads-through-tags-and-groups.md).
                    logging.getLogger(__name__).warning(
                        "Hold %s of %s no longer carries %s=%s: not grown",
                        hold.reservation_id, display_key(name), key, value,
                    )
                elif hold.request.partial and allow_grow:
                    state = await _grown(
                        name, state, request,
                        alerts_waiting=alerts_waiting, aws=aws, store=store, io=io,
                    )
            return state
    own_end = HoldEndReason.RELEASED if hold.released_at is not None else HoldEndReason.ENDED
    if reservation_state is ReservationState.EXPIRED:
        # AWS's own word wins, even over a Cancel this check sent: it expired first.
        reason = HoldEndReason.EXPIRED
    elif cancelled:
        reason = own_end
    elif hold.ending:
        reason = own_end
    elif reservation_state is ReservationState.CANCELLED:
        reason = HoldEndReason.CANCELLED
    elif reservation_state is ReservationState.FAILED:
        reason = HoldEndReason.FAILED
    else:
        reason = HoldEndReason.GONE
    io.regional_quota(region).record(hold.reservation_id, None)
    found_in_time = _past_deadline(hold.request, now)
    return replace(
        state,
        hold=None,
        # Its Alert says the capacity is gone: a Request edited to notify Alerts afresh.
        last_outcome=None,
        pending_alerts=(
            # Its end supersedes any reminder still queued: the Hold is no longer billing; and
            # any join instructions: it is never joined again.
            *(a for a in state.pending_alerts if not _superseded_by_end(a, hold.reservation_id)),
            Alert(AlertKind.HOLD_ENDED, hold.request, hold, reason=reason),
        ),
        # Capacity was found in time: the deadline passes without its own Alert.
        passed_deadline=hold.request.deadline if found_in_time else state.passed_deadline,
    )


async def _grown(
    name: str,
    state: RequestState,
    request: Request | None,
    *,
    alerts_waiting: bool,
    aws: Aws,
    store: StateStore,
    io: _RequestIO,
) -> RequestState:
    """The Request's state once this Cycle has grown its partial Hold, read active and not
    past its end, toward its full count, capped at the count ``request`` is configured with
    now, where it can: a Modify to that count, then, on no capacity, to the held count plus
    the remainder halved, rounding up, down to one more (``_halvings``), starting at the
    largest the quota fits and stopping at the first that takes. Each Modify is its own grow
    intent, the Hold's ``modify_floor``, saved before it, with the instances it adds reserved
    in the Cycle's quota; only a definite refusal of that first send lowers the floor again.

    One whose answer was lost, or that was refused after a 5xx or timeout, may have taken
    without any read showing it yet, however many Cycles later. So the floor stays until a
    read finds at least that count: until then only the floor is sent again, before any
    other count, and its refusal ends the Cycle's grow with its charge kept. No Modify ever
    asks for fewer: a Hold never shrinks, and one whose floor is above the count configured
    now isn't grown at all.

    Growing is probing, so no Modify is sent while the Request's Alerts wait (the Cycle that
    made the Hold queued its Alert), or unless ``_grows``: a Hold whose Request no longer runs,
    or no longer grows it, is only read, and keeps its floor for when it grows again
    (docs/adr/0006-partial-capacity.md)."""
    hold = state.hold
    assert hold is not None
    held = hold.request.instance_count
    if not _grows(hold, request):
        return state  # only read: a grow that took is seen by a later read
    if alerts_waiting:
        return state  # an unanswered Modify is sent again once they are delivered
    assert request is not None
    wanted = min(hold.request.wanted, request.instance_count)
    region = hold.request.region
    regional = io.regional_quota(region)
    charge = f"{hold.reservation_id}:grow"
    if hold.modify_floor is not None and hold.modify_floor > wanted:
        return state  # any Modify the cap allows could shrink it: only read
    if hold.modify_floor is not None:
        # An earlier send may have taken, and this read may not show it yet: only the same
        # count is sent again, and a refusal leaves it for a later read to settle.
        target = hold.modify_floor
        added = replace(hold.request, instance_count=target - held)
        regional.record(charge, added)
        try:
            grown = await _sent(io, region, charge, partial(
                _modify, aws, region, hold.reservation_id, target
            ), replay=True)
        except QuotaLimit:
            grown = False
        except Exception as exc:
            raise _CheckFailed(state) from exc
        if grown:
            regional.record(hold.reservation_id, hold.request.asking(target))
            return _hold_grown(replace(state, quota_blocked=None), target)
        regional.record(charge, added)  # the earlier send may have taken them
        return state
    targets = [held + more for more in _halvings(wanted - held)] if held < wanted else []
    blocked: Quota | None = None
    for target in targets:
        added = replace(hold.request, instance_count=target - held)
        gate = await io.quota(added, aws)
        if gate and gate.free < gate.needed:
            blocked = blocked or gate
            if target != targets[-1]:
                continue  # the largest step that fits is tried
            return _quota_blocked(state, hold.request, blocked)
        regional.record(charge, added)
        hold = replace(hold, modify_floor=target)
        state = replace(state, hold=hold)
        try:
            await io.call(store.save, name, state)
        except Exception:
            regional.drop(charge)
            raise
        try:
            grown = await _sent(io, region, charge, partial(
                _modify, aws, region, hold.reservation_id, target
            ))
        except QuotaLimit as exc:
            hold = replace(hold, modify_floor=None)
            return _quota_blocked(replace(state, hold=hold), hold.request, gate or str(exc))
        except Exception as exc:
            raise _CheckFailed(state) from exc
        if grown:
            regional.record(hold.reservation_id, hold.request.asking(target))
            return _hold_grown(replace(state, quota_blocked=None), target)
        # Refused for certain, with no earlier send of it: a smaller count can't shrink the Hold.
        hold = replace(hold, modify_floor=None)
        state = replace(state, hold=hold)
    return state


async def _joined(state: RequestState, aws: Aws, io: _RequestIO) -> RequestState:
    """The Request's state once its Hold, read active and not ending, has tried to join each
    of its Request's Capacity Reservation groups it hasn't joined yet, with only its own ARN.
    Each group is read first (GetGroup, then ListGroupResources): one the Hold is already a
    member of, by an earlier join whose reply or record was lost, is joined, and never sent
    again. Only a group it is not in gets GroupResources, and one AWS doesn't answer
    Succeeded for is read again before it counts as not joined. Each call is admitted on its
    own, and leaves the budget its save. One not joined keeps the Hold and is tried again next
    Cycle; the first time a try leaves one definitely unjoined, its Alert gives the commands.
    A group whose reads fail without AWS's answer (throttled, timed out, out of budget) is
    only tried again: it keeps no Alert, but ``last_error`` says why, and the other groups'
    results stand (docs/adr/0011-holds-reach-workloads-through-tags-and-groups.md)."""
    hold = state.hold
    assert hold is not None
    if not hold.unjoined:
        return state
    region = hold.request.region
    joined, errors, unknown = list(hold.joined), [], []
    log = logging.getLogger(__name__)
    try:
        arn = await io.retry(_group_allowance(), aws.reservation_arn, region, hold.reservation_id)
    except Exception as exc:
        log.warning("Hold %s did not join its groups yet", hold.reservation_id, exc_info=True)
        unknown = [f"the Hold's ARN could not be read: {exc!r}"]
        arn = ""
    tried: dict[str, str | None | Exception] = {}  # each group's result, by its ARN: one try per group
    for group in hold.unjoined if arn else ():
        try:
            group_arn = await io.retry(_group_allowance(), aws.group_arn, region, group)
            if group_arn is None:
                result: str | None | Exception = f"no such group in {region}"
            else:
                if group_arn not in tried:  # a name and its ARN, saved before aliases were refused
                    try:
                        tried[group_arn] = await _group_joined(aws, io, hold, group_arn, arn)
                    except Exception as exc:
                        tried[group_arn] = exc
                result = tried[group_arn]
            if isinstance(result, Exception):
                raise result
        except Exception as exc:
            log.warning("Hold %s did not join group %r yet", hold.reservation_id, group, exc_info=True)
            unknown.append(f"Capacity Reservation group {group!r} not read: {exc!r}")
            continue
        if result is None:
            joined.append(group)
        else:
            errors.append(f"Capacity Reservation group {group!r}: {result}")
    request = display_key(hold.request.request_candidates)
    error = f"Hold of Request {request!r} did not join " + "; ".join(errors) if errors else ""
    pending = f"Hold of Request {request!r} join to try again: " + "; ".join(unknown) if unknown else ""
    updated = replace(hold, joined=tuple(joined), join_error=error, join_unknown=pending)
    if not updated.unjoined:
        # Joined every group: a queued Alert's commands would join it again.
        updated = replace(updated, join_alerted=False)
        queue = tuple(a for a in state.pending_alerts if not _is_join_failed_for(a, hold.reservation_id))
        return replace(state, hold=updated, pending_alerts=queue)
    queue = tuple(replace(a, hold=updated) if _is_join_failed_for(a, hold.reservation_id) else a
                  for a in state.pending_alerts)
    state = replace(state, hold=updated, pending_alerts=queue)
    if error and not hold.join_alerted:
        updated = replace(updated, join_alerted=True)
        alert = Alert(AlertKind.GROUP_JOIN_FAILED, hold.request, updated, reservation_arn=arn)
        state = replace(state, hold=updated, pending_alerts=(*state.pending_alerts, alert))
    return state


def _is_join_failed_for(alert: Alert, reservation_id: str) -> bool:
    return (
        alert.kind is AlertKind.GROUP_JOIN_FAILED
        and alert.hold is not None
        and alert.hold.reservation_id == reservation_id
    )


def _group_allowance() -> float:
    """What each group call needs left: its own, then the saves and Alert that must follow it."""
    return 3 * CALL_SECONDS


async def _group_joined(aws: Aws, io: _RequestIO, hold: Hold, group_arn: str, arn: str) -> str | None:
    """None once the Hold ``hold``'s reservation ``arn`` is a member of the group ``group_arn`` (as GetGroup
    resolved it), joined now or before; else why not, as AWS says. Each call
    (ListGroupResources, GroupResources) is admitted on its own, for ``CALL_SECONDS``, and only
    while it leaves the budget the saves and the Alert that must follow it (ADR 0002)."""
    region, allowance = hold.request.region, _group_allowance()
    for delay in (0.1, 0.2, 0.4, None):
        # Membership is read before every send, a retry's too: a lost reply may have joined it.
        if await _member(aws, io, allowance, region, group_arn, arn):
            return None
        try:
            error = await io.call_with_allowance(
                allowance, aws.group_resources, region, group_arn, arn,
                hold_id=hold.reservation_id, request=hold.request.name,
            )
        except Retryable:
            if delay is None or io.deadline - time.monotonic() < delay + allowance:
                raise
            await io.call_with_allowance(delay, io.sleep, delay)
            continue
        if error is None or await _member(aws, io, allowance, region, group_arn, arn):
            return None
        return error
    raise AssertionError("unreachable")


async def _member(aws: Aws, io: _RequestIO, allowance: float, region: str, group_arn: str, arn: str) -> bool:
    """Whether the reservation ``arn`` is a member of ``group_arn``, read page by page, each
    page admitted (with its retries) on its own for ``allowance``: a page the budget can't
    admit raises, so a read that can't finish leaves the group unknown, never "not a member"
    (ADR 0002)."""
    token: str | None = None
    while True:
        members, token = await io.retry(allowance, aws.group_members_page, region, group_arn, token)
        if arn in members:
            return True
        if token is None:
            return False


def _reconciled(state: RequestState, reading: ReservationReading) -> RequestState:
    """The Request's state once its partial Hold's read ``reading`` is taken in: a count EC2
    reads larger than the one held is the held count from then on (a lost or late-reported
    Modify, or one made by hand), with its Alert; a smaller one changes nothing, so the Hold
    never shrinks."""
    hold = state.hold
    assert hold is not None
    if reading.total_instance_count > hold.request.instance_count:
        return _hold_grown(state, reading.total_instance_count)
    return state


def growth_target(hold: Hold, request: Request | None, held: int) -> int | None:
    """The count a Cycle would grow the partial ``hold`` of ``held`` instances to, with
    ``request`` as configured now (None: the Request no longer runs): the smaller of the Hold's
    original target and the current one, as ``_grown`` caps it; None if it would not grow it
    (``_grows``), or if a saved floor above that cap leaves the Hold only read."""
    if not _grows(hold, request):
        return None
    assert request is not None
    wanted = min(hold.request.wanted, request.instance_count)
    if hold.modify_floor is not None and hold.modify_floor > wanted:
        return None
    return wanted if wanted > held else None


def _grows(hold: Hold, request: Request | None) -> bool:
    """Whether AleRTX may grow ``hold`` with ``request`` as configured now (None: the Request no
    longer runs): a partial hold Request for the same instance type in the same region, and
    the Hold's AZ ID or any. The Cycle role always grants Modify on this stack's reservations.
    """
    return (
        request is not None
        and request.mode is Mode.HOLD
        and request.partial
        and (request.instance_type, request.region) == (hold.request.instance_type, hold.request.region)
        and request.platform == hold.request.platform
        and request.tenancy == hold.request.tenancy
        and request.placement_group_arn == hold.request.placement_group_arn
        and _lists(request, hold.request.zone_id)
    )


def _lists(request: Request, zone_id: str | None) -> bool:
    """Whether ``request`` as configured now may reserve in ``zone_id``: one of its AZ IDs, or any."""
    return request.availability_zone_ids is None or zone_id in request.availability_zone_ids


def _modify(
    aws: Aws, region: str, reservation_id: str, count: int, uncertain: UncertainCreate | None
) -> bool:
    """One send of a grow's Modify: a count, so an earlier send that took makes no difference
    to it. But after an ``uncertain`` one, a refusal is not definite: that send may have
    grown the Hold, and a smaller count would shrink it."""
    try:
        grown = aws.modify_capacity_reservation(region, reservation_id, count)
    except (QuotaLimit, CreateRejected, PermissionError):
        if uncertain is None:
            raise
        raise RuntimeError(f"Earlier Modify may have taken effect: {uncertain}")
    if not grown and uncertain is not None:
        raise RuntimeError(f"Earlier Modify may have taken effect: {uncertain}")
    return grown


def _hold_grown(state: RequestState, count: int) -> RequestState:
    """The Request's state once its Hold holds ``count`` instances, more than before: its grow
    intent ends once reached, and the change earns an Alert."""
    hold = state.hold
    assert hold is not None
    floor = hold.modify_floor if hold.modify_floor is not None and count < hold.modify_floor else None
    hold = replace(hold, request=hold.request.asking(count), modify_floor=floor)
    return replace(
        state, hold=hold,
        pending_alerts=(*state.pending_alerts, Alert(AlertKind.HOLD_GROWN, hold.request, hold)),
    )


def _usage_checked(
    state: RequestState, reading: ReservationReading, now: datetime, config: Config
) -> RequestState:
    """The Request's state once this Cycle's describe of its active Hold, not past its end,
    read ``reading``: an unused Hold whose grace has passed earns one unused-Hold Alert,
    then one per repeat interval, queued behind any Alerts still pending. One in use earns
    none, and once unused again its grace starts over."""
    hold = state.hold
    assert hold is not None
    if not reading.unused:
        return replace(state, hold=replace(hold, in_use=True, unused_since=None, reminded_at=None))
    if hold.in_use:
        hold = replace(hold, in_use=False, unused_since=now, reminded_at=None)
    due = hold.reminder_due(now, config.unused_hold_grace, config.unused_hold_repeat)
    if due is None:
        return replace(state, hold=hold)
    hold = replace(hold, reminded_at=due)
    return replace(
        state,
        hold=hold,
        pending_alerts=_queued_reminder(state.pending_alerts, Alert(AlertKind.UNUSED_HOLD, hold.request, hold)),
    )


def _queued_reminder(queue: tuple[Alert, ...], reminder: Alert) -> tuple[Alert, ...]:
    """``queue`` with ``reminder`` in it: it replaces an undelivered reminder for the same
    Hold where that one waits, else goes at the end. A Hold therefore owes at most one
    reminder, however long SNS refuses them (docs/adr/0005-unused-hold-reminders.md)."""
    assert reminder.hold is not None
    for i, queued in enumerate(queue):
        if _is_reminder_for(queued, reminder.hold.reservation_id):
            return (*queue[:i], reminder, *queue[i + 1:])
    return (*queue, reminder)


def _superseded_by_end(alert: Alert, reservation_id: str) -> bool:
    """A queued Alert about the Hold ``reservation_id`` that its end makes wrong to send."""
    return (
        alert.kind in (AlertKind.UNUSED_HOLD, AlertKind.GROUP_JOIN_FAILED)
        and alert.hold is not None
        and alert.hold.reservation_id == reservation_id
    )


def _is_reminder_for(alert: Alert, reservation_id: str) -> bool:
    return (
        alert.kind is AlertKind.UNUSED_HOLD
        and alert.hold is not None
        and alert.hold.reservation_id == reservation_id
    )


class _CheckFailed(Exception):
    """A Hold's Cancel or its verification failed after its ``ending`` was saved."""

    def __init__(self, state: RequestState) -> None:
        super().__init__()
        self.state = state
        """The Request's state as saved."""


async def _checked_or_error(
    name: str,
    state: RequestState,
    request: Request | None,
    now: datetime,
    config: Config,
    aws: Aws,
    store: StateStore,
    sleep: Callable[[float], None],
    io: _RequestIO,
    *,
    allow_grow: bool,
    release: bool = False,
) -> tuple[RequestState, Exception | None]:
    """``_checked``, but a failed check returns the state as saved, with the Hold kept, and
    the error, for the caller to raise once it has delivered the Alerts already queued. A
    conflict with another Cycle still raises at once: that Cycle has the Request. (``_release``
    makes no store calls, so ``_CheckFailed`` never wraps one.)"""
    try:
        return await _checked(
            name, state, request, now, config, aws, store, sleep, io, allow_grow=allow_grow, release=release
        ), None
    except _CheckFailed as failed:
        assert isinstance(failed.__cause__, Exception)
        return failed.state, failed.__cause__
    except StateConflict:
        raise
    except Exception as exc:
        return state, exc


def _held(
    key: str,
    state: RequestState,
    request: Request,
    reservation_id: str,
    created_at: datetime,
    end_date: datetime | None,
    probed_at: datetime,
) -> RequestState:
    """The state of the Candidate ``key`` once a hold Probe of ``request``, sent at
    ``probed_at``, created an active reservation, which AWS started at ``created_at``: kept
    as a Hold, with its Alert. ``end_date`` is the EndDate its Create asked for. A win ``key``'s Request doesn't own is refused: the Hold is still kept, and ended on
    time, but its win and Alert are not."""
    hold = Hold(reservation_id, request, created_at=created_at, end_date=end_date)
    won: str | None = request.request_candidates
    alerts: tuple[Alert, ...] = (Alert(AlertKind.HOLD, request, hold),)
    if key_owner(key) != won:
        # A Candidate's win is only ever its own Request's (docs/adr/0008-candidates.md).
        _log_foreign_win(key, request.request_candidates)
        won = state.won_request_candidates
        alerts = ()
    return replace(
        state.after_probe(ProbeOutcome.AVAILABLE, probed_at),
        hold=hold,
        pending_alerts=alerts,
        passed_deadline=state.passed_deadline,
        # A hold Request finishes at its first Hold, in this same write.
        won_request_candidates=won,
    )


def _zone_order(zone: str) -> tuple[str, int, str]:
    suffix = re.search(r"[0-9]+$", zone)
    return (zone[:suffix.start()], int(suffix[0]), zone) if suffix else (zone, 0, zone)


async def _probe_offerings(
    config: Config,
    key: str,
    intent: ProbeIntent,
    state: RequestState,
    now: datetime,
    aws: Aws,
    store: StateStore,
    sleep: Callable[[float], None],
    io: _RequestIO,
    previous_block: QuotaBlockKey | None,
) -> tuple[Probe | None, RequestState, CreateRejected | None]:
    # The Request at its full count: a partial intent may ask fewer, as its quota fits.
    request = intent.request.asking(intent.request.wanted)
    counts = _halvings(request.instance_count) if request.partial else [request.instance_count]
    if request.zone_id:
        zones = [request.zone_id]
        # A pinned search starts at the count it claimed, not one the quota fits only since.
        counts = _halvings(intent.request.instance_count) if request.partial else counts
    else:
        zones = await _offered_zones(request, aws, io)
    probe = None
    rejected: CreateRejected | None = None
    stored = intent if request.zone_id else None  # the intent saved now
    for zone in zones:
        blocked: Quota | None = None
        for count in counts:
            asked = request.in_zone(zone).asking(count)
            gate = await io.quota(asked, aws)
            if gate and gate.free < gate.needed:
                blocked = blocked or gate
                if count != counts[-1]:
                    continue  # a partial search starts at the largest step that fits
                return None, _quota_blocked(replace(state, quota_blocked=previous_block), request, blocked), None
            attempt = intent
            if asked != intent.request:
                attempt = replace(
                    intent, searching=True, client_token=uuid.uuid4().hex, request=asked
                )
            regional = io.regional_quota(request.region)
            regional.record(attempt.client_token, attempt.request)
            # Each step's intent is saved immediately before its Create, so the token of an
            # unanswered Create is always the one stored. A pinned Request's claim stored its
            # first; any step after it has been replaced, or cleared by a miss.
            if attempt is not stored:
                try:
                    await io.call(store.save, request.name, replace(state, probe_intent=attempt))
                except Exception:
                    regional.drop(attempt.client_token)
                    raise
                stored = attempt
            try:
                probe, observed = await _probe(config, key, attempt, state, now, aws, store, sleep, io, previous_block, gate)
            except CreateRejected as exc:
                await io.call(store.save, request.name, state)
                stored = None
                if request.zone_id or str(exc) != "InvalidParameterValue":
                    raise
                rejected = exc
                break  # another offering can accept the same instance type
            if (
                not attempt.searching
                or probe.outcome != ProbeOutcome.NO_CAPACITY
                or observed.pending_release
            ):
                return probe, observed, None
            # A definite miss retires just this attempt's intent. Budget exhaustion restarts
            # the search next Cycle. Only the final miss earns a Request-level GONE.
            await io.call(store.save, request.name, state)
            stored = None
    if rejected and probe is None:
        raise rejected
    return probe, _observed(config, state, request, ProbeOutcome.NO_CAPACITY, now), rejected


async def _offered_zones(request: Request, aws: Aws, io: _RequestIO) -> list[str]:
    """The AZ IDs a Request of any or several AZ IDs probes, in turn: those that offer its
    instance type, in numeric order for any, in the Request's own order for several."""
    offered: set[str] = set()
    token = None
    while True:
        page, token = await io.cached(aws.offering_page, request.region, request.instance_type, token)
        offered.update(page)
        if not token:
            break
    if request.availability_zone_ids is None:
        return sorted(offered, key=_zone_order)
    zones = [z for z in request.availability_zone_ids if z in offered]
    for zone in request.availability_zone_ids:
        if zone not in offered:
            logging.getLogger(__name__).warning(
                "%s: %s offers no %s in %s; skipped", display_key(request.name), zone, request.instance_type, request.region
            )
    if not zones:
        raise RuntimeError(
            f"None of {', '.join(request.availability_zone_ids)} offers {request.instance_type} in {request.region}"
        )
    return zones


async def _fitting(request: Request, aws: Aws, io: _RequestIO) -> tuple[Request | None, Quota | None]:
    """``request`` asking for the most instances the region's free quota fits, with that
    count's quota: all of them for an all-or-nothing Request, the largest halving step
    (``_halvings``) for a partial one. None if not even the smallest fits, with the quota
    for the full count, which the Request's quota Alert gives."""
    blocked: Quota | None = None
    counts = _halvings(request.wanted) if request.partial else [request.wanted]
    for count in counts:
        asked = request.asking(count)
        gate = await io.quota(asked, aws)
        if not gate or gate.free >= gate.needed:
            return asked, gate
        blocked = blocked or gate
    return None, blocked


def _halvings(count: int) -> list[int]:
    """``count``, then halved, rounding up, down to 1: 4, 2, 1; 5, 3, 2, 1."""
    counts = [count]
    while counts[-1] > 1:
        counts.append((counts[-1] + 1) // 2)
    return counts


def _failed_probe(request: Request, outcome: ProbeOutcome) -> Probe:
    assert request.zone_id is not None
    return Probe(request.name, request.zone_id, request.instance_count, outcome, None)


def _quota_blocked(state: RequestState, request: Request, reason: Quota | str) -> RequestState:
    if isinstance(reason, Quota):
        key: QuotaBlockKey = (reason.code, reason.needed)
        message = reason.message(request.region)
    else:
        key = (reason, None)
        message = reason
    alerted = _CANDIDATES_QUOTA.get()
    alerts = () if state.quota_blocked == key or (alerted is not None and key in alerted) else (
        Alert(AlertKind.QUOTA_BLOCKED, request, quota_message=message),
    )
    return replace(state, quota_blocked=key, pending_alerts=(*state.pending_alerts, *alerts))


async def _probe(
    config: Config,
    key: str,
    intent: ProbeIntent,
    state: RequestState,
    now: datetime,
    aws: Aws,
    store: StateStore,
    sleep: Callable[[float], None],
    io: _RequestIO,
    previous_block: QuotaBlockKey | None,
    gate: Quota | None,
) -> tuple[Probe, RequestState]:
    """Probe the Request; returns the Probe and the Request's new state, with any Alert earned."""
    request = intent.request
    assert request.zone_id is not None
    try:
        created = await _create(intent, aws, io)
    except QuotaLimit as exc:
        blocked = _quota_blocked(replace(state, quota_blocked=previous_block), request, gate or str(exc))
        return _failed_probe(request, ProbeOutcome.QUOTA_BLOCKED), blocked
    if created is None:
        outcome = ProbeOutcome.NO_CAPACITY
        new_state = _observed(config, state, request, outcome, now)
    else:
        pending = PendingRelease(
            created.reservation_id,
            request,
            probed_at=now,
            end_date=intent.end_date,
            created_at=created.start_date,
            searching=intent.searching,
        )
        reservation_state: ReservationState | None = created.state
        if reservation_state is ReservationState.PENDING:
            pending = replace(pending, provisioning=True)
            await io.call(store.save, request.name, replace(state, pending_release=pending))
            reservation_state = await _provisioned(aws, request.region, created, sleep, io)
        outcome = _outcome(reservation_state)
        pending = replace(pending, outcome=outcome)
        new_state = await _settled(config, key, state, pending, reservation_state, now, aws, store, sleep, io)
    probe = Probe(
        request.name,
        request.zone_id,
        request.instance_count,
        outcome,
        created.reservation_id if created is not None else None,
    )
    return probe, new_state


async def _settled(
    config: Config,
    key: str,
    state: RequestState,
    pending: PendingRelease,
    reservation_state: ReservationState | None,
    now: datetime,
    aws: Aws,
    store: StateStore,
    sleep: Callable[[float], None],
    io: _RequestIO,
) -> RequestState:
    """The Request's state once the reservation its Probe made, ``pending``, reads as
    ``reservation_state`` after provisioning, in the Cycle that started at ``now``: a hold
    Probe's active reservation is kept as its Hold; any other is released, and then what
    its Probe found applies. One not known released yet stays the Pending release."""
    if pending.provisioning and pending.outcome is None:
        pending = replace(pending, outcome=_outcome(reservation_state))
    if pending.request.mode is Mode.HOLD and pending.outcome is ProbeOutcome.AVAILABLE:
        io.regional_quota(pending.request.region).record(pending.reservation_id, pending.request)
        held = _held(
            key, state, pending.request, pending.reservation_id, pending.created_at or pending.probed_at,
            pending.end_date, pending.probed_at,
        )
        if held.hold is not None and held.hold.unjoined:
            # Every path to a Hold (a fresh Create, a Pending release read active, a replay
            # or lookup that found it) settles here: a Hold with groups is saved before any
            # join names it, so a join is always of a Hold the state knows, and an
            # interrupted one is found next Cycle.
            await io.call(store.save, pending.request.name, held)
        return held
    frequency = config.probe_frequency
    if not _is_released(reservation_state, pending.missing_since, now, frequency):
        # Saved first, so that a failed Cancel doesn't lose what this read found.
        pending = replace(
            pending, missing_since=_missing_since(reservation_state, pending.missing_since, now)
        )
        if pending != state.pending_release:
            await io.call(store.save, pending.request.name, replace(state, pending_release=pending))
        try:
            reservation_state = await _release(aws, pending.request.region, pending.reservation_id, sleep, io)
        except ReleaseNotVerified:
            if pending.missing_since is not None:
                # Read found since: a later miss starts afresh.
                pending = replace(pending, missing_since=None)
                await io.call(store.save, pending.request.name, replace(state, pending_release=pending))
            raise
        if not _is_released(reservation_state, pending.missing_since, now, frequency):
            missing = _missing_since(reservation_state, pending.missing_since, now)
            return replace(state, pending_release=replace(pending, missing_since=missing))
    io.regional_quota(pending.request.region).record(pending.reservation_id, None)
    return _released(config, state, pending)


def _released(config: Config, state: RequestState, pending: PendingRelease) -> RequestState:
    """The Request's state once AWS reports the pending reservation released."""
    if pending.outcome is None or (pending.searching and pending.outcome is ProbeOutcome.NO_CAPACITY):
        return replace(state, pending_release=None)
    return _observed(config, state, pending.request, pending.outcome, pending.probed_at)


def _observed(
    config: Config, state: RequestState, request: Request, outcome: ProbeOutcome, probed_at: datetime
) -> RequestState:
    """The Request's new state after a Probe of ``request`` found ``outcome``, with any Alert it
    earned. A hold Request earns none here: its Alerts are about its Holds."""
    observed = state.after_probe(outcome, probed_at)
    if request.mode is Mode.HOLD:
        return replace(observed, passed_deadline=state.passed_deadline)
    if outcome is ProbeOutcome.AVAILABLE:
        return replace(
            observed,
            cooldown_until=probed_at + config.notify_cooldown,
            pending_alerts=(
                (Alert(AlertKind.AVAILABLE, request),)
                if state.last_outcome is not ProbeOutcome.AVAILABLE
                else ()
            ),
        )
    return replace(
        observed,
        pending_alerts=(
            (Alert(AlertKind.GONE, request),) if state.last_outcome is ProbeOutcome.AVAILABLE else ()
        ),
    )


def _outcome(reservation_state: ReservationState | None) -> ProbeOutcome:
    """What a Probe found, from its reservation's state once provisioning has ended."""
    return (
        ProbeOutcome.AVAILABLE
        if reservation_state is ReservationState.ACTIVE
        else ProbeOutcome.NO_CAPACITY
    )


async def _provisioned(
    aws: Aws,
    region: str,
    created: CreatedReservation,
    sleep: Callable[[float], None],
    io: _RequestIO,
) -> ReservationState | None:
    """The reservation's state once AWS has stopped provisioning it, or ``pending`` if it
    is still provisioning after the release-check delays. Only ``active`` is capacity."""
    state: ReservationState | None = created.state
    for delay in RELEASE_CHECK_DELAYS_S:
        if state is not ReservationState.PENDING:
            return state
        await io.call(sleep, delay)
        state = await io.call(aws.capacity_reservation_state, region, created.reservation_id)
    return state


async def _replayed(
    config: Config,
    key: str,
    state: RequestState,
    intent: ProbeIntent,
    now: datetime,
    aws: Aws,
    store: StateStore,
    sleep: Callable[[float], None],
    io: _RequestIO,
    *,
    lookup_only: bool = False,
) -> tuple[RequestState, ProbeOutcome | None]:
    """Reconcile an unfinished Create and return its state and any refusal outcome.

    ADR 0002's drain means no earlier send of the token is in flight. Recovery sends no
    fresh Probe and never replays the Create.

    A hold Probe's reservation bills until it ends (ADR 0004). After a no-capacity replay,
    look it up by its client-token tag. Two empty lookups at least one Probe frequency
    apart end the intent. An active Request can then probe afresh, so a later Hold counts
    from its own creation. A hold intent past its EndDate is only looked up, each Cycle
    until AWS would have expired its reservation. A failed lookup keeps the intent.

    With ``lookup_only``, the Request is in Recovery (removed or skipped), no longer lists
    the AZ ID or region, or its notify intent is past its EndDate (R1: AWS keeps the
    reservation up to ``LIMITED_EXPIRY_GRACE`` longer, and rejects a past EndDate).
    Replaying the Create could make a new reservation there. Look it up by tag each Cycle
    and keep or release a match according to its saved mode. Settle an ended match as
    ended, without an outcome: it says nothing about capacity now. The intent blocks a fresh Create until ``UNFOUND_CREATE_LOOKUPS`` empty lookups
    span ``UNFOUND_CREATE_SPAN`` and, for notify, the expiry grace has passed. Dropping
    the unfound intent queues a Create not found Alert."""
    state = replace(state, probe_intent=None)
    hold = intent.request.mode is Mode.HOLD
    overdue = hold and _ended(intent.end_date, now)
    created: CreatedReservation | None = None
    verify_missing = hold or lookup_only or intent.searching
    limit: QuotaLimit | None = None
    if not overdue and not lookup_only:
        io.regional_quota(intent.request.region).record(intent.client_token, intent.request)
        try:
            created = await _create(intent, aws, io, replay=True)
        except QuotaLimit as exc:
            verify_missing = hold or intent.searching
            limit = exc
        except CreateRejected:
            # IdempotentParameterMismatch is definitive only because _request rebuilds the
            # Create purely from the saved intent (a Hold's matching and EndDate included),
            # so a replay never differs from the first send.
            # The AZ, including one selected from offerings, comes from that saved intent.
            return state, ProbeOutcome.REJECTED
    if created is None and verify_missing:
        created = await _found_by_token(intent, config.name, aws, io, ended=lookup_only)
    if created is None:
        refusal = ProbeOutcome.QUOTA_BLOCKED if limit else None
        if limit:
            try:
                gate = await io.quota(intent.request, aws)
            except Exception:
                logging.getLogger(__name__).warning("Quota details unavailable for %s", display_key(intent.request.name), exc_info=True)
                gate = None
            state = _quota_blocked(state, intent.request, gate or str(limit))
            if not verify_missing:
                return replace(state, probe_intent=intent), refusal
        if lookup_only:
            unseen = replace(
                intent, unseen_since=intent.unseen_since or now, unseen_lookups=intent.unseen_lookups + 1
            )
            if not _unfound_for_good(unseen, now):
                return replace(state, probe_intent=unseen), None
            alert = Alert(AlertKind.CREATE_NOT_FOUND, intent.request, client_token=intent.client_token)
            return replace(state, pending_alerts=(*state.pending_alerts, alert)), None
        if overdue:
            if intent.end_date is not None and now < intent.end_date + LIMITED_EXPIRY_GRACE:
                # AWS may not have expired it yet: look again next Cycle.
                return replace(state, probe_intent=intent), None
        elif verify_missing and (
            intent.unseen_since is None or now < intent.unseen_since + config.probe_frequency
        ):
            # One lookup may miss a reservation that exists: look again next Cycle.
            unseen = replace(intent, unseen_since=intent.unseen_since or now)
            return replace(state, probe_intent=unseen), refusal
        if intent.searching or limit:
            return state, refusal
        observed = _observed(config, state, intent.request, ProbeOutcome.NO_CAPACITY, now)
        if hold:
            return observed, None
        return replace(observed, probe_intent=intent), None
    # A Hold keeps the intent's EndDate, so every send of the Create is the same: one that
    # a later replay found may therefore end up to a retry interval early.
    pending = PendingRelease(
        created.reservation_id,
        intent.request,
        now,
        provisioning=created.state is ReservationState.PENDING,
        end_date=intent.end_date,
        created_at=created.start_date,
        searching=intent.searching,
    )
    if pending.provisioning:
        # Still provisioning: the caller checks it as a Pending release.
        state = replace(state, pending_release=pending)
        await io.call(store.save, intent.request.name, state)
        return state, None
    if not (lookup_only and created.state in ENDED_STATES):
        # One only looked up and found expired or cancelled says nothing about capacity
        # now: it is settled without an outcome, so the last observed one stands. One
        # found failed is a miss.
        pending = replace(pending, outcome=_outcome(created.state))
    return await _settled(config, key, state, pending, created.state, now, aws, store, sleep, io), None


def _unfound_for_good(intent: ProbeIntent, now: datetime) -> bool:
    """Whether the empty tag lookups of a Create only looked up are enough to give it up."""
    assert intent.unseen_since is not None
    expired = (
        intent.request.mode is Mode.HOLD
        or intent.end_date is None
        or now >= intent.end_date + LIMITED_EXPIRY_GRACE
    )
    return (
        intent.unseen_lookups >= UNFOUND_CREATE_LOOKUPS
        and now >= intent.unseen_since + UNFOUND_CREATE_SPAN
        and expired
    )


async def _found_by_token(
    intent: ProbeIntent, stack_name: str, aws: Aws, io: _RequestIO, *, ended: bool = False
) -> CreatedReservation | None:
    """The reservation a hold Probe's Create made, looked up by its client-token tag in the
    Probe's region: one this account owns, not released, and as the intent asked for it;
    None if there is none. Only AleRTX's Create sets the tag, so it is the Create's; one
    copied by hand onto a reservation like it is out of scope (docs/adr/0004-hold-mode.md).
    With ``ended``, one that has already ended is returned when none is live, so a Create
    only looked up is settled as ended rather than counted as not found. Every page is
    read, each its own admitted call, before deciding; then alertx.probe_match decides, as
    teardown does. Raises ``AmbiguousReservations`` if more than one matches."""
    request = intent.request
    check_token(intent.client_token)  # never a wildcard in the tag filter
    account = await io.call(aws.account_id)
    tags = {CLIENT_TOKEN_TAG: intent.client_token, STACK_TAG: stack_name}
    tagged, next_token = await io.call(
        aws.capacity_reservations_tagged, request.region, tags
    )
    while next_token is not None:
        page, next_token = await io.call(
            aws.capacity_reservations_tagged,
            request.region, tags, next_token,
        )
        tagged += page
    return created_by(tagged, token=intent.client_token, request=request, account=account, ended=ended)


async def _create(
    intent: ProbeIntent, aws: Aws, io: _RequestIO, *, replay: bool = False
) -> CreatedReservation | None:
    parameters = _create_parameters(intent)
    if io.announce is not None and not replay:
        await io.announce(intent)

    def send(uncertain: UncertainCreate | None) -> CreatedReservation | None:
        try:
            result = aws.create_capacity_reservation(parameters)
        except (QuotaLimit, CreateRejected):
            if uncertain is None:
                raise
            raise RuntimeError(f"Earlier Create may have succeeded: {uncertain}")
        if result is None and uncertain is not None:
            raise RuntimeError(f"Earlier Create may have succeeded: {uncertain}")
        return result

    region = intent.request.region
    created = await _sent(io, region, intent.client_token, send, replay=replay)
    if created is not None:
        io.regional_quota(region).record(created.reservation_id, intent.request)
    return created


async def _sent[T](
    io: _RequestIO,
    region: str,
    charge: str,
    send: Callable[[UncertainCreate | None], T],
    *,
    replay: bool = False,
) -> T:
    """``send`` a Create or Modify, retried within the Request's budget, and told of an
    earlier attempt that may have succeeded; the vCPUs it asks for are reserved in the
    region's quota for this Cycle as ``charge``. The charge is dropped once EC2 answers,
    or refuses for certain. It is kept, for the rest of the Cycle, after an uncertain
    send, or a replay's failure: either may have taken the capacity."""
    uncertain: UncertainCreate | None = None

    def attempt() -> T:
        nonlocal uncertain
        try:
            return send(uncertain)
        except UncertainCreate as exc:
            uncertain = exc
            raise

    regional = io.regional_quota(region)
    try:
        result = await io.retry(CREATE_CALL_SECONDS, attempt)
    except Exception:
        if uncertain is None and not replay:
            regional.drop(charge)
        raise
    regional.drop(charge)
    return result


def _oversized(intent: ProbeIntent) -> str | None:
    """Why the saved Create ``intent`` is never sent: its own tag snapshot, with its client
    token, is over EC2's limit (an intent saved before the budget was checked)."""
    request = intent.request
    error = tag_budget_error(
        display_key(request.request_candidates), request.instance_type, request.region, intent.tags, {},
        {key: intent.tags[key] for key, _ in request.copied_tags if key in intent.tags} if request.mode is Mode.HOLD else {},
    )
    return f"{error}; its saved Create was not resent" if error else None


def _create_parameters(intent: ProbeIntent) -> CreateReservationParameters:
    """The Create parameters, built only from the intent so every send of it is identical."""
    request = intent.request
    assert request.zone_id is not None
    return CreateReservationParameters(
        region=request.region,
        instance_type=request.instance_type,
        instance_count=request.instance_count,
        availability_zone_id=request.zone_id,
        instance_match_criteria=(
            request.instance_match_criteria
            if request.mode is Mode.HOLD
            else InstanceMatchCriteria.TARGETED
        ),
        platform=request.platform, tenancy=request.tenancy, placement_group_arn=request.placement_group_arn,
        tags={**intent.tags, CLIENT_TOKEN_TAG: intent.client_token},
        client_token=intent.client_token,
        end_date=intent.end_date,
    )


async def _release(
    aws: Aws,
    region: str,
    reservation_id: str,
    sleep: Callable[[float], None],
    io: _RequestIO,
) -> ReservationState | None:
    """Cancel the reservation and check it: returns the terminal state it then reads, or
    None if AWS reports it not found, which is not proof it is released (``_is_released``).
    Raises ``ReleaseNotVerified`` if it still reads otherwise after the checks."""
    await io.call(aws.cancel_capacity_reservation, region, reservation_id)
    state = await io.call(aws.capacity_reservation_state, region, reservation_id)
    for delay in RELEASE_CHECK_DELAYS_S:
        if state is None or state in TERMINAL_STATES:
            return state
        await io.call(sleep, delay)
        state = await io.call(aws.capacity_reservation_state, region, reservation_id)
    if state is None or state in TERMINAL_STATES:
        return state
    raise ReleaseNotVerified(f"{reservation_id} is {state} after cancelling")
