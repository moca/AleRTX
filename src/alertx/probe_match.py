"""Which reservation a Probe's Create made, found by its client-token tag: the one rule the
Cycle (alertx.engine) and ``alertx teardown`` share. Pure, with no AWS SDK: each caller looks
the reservations up its own way, then asks this module which one is the Create's.

Only AleRTX's Create sets the client-token tag, so a reservation carrying it, owned by this
account and as the Create asked for it (type, count, AZ, and the Candidate's platform, tenancy
and placement group), is that Create's; more than one is ambiguous, and neither caller takes
any (docs/adr/0004-hold-mode.md). v1's teardown checked the type, platform, count and AZ
(its ``lookup_create``)."""

from __future__ import annotations

import re
from collections.abc import Iterable

from alertx.config import Request
from alertx.ports import ReservationState, TaggedReservation

TERMINAL_STATES: frozenset[ReservationState | None] = frozenset(
    {ReservationState.CANCELLED, ReservationState.EXPIRED, ReservationState.FAILED}
)
"""States in which a reservation holds no capacity. A reservation AWS reports not found
(None) may only not be visible yet: see ``engine._is_released``."""
TOKEN = re.compile(r"[A-Za-z0-9-]{1,64}")
"""A client token as AleRTX makes them (a UUID's hex): nothing a tag filter reads as a
wildcard (``*``, ``?``) or that splits a value."""


class InvalidToken(ValueError):
    """A client token AleRTX didn't make: it is never put in a tag filter."""


class AmbiguousReservations(RuntimeError):
    """More than one reservation matches a Probe's token: AleRTX takes none of them."""


def check_token(token: str) -> str:
    if not TOKEN.fullmatch(token):
        raise InvalidToken(f"Invalid client token {token[:80]!r}: not one AleRTX makes.")
    return token


def created_by(found: Iterable[TaggedReservation], *, token: str, request: Request, account: str,
               ended: bool = False) -> TaggedReservation | None:
    """The reservation of ``found`` (those a lookup of client token ``token`` found) that a Create of
    ``request`` made: owned by ``account``, and of its type, count and AZ (any, if it names
    none), and its platform, tenancy and placement group (a Candidate saved without them has
    INSTANCE_PLATFORM, DEFAULT_TENANCY and none: alertx.store); None if there is none. A live one only, unless ``ended``: then an ended one
    when none is live, so a Create only looked up is settled as ended rather than not found.
    Raises AmbiguousReservations if more than one matches, InvalidToken for a ``token``
    AleRTX didn't make."""
    check_token(token)
    exact = [
        r for r in found
        if (r.owner_id, r.instance_type, r.instance_count) == (account, request.instance_type, request.instance_count)
        and (r.instance_platform, r.tenancy, r.placement_group_arn)
        == (request.platform, request.tenancy, request.placement_group_arn)
        and request.zone_id in (None, r.availability_zone_id)
    ]
    matching = [r for r in exact if r.state not in TERMINAL_STATES]
    if not matching and ended:
        matching = exact
    if len(matching) > 1:
        ids = ", ".join(r.reservation_id for r in matching)
        raise AmbiguousReservations(f"Several reservations match client token {token}: {ids}")
    return matching[0] if matching else None
