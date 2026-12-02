"""The AWS interface the cycle engine uses, and its value types. Nothing here imports boto.

``alertx.aws.Boto3Aws`` is the real implementation.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal, Protocol


INSTANCE_PLATFORM = "Linux/UNIX"
DEFAULT_TENANCY = "default"


class ProbeOutcome(StrEnum):
    REJECTED = "rejected"
    QUOTA_BLOCKED = "quota_blocked"
    AVAILABLE = "available"
    NO_CAPACITY = "no_capacity"


class InstanceMatchCriteria(StrEnum):
    OPEN = "open"
    TARGETED = "targeted"


class ReservationState(StrEnum):
    """A capacity reservation's State, as DescribeCapacityReservations reports it."""

    ACTIVE = "active"
    EXPIRED = "expired"
    CANCELLED = "cancelled"
    PENDING = "pending"
    FAILED = "failed"
    SCHEDULED = "scheduled"
    PAYMENT_PENDING = "payment-pending"
    PAYMENT_FAILED = "payment-failed"
    ASSESSING = "assessing"
    DELAYED = "delayed"
    UNSUPPORTED = "unsupported"
    CANCELLING = "cancelling"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class CreateReservationParameters:
    region: str
    instance_type: str
    instance_count: int
    availability_zone_id: str
    instance_match_criteria: InstanceMatchCriteria
    tags: Mapping[str, str]
    client_token: str
    """Idempotency token (64 ASCII characters at most): a retry with the same token gets the
    same reservation, not a second one."""
    platform: str = INSTANCE_PLATFORM
    tenancy: str = DEFAULT_TENANCY
    placement_group_arn: str | None = None
    end_date: datetime | None = None
    """When AWS ends the reservation by itself (within an hour after it); None: never."""


@dataclass(frozen=True)
class CreatedReservation:
    reservation_id: str
    state: ReservationState
    """As CreateCapacityReservation reports it: ``pending`` while AWS is still provisioning."""
    start_date: datetime | None = None
    """When EC2 created it (its StartDate), if AWS said."""


@dataclass(frozen=True)
class ReservationReading:
    """One describe of a reservation: its state and how much of it instances use."""

    state: ReservationState
    total_instance_count: int
    available_instance_count: int
    """How many of its instances are free: the total, nothing uses it."""
    tags: Mapping[str, str]
    """Its tags as this describe found them: AleRTX's own may have been removed since."""
    arn: str | None = None
    """Its ARN, as this describe found it: what a group join names, with no other read."""

    @property
    def unused(self) -> bool:
        return self.available_instance_count == self.total_instance_count


@dataclass(frozen=True, kw_only=True)
class TaggedReservation(CreatedReservation):
    """A reservation a tag lookup found, with what its Create asked for."""

    instance_type: str
    availability_zone_id: str
    instance_count: int
    instance_platform: str
    tenancy: str
    placement_group_arn: str | None
    owner_id: str
    """The AWS account that owns it."""


@dataclass(frozen=True)
class ReferenceReservation:
    """An EC2 reservation read by the settings role for a prospective Candidate."""

    reservation_id: str
    owner_id: str
    state: str
    instance_type: str
    platform: str
    tenancy: str
    zone_id: str
    placement_group_arn: str | None
    matching: str
    tags: Mapping[str, str]


CLIENT_TOKEN_TAG = "alertx:client-token"
"""Every Create tags its reservation with its ClientToken, so AleRTX can find what a send
made even when no reply said so (docs/adr/0004-hold-mode.md)."""


class QuotaLimit(RuntimeError):
    """EC2 refused the operation because an account limit was reached."""


class Retryable(RuntimeError):
    """An AWS call can be retried with the same parameters after backoff."""


class UncertainCreate(Retryable):
    """EC2 may have accepted the Create (or Modify) before returning a server error."""


class CreateReadTimeout(UncertainCreate):
    """Replay the saved intent next Cycle after a Create (or Modify) exhausted its read
    allowance."""


class CreateRejected(RuntimeError):
    """AWS refused a Create in a way that proves it created nothing, and that sending the
    same call again creates nothing either: e.g. an invalid parameter. A denied call is
not proof: an earlier send of the same token may have created a reservation."""


InventoryKind = Literal["applied", "defaults", "reservations", "instances"]


class Aws(Protocol):
    def prepare_region(self, region: str) -> None:
        """Prepare local client state on the invocation thread before issuing AWS calls."""
        ...

    def create_capacity_reservation(
        self, parameters: CreateReservationParameters
    ) -> CreatedReservation | None:
        """Probe: try to create the reservation with the Candidate attributes; None if
        AWS has no capacity for it. QuotaLimit and CreateRejected are definite refusals.
        Retryable indicates throttling. UncertainCreate means a send may have succeeded."""
        ...

    def modify_capacity_reservation(
        self, region: str, reservation_id: str, instance_count: int
    ) -> bool:
        """Grow: set the reservation's instance count to ``instance_count``; False if AWS
        has no capacity for it. A count, not an increment: sending it again can't overshoot.
        Raises as ``create_capacity_reservation`` does."""
        ...

    def cancel_capacity_reservation(self, region: str, reservation_id: str) -> None:
        """Cancel the reservation; a reservation AWS no longer knows needs no cancelling."""
        ...

    def capacity_reservation_state(
        self, region: str, reservation_id: str
    ) -> ReservationState | None:
        """The reservation's state; None if AWS reports it not found, which alone is no
        proof it is released: EC2 reads are eventually consistent."""
        ...

    def capacity_reservation(
        self, region: str, reservation_id: str
    ) -> ReservationReading | None:
        """``capacity_reservation_state`` with the instance counts, in the same one call."""
        ...

    def capacity_reservations_tagged(
        self, region: str, tags: Mapping[str, str], next_token: str | None = None
    ) -> tuple[list[TaggedReservation], str | None]:
        """One page of the reservations in ``region`` that carry all ``tags``,
        in any state, from ``next_token`` (None: the first page); and the token of the next
        page (None: this was the last)."""
        ...

    def inventory_page(
        self, region: str, kind: InventoryKind, token: str | None
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Read one regional quota or usage page and its continuation token."""
        ...

    def quota_value(self, region: str, code: str) -> float | None:
        """Return the applied EC2 quota value when available."""
        ...

    def vcpus(self, region: str, kind: str) -> int:
        """Read the default vCPU count of one instance of this type."""
        ...

    def offering_page(
        self, region: str, instance_type: str, token: str | None
    ) -> tuple[list[str], str | None]:
        """Read one page of AZ IDs offering the instance type and its continuation token."""
        ...

    def zone_names(self, region: str) -> Mapping[str, str]:
        """The region's AZ IDs, each with its AZ name in this account (e.g. "use2-az1":
        "us-east-2a"): the same AZ ID has another name in another account."""
        ...

    def account_id(self) -> str:
        """The AWS account AleRTX runs in: the owner of every reservation it creates."""
        ...

    def reservation_arn(self, region: str, reservation_id: str) -> str:
        """The ARN of this account's reservation ``reservation_id`` in ``region``."""
        ...

    def group_arn(self, region: str, group: str) -> str | None:
        """The ARN of the Capacity Reservation group ``group`` (a name, resolved in ``region``,
        or an ARN in it); None if there is no such group. Retryable: nothing is known."""
        ...

    def group_members_page(
        self, region: str, group_arn: str, token: str | None
    ) -> tuple[list[str], str | None]:
        """One page of the group ``group_arn``'s members (ListGroupResources): their resource
        ARNs, and the token of the next page, None after the last. One call, so the caller
        admits each page under its own budget. Retryable: nothing is known."""
        ...

    def group_resources(
        self, region: str, group_arn: str, reservation_arn: str, *, hold_id: str, request: str
    ) -> str | None:
        """Add only the reservation ``reservation_arn`` to the group ``group_arn``: None if AWS
        says it succeeded, else why not, as AWS says (the join failed or is pending).
        ``hold_id`` is the Hold the join means, stored under the Request (Candidate) key
        ``request``: what the call is for, so a check at this boundary can bind the ARN sent
        to it. Retryable: throttled or timed out, so whether it joined is unknown."""
        ...
