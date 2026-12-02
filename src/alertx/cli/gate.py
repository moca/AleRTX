"""Evidence required immediately before a destructive call (ADR 0014 and ADR 0015)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

import click

from alertx.config import MANAGED_BY_TAG, STACK_TAG

if TYPE_CHECKING:
    from .teardown import Clock, Reservation, TeardownReads


LOCK_TAKEN_OVER = "Another teardown took over the lock {uri}: this one stops."
LEGACY = "from before deployment IDs"
"""A stack record without ``deployment_id``: its bucket is never deleted automatically."""
ENDED_STATES = ("cancelled", "expired", "failed", "unsupported", "absent")
"""The states of a reservation that no longer bills; the tag scan finds every other one."""


class Doubt(click.ClickException):
    """Something isn't verified: teardown stops before ``terraform destroy``."""


def alertx_tag(key: str, value: str) -> bool:
    """One of AleRTX's own tags: every ``alertx:*`` key, and ``ManagedBy`` only as AleRTX's value."""
    return key.startswith("alertx:") or (key, value) == MANAGED_BY_TAG


def tags_of(described: dict[str, Any]) -> dict[str, str]:
    return {t["Key"]: t["Value"] for t in described.get("Tags", [])}


def inspect(id_: str, region: str) -> str:
    return f"Inspect it: aws ec2 describe-capacity-reservations --region {region} --capacity-reservation-ids {id_}"


@dataclass(frozen=True)
class EvidenceSnapshot:
    functions: tuple[str, ...]  # the fence covers the stack schedule and these functions
    left_out: tuple[Mapping[str, str], ...]
    lock_etag: str | None
    table_names: Mapping[str, str]
    tables: Mapping[str, Mapping[str, str] | None]
    config_present: bool
    requests_version: int | None
    export: tuple[Path, str] | None
    export_lost: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "left_out", tuple(MappingProxyType(dict(row)) for row in self.left_out))
        object.__setattr__(self, "table_names", MappingProxyType(dict(self.table_names)))
        object.__setattr__(self, "tables", MappingProxyType({
            key: MappingProxyType(dict(value)) if value is not None else None for key, value in self.tables.items()
        }))


@dataclass(frozen=True)
class StateEvidence:
    """What the state's cleanup observed under the lock: the bucket, its creation date
    (``ListBuckets``; None if it couldn't be read), and the stack record's provenance."""

    bucket: str
    account: str
    region: str
    stack: str
    coordination: tuple[str, str]
    """The lock's and the journal's keys: only a teardown holding the lock writes them."""
    bucket_created: bool
    deployment_id: str | None
    created: datetime | None


class Kept(Exception):
    """The bucket stays, as ADR 0014 says it must: the run ends normally, and says why."""


@dataclass
class Gate:
    """May this call run now? One method per kind of call, made immediately before it: no other
    read or write comes between the method's last read and the call. Each raises the run's
    Doubt, and the call isn't made (ADR 0015)."""

    reads: TeardownReads
    clock: Clock
    stack: str
    """The stack's name: the ``alertx:stack`` tag its reservations carry."""
    lock_uri: str
    lock_etag: str | None
    """The lock's ETag, as this run took it."""
    lock_etag_now: Callable[[], str | None]
    record_pending: Callable[[str, str, str], None]
    """Records a call (its reservation, region and action) in the journal as pending, with the
    journal's conditional write."""
    clear_pending: Callable[[], None]
    reconcile: Callable[[Sequence[str]], list[Reservation]]
    left_out_now: Callable[[list[Reservation], str | None, bool], list[dict[str, str]] | None]
    requests_version_now: Callable[[str], int]

    def check_lock(self) -> None:
        """The lock is still this run's (ADR 0014, fix round 4: ownership before each mutation)."""
        if self.lock_etag_now() != self.lock_etag:
            raise Doubt(LOCK_TAKEN_OVER.format(uri=self.lock_uri))

    def before_fence_write(self) -> None:
        """Before each write of the fence (the schedule ``DISABLED``, a Lambda's reserved
        concurrency 0): the lock is still this run's."""
        self.check_lock()

    def before_restore_write(self) -> None:
        """Before each write that sets a declined stack back: the lock is still this run's. The
        decline has checked that no destroy can have started."""
        self.check_lock()

    def before_cancel(self, id_: str, region: str, ec2: Any) -> None:
        """Before the ``CancelCapacityReservation`` of ``id_``, read on ``ec2``, the cancel's client."""
        self.sending(id_, region, "cancel", ec2)

    def before_handover(self, id_: str, region: str, ec2: Any) -> list[dict[str, str]]:
        """Before the ``DeleteTags`` of ``id_``'s handover, read on ``ec2``, its client. The tags
        it may delete: only AleRTX's, with the values ``id_`` carries now."""
        described = self.sending(id_, region, "delete tags", ec2)
        return [{"Key": k, "Value": v} for k, v in tags_of(described).items() if alertx_tag(k, v)]

    def sending(self, id_: str, region: str, action: str, ec2: Any) -> dict[str, Any]:
        """In this order (ADR 0014, "Delete or leave alive", fix rounds 4–5): the call recorded
        pending, so a teardown that takes the lock over settles it; the lock still this run's;
        and last, read now, ``id_`` carries this stack's tag, and a handover's hasn't ended (a
        Handover that ends is a mismatch). Refused, the call isn't sent, and so isn't pending.
        What ``id_`` reads now."""
        self.record_pending(id_, region, action)
        try:
            self.check_lock()
            described = self.reads.reservation(region, id_, ec2) or {}
            if tags_of(described).get(STACK_TAG) != self.stack:
                raise Doubt(f"{id_} no longer carries {STACK_TAG}={self.stack}: not "
                            f"{'cancelled' if action == 'cancel' else 'handed over'}. {inspect(id_, region)}")
            if action == "delete tags" and described["State"] in ENDED_STATES:
                raise Doubt(f"{id_} reads {described['State']} now: not handed over. {inspect(id_, region)}")
        except Exception:
            self.clear_pending()
            raise
        return described

    def destroy_checks(self, expected: EvidenceSnapshot) -> None:
        table = expected.table_names["config_table_name"] if expected.config_present else None
        now = self.left_out_now(self.reconcile(expected.functions), table, expected.tables["state_table_name"] is not None)
        if now is not None and tuple(now) != expected.left_out:
            raise Doubt(f"The Requests to leave out of the export changed since it was written (now "
                        f"{', '.join(lo['request'] for lo in now) or 'none'}): re-run `alertx teardown` to export "
                        "again.")
        if expected.lock_etag is not None and self.lock_etag_now() != expected.lock_etag:
            raise Doubt(LOCK_TAKEN_OVER.format(uri=self.lock_uri))
        self.check_tables(expected)
        if expected.requests_version is not None:
            version = self.requests_version_now(expected.table_names["config_table_name"])
            if version != expected.requests_version:
                raise Doubt(f"The Requests document changed since the export (version {expected.requests_version}, now "
                            f"{version}): re-run `alertx teardown` to export it again.")
        if not expected.export_lost and expected.export is not None:
            path, digest = expected.export
            if self.reads.export_digest(path) != digest:
                raise Doubt(f"The export {path} isn't as it was exported (gone, or other bytes): " + (
                    "re-run `alertx teardown` to export again." if expected.requests_version is not None else
                    "restore it, or re-run with `--export-lost` to finish without it."))

    def check_record(self, state: StateEvidence) -> None:
        """When cleanup starts, the stack record is still the one this run found under its lock:
        the same deployment (ADR 0014, fix round 5). Checked once: cleanup deletes it last, and
        ``before_delete_bucket`` relies on it."""
        key = f"{state.stack}/stack.json"
        found = self.reads.record(state.bucket, key, state.account)
        if not found or found.get("deployment_id") != state.deployment_id:
            raise Doubt(f"The stack record s3://{state.bucket}/{key} isn't the one this run found under its lock "
                        f"({'unreadable' if found is None else 'gone' if not found else 'another deployment'} now): "
                        "nothing more is deleted. Re-run `alertx teardown`.")

    def before_version_batch(self, state: StateEvidence, batch: list[dict[str, str]], *, held: bool,
                             downgraded: bool = False) -> tuple[list[dict[str, str]], bool]:
        """Before each DeleteObjects of versions this run listed under its lock (ADR 0014, fix
        rounds 5–6): ``held``, the lock still this run's; and last, read now, the bucket's
        versioning. A version named only by ``null`` names whatever is written there next, and
        S3 checks a delete's condition only on a key's current version: it never goes. While
        versioning is Enabled, and was at each batch before (not ``downgraded``), the rest of
        ``batch`` may go; otherwise only the lock's versions. What of ``batch`` may go, and
        whether versioning read Enabled."""
        if held:
            self.check_lock()
        enabled = self.reads.versioning_enabled(state.bucket, state.account) and not downgraded
        named = [v for v in batch if v["VersionId"] != "null"]
        return (named if enabled else [v for v in named if v["Key"] == state.coordination[0]]), enabled

    def before_delete_bucket(self, state: StateEvidence) -> None:
        """Before DeleteBucket, after the lock is let go of (ADR 0014, fix rounds 5–6): the stack
        record read under the lock says AleRTX made the bucket and names a deployment
        (``check_record`` found it still the same); then, read now, the bucket is empty, and last,
        its creation date is the one read under the lock. Raises Kept otherwise."""
        where = f"`aws s3api delete-bucket --bucket {state.bucket} --region {state.region}`"
        inspect_ = f"Inspect it (`aws s3api list-object-versions --bucket {state.bucket}`); after you verify it's yours, " \
                   f"delete it: {where}."
        listed = f"Deleted the versions of s3://{state.bucket}/{state.stack}/ this run listed; the bucket stays"
        if not state.bucket_created:
            raise Kept(f"{listed}: you chose it.")
        if not self.reads.emptied(state.bucket, state.account):
            raise Kept(f"{listed}: it holds other objects. Inspect it (`aws s3api list-object-versions --bucket "
                       f"{state.bucket}`).")
        if state.deployment_id is None:  # two absent IDs match, and prove nothing
            raise Kept(f"The state bucket {state.bucket} stays: its stack record is {LEGACY}, so nothing proves it is "
                       f"this deployment's. {inspect_}")
        now = self.reads.creation_date(state.bucket)
        if state.created is None or now != state.created:  # one made again since reads later
            raise Kept(f"The state bucket {state.bucket} stays: it isn't the one this run listed under its lock (its "
                       f"creation date {'could not be read' if None in (state.created, now) else 'reads otherwise now'})"
                       f". {inspect_}")

    def check_tables(self, expected: EvidenceSnapshot) -> None:
        """Each table is still the one this run planned with: a table made since, or made again,
        is a deployment this run hasn't read."""
        for output, now_ in self.reads.table_identities(expected.table_names, self.clock).items():
            was = expected.tables[output]
            if now_ != was:
                raise Doubt(f"The table {expected.table_names[output]} isn't the one this run planned with "
                            f"({'none' if was is None else 'one'} then, "
                            f"{'none' if now_ is None else 'one' if was is None else 'another'} now): "
                            "re-run `alertx teardown`.")
