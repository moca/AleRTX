"""Regional EC2 On-Demand vCPU quota accounting, as AWS counts the family quotas."""

import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from functools import cache
from typing import Any

from alertx.config import Request
from alertx.ports import CLIENT_TOKEN_TAG, Aws, InventoryKind


def quota_for(instance_type: str, quotas: list[dict[str, Any]]) -> dict[str, Any] | None:
    match = re.match(r"[a-z]+", instance_type)
    if not match:
        return None
    family = {"gr": "g", "im": "i", "is": "i"}.get(match[0], match[0])
    for quota in quotas:
        name = re.fullmatch(r"Running On-Demand (.+) instances", quota["QuotaName"])
        if name:
            group = name[1]
            letters = re.search(r"\(([^)]*)\)", group)
            if (family == "u" and group == "High Memory") or family in re.split(
                ", | and ", (letters[1] if letters else group).lower()
            ):
                return quota
    return None


def reserved_instances(reservation: dict[str, Any], account: str) -> int | None:
    """The instances a DescribeCapacityReservations entry holds on ``account``'s Running
    On-Demand quota, or None if it holds none there: another account's (shared, interruptible
    or not) counts on its owner's, and a Capacity Block on its own quota. An interruptible
    reservation counts in full like any other, and its source shows only what it kept, so
    InterruptibleCapacityAllocation is never subtracted. A total observed at zero (a retained
    interruptible reservation, or a source that gave it all) holds 0; a missing total with no
    commitment is unknown (docs/research/v2-interruptible-reservations.md)."""
    if reservation["OwnerId"] != account or reservation.get("ReservationType", "default") != "default":
        return None
    total = reservation.get("TotalInstanceCount")
    count = max(int(total or 0), int(reservation.get("CommitmentInfo", {}).get("CommittedInstanceCount", 0)))
    if count <= 0 and total is None:
        raise ValueError(f"Unknown reservation size for {reservation['InstanceType']}")
    return count


@dataclass(frozen=True)
class Quota:
    name: str
    code: str
    value: int
    free: int
    needed: int
    running: int
    reserved: int

    def message(self, region: str) -> str:
        return (
            f"{self.name} ({self.code}): {self.free} free vCPUs, {self.needed} needed.\n"
            f"aws service-quotas request-service-quota-increase --region {region} "
            f"--service-code ec2 --quota-code {self.code} "
            f"--desired-value {self.value + (self.needed - self.free if self.free < self.needed else self.needed)} --output json"
        )


class RegionalQuota:
    """Per-Cycle family quota and usage for types already checked in this region."""

    def __init__(self) -> None:
        self._per_instance: dict[str, Quota | None] = {}
        self._changes: dict[str, Request | None] = {}
        self._version = 0

    def record(self, reservation_id: str, request: Request | None) -> None:
        # Inventory pages remain cached. Apply our Creates and releases over that snapshot.
        self._changes[reservation_id] = request
        self._per_instance.clear()
        self._version += 1

    def drop(self, client_token: str) -> None:
        del self._changes[client_token]
        self._per_instance.clear()
        self._version += 1

    async def check(self, request: Request, aws: Aws, cached: Callable[..., Awaitable[Any]]) -> Quota | None:
        while request.instance_type not in self._per_instance:
            version = self._version
            single = replace(request, instance_count=1)
            measured = await _measure(single, aws, cached, self._changes.copy())
            if version == self._version:
                self._per_instance[request.instance_type] = measured
        measured = self._per_instance[request.instance_type]
        if measured is None:
            return None
        return replace(measured, needed=request.instance_count * measured.needed)


async def _measure(
    request: Request,
    aws: Aws,
    cached: Callable[..., Awaitable[Any]],
    changes: dict[str, Request | None],
) -> Quota | None:
    """Free quota from this Cycle's regional inventory, including Creates and releases since."""

    async def rows(kind: InventoryKind) -> list[dict[str, Any]]:
        result = []
        token = None
        while True:
            page, token = await cached(aws.inventory_page, request.region, kind, token)
            result.extend(page)
            if not token:
                return result

    quotas = await rows("applied")
    quota = quota_for(request.instance_type, quotas)
    if not quota:
        quotas += await rows("defaults")
        quota = quota_for(request.instance_type, quotas)
        if not quota:
            _log_unmapped(request.region, request.instance_type)
            return None
        applied = await cached(aws.quota_value, request.region, quota["QuotaCode"])
        quota = dict(quota, Value=applied if applied is not None else quota["Value"])
    reservations = await rows("reservations")
    visible = {r["CapacityReservationId"] for r in reservations} | changes.keys()
    reserved_counts: dict[str, int] = {}
    for reservation in reservations:
        if reservation["CapacityReservationId"] in changes:
            continue
        kind = reservation["InstanceType"]
        family = quota_for(kind, quotas)
        # Another family's reservation, sized or not, never touches this quota.
        if not family or family["QuotaCode"] != quota["QuotaCode"]:
            continue
        count = reserved_instances(reservation, await cached(aws.account_id))
        if count is not None:
            reserved_counts[kind] = reserved_counts.get(kind, 0) + count
            # A replay can already be visible in the inventory under its original token.
            for tag in reservation.get("Tags", []):
                if tag["Key"] == CLIENT_TOKEN_TAG:
                    pending = changes.get(tag["Value"])
                    if (pending and pending.instance_type == kind and pending.instance_count == count
                            and pending.zone_id == reservation.get("AvailabilityZoneId")
                            and reservation.get("InstancePlatform") == pending.platform):
                        del changes[tag["Value"]]
    for changed in changes.values():
        if changed:
            reserved_counts[changed.instance_type] = (
                reserved_counts.get(changed.instance_type, 0) + changed.instance_count
            )
    running_counts: dict[str, int] = {}
    for group in await rows("instances"):
        for instance in group["Instances"]:
            if (
                not instance.get("InstanceLifecycle")
                and instance["Placement"].get("Tenancy") != "host"
                and instance.get("CapacityReservationId") not in visible
            ):
                kind = instance["InstanceType"]
                running_counts[kind] = running_counts.get(kind, 0) + 1
    value = int(quota["Value"])
    async def used(counts: dict[str, int]) -> int:
        total = 0
        for kind, count in counts.items():
            family = quota_for(kind, quotas)
            if family and family["QuotaCode"] == quota["QuotaCode"]:
                total += count * await cached(aws.vcpus, request.region, kind)
        return total

    running, reserved = await used(running_counts), await used(reserved_counts)
    free = value - running - reserved
    needed = request.instance_count * await cached(aws.vcpus, request.region, request.instance_type)
    return Quota(quota["QuotaName"], quota["QuotaCode"], value, free, needed, running, reserved)


@cache
def _log_unmapped(region: str, instance_type: str) -> None:
    logging.getLogger(__name__).warning(
        "No Running On-Demand family quota for %s in %s; probing ungated", instance_type, region
    )
