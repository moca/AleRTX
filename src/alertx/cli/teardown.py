"""``alertx teardown``: decide every reservation the stack made, export its Requests, destroy it.

It runs with the admin's own login, never through the settings Lambda: it ends by destroying
both Lambdas. Every run works everything out again from AWS and Terraform, in this order, and
each action reads AWS first, so a run after any interruption converges
(docs/adr/0014-teardown-in-the-cli.md):

1. resolve the stack (the account check) and confirm this identity;
2. take the teardown lock, then find the stack's record, tables, Lambdas and deployment (without
   a state bucket there is no lock: only read, and stop if anything of the stack is left);
3. fence: the schedule ``DISABLED``, the Cycle and the settings Lambda at reserved concurrency 0
   (which fences ``release``, ``request add`` and the rest), verified; then wait the longest
   Lambda timeout and every live Lease out, timed from this run's verification;
4. inventory every reservation: the state's Holds, Pending releases and Probe intents, of every
   Generation, those an earlier run decided on, and a stack-tag scan of every enabled region,
   merged by reservation ID;
5. a decision per reservation of this stack's (delete: cancel it; leave alive: hand it over),
   ``--keep``, else an earlier run's, else ``--delete-all``, else the admin's, what AWS shows
   now before them all; the plan, approved by typing ``apply``;
6. carry out and verify each decision, reading first;
7. inventory again, with the fence verified again: each live reservation as this run left it;
8. export the Requests but those whose reservation stays alive (Q3c), fresh, never over a file;
9. ``terraform destroy``, of this stack's resources only, by address and physical identity;
   just before it applies, the fence checked and the inventory reconciled again, then the
   tables and the export, last;
10. once Terraform's state is empty and the tables, Lambdas and schedule are gone: the state
    bucket, deleted only if AleRTX made it and nothing else is in it, otherwise only this
    stack's objects; then this machine's record of the stack.

The journal, ``<name>/teardown.json`` in the state bucket (written conditionally, with a copy on
this machine as a cache), authorises nothing: it keeps the stack's settings before the first
fence (restored if a first plan is declined), the lock owner, each reservation's decision (only
a default for the next run) and Handover baseline, and the last export. Its content is an
untrusted default (docs/safety.md, "Teardown threat model"). Anything in doubt stops before
``terraform destroy``, the stack left fenced.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import socket
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn, Protocol, TypeVar, runtime_checkable

import boto3
import click
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from alertx.config import STACK_TAG, display_key, key_owner, request_id_of, request_key
from alertx.config_store import CONFIG_KEY, ConfigUnavailable, entries, requests_of
from alertx.engine import REQUEST_LEASE, join_command
from alertx.ports import CLIENT_TOKEN_TAG, ReservationState, TaggedReservation
from alertx.probe_match import check_token, created_by
from alertx.store import state_of

from . import backup, bucket, resources, stacks, terraform
from .gate import (ENDED_STATES, LEGACY, LOCK_TAKEN_OVER, Doubt as Doubt, EvidenceSnapshot, Gate, Kept, StateEvidence,
                   alertx_tag, inspect, tags_of)
from .requests import stack_option
from .settings import extra_tags_errors

T = TypeVar("T")


class Clock(Protocol):
    """Teardown's waits and deadlines: injected, so a test can script them."""

    def sleep(self, seconds: float) -> None: ...

    def poll(self, seconds: float) -> None:
        """A wait in real time, for DynamoDB to finish deleting a table."""

    def monotonic(self) -> float:
        """The clock of that wait's deadline."""

    def now(self) -> datetime: ...


class SystemClock:
    """The real one: ``time`` and ``datetime``."""

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def poll(self, seconds: float) -> None:
        time.sleep(seconds)

    def monotonic(self) -> float:
        return time.monotonic()

    def now(self) -> datetime:
        return datetime.now(UTC)


JOURNAL_VERSION = 3
"""The journal's schema: 3 records what each export left out, which 2 may not have."""
ACTIONS = ("delete", "leave alive")
LEASE_MARGIN = timedelta(seconds=30)
"""Added to the longest Lambda timeout, and to the longest Lease, before the stack is quiet."""
CANCEL_CHECKS = 20
"""Describes after a Cancel, ``CHECK_SECONDS`` apart, before it is reported unverified."""
CHECK_SECONDS = 3
TABLE_SECONDS = 120
"""How long a table that reads DELETING is waited for, its DescribeTables' own time counted,
before it stops the teardown."""
PROBE_SECONDS = 300
"""The Probe frequency, if the schedule's expression can't be read: the wait between two
lookups that establish a reservation's absence (ADR 0004)."""
EXPORT_LOST = "destroy without export"
DISPOSITIONS = ("handed over", "another stack's", "uncertain")
"""Why a reservation whose Request the export left out stays alive."""
PENDING = ("cancel", "delete tags")
"""The calls a run records as pending in the journal before it sends them: they can't be undone."""


PLACEHOLDER_EMAIL = "teardown@example.invalid"
"""The alert email a destroy is planned with when no settings were saved: a destroy sends none."""
UNTAGGED = ("The saved extra_tags break the current rules; the destroy is planned without them "
            "(tags don't affect what is destroyed).")


class Declined(Exception):
    """The admin declined or quit before ``apply``: nothing was carried out."""


@dataclass
class Reservation:
    """One reservation of the inventory, merged by its ID from every source that names it."""

    id: str
    region: str
    owners: list[str] = field(default_factory=list)
    """The owner key of each Generation whose state names it."""
    kinds: list[str] = field(default_factory=list)
    """``Hold``, ``Pending release``, ``Probe intent``, ``earlier decision``, ``earlier export``
    or ``tag scan``: where it was found."""
    releasing: bool = False
    """A release of its Hold started (``Hold.released_at``): it can only be deleted."""
    hold_end: str | None = None
    unjoined: tuple[str, ...] = ()
    """The Capacity Reservation groups its stored Hold hasn't joined yet (pending or failed):
    the Cycle, stopped, no longer tries them."""
    described: dict[str, Any] | None = None
    """What EC2 reports of it; None: AWS doesn't report it (``absent``), or not looked up yet."""
    checked: bool = False
    """Whether ``described`` is what EC2 reported: until then it may bill."""

    @property
    def state(self) -> str:
        return str(self.described["State"]) if self.described else "absent"

    @property
    def tags(self) -> dict[str, str]:
        return {t["Key"]: t["Value"] for t in (self.described or {}).get("Tags", [])}

    def ours(self, name: str) -> bool:
        return self.tags.get(STACK_TAG) == name

    def live(self) -> bool:
        return self.state not in ENDED_STATES

    def requests(self) -> str:
        if not self.owners:
            return f"{' and '.join(self.kinds)} only: not in this stack's state"
        return ", ".join(
            f"Request {display_key(o)}" + (f" (Request id {request_id_of(o)})" if request_id_of(o) is not None else "")
            for o in self.owners
        )

    def line(self) -> str:
        d = self.described or {}
        used = (d["TotalInstanceCount"] - d["AvailableInstanceCount"]) if d else None
        group = d.get("PlacementGroupArn")
        return (f"{self.id} {self.region}, {self.requests()}: "
                f"{d.get('InstanceType', '?')} × {d.get('TotalInstanceCount', '?')}, {d.get('AvailabilityZoneId', '?')}, "
                f"{d.get('InstancePlatform', '?')}, {d.get('Tenancy', '?')} tenancy, "
                f"{f'placement group {group}' if group else 'no placement group' if d else 'placement group ?'}, "
                f"{self.state}{', being released' if self.releasing else ''}, "
                f"Hold end {self.hold_end or 'open-ended' if 'Hold' in self.kinds else d.get('EndDate') or 'none'}, "
                f"in use: {'unknown' if used is None else f'{used} of {d['TotalInstanceCount']}'}")


class ReadObserver(Protocol):
    """Told of each AWS operation call made through the reader's clients, as it is made: each
    page of a paginated read, each module probe, each call a shared helper makes. ``operation``
    is ``<service>.<Operation>`` (``dynamodb.Scan``), ``params`` the call's own; ``outcome`` is
    its response, or its error. An observer implementing ExportObserver also receives the
    before_export and after_export events around the local export digest. One that raises fails that call: the gate's fault matrix."""

    def before(self, operation: str, params: dict[str, Any]) -> None: ...

    def after(self, operation: str, params: dict[str, Any], outcome: dict[str, Any] | Exception) -> None: ...


@runtime_checkable
class ExportObserver(Protocol):
    """Optional file events alongside ReadObserver's AWS-only events."""

    def before_export(self, path: Path) -> None: ...

    def after_export(self, path: Path, outcome: str | None | Exception) -> None: ...


class Unobserved:
    """The real observer: it does nothing."""

    def before(self, operation: str, params: dict[str, Any]) -> None:
        pass

    def after(self, operation: str, params: dict[str, Any], outcome: dict[str, Any] | Exception) -> None:
        pass


class ObservedSession:
    """A boto3 session whose every client tells ``observer`` of each operation call, around the
    client's own API-call entry: once per call, whatever botocore's handlers do inside it (a fault
    raised while its parameters are built, an answer given without sending, an error after it),
    and once across botocore's own HTTP retries. Paginators and waiters call through it too."""

    def __init__(self, session: Any, observer: ReadObserver) -> None:
        self.session, self.observer = session, observer

    def client(self, service: str, **options: Any) -> Any:
        made = self.session.client(service, **options)
        observer, call = self.observer, made._make_api_call
        prefix = made.meta.service_model.service_id.hyphenize()

        def observed(name: str, params: dict[str, Any]) -> Any:
            operation, seen = f"{prefix}.{name}", dict(params)  # as the caller passed them
            observer.before(operation, seen)
            try:
                answer = call(name, params)
            except Exception as exc:
                observer.after(operation, seen, exc)
                raise
            observer.after(operation, seen, answer)
            return answer

        made._make_api_call = observed
        return made


class TeardownReads:
    """Every AWS read teardown makes once it holds its lock, the lock's own reads too, one method
    per kind of read: injected, so a test (the gate's fault matrix) can script any of them. Each
    makes the calls, parameters, pagination, retries and errors teardown made itself; a read a
    helper shared with other commands makes goes through that helper. Writes are teardown's.

    Its ``observer`` sees each AWS call made through its clients as it is made. Teardown's writes
    take their clients from it too, so a write shares its client (and botocore's retry quota and
    rate limiter, kept per client) with the reads it shared one with before the reader; the
    observer sees those writes too. ExportObserver receives the local export read-back and its digest or error."""

    def __init__(self, session: Any, region: str, observer: ReadObserver | None = None) -> None:
        self.session, self.region = ObservedSession(session, observer or Unobserved()), region
        self.s3 = self.session.client("s3", region_name=region)
        """The run's one S3 client: the lock's, the journal's and the bucket's reads and writes."""

    def client(self, service: str, region: str | None = None, **options: Any) -> Any:
        return self.session.client(service, region_name=region or self.region, **options)

    def export_digest(self, path: Path) -> str | None:
        """One observable file read, including its bytes in the digest before reporting completion."""
        import hashlib

        observer = self.session.observer
        files = observer if isinstance(observer, ExportObserver) else None
        if files:
            files.before_export(path)
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        except OSError as exc:
            if files:
                with suppress(Exception):  # the file error is the evidence the caller needs
                    files.after_export(path, exc)
            raise
        if files:
            files.after_export(path, digest)
        return digest

    def table_identities(self, names: Mapping[str, str], clock: Clock) -> dict[str, Any]:
        """Each table's ARN and creation time, as DynamoDB describes it now (None: there is none).
        A table being deleted is still there: it is gone only once DynamoDB says it doesn't exist,
        waited for a while, else teardown stops."""
        tables: dict[str, Any] = {}
        for output, name in names.items():
            tables[output] = None
            deadline = clock.monotonic() + TABLE_SECONDS
            while (left := deadline - clock.monotonic()) > 0:
                found = self.table(name, left)  # the call and its retries bounded by what is left
                if found is None:
                    break
                if found.get("TableStatus") != "DELETING":
                    tables[output] = {"arn": found["TableArn"], "created": found["CreationDateTime"].isoformat()}
                    break
                clock.poll(min(1.0, max(0.0, deadline - clock.monotonic())))
            else:
                raise Doubt(f"The table {name} still reads DELETING: its Requests and state can't be read, nor can it "
                            "be counted gone. Re-run `alertx teardown` once DynamoDB has deleted it.")
        return tables

    # The state bucket

    def lock(self, bucket_: str, key: str) -> tuple[dict[str, Any] | None, str | None]:
        """The teardown lock's contents and ETag; (None, None) if there is none."""
        try:
            found = self.s3.get_object(Bucket=bucket_, Key=key)
        except ClientError as exc:
            if exc.response["Error"]["Code"] in ("NoSuchKey", "NoSuchBucket"):
                return None, None
            raise
        held = json.loads(found["Body"].read())
        return (held if isinstance(held, dict) else {}), found["ETag"]

    def journal(self, bucket_: str, key: str, account: str) -> tuple[bytes, str]:
        """The journal's body and ETag; S3's error if it can't be read."""
        found = self.s3.get_object(Bucket=bucket_, Key=key, ExpectedBucketOwner=account)
        return found["Body"].read(), found["ETag"]

    def record(self, bucket_: str, key: str, account: str) -> dict[str, Any] | None:
        """A record in the bucket (the stack's, its saved settings, the journal): as
        ``bucket.read_record`` reads it."""
        return bucket.read_record(self.s3, bucket_, key, account)

    def settings(self, bucket_: str, key: str) -> dict[str, Any]:
        """The saved settings, as ``bucket.read`` reads them: {} if there are none."""
        return bucket.read(self.s3, bucket_, key)

    def deploying(self, bucket_: str, key: str) -> bool:
        """Whether the deploy lock is there (HeadObject)."""
        return bucket.exists(self.s3, bucket_, key)

    def location(self, bucket_: str, account: str) -> str | None:
        """The bucket's region; None if there is none."""
        return bucket.location(self.s3, bucket_, account)

    def versioning_enabled(self, bucket_: str, account: str) -> bool:
        return bucket.versioned(self.s3, bucket_, account)

    def creation_date(self, bucket_: str) -> datetime | None:
        """The bucket's creation date (ListBuckets); None if it can't be read, or there is none."""
        return bucket.created(self.s3, bucket_)

    def object_versions(self, bucket_: str, prefix: str) -> list[dict[str, str]]:
        return bucket.versions(self.s3, bucket_, prefix)

    def stack_names(self, bucket_: str, account: str) -> list[str]:
        return bucket.stack_names(self.s3, bucket_, account)

    def emptied(self, bucket_: str, account: str) -> bool:
        """Whether the bucket holds no version and no delete marker."""
        return bucket.empty(self.s3, bucket_, account)

    # The stack's tables, Lambdas, schedule and module resources

    def table(self, name: str, seconds: float) -> dict[str, Any] | None:
        """DynamoDB's description of the table, the call and its retries bounded by ``seconds``;
        None if there is none."""
        try:
            return dict(self.client("dynamodb", config=Config(
                connect_timeout=seconds / 2, read_timeout=seconds / 2, retries={"total_max_attempts": 1},
            )).describe_table(TableName=name)["Table"])
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ResourceNotFoundException":
                raise
            return None

    def state_items(self, table: str) -> Iterator[dict[str, Any]]:
        """The state table's items, page by page, read consistently."""
        for page in self.client("dynamodb").get_paginator("scan").paginate(TableName=table, ConsistentRead=True):
            yield from page["Items"]

    # A read given a client shares it with the calls around it, as teardown shared it before the
    # reader; otherwise it makes its own.

    def requests_document(self, table: str, dynamodb: Any = None) -> dict[str, Any] | None:
        """The current Requests document's item, read consistently; None if there is none."""
        found = (dynamodb or self.client("dynamodb")).get_item(TableName=table, Key={"pk": {"S": CONFIG_KEY}}, ConsistentRead=True)
        return found.get("Item")  # type: ignore[no-any-return]

    def requests_history(self, table: str, dynamodb: Any = None) -> list[dict[str, Any]]:
        """Each version in the Requests document's history, every page read consistently."""
        return [found for page in (dynamodb or self.client("dynamodb")).get_paginator("scan").paginate(
            TableName=table, ConsistentRead=True, FilterExpression="begins_with(pk, :history)",
            ExpressionAttributeValues={":history": {"S": f"{CONFIG_KEY}#v"}}) for found in page["Items"]]

    def reserved_concurrency(self, function: str, functions: Any = None) -> int | None:
        """The Lambda's reserved concurrency; None if it has none."""
        return (functions or self.client("lambda")).get_function_concurrency(  # type: ignore[no-any-return]
            FunctionName=function).get("ReservedConcurrentExecutions")

    def function_configuration(self, function: str, functions: Any = None) -> dict[str, Any]:
        """The Lambda's configuration; Lambda's error if there is none."""
        return dict((functions or self.client("lambda")).get_function_configuration(FunctionName=function))

    def schedule(self, group: str, name: str) -> dict[str, Any] | None:
        """The schedule as GetSchedule answers; None if it doesn't exist."""
        try:
            return dict(self.client("scheduler").get_schedule(GroupName=group, Name=name))
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ResourceNotFoundException":
                raise
            return None

    def module_resources(self, stack: stacks.Stack, *, email_optional: bool) -> resources.Inventory:
        return resources.observe(self.session, stack, email_optional=email_optional)

    def terraform_state(self, staged: terraform.Staged) -> list[str]:
        """``terraform state list``: what the stack's state still holds."""
        return staged.state()

    # Reservations

    def enabled_regions(self) -> set[str]:
        return {r["RegionName"] for r in self.client("ec2").describe_regions()["Regions"]}  # enabled only

    def reservations(self, region: str, filters: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
        """The reservations in ``region`` that ``filters`` find, page by page."""
        for page in self.client("ec2", region).get_paginator("describe_capacity_reservations").paginate(
                Filters=filters):
            yield from page["CapacityReservations"]

    def reservation(self, region: str, id_: str, ec2: Any = None) -> dict[str, Any] | None:
        """What EC2 reports of ``id_`` now; None if it reports it NotFound."""
        try:
            [described] = (ec2 or self.client("ec2", region)).describe_capacity_reservations(
                CapacityReservationIds=[id_])["CapacityReservations"]
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "InvalidCapacityReservationId.NotFound":
                raise
            return None
        return dict(described)

    def reservation_groups(self, region: str, id_: str, ec2: Any = None) -> list[str]:
        """The Capacity Reservation groups ``id_`` is in, sorted."""
        found: list[str] = []
        for page in (ec2 or self.client("ec2", region)).get_paginator("get_groups_for_capacity_reservation").paginate(
                CapacityReservationId=id_):
            found.extend(g["GroupArn"] for g in page["CapacityReservationGroups"])
        return sorted(found)


class Journal:
    """``<name>/teardown.json`` in the state bucket, written conditionally, and its copy on this
    machine: only a cache, read once the bucket is gone. It holds the stack's settings before
    the first fence (``originals``), the lock owner, each reservation's ``decisions`` (only a
    default for the next run), each Handover's ``baselines``, and the last ``export``.

    It is bound to the deployment it tears down: the stack record's ``deployment_id``, or without
    one, both tables' ARNs and creation times. One of another deployment is dropped whole: its
    settings are another deployment's too, so this run saves them afresh."""

    def __init__(self, s3: Any, reads: TeardownReads, stack: stacks.Stack, deployment: dict[str, Any],
                 clock: Clock) -> None:
        self.s3, self.reads, self.stack, self.deployment, self.clock = s3, reads, stack, deployment, clock
        self.key = f"{stack.name}/teardown.json"
        self.local = stacks.directory("config") / f"teardown-{stack.account}-{stack.name}.json"
        self.etag: str | None = None
        self.owner: str | None = None
        """The nonce of the lock this run holds: recorded with each write."""
        self.data: dict[str, Any] = self.bound(self.load())

    def load(self) -> dict[str, Any]:
        try:
            body, etag = self.reads.journal(self.stack.bucket, self.key, self.stack.account)
        except ClientError as exc:
            code = exc.response["Error"]["Code"]
            if code == "NoSuchBucket" and self.local.exists():  # the bucket is gone: only this machine's copy
                return check_journal(json.loads(self.local.read_text()), str(self.local))
            if code not in ("NoSuchKey", "NoSuchBucket"):
                raise
            return {}
        self.etag = etag
        return check_journal(json.loads(body), f"s3://{self.stack.bucket}/{self.key}")

    def bound(self, data: dict[str, Any]) -> dict[str, Any]:
        if data and not same_deployment(data["deployment"], self.deployment):
            click.echo("The teardown journal is an earlier deployment's: its settings, decisions, baselines and "
                       "export are dropped.")
            data = {}
        return data | {"deployment": self.deployment} if data else data

    def save(self, **changes: Any) -> None:
        self.data = {"version": JOURNAL_VERSION, "deployment": self.deployment} | self.data | changes
        if self.owner is not None:
            self.data["owner"] = self.owner
        self.persist(json.dumps(self.data, indent=2).encode())

    def persist(self, body: bytes) -> None:
        """Written to the bucket, then to this machine: one the bucket can't take stops the run
        before what it records is acted on, since another machine couldn't read it."""
        try:
            self.etag = bucket.put_if(self.s3, self.stack.bucket, self.key, body, self.etag)
        except bucket.Conflict:
            raise Doubt(f"s3://{self.stack.bucket}/{self.key} changed: another teardown of this stack is running. "
                        "Let it finish, or re-run `alertx teardown`.") from None
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "NoSuchBucket":
                raise
            raise Doubt(f"The teardown journal can't be written to s3://{self.stack.bucket}/{self.key}: the state "
                        "bucket is gone. Nothing more is changed. Re-run `alertx teardown`.") from exc
        write_atomically(self.local, body)

    @property
    def started(self) -> bool:
        return bool(self.data)

    @property
    def committed(self) -> bool:
        """An earlier run approved a plan, even an empty one: a decline leaves the stack fenced."""
        return any(k in self.data for k in ("decisions", "baselines", "export"))

    @property
    def originals(self) -> dict[str, Any] | None:
        """The schedule's state, each Lambda's reserved concurrency and the Probe frequency
        before the first fence."""
        return self.data.get("originals")

    def record_originals(self, originals: dict[str, Any]) -> None:
        self.save(originals=originals)

    def decisions(self) -> dict[str, dict[str, Any]]:
        """Each reservation's decision as last approved: its region, action and owners."""
        return {id_: dict(d) for id_, d in self.data.get("decisions", {}).items()}

    def disclosures(self) -> Iterator[Reservation]:
        return self.disclosures_from(self.data)

    @staticmethod
    def disclosures_from(data: dict[str, Any]) -> Iterator[Reservation]:
        """Identifiers for a billing report, including from a journal that cannot authorize work."""
        for id_, decision in data.get("decisions", {}).items():
            yield Reservation(id_, decision["region"], kinds=["earlier decision"])
        for row in (data.get("export") or {}).get("left_out", []):
            yield Reservation(row["reservation"], row["region"], kinds=["earlier export"])
        if pending := data.get("pending"):
            yield Reservation(pending["id"], pending["region"], kinds=["pending call"])

    def record_decisions(self, plan: dict[str, dict[str, Any]]) -> None:
        self.save(decisions=self.decisions() | plan)

    def baselines(self) -> dict[str, dict[str, Any]]:
        """Each Handover's reservation as it was before AleRTX's tags were first removed: the
        user's tags and groups, its owner, type and AZ."""
        return {id_: dict(b) for id_, b in self.data.get("baselines", {}).items()}

    def record_baseline(self, reservation: str, baseline: dict[str, Any]) -> None:
        self.save(baselines=self.baselines() | {reservation: baseline})

    @property
    def pending(self) -> dict[str, str] | None:
        """The Cancel or DeleteTags a run was about to send, and hadn't verified yet: its
        reservation (``id``, ``region``), ``action``, the run's ``nonce`` and when (``at``)."""
        return self.data.get("pending")

    def record_pending(self, reservation: str, region: str, action: str) -> None:
        self.save(pending={"id": reservation, "region": region, "action": action, "nonce": self.owner or "",
                           "at": self.clock.now().isoformat()})

    def clear_pending(self) -> None:
        self.save(pending=None)

    @property
    def export(self) -> dict[str, Any] | None:
        """The last export: its path, SHA-256, Requests version and the Requests it left out."""
        return self.data.get("export")

    def record_exported(self, path: Path, digest: str, version: int, left_out: list[dict[str, str]]) -> None:
        self.save(export={"path": str(path), "digest": digest, "version": version,
                          "left_out": [{k: v for k, v in lo.items() if k != "earlier"} for lo in left_out]})

    def forget(self) -> None:
        """Once its versions are deleted: this machine's copy."""
        self.local.unlink(missing_ok=True)
        self.data, self.etag = {}, None


def same_deployment(recorded: dict[str, Any], current: dict[str, Any]) -> bool:
    """Whether a journal of the deployment ``recorded`` is of ``current``'s: the same
    ``deployment_id``, or without one, each table as recorded (or gone since)."""
    if "id" in recorded or "id" in current:
        return recorded.get("id") == current.get("id")
    was, now_ = recorded.get("tables", {}), current.get("tables", {})
    return all(now_.get(k) == was.get(k) or (now_.get(k) is None and was.get(k) is not None)
               for k in set(was) | set(now_))


def write_atomically(path: Path, body: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_bytes(body)
    os.replace(temporary, path)


class Lock:
    """``<name>/teardown.lock``: one teardown of the stack at a time, made with a conditional
    create, taken over (``--force-unlock <nonce>``) and released only if it is still the object
    this run wrote or read (its ETag). It holds this run's nonce, host and start; a teardown
    that stops lets go of it, one that dies leaves it for ``--force-unlock``."""

    def __init__(self, stack: stacks.Stack, clock: Clock, reads: TeardownReads) -> None:
        self.stack, self.clock, self.reads = stack, clock, reads
        self.s3 = reads.s3  # its conditional writes share the client of its reads
        self.key = f"{stack.name}/teardown.lock"
        self.nonce = uuid.uuid4().hex
        self.etag: str | None = None
        """The lock's ETag while this run holds it."""

    @property
    def taken(self) -> bool:
        return self.etag is not None

    def read(self) -> tuple[dict[str, Any] | None, str | None]:
        """The lock's contents and ETag; (None, None) if there is none."""
        return self.reads.lock(self.stack.bucket, self.key)

    def acquire(self, force_unlock: str | None) -> None:
        stack = self.stack
        body = json.dumps({"nonce": self.nonce, "host": socket.gethostname(), "identity": stack.arn,
                           "since": self.clock.now().isoformat()}).encode()
        try:
            self.etag = bucket.put_if(self.s3, stack.bucket, self.key, body, None)
            return
        except (bucket.Conflict, BotoCoreError):  # its answer lost, or an SDK retry met its own write: maybe ours
            if self.recognised():
                return
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "NoSuchBucket":
                raise
            return  # the state bucket is gone: only this machine's records are left
        held, etag = self.read()
        if held is None or etag is None:
            raise click.ClickException(f"The teardown lock s3://{stack.bucket}/{self.key} changed while it was read: "
                                       "re-run `alertx teardown`.")
        if force_unlock is None:
            raise click.ClickException(
                f"A teardown is running ({held.get('identity', '?')}, {held.get('host', '?')}, since "
                f"{held.get('since', '?')}); if it died, re-run with `--force-unlock {held.get('nonce', '?')}`.")
        if held.get("nonce") != force_unlock:
            raise click.ClickException(f"--force-unlock {force_unlock} isn't the nonce of the teardown lock "
                                       f"s3://{stack.bucket}/{self.key}: nothing changed.")
        try:  # only if it is still the dead teardown's: of two recoveries, one wins
            self.etag = bucket.put_if(self.s3, stack.bucket, self.key, body, etag)
        except bucket.Conflict:
            if not self.recognised():
                raise click.ClickException(f"The teardown lock s3://{stack.bucket}/{self.key} changed while it was "
                                           "taken over: another teardown holds it now. Nothing changed.") from None
        except BotoCoreError:
            if not self.recognised():
                raise click.ClickException(f"The teardown lock s3://{stack.bucket}/{self.key} wasn't taken over (its "
                                           "answer was lost): re-run `alertx teardown`. Nothing changed.") from None

    def recognised(self) -> bool:
        """After a put whose answer was lost, or that met a lock (an SDK retry meets its own
        write so): whether the lock is this run's (its nonce), which it then holds; a lock it
        can't read back stops, with this run's nonce to recover it by."""
        try:
            held, etag = self.read()
        except (ClientError, BotoCoreError) as exc:
            raise click.ClickException(
                f"The teardown lock s3://{self.stack.bucket}/{self.key} may be this run's (nonce {self.nonce}): its "
                f"answer was lost, and it can't be read back ({exc}). Nothing else changed. If no other teardown is "
                f"running, re-run with `--force-unlock {self.nonce}`.") from exc
        if held is not None and held.get("nonce") == self.nonce:
            self.etag = etag
            return True
        return False

    def check_deploy(self) -> None:
        stack = self.stack
        if self.taken and self.reads.deploying(stack.bucket, f"{stack.name}/deploy.lock"):
            # deploy checks this lock after its own
            raise click.ClickException(f"A deploy of stack {stack.name} is applying (s3://{stack.bucket}/"
                                       f"{stack.name}/deploy.lock): let it finish, then re-run `alertx teardown`.")

    def held(self) -> bool:
        """Whether this run still holds the lock: another may have forced it."""
        if not self.taken:
            return True
        return self.read()[1] == self.etag

    def check_held(self) -> None:
        if self.etag is not None and self.read()[1] != self.etag:
            raise Doubt(LOCK_TAKEN_OVER.format(uri=f"s3://{self.stack.bucket}/{self.key}"))

    def release(self, *, owned: bool = False) -> dict[str, str] | None:
        """Let go of the lock if it is still this run's; ``owned``: it must be, or the run stops,
        nothing more done. The delete marker it leaves, if any."""
        if self.etag is None:
            return None
        try:
            return bucket.delete_if(self.s3, self.stack.bucket, self.key, self.etag)
        except bucket.Conflict:
            if owned:
                raise Doubt(f"Another teardown took over the lock s3://{self.stack.bucket}/{self.key}: this one "
                            "stops, and deletes nothing more.") from None
            click.echo("Another teardown holds this stack's lock now: it is left as it is.", err=True)
        except ClientError as exc:
            if exc.response["Error"]["Code"] not in ("NoSuchBucket", "NoSuchKey"):
                raise
            if owned:
                raise Doubt(f"Another teardown took over the lock s3://{self.stack.bucket}/{self.key} and let go of "
                            "it: this one stops, and deletes nothing more.") from None
        finally:
            self.etag = None
        return None


@click.command(name="teardown")
@stack_option
@click.option("--delete-all", is_flag=True,
              help="Delete (cancel) every reservation of this stack's that --keep or an earlier run's decision doesn't "
                   "leave alive. Each reservation's decision is --keep, else an earlier run's, else --delete-all, else "
                   "your answer; a reservation being released can only be deleted, and one without the stack's tag "
                   "is never touched.")
@click.option("--keep", multiple=True, metavar="CR-ID", help="Leave this reservation alive: it becomes yours. Repeatable.")
@click.option("--export-to", type=click.Path(dir_okay=False, path_type=Path),
              help="Where to export the Requests, a file that doesn't exist yet (default "
                   "alertx-requests-<stack>-<date>.yaml, or -2, -3 and so on if that exists).")
@click.option("--export-lost", is_flag=True,
              help="Finish a destroy that removed the config table without the export it wrote, which is gone: "
                   f"asks you to type `{EXPORT_LOST}`.")
@click.option("--yes", is_flag=True,
              help="Skip the confirmations, as Terraform's -auto-approve applies: with --delete-all, no question "
                   "is asked, but --keep and an earlier run's leave alive still keep their reservations, those "
                   "without the stack's tag are left untouched (both go on billing), and --export-lost still asks "
                   f"you to type `{EXPORT_LOST}`.")
@click.option("--force-unlock", metavar="NONCE",
              help="Take over the teardown lock of a teardown that died, by the nonce its refusal names.")
@click.option("--bucket", "state_bucket", metavar="BUCKET",
              help="The stack's state bucket, if you chose it (`alertx deploy --state-bucket`) and this machine has no "
                   "record of the stack.")
@click.pass_context
def teardown_command(ctx: click.Context, stack: str | None, delete_all: bool, keep: tuple[str, ...],
                     export_to: Path | None, export_lost: bool, yes: bool, force_unlock: str | None,
                     state_bucket: str | None) -> None:
    """Decide every reservation, export the Requests, destroy the stack and its state."""
    terraform.check_version()
    deps = ctx.obj if isinstance(ctx.obj, TeardownDeps) else TeardownDeps()
    session = boto3.Session()
    name = stack or stacks.default_name(session, None)
    found = stacks.resolve_stack(session, name, None, state_bucket, deployed=True)
    reads = deps.reads(session, found.region) if deps.reads else TeardownReads(session, found.region)
    Teardown(found, clock=deps.clock or SystemClock(), reads=reads, delete_all=delete_all,
             keep=set(keep), export_to=export_to, export_lost=export_lost, yes=yes, force_unlock=force_unlock).run()


@dataclass(frozen=True)
class TeardownDeps:
    """What a test injects into ``alertx teardown`` through click's context object
    (``obj=``); each one it leaves None is the real one."""

    clock: Clock | None = None
    reads: Callable[[Any, str], TeardownReads] | None = None
    """Made of the admin's session and the stack's region, as the real one is."""


@dataclass(frozen=True)
class RequestsRead:
    texts: list[str]
    version: int
    note: str = ""


class Teardown:
    def __init__(self, stack: stacks.Stack, *, clock: Clock, reads: TeardownReads, delete_all: bool,
                 keep: set[str], export_to: Path | None, yes: bool, export_lost: bool = False,
                 force_unlock: str | None = None) -> None:
        self.stack, self.clock, self.reads = stack, clock, reads  # every AWS client is the reader's
        self.delete_all, self.keep, self.yes, self.export_lost = delete_all, keep, yes, export_lost
        self.export_to = export_to.absolute() if export_to else None
        self.region = stack.region
        self.s3 = reads.s3
        self.functions: list[str]  # found under the lock (discover), as the tables and the deployment are
        self.tables: dict[str, str]
        self.present: dict[str, Any]
        self.deployment: dict[str, Any]
        self.journal: Journal  # opened under the lock (open)
        self.gate: Gate  # made once the journal is open
        self.lock = Lock(stack, clock, reads)
        self.force_unlock = force_unlock
        # What this run saw and did: what it reports, and checks before the destroy.
        self.fenced = False
        """The fence was verified, and not found lifted since."""
        self.approved = False
        self.destroying = False
        self.destroy_finished = False
        self.cleaning = False
        """The state's cleanup began: what is left of it is named if it stops."""
        self.retained: list[dict[str, str]] = []
        """The versions the cleanup listed under the lock, and the delete markers its own
        conditional deletes left, that it hasn't deleted: each named if it stops."""
        self.downgraded = False
        """A batch of the state's deletes read the bucket's versioning other than Enabled: the
        rest is kept, though it reads Enabled again (ADR 0015)."""
        self.untagged = False
        """The destroy is planned with ``extra_tags = {}``, and this run said so."""
        self.known: dict[str, Reservation] = {}
        self.plan: dict[str, dict[str, Any]] = {}
        self.sources: dict[str, str] = {}
        """Why a decision is what it is, if not this run's flag or answer: shown with the plan."""
        self.untouched: set[str] = set()
        self.outcomes: dict[str, str] = {}
        """What carrying out each decision found: ``handed over``, or how it ended."""
        self.left_out: list[dict[str, str]] = []
        self.shown: list[str] = []
        """What the destroy plan shown deletes."""
        self.exported: int | None = None
        """The Requests version this run exported."""
        self.lost = False
        """The admin typed EXPORT_LOST: the destroy goes ahead without the export that is gone."""
        self.left_in_state: list[str] | None = None
        """What ``terraform state list`` showed after the apply, under the lock: None, not run."""

    def client(self, service: str, region: str | None = None) -> Any:
        """A new client of the reader's, for writes and the reads that share it."""
        return self.reads.client(service, region)

    def discover(self) -> None:
        """The stack's record as its bucket holds it now, its Lambdas and tables, and the
        deployment they are: found under the lock, so nothing found before it counts. A record
        this login may not read, or one gone since the run started, stops it; without one from
        the start, the names are the module's and the deployment its tables."""
        stack, key = self.stack, f"s3://{self.stack.bucket}/{self.stack.name}/stack.json"
        record = self.reads.record(stack.bucket, f"{stack.name}/stack.json", stack.account) if stack.bucket else {}
        if record is None:
            raise click.ClickException(f"The stack record {key} can't be read under the lock (access denied): what "
                                       "this teardown acts on isn't known. Nothing changed.")
        if record:
            fresh = stacks.Stack.from_json(record)
            if (fresh.name, fresh.account, fresh.bucket) != (stack.name, stack.account, stack.bucket):
                raise click.ClickException("State bucket conflicts with its stack record.")
            if fresh.region != self.region:
                raise click.ClickException(f"The stack record names the region {fresh.region} now, not {self.region}, "
                                           "which this run confirmed: nothing changed. Re-run `alertx teardown`.")
            self.stack = stack = replace(fresh, arn=stack.arn, recorded=True)
        elif stack.recorded and stack.bucket:
            raise click.ClickException(f"The stack record {key} was there when this run started, and is gone now: "
                                       "nothing changed. Re-run `alertx teardown`.")
        else:  # this machine's record only, read before the lock: none of its names or identity
            self.stack = stack = replace(stack, outputs={}, deployment_id=None)
        outputs = stack.outputs  # none if the first apply didn't finish: the module's own names
        self.functions = [outputs.get("function_name") or f"{stack.name}-cycle",
                          outputs.get("settings_function_name") or f"{stack.name}-settings"]
        self.tables = {"state_table_name": outputs.get("state_table_name") or f"{stack.name}-state",
                       "config_table_name": outputs.get("config_table_name") or f"{stack.name}-config"}
        self.present = self.reads.table_identities(self.tables, self.clock)
        self.deployment = {"id": stack.deployment_id} if stack.deployment_id else {"tables": self.present}

    def open_journal(self) -> None:
        """Discover, then open the journal; what it names may bill until an inventory reads it:
        each earlier decision's reservation and each the last export left out."""
        self.discover()
        self.journal = Journal(self.s3, self.reads, self.stack, self.deployment, self.clock)
        self.journal.owner = self.lock.nonce if self.lock.taken else None
        self.remember(self.journal.disclosures())
        self.gate = Gate(self.reads, self.clock, self.stack.name, f"s3://{self.stack.bucket}/{self.lock.key}",
                         self.lock.etag, lambda: self.lock.read()[1], self.journal.record_pending,
                         self.journal.clear_pending, self.reconcile, self.left_out_now, self.requests_version_now)

    def run(self) -> None:
        stack = self.stack
        click.echo(f"Account {stack.account}\nARN {stack.arn}\nRegion {self.region}\nStack {stack.name}")
        try:
            if not self.yes:
                self.ask_yes(f"Tear down stack {stack.name} with this identity?")
        except Declined:
            click.echo("Nothing changed.")
            raise click.exceptions.Exit(1) from None
        self.lock.acquire(self.force_unlock)
        if not self.lock.taken:
            try:
                self.without_bucket()
            finally:
                self.disclose()
            return
        try:  # from here on, every way out lets go of the lock (if it is still this run's)
            try:
                self.lock.check_deploy()
                self.open_journal()
            except BaseException as exc:
                # Neither source grants authority here. Read what is available for the exit report.
                with suppress(Exception):
                    self.seed_local()
                with suppress(Exception):
                    key = f"{stack.name}/teardown.json"
                    data = self.reads.record(stack.bucket, key, stack.account)
                    if data:
                        self.remember(Journal.disclosures_from(check_journal(data, key)))
                self.disclose()
                if isinstance(exc, Exception) and not isinstance(exc, click.ClickException):
                    raise click.ClickException(str(exc)) from exc
                raise
            if self.journal.started:
                click.echo(f"Resuming the teardown of {stack.name}: earlier decisions are the defaults, and everything "
                           "else is worked out again from AWS.")
            self.guarded(self.carry_on)
        finally:
            self.lock.release()

    def remember(self, reservations: Iterator[Reservation]) -> None:
        for reservation in reservations:
            self.known.setdefault(reservation.id, reservation)

    def seed_local(self) -> None:
        stack = self.stack
        path = stacks.directory("config") / f"teardown-{stack.account}-{stack.name}.json"
        if stack.deployment_id and path.exists():
            data = check_journal(json.loads(path.read_text()), str(path))
            if same_deployment(data["deployment"], {"id": stack.deployment_id}):
                self.remember(Journal.disclosures_from(data))

    def without_bucket(self) -> None:
        """The state bucket is gone, and with it the lock and Terraform's state: only read. If
        nothing of the stack is left, not even a reservation of its, forget this machine's record
        of it; otherwise stop, nothing changed."""
        stack = self.stack
        try:
            self.seed_local()
            self.open_journal()
            self.inventory()
            for reservation in self.known.values():
                if not reservation.checked:
                    reservation.described = self.describe(reservation.region, reservation.id)
                    reservation.checked = True
            left = self.module().left
        except Exception as exc:
            raise click.ClickException(f"The state bucket {stack.bucket} is gone, and what is left of stack "
                                       f"{stack.name} can't be read ({exc}): nothing changed.") from exc
        saved = self.journal.decisions()
        left += [f"reservation {r.id} ({r.region})" for r in self.known.values()
                 if r.live() and (r.ours(stack.name) or saved.get(r.id, {}).get("action") == "delete")]
        if left:
            raise click.ClickException(
                f"The state bucket {stack.bucket} is gone, but {', '.join(left)} still exist: teardown can't take "
                "the stack's lock or run terraform destroy without it: nothing changed. Delete them by hand "
                "(docs/teardown.md, \"A stack deployed with your own Terraform\"), or restore the bucket and re-run "
                "`alertx teardown`.")
        if self.reads.location(stack.bucket, stack.account):
            raise click.ClickException(f"The state bucket {stack.bucket} exists again: re-run `alertx teardown`.")
        stacks.forget(stack.account, stack.name)
        self.journal.local.unlink(missing_ok=True)
        click.echo(f"The state bucket {stack.bucket} is gone, and nothing of stack {stack.name} is left: this "
                   "machine's record of it is removed.")

    def disclose(self) -> None:
        if lines := self.reservations_now(final=False):
            click.echo("\n".join(["Reservations now:", *lines]), err=True)

    def guarded(self, operation: Callable[[], T]) -> T:
        """``operation()``, and on any way out but its end, the stop reported the one way: where it
        stopped, and then, whatever stopped it, a decline's restoring too, every reservation
        that may bill with its cancel command."""
        try:
            return self.reported(operation)
        except BaseException:
            self.disclose()
            raise

    def reported(self, operation: Callable[[], T]) -> T:
        try:
            return operation()
        except Declined as declined:
            self.decline(str(declined))
        except KeyboardInterrupt:  # before apply, as quitting at a prompt; after it, any doubt
            if self.approved or self.journal.committed:
                self.stopped()
                raise click.ClickException("Interrupted.") from None
            self.decline("Interrupted.")
        except click.ClickException:
            self.stopped()
            raise
        except Exception as exc:  # any doubt: nothing more is done, and destroy only follows what was verified
            self.stopped()
            raise click.ClickException(f"{type(exc).__name__}: {exc}") from exc

    def carry_on(self) -> None:
        final = self.reconciled()
        self.export(final)
        self.destroy(self.shown)
        self.clean_up()
        self.summary()

    def reconciled(self) -> list[Reservation]:
        """Fence, wait, inventory, decide, approve, carry out and inventory again: the
        reservations as this run left them, verified."""
        self.fence()
        self.drain()
        self.settle()
        inventory = self.inventory()
        plan = self.decide(inventory)
        self.approve(inventory, plan)
        self.approved = True
        self.journal.record_decisions(plan)
        self.lock.check_held()
        for reservation, decision in plan.items():
            self.outcomes[reservation] = self.carry_out(reservation, decision)
        return self.reconcile(self.functions)

    def settle(self) -> None:
        """An earlier run's Cancel or DeleteTags the journal records as pending, settled before
        anything is decided: a run whose lock was taken over (``--force-unlock`` of one still
        going) may have that one call in flight. Its reservation is described twice: a Cancel
        is settled once both read it ended; until then it may still land, so the reservation can
        only be deleted, and the run stops, the journal kept. A DeleteTags only removes
        AleRTX's own tags, which each later step reads before it acts: settled by the reads."""
        pending = self.journal.pending
        if pending is None or pending["nonce"] == self.lock.nonce:
            return
        id_, region, action = pending["id"], pending["region"], pending["action"]
        reads = [self.describe(region, id_)]
        self.clock.sleep(CHECK_SECONDS)
        reads.append(self.describe(region, id_))
        reservation = self.known.setdefault(id_, Reservation(id_, region, kinds=[f"pending {action}"]))
        reservation.described, reservation.checked = reads[-1], True
        if action == "cancel" and (live := [r["State"] for r in reads if r and r["State"] not in ENDED_STATES]):
            raise Doubt(f"An earlier teardown was cancelling {id_} ({region}), and it still reads {live[-1]}: that "
                        f"Cancel may yet land, so {id_} can only be deleted, and isn't handed over. The journal "
                        f"records it pending (teardown {pending['nonce']}, at {pending['at']}). Once no other "
                        f"teardown is running, cancel it (`{cancel_command(id_, region)}`), then re-run "
                        "`alertx teardown`.")
        click.echo(f"{id_}: an earlier teardown's {'Cancel' if action == 'cancel' else 'DeleteTags'} is settled: it "
                   f"reads {reservation.state}.")
        self.journal.clear_pending()

    def approve(self, inventory: list[Reservation], plan: dict[str, dict[str, Any]]) -> None:
        """The plan, with the export and the destroy planned now, shown, and approved."""
        requests = self.requests()
        self.shown = self.destroy_plan()
        self.show(inventory, plan, requests, self.shown)
        if (plan or self.shown) and not self.yes:
            if self.prompt("Type apply to carry out this plan and destroy the stack") != "apply":
                raise Declined("")
        if requests is None and self.export_gone()[1]:
            self.confirm_lost()

    # 3. Fence, and wait out Leases and running invocations

    def fence(self) -> None:
        """Save the schedule's and both Lambdas' settings if no earlier run did, then fence them
        and verify the fence. A Lambda or schedule a destroy already removed fences itself."""
        functions = self.client("lambda")
        schedule = self.schedule()
        present = [f for f in self.functions if self.exists(f)]
        if self.journal.originals is None:  # before anything changes
            concurrency = {f: self.reads.reserved_concurrency(f, functions) for f in present}
            self.journal.record_originals({"schedule": schedule["State"] if schedule else None,
                                           "concurrency": concurrency,
                                           "probe_seconds": rate_of(schedule) or PROBE_SECONDS})
        if schedule and schedule["State"] != "DISABLED":
            scheduler = self.client("scheduler")
            self.gate.before_fence_write()  # before each write: a teardown that took over the lock acts alone
            scheduler.update_schedule(**schedule | {"State": "DISABLED"})
        for function in present:
            if self.reads.reserved_concurrency(function, functions) != 0:
                self.gate.before_fence_write()
                functions.put_function_concurrency(FunctionName=function, ReservedConcurrentExecutions=0)
        self.verify_fence(self.functions)
        click.echo("Paused: the schedule is disabled and both Lambdas are at reserved concurrency 0.")

    def verify_fence(self, functions_to_check: Sequence[str]) -> None:
        """The schedule reads ``DISABLED`` and both Lambdas reserved concurrency 0, as AWS reports
        them now (a Lambda or schedule already destroyed fences itself)."""
        self.fenced = False
        functions = self.client("lambda")
        wrong = []
        schedule = self.schedule()
        if schedule and schedule["State"] != "DISABLED":
            wrong.append(f"the schedule is {schedule['State']}")
        for function in functions_to_check:
            if not self.exists(function):
                continue
            value = self.reads.reserved_concurrency(function, functions)
            if value != 0:
                wrong.append(f"{function} reads reserved concurrency {'none' if value is None else value}")
        if wrong:
            raise Doubt(f"The fence isn't in place: {', '.join(wrong)}. Re-run `alertx teardown` to fence it again.")
        self.fenced = True

    def drain(self) -> None:
        """Wait, from now (the fence just verified), the longest timeout of the Lambdas as they
        are now plus a margin, and until no Lease is live: whatever started before the fence
        has ended."""
        functions = self.client("lambda")
        longest = max([self.reads.function_configuration(f, functions)["Timeout"]
                       for f in self.functions if self.exists(f)] or [0])
        quiet = self.clock.now() + timedelta(seconds=longest) + LEASE_MARGIN
        deadline = quiet + REQUEST_LEASE + LEASE_MARGIN
        while True:
            at = self.clock.now()
            leased = {display_key(key_owner(pk.split("#", 1)[1])): until for pk, until in self.leases() if until > at}
            if not leased and at >= quiet:
                return
            if at >= deadline:
                raise Doubt("Still leased after the longest Lease: " + ", ".join(
                    f"Request {n} until {u.isoformat()}" for n, u in sorted(leased.items())) + ".")
            until = min(deadline, max([quiet, *leased.values()]))
            seconds = max(1, int((until - at).total_seconds() + 0.999))
            what = f"Leases of {', '.join(sorted(leased))}" if leased else "running Cycles"
            click.echo(f"Waiting {seconds}s for {what} to end...")
            self.clock.sleep(seconds)

    def schedule(self) -> dict[str, Any] | None:
        """The Cycle's schedule as UpdateSchedule takes it; None if it doesn't exist."""
        if (found := self.reads.schedule(self.stack.name, f"{self.stack.name}-cycle")) is None:
            return None
        return {k: v for k, v in found.items() if k not in ("Arn", "CreationDate", "LastModificationDate",
                                                            "ResponseMetadata")}

    def exists(self, function: str) -> bool:
        try:
            self.reads.function_configuration(function)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ResourceNotFoundException":
                raise
            return False
        return True

    def restore(self) -> None:
        """Set this stack's Lambdas, as found now, and its schedule back as the originals say."""
        originals = self.journal.originals
        assert originals is not None  # saved before the fence
        functions = self.client("lambda")
        for function in self.functions:
            if function not in originals["concurrency"] or not self.exists(function):
                continue
            if (value := originals["concurrency"][function]) is None:
                self.gate.before_restore_write()
                functions.delete_function_concurrency(FunctionName=function)
            else:
                self.gate.before_restore_write()
                functions.put_function_concurrency(FunctionName=function, ReservedConcurrentExecutions=value)
        schedule = self.schedule()
        if schedule and schedule["State"] != originals["schedule"]:
            scheduler = self.client("scheduler")
            self.gate.before_restore_write()
            scheduler.update_schedule(**schedule | {"State": originals["schedule"]})

    def decline(self, reason: str) -> NoReturn:
        if reason:
            click.echo(reason, err=True)
        originals = self.journal.originals
        if not self.lock.held():
            click.echo("Another teardown holds this stack's lock now: nothing restored.", err=True)
        elif originals is None:
            click.echo("Nothing changed.")
        elif self.journal.committed:
            click.echo(f"The teardown already started: the stack stays paused. {self.read_back()[1]} Re-run "
                       "`alertx teardown` to finish.")
        elif missing := self.missing_resources():
            click.echo(f"Not all of the stack is there ({', '.join(missing)}): a destroy may have started, so the "
                       f"stack stays paused. {self.read_back()[1]} Re-run `alertx teardown` to finish.")
        else:
            self.restore_verified(originals)
        raise click.exceptions.Exit(1)

    def restore_verified(self, originals: dict[str, Any]) -> None:
        """Set the stack back as ``originals`` say and read it back; the journal removed only
        once it reads back so. Any failure says the restoration is unverified."""
        try:
            self.restore()
        except Exception as exc:
            raise click.ClickException(f"The stack's settings couldn't all be set back ({exc}): it may be paused, "
                                       "partly or wholly running again, unverified. Re-run `alertx teardown` to pause "
                                       "it again, or check it by hand.") from exc
        try:
            found, said = self.read_back()
        except Exception as exc:
            raise click.ClickException(f"The stack's settings were set back, but couldn't be read back ({exc}): "
                                       "whether it runs again is unverified. Re-run `alertx teardown` to pause it "
                                       "again, or check it by hand.") from exc
        if found != {"schedule": originals["schedule"],
                     "concurrency": {f: originals["concurrency"].get(f) for f in self.functions}}:
            click.echo(f"The stack doesn't read back as it was before the first pause: {said} Re-run "
                       "`alertx teardown` to pause it again, or set it back by hand.")
            return
        runs = originals["schedule"] == "ENABLED"
        try:
            self.forget_journal()
        except Exception as exc:  # another teardown's lock or journal, or any error: the stack is set back all the same
            stack, key = self.stack, self.journal.key
            raise Doubt(f"{exc} The stack was set back: {'it runs again' if runs else 'it is as it was'}. {said} What "
                        f"is left of the journal s3://{stack.bucket}/{key} is kept: inspect it (`aws s3api "
                        f"list-object-versions --bucket {stack.bucket} --prefix {key}`).") from None
        click.echo("Nothing changed; the stack runs again." if runs else
                   "Nothing changed; the stack is restored as it was.")
        click.echo(said)

    def missing_resources(self) -> list[str]:
        stack = self.stack
        saved = self.reads.record(stack.bucket, f"{stack.name}/terraform.tfvars.json", stack.account) or {}
        missing = self.module(email_optional=bool(saved) and saved.get("alert_email") is None).missing
        if not saved:
            missing.append("email subscription intent unknown: no readable saved settings")
        return missing

    def module(self, *, email_optional: bool = False) -> resources.Inventory:
        """Every module resource of the stack, as AWS shows it now: a table being deleted
        waited out first."""
        self.reads.table_identities(self.tables, self.clock)
        return self.reads.module_resources(self.stack, email_optional=email_optional)

    def read_back(self) -> tuple[dict[str, Any], str]:
        """The schedule's state and each Lambda's reserved concurrency as AWS reports them now
        (None: gone, or unreserved), and so said."""
        schedule, functions = self.schedule(), self.client("lambda")
        concurrency = {f: self.reads.reserved_concurrency(f, functions) if self.exists(f) else None
                       for f in self.functions}
        said = [f"the schedule {schedule['State'] if schedule else 'gone'}"]
        said += [f"{f} {'gone' if not self.exists(f) else 'unreserved' if v is None else f'reserved concurrency {v}'}"
                 for f, v in concurrency.items()]
        return {"schedule": schedule["State"] if schedule else None, "concurrency": concurrency}, \
            f"Read back: {'; '.join(said)}."

    def stopped(self) -> None:
        """Say where the teardown stopped, and how each reservation it knows of stands."""
        if self.destroy_finished:
            click.echo("terraform destroy finished. Cleanup stopped. Re-run `alertx teardown` to finish.", err=True)
            if self.cleaning:  # another teardown's or deploy's, maybe: named, never offered for deletion
                stack = self.stack
                click.echo(f"What is left of s3://{stack.bucket}/{stack.name}/ stays as it is. Inspect it: `aws s3api "
                           f"list-object-versions --bucket {stack.bucket} --prefix {stack.name}/`.", err=True)
                if self.retained:
                    click.echo("\n".join(["Of it, the versions this run listed under its lock and didn't delete (another "
                                          "teardown's or deploy's now, maybe):",
                                          *(f"  aws s3api {self.inspected(v)}" for v in self.retained)]), err=True)
        elif self.destroying:
            click.echo("terraform destroy didn't finish. Re-run `alertx teardown` to finish.", err=True)
        elif self.journal.originals is None:
            click.echo("Teardown stopped. Re-run `alertx teardown` to finish.", err=True)
        elif not self.fenced:
            click.echo("Teardown stopped with the stack not verified paused: it may be only partly paused. "
                       "Re-run `alertx teardown` to pause it and go on.", err=True)
        else:
            click.echo("Teardown stopped before terraform destroy. The stack stays paused. "
                       "Fix what's reported, then re-run `alertx teardown` to finish.", err=True)

    def items(self) -> Iterator[dict[str, Any]]:
        if self.present["state_table_name"] is None:
            return  # never made, or destroyed: there is no state, only the tag scan and earlier decisions
        yield from self.reads.state_items(self.tables["state_table_name"])

    def leases(self) -> list[tuple[str, datetime]]:
        """Each Lease in the state; each Hold and Pending release the state names is known
        since, to disclose if the run stops before its inventory."""
        leases = []
        for item in self.items():
            if "lease_until" in item:
                leases.append((item["pk"]["S"], datetime.fromisoformat(item["lease_until"]["S"])))
            if (pk := item["pk"]["S"]).startswith("request#"):
                state = state_of(item)
                for kind, found in (("Hold", state.hold), ("Pending release", state.pending_release)):
                    if found is not None:
                        self.known.setdefault(found.reservation_id, Reservation(
                            found.reservation_id, found.request.region, [key_owner(pk.removeprefix("request#"))],
                            [kind]))
        return leases

    # 4. Inventory

    def inventory(self) -> list[Reservation]:
        found: dict[str, Reservation] = {}

        def add(id_: str, region: str, kind: str, owner: str | None = None) -> Reservation:
            reservation = found.setdefault(id_, Reservation(id_, region))
            self.known[id_] = reservation  # as soon as it is found: the latest of this run's inventories
            if kind not in reservation.kinds:
                reservation.kinds.append(kind)
            if owner is not None and owner not in reservation.owners:
                reservation.owners.append(owner)
            return reservation

        intents, recorded = [], set()
        for item in self.items():
            pk = item["pk"]["S"]
            if not pk.startswith("request#"):
                continue  # a Request's Candidates item names a winner, not a reservation of its own
            if "@" in pk:
                recorded.add(pk.rsplit("@", 1)[1])  # a Candidate's region: it may have made one there
            owner, state = key_owner(pk.removeprefix("request#")), state_of(item)
            if (hold := state.hold) is not None:
                held = add(hold.reservation_id, hold.request.region, "Hold", owner)
                held.releasing = held.releasing or hold.released_at is not None
                held.hold_end = hold.end_date.isoformat() if hold.end_date else held.hold_end
                held.unjoined = tuple(dict.fromkeys((*held.unjoined, *hold.unjoined)))
            if (release := state.pending_release) is not None:
                add(release.reservation_id, release.request.region, "Pending release", owner).releasing = True
            if (intent := state.probe_intent) is not None:
                intents.append((owner, intent))
        for id_, decision in self.journal.decisions().items():  # verified again, wherever it is now
            decided = add(id_, decision["region"], "earlier decision")
            decided.owners.extend(o for o in decision["owners"] if o not in decided.owners)
        for lo in (self.journal.export or {}).get("left_out", []):  # a lookup and its disclosure, never a decision
            add(lo["reservation"], lo["region"], "earlier export")
        enabled = self.reads.enabled_regions()
        if not enabled:
            raise Doubt("DescribeRegions listed no enabled region: where this stack has reservations is unknown.")
        recorded |= {r.region for r in found.values()} | {i.request.region for _, i in intents}
        if missing := sorted(recorded - enabled):
            raise Doubt(f"This stack's state names reservations in {', '.join(missing)}, not an enabled region of "
                        "this account (or not one this login can see): enable it, then re-run `alertx teardown`.")
        regions = sorted(enabled)
        for n, region in enumerate(regions):
            try:  # each page known as it comes: one that fails after it still names it
                for described in self.matching(region, [{"Name": f"tag:{STACK_TAG}", "Values": [self.stack.name]}]):
                    found_ = add(described["CapacityReservationId"], region, "tag scan")
                    found_.described, found_.checked = described, True
            except (ClientError, BotoCoreError) as exc:
                raise Doubt(f"The tag scan couldn't read {region} ({exc}). Not scanned: {', '.join(regions[n:])}: "
                            "a reservation of this stack's there is unknown.") from exc
        unmatched = []
        for owner, intent in intents:
            if (made := self.created(intent)) is not None:
                matched = add(made["CapacityReservationId"], intent.request.region, "Probe intent", owner)
                matched.described, matched.checked = made, True
            else:
                unmatched.append((owner, intent))
        if unmatched:  # a Create can take a moment to show: look once more, a Probe frequency later
            self.clock.sleep(self.probe_seconds())
        for owner, intent in unmatched:
            if (made := self.created(intent)) is not None:
                matched = add(made["CapacityReservationId"], intent.request.region, "Probe intent", owner)
                matched.described, matched.checked = made, True
            else:
                click.echo(f"Request {display_key(owner)}'s interrupted Probe made no reservation "
                           f"(none tagged {CLIENT_TOKEN_TAG}={intent.client_token} in {intent.request.region}).")
        for reservation in found.values():
            if not reservation.checked:
                reservation.described, reservation.checked = self.describe(reservation.region, reservation.id), True
        return sorted(found.values(), key=lambda r: (r.region, r.id))

    def created(self, intent: Any) -> dict[str, Any] | None:
        """The reservation a Probe intent's Create made, as EC2 describes it, by the rule the
        Cycle uses (alertx.probe_match): found by its client token alone, whatever its other
        tags say now, then checked for the Create's shape; None if a lookup finds none."""
        token = check_token(intent.client_token)  # never a wildcard in the tag filter
        looked = list(self.matching(intent.request.region, [{"Name": f"tag:{CLIENT_TOKEN_TAG}", "Values": [token]}],
                                live=False))
        match = created_by([tagged_of(d) for d in looked], token=token, request=intent.request,
                           account=self.stack.account, ended=True)
        return next(d for d in looked if d["CapacityReservationId"] == match.reservation_id) if match else None

    def matching(self, region: str, filters: list[dict[str, Any]], *, live: bool = True
                 ) -> Iterator[dict[str, Any]]:
        """This account's reservations in ``region`` that ``filters`` find, page by page: only
        those not ended, if ``live``, so a state AWS adds later counts as live."""
        yield from (r for r in self.reads.reservations(region, filters) if r.get("OwnerId") == self.stack.account
                    and not (live and r["State"] in ENDED_STATES))

    def probe_seconds(self) -> int:
        """The Probe frequency: the wait between two lookups that establish an absence. The
        schedule's, as it is now; without one, the saved one or the default, whichever is longer."""
        if (current := rate_of(self.schedule())) is not None:
            return current
        originals = self.journal.originals
        return max(int(originals["probe_seconds"]) if originals else 0, PROBE_SECONDS)

    def describe(self, region: str, id_: str, *, twice: bool = True) -> dict[str, Any] | None:
        """What EC2 reports of ``id_`` now; None if it reports it NotFound twice, a Probe
        frequency apart (ADR 0004)."""
        ec2 = self.client("ec2", region)
        for attempt in range(2 if twice else 1):
            if attempt:
                self.clock.sleep(self.probe_seconds())
            if (described := self.reads.reservation(region, id_, ec2)) is not None:
                return described
        return None

    def settled(self, region: str, id_: str) -> dict[str, Any] | None:
        """What EC2 reports of ``id_``, read once more if it reads ended: ended only on two reads."""
        described = self.describe(region, id_)
        if described is not None and described["State"] in ENDED_STATES:
            self.clock.sleep(CHECK_SECONDS)
            described = self.describe(region, id_)
        return described

    # 5. Decisions

    def decide(self, inventory: list[Reservation]) -> dict[str, dict[str, Any]]:
        """A decision for each live reservation of this stack's: one carrying its tag, or one
        an earlier run started to hand over (with no other stack's tag since). ``--keep``
        first, then an earlier run's decision, then ``--delete-all``, then the admin's; what
        AWS and the state show now comes before them all: a reservation being released can only
        be deleted, and one an earlier run was to leave alive that another stack's tag names now
        stops the teardown."""
        name, saved, baselines = self.stack.name, self.journal.decisions(), self.journal.baselines()
        for r in inventory:
            other = r.tags.get(STACK_TAG)
            if r.live() and saved.get(r.id, {}).get("action") == "leave alive" and other not in (None, name):
                raise Doubt(f"{r.id} ({r.region}) was to be left alive, an earlier run's decision, but carries "
                            f"{STACK_TAG}={other} now: not this stack's to hand over. {inspect(r.id, r.region)}")

        def handing_over(r: Reservation) -> bool:
            return STACK_TAG not in r.tags and r.id in baselines and saved.get(r.id, {}).get("action") == "leave alive"

        open_ = {r.id: r for r in inventory if r.live() and (r.ours(name) or handing_over(r))}
        unknown = sorted(self.keep - set(open_))
        if unknown:
            raise Declined(f"--keep {', '.join(unknown)}: not a live reservation of this stack.")
        click.echo("Reservations:" if inventory else "No reservations found.")
        for reservation in inventory:
            click.echo(f"  {reservation.line()}")
        plan, self.sources = {}, {}
        for reservation in open_.values():
            earlier = saved.get(reservation.id)
            if reservation.id in self.keep and reservation.releasing:
                raise Declined(f"{reservation.id} is being released: it can only be deleted.")
            if earlier is not None and earlier["action"] == "leave alive" and reservation.releasing:
                self.sources[reservation.id] = (" (an earlier run's leave alive no longer applies: it is being "
                                                "released, so it can only be deleted)")
                earlier = None
            if reservation.id in self.keep:
                action = "leave alive"
            elif earlier is not None:
                action = earlier["action"]
                self.sources[reservation.id] = " (an earlier run's decision)"
            elif self.delete_all or reservation.releasing:
                action = "delete"
            else:
                action = self.prompt(f"{reservation.id}: delete (cancel it) or leave alive (it becomes yours)?",
                                     type=click.Choice(list(ACTIONS)))
            plan[reservation.id] = {"region": reservation.region, "action": action, "owners": reservation.owners}
        self.plan = plan
        self.untouched = {r.id for r in inventory if r.live() and r.id not in plan}
        return plan

    def export_path(self, at: datetime) -> Path:
        """Where the export goes: ``--export-to``, which must not exist, or the default name (of
        ``at``, the export's time), or if that exists, the first of its ``-2``, ``-3`` and so on
        that doesn't."""
        if self.export_to is not None:
            if os.path.lexists(self.export_to):
                taken = f"{self.export_to} already exists: choose another file with --export-to."
                raise Doubt(taken) if self.approved else Declined(taken)
            return self.export_to
        path = backup.default_path(self.stack.name, at).absolute()
        candidate, n = path, 1
        while os.path.lexists(candidate):
            n += 1
            candidate = path.with_name(f"{path.stem}-{n}{path.suffix}")
        return candidate

    def prompt(self, text: str, **options: Any) -> str:
        try:
            return str(click.prompt(text, default="" if "type" not in options else None, show_default=False, **options))
        except click.Abort:  # end of input, or an interrupt
            click.echo()
            raise Declined("") from None

    def ask_yes(self, text: str) -> None:
        if self.prompt(f"{text} [y/N]").strip().lower() not in ("y", "yes"):
            raise Declined("")

    # The plan

    def requests(self) -> RequestsRead | None:
        """Each Request's text in the current document, read directly and consistently, its
        version, and a note if it is the history's: with the current item missing, the history's
        latest version is the document (the settings Lambda refuses to write over it). None: the
        config table is gone."""
        table = self.tables["config_table_name"] if self.present["config_table_name"] is not None else None
        return self.requests_from(table) if table is not None else None

    def requests_from(self, table: str) -> RequestsRead:
        dynamodb = self.client("dynamodb")
        item = self.reads.requests_document(table, dynamodb)
        history = self.reads.requests_history(table, dynamodb)
        latest = max(history, key=lambda found: int(found["version"]["N"])) if history else None
        note = ""
        if item is not None and latest is not None and int(latest["version"]["N"]) != int(item["version"]["N"]):
            raise Doubt(f"The current Requests document is v{item['version']['N']}, its history's latest "
                        f"v{latest['version']['N']}: which is the Requests isn't known. Inspect the config table "
                        f"{table}, then re-run `alertx teardown`.")
        if item is None:
            if latest is None:
                return RequestsRead([], 0)  # no Request was ever written
            item = latest
            note = (f"The current Requests document is missing: the export is its history's latest, "
                    f"version {item['version']['N']}.")
        try:
            requests_of(item)  # fail closed: a document the Cycle can't read isn't exported as no Requests
        except ConfigUnavailable as exc:
            raise Doubt(f"The Requests document can't be read ({exc.reason}): nothing to export. "
                        "Restore a good version from its history, then re-run `alertx teardown`.") from exc
        return RequestsRead(entries(item), int(item["version"]["N"]), note)

    def leaving_out(self, inventory: list[Reservation], texts: list[str], state_present: bool) -> list[dict[str, str]]:
        """The current Requests whose reservation stays alive: kept, or not this stack's to
        decide; by owner key (its name and id), from the state and earlier decisions alike, each
        with why its reservation stays alive (``disposition``)."""
        current = {}
        for text in texts:
            raw = json.loads(text)
            if isinstance(raw, dict) and isinstance(raw.get("name"), str):
                current[request_key(raw["name"], raw.get("id"))] = raw["name"]
        alive = [r for r in inventory if r.live() and self.plan.get(r.id, {}).get("action") != "delete"]
        found = [{"request": current[o], "key": o, "reservation": r.id, "region": r.region} | self.disposition(r)
                 for r in alive for o in r.owners if o in current]
        if not state_present and (earlier := self.journal.export):
            # the state that named their reservation is gone: left out still, never fewer
            keys = {lo["key"] for lo in found}
            found += [lo | {"earlier": "yes"} for lo in earlier["left_out"]
                      if lo["key"] in current and lo["key"] not in keys]
        return found

    def disposition(self, r: Reservation) -> dict[str, str]:
        """Why the live ``r`` stays alive: ``handed over``, ``another stack's`` (its ``stack``),
        or ``uncertain`` (``why``)."""
        if self.plan.get(r.id, {}).get("action") == "leave alive":
            return {"disposition": "handed over"}
        if (other := r.tags.get(STACK_TAG)) not in (None, self.stack.name):
            return {"disposition": "another stack's", "stack": other}
        return {"disposition": "uncertain",
                "why": f"it doesn't carry {STACK_TAG}={self.stack.name}, so whose it is isn't known"}

    def show(self, inventory: list[Reservation], plan: dict[str, dict[str, Any]],
             requests: RequestsRead | None, destroyed: list[str]) -> None:
        lines = ["", "Teardown plan:", "Reservations:"]
        for r in inventory:
            if r.id in plan:
                lines.append(f"  {r.id} {r.region}: {plan[r.id]['action']}{self.sources.get(r.id, '')}")
            elif not r.live():
                lines.append(f"  {r.id} {r.region}: already {r.state}, nothing to do")
            else:
                lines.append(f"  {r.id} {r.region}: doesn't carry {STACK_TAG}={self.stack.name}: not this stack's, "
                             "left untouched")
        if not inventory:
            lines.append("  none")
        if requests is None:
            lines.append(self.export_gone()[0])
        else:
            texts, version = requests.texts, requests.version
            if requests.note:
                lines.append(requests.note)
            left_out = self.leaving_out(inventory, texts, self.present["state_table_name"] is not None)
            at = self.clock.now()
            rendered = backup.render(texts, stack=self.stack, version=version, at=at,
                                     exclude={lo["key"] for lo in left_out})
            lines.append(f"Export {backup.counted(rendered.count)} to {self.export_path(at)}"
                         + (f": {', '.join(rendered.restored)}" if rendered.restored else ""))
            if rendered.skipped:
                lines.append(f"  Under `skipped:`, not restored: {', '.join(rendered.skipped)}")
            lines.extend(f"  Left out: {left(lo)}" for lo in left_out)
        lines.append(f"Terraform: destroy {backup.counted(len(destroyed), 'resource')} of stack {self.stack.name}"
                     + (":" if destroyed else "."))
        lines.extend(f"  {address}" for address in destroyed)
        lines.append(f"State bucket: {self.bucket_action()}.")
        click.echo("\n".join(lines))

    def export_gone(self) -> tuple[str, bool]:
        """With the config table gone, what stands for the export, and whether it is lost: the
        export an earlier run wrote stands only if it is still there as written; otherwise the
        teardown stops, unless ``--export-lost``."""
        earlier = self.journal.export
        if earlier is None:
            return "There is no config table (the first apply didn't make it): no Requests to export.", False
        path = Path(earlier["path"])
        if self.reads.export_digest(path) == earlier["digest"]:
            return (f"The config table is gone: the export {path} (Requests version {earlier['version']}) written "
                    "before stands, as written."), False
        if not self.export_lost:
            raise Doubt(f"The export {path} (SHA-256 {earlier['digest']}) is gone and the config table was destroyed: "
                        "its Requests can't be exported again. Restore the file, or re-run with `--export-lost` to "
                        "finish without it.")
        return f"The config table is gone, and so is the export {path}: --export-lost finishes without it.", True

    def confirm_lost(self) -> None:
        if not self.lost and self.prompt(f"Type {EXPORT_LOST} to finish without its Requests") != EXPORT_LOST:
            raise Declined("")
        self.lost = True

    def unrecorded(self) -> str:
        stack = self.stack
        return (f"no stack record in it names stack {stack.name}, so neither s3://{stack.bucket}/{stack.name}/ nor the "
                "bucket is this run's to delete")

    def bucket_action(self) -> str:
        if not self.stack.recorded:
            return f"delete only this run's lock and journal; keep the rest: {self.unrecorded()}"
        if not self.reads.versioning_enabled(self.stack.bucket, self.stack.account):
            return (f"delete only this run's lock and journal; keep s3://{self.stack.bucket}/{self.stack.name}/ and "
                    "the bucket: its versioning isn't enabled, so a version ID can't tell this deployment's objects "
                    "from a later one's (each is named, with its delete command)")
        others = [n for n in self.reads.stack_names(self.stack.bucket, self.stack.account) if n != self.stack.name]
        if self.stack.bucket_created and not others and self.stack.deployment_id is None:
            return (f"delete only s3://{self.stack.bucket}/{self.stack.name}/ (every version); keep the bucket: its "
                    f"stack record is {LEGACY}, so nothing proves the bucket is this deployment's (it is named, with "
                    "its delete command)")
        if self.stack.bucket_created and not others:
            return (f"delete s3://{self.stack.bucket}/{self.stack.name}/ (every version), then the bucket, which "
                    "AleRTX made, if nothing else is in it")
        why = f"it holds stack {', '.join(others)}" if others else "you chose it"
        return f"delete only s3://{self.stack.bucket}/{self.stack.name}/ (every version); keep the bucket: {why}"

    # 6. Carry out and verify, reading first

    def carry_out(self, id_: str, decision: dict[str, Any]) -> str:
        if decision["action"] == "delete":
            return self.cancel(id_, decision["region"])
        return self.hand_over(id_, decision["region"])

    def cancel(self, id_: str, region: str) -> str:
        """Cancel ``id_`` if two reads don't show it ended already, and only while it carries
        this stack's tag; then verify it ended, on two reads in a row. How it ended."""
        described = self.settled(region, id_)
        if described is None or described["State"] in ENDED_STATES:
            state = described["State"] if described else "absent"
            click.echo(f"{id_}: already {state}.")
            return f"already {state}"
        if tags_of(described).get(STACK_TAG) != self.stack.name:
            raise Doubt(f"{id_} no longer carries {STACK_TAG}={self.stack.name}: not cancelled. {inspect(id_, region)}")
        ec2 = self.client("ec2", region)
        self.gate.before_cancel(id_, region, ec2)
        ec2.cancel_capacity_reservation(CapacityReservationId=id_)
        ended: list[str] = []
        state = described["State"]
        for _ in range(CANCEL_CHECKS):  # ended on two reads in a row: one NotFound may only be a lag
            after = self.describe(region, id_, twice=False)
            state = after["State"] if after else "absent"
            ended = [*ended, state] if state in ENDED_STATES else []
            if len(ended) == 2:
                break
            self.clock.sleep(CHECK_SECONDS)
        else:
            raise Doubt(f"{id_} was cancelled but AWS still reports it {state}. {inspect(id_, region)}")
        self.journal.clear_pending()
        if "cancelled" in ended:
            outcome = "cancelled"
        elif "expired" in ended:
            outcome = "expired: AWS ended it, not this cancel"
        elif ended == ["absent", "absent"]:
            outcome = "gone: AWS no longer reports it"
        else:
            outcome = state
        click.echo(f"{id_}: {outcome}.")
        return outcome

    def hand_over(self, id_: str, region: str) -> str:
        """Remove AleRTX's tags from a reservation that carries this stack's, its baseline (the
        user's tags and groups, its owner, type and AZ) saved in the journal before the first
        write; without the stack's tag and with a baseline, only check it. Either way it is
        handed over only once a live describe matches the baseline, with no AleRTX tag."""
        name = self.stack.name
        ec2 = self.client("ec2", region)
        described = self.settled(region, id_)
        if described is None or described["State"] in ENDED_STATES:
            state = described["State"] if described else "absent"
            click.echo(f"{id_}: already {state}: nothing to hand over.")
            return f"already {state}"
        tags = tags_of(described)
        baseline = self.journal.baselines().get(id_)
        wrote = False
        if tags.get(STACK_TAG) == name:
            if baseline is None:
                baseline = {"tags": {k: v for k, v in tags.items() if not alertx_tag(k, v)},
                            "groups": self.reads.reservation_groups(region, id_, ec2), **identity_of(described)}
                self.journal.record_baseline(id_, baseline)
            ours = self.gate.before_handover(id_, region, ec2)  # AleRTX's, with the exact values it carries now
            ec2.delete_tags(Resources=[id_], Tags=ours)
            wrote = True
        elif STACK_TAG in tags or baseline is None:
            raise Doubt(f"{id_} no longer carries {STACK_TAG}={name}: not handed over. {inspect(id_, region)}")
        for _ in range(CANCEL_CHECKS):  # a live describe without AleRTX's tags, and only one
            after = self.describe(region, id_, twice=False)
            if after is not None and after["State"] not in ENDED_STATES \
                    and not any(alertx_tag(k, v) for k, v in tags_of(after).items()):
                break
            self.clock.sleep(CHECK_SECONDS)
        else:
            raise Doubt(f"{id_} still carries AleRTX's tags{' after DeleteTags' if wrote else ''}. "
                        f"{inspect(id_, region)}")
        if wrote:
            self.journal.clear_pending()
        if (why := self.unlike(ec2, after, baseline)) is not None:
            raise Doubt(f"{id_}: {why}. {inspect(id_, region)}")
        click.echo(f"{id_}: handed over (AleRTX's tags removed; your tags and groups kept).")
        return "handed over"

    def unlike(self, ec2: Any, described: dict[str, Any], baseline: dict[str, Any]) -> str | None:
        """How ``described`` differs from the Handover baseline; None if it doesn't."""
        if identity_of(described) != {k: baseline[k] for k in ("owner", "type", "zone")}:
            return "it isn't the reservation its baseline was saved of (its owner, type or AZ differ)"
        if tags_of(described) != baseline["tags"] \
                or self.reads.reservation_groups(ec2.meta.region_name, described["CapacityReservationId"], ec2) \
                != baseline["groups"]:
            return "your tags or groups aren't as they were before AleRTX's tags were removed"
        return None

    # 7. Inventory again

    def reconcile(self, functions: Sequence[str]) -> list[Reservation]:
        """The fence verified again, then the whole inventory again: each live reservation in it
        must be as this run left it. Deleted: not live; handed over: without AleRTX's tags, as
        its baseline; untouched: still without this stack's tag. Anything else, new ones too,
        stops the teardown: the next run decides on it."""
        self.verify_fence(functions)
        final = self.inventory()
        baselines = self.journal.baselines()
        wrong = []
        for r in final:
            decision, outcome = self.plan.get(r.id), self.outcomes.get(r.id)
            if not r.live():
                if outcome == "handed over":  # a Cancel in flight when this run took over may land after it
                    wrong.append(f"{r.id} ({r.region}): reads {r.state} since it was handed over")
                continue
            if decision is not None and outcome != "handed over":
                wrong.append(f"{r.id} ({r.region}): {r.state} again, after it read {outcome}")
            elif decision is not None:
                assert r.described is not None  # live
                if any(alertx_tag(k, v) for k, v in r.tags.items()):
                    wrong.append(f"{r.id} ({r.region}): carries AleRTX's tags again since its handover")
                elif why := self.unlike(self.client("ec2", r.region), r.described, baselines[r.id]):
                    wrong.append(f"{r.id} ({r.region}): {why}")
            elif r.id in self.untouched:
                if r.ours(self.stack.name):
                    wrong.append(f"{r.id} ({r.region}): carries {STACK_TAG}={self.stack.name} now")
            else:
                wrong.append(f"{r.id} ({r.region}): new since the plan")
        if wrong:
            ids = ", ".join(w.split(" ", 1)[0] for w in wrong)
            raise Doubt(f"Live reservations not as this run left them: {'; '.join(wrong)}. "
                        f"Re-run `alertx teardown` to decide on {ids}.")
        return final

    # 8. Export

    def export(self, final: list[Reservation]) -> None:
        """Render the Requests from the current document now, leaving out those whose
        reservation stays alive, and publish them to a file that doesn't exist yet; record it.
        With the config table gone, the export an earlier run wrote must still be as written."""
        requests = self.requests()
        if requests is None:
            line, lost = self.export_gone()  # still there, just before the destroy
            click.echo(line)
            if lost:
                self.confirm_lost()
            return
        texts, version = requests.texts, requests.version
        self.left_out = self.leaving_out(final, texts, self.present["state_table_name"] is not None)
        at = self.clock.now()
        rendered = backup.render(texts, stack=self.stack, version=version, at=at,
                                 exclude={lo["key"] for lo in self.left_out})
        path = backup.publish(self.export_path(at), rendered)
        self.journal.record_exported(path, rendered.digest, version, self.left_out)
        self.exported = version
        click.echo(f"Exported {backup.counted(rendered.count)} (Requests version {version}) to {path}.")

    def requests_version_now(self, table: str) -> int:
        return self.requests_from(table).version

    def left_out_now(self, final: list[Reservation], table: str | None, state_present: bool) -> list[dict[str, str]] | None:
        if table is None:
            return None
        return self.leaving_out(final, self.requests_from(table).texts, state_present)

    # 9. Destroy

    def settings(self) -> dict[str, Any]:
        stack = self.stack
        settings = self.reads.settings(stack.bucket, f"{stack.name}/terraform.tfvars.json")
        if not settings:  # deploy saves them after its first apply: the variables a destroy plan needs
            settings = {"name": stack.name, "home_region": stack.region, "alert_email": PLACEHOLDER_EMAIL}
        return settings

    @contextmanager
    def staged_destroy(self) -> Iterator[terraform.Staged]:
        """The destroy staged and planned on the saved settings, but with ``extra_tags = {}`` if
        the saved ones break the current rules (a deploy before them may have saved them), as
        this CLI checks them or as ``terraform plan`` refuses: tags don't affect what is
        destroyed, and identity is by names and ARNs."""
        saved = self.settings()
        untagged = saved | {"extra_tags": {}}

        def staged(settings: dict[str, Any]) -> terraform.Staged:
            planned = staging.enter_context(terraform.apply_staged(self.s3, self.stack, settings, destroy=True))
            if settings is untagged and not self.untagged:  # once planned so
                click.echo(UNTAGGED)
                self.untagged = True
            return planned

        with ExitStack() as staging:
            if extra_tags_errors(saved.get("extra_tags", {})):
                yield staged(untagged)
                return
            try:
                planned = staged(saved)
            except subprocess.CalledProcessError as exc:
                if not saved.get("extra_tags") or exc.cmd[1:2] != ["plan"]:
                    raise
                planned = staged(untagged)
            yield planned

    def destroy_plan(self) -> list[str]:
        """What ``terraform destroy`` deletes, planned now: only this stack's resources, by
        address and physical name."""
        if not self.reads.location(self.stack.bucket, self.stack.account):
            raise Doubt(f"The state bucket {self.stack.bucket} reads missing, though this run holds its lock: "
                        "Terraform's state can't be read. Re-run `alertx teardown`.")
        with self.staged_destroy() as staged:
            return staged.destroyed()

    def destroy(self, shown: list[str]) -> None:
        """Plan the destroy again and apply it only if it deletes no more than the plan shown.
        Just before the apply, in this order: the fence verified and every reservation
        reconciled again (the waits), the lock still this run's, the tables, the Requests
        document's version (its GetItem and history Scan), and last, with no AWS call after it,
        the export's bytes (fresh or inherited) as they were exported; then only the apply.
        Then what Terraform's state still holds."""
        with self.staged_destroy() as staged:
            if new := [d for d in staged.destroyed() if d not in shown]:
                raise Doubt(f"The destroy plan changed since it was shown: {', '.join(new)} new in it. "
                            "Re-run `alertx teardown` to see it.")

            export = self.journal.export
            evidence = EvidenceSnapshot(
                functions=tuple(self.functions), left_out=tuple(self.left_out),
                lock_etag=self.lock.etag, table_names=self.tables, tables=self.present,
                config_present=self.present["config_table_name"] is not None, requests_version=self.exported,
                export=(Path(export["path"]), export["digest"]) if export else None, export_lost=self.lost,
            )

            def before() -> None:
                self.gate.destroy_checks(evidence)
                self.destroying = True

            with staged.applying(before=before, started=self.clock.now()):
                self.destroy_finished = True
                self.left_in_state = self.reads.terraform_state(staged)

    # 10. The bucket, once AWS and Terraform show the stack gone

    def clean_up(self) -> None:
        if self.left_in_state is None:
            raise Doubt("Terraform's state wasn't listed after the destroy: the bucket is kept. Re-run "
                        "`alertx teardown` to finish.")
        if self.left_in_state:
            raise Doubt(f"Terraform's state still holds {', '.join(self.left_in_state)}: the bucket is kept. "
                        "Re-run `alertx teardown` to finish.")
        if left := self.module().left:  # one unread counts as there
            raise Doubt(f"{', '.join(left)} still exist: the bucket is kept. Re-run `alertx teardown` to finish.")
        self.remove_state()
        stacks.forget(self.stack.account, self.stack.name)
        self.journal.local.unlink(missing_ok=True)

    def state_evidence(self, created: datetime | None = None) -> StateEvidence:
        stack = self.stack
        return StateEvidence(stack.bucket, stack.account, stack.region, stack.name, (self.lock.key, self.journal.key),
                             stack.bucket_created, stack.deployment_id, created)

    def remove_state(self) -> None:
        """This stack's objects, then the bucket if AleRTX made it, as the stack record read under
        the lock says: only the versions listed while this run holds the lock, by version ID (never
        one named by ``null``: it names whatever is written there next), each batch right after the
        gate, so nothing a deploy or teardown wrote since is deleted. Without that record, this machine's
        names a bucket and proves nothing of what is in it now (S3 reuses a name): only the lock
        and the journal go, the rest is reported. So too in a bucket without versioning Enabled,
        whose version IDs (``null``) don't tell this deployment's objects from a later one's: the
        lock and the journal go conditionally, on the ETags this run wrote, and each other
        version is reported with its delete command. A bucket whose versioning reads otherwise at
        a later batch keeps what is left the same way, the record and the bucket too; and a record
        with a version of its own named by null keeps all of its versions, found before any goes."""
        stack = self.stack
        if not self.reads.location(stack.bucket, stack.account):
            return  # removed already
        self.cleaning = True
        record = f"{stack.name}/stack.json"
        made = self.reads.creation_date(stack.bucket) if stack.bucket_created else None  # the bucket listed
        listed = self.reads.object_versions(stack.bucket, f"{stack.name}/")
        self.retained = list(listed)
        versioned = self.reads.versioning_enabled(stack.bucket, stack.account)
        self.lock.check_held()  # listed while this run held it
        self.downgraded = not versioned
        state = self.state_evidence(made)

        def of(key: str) -> list[dict[str, str]]:
            return [v for v in listed if v["Key"] == key]

        kept: list[dict[str, str]] = []
        """Listed, and not deleted: its batch read versioning otherwise, or it is named by null."""
        if stack.recorded and versioned:
            self.gate.check_record(state)
            kept = self.delete_listed(state, [v for v in listed if v["Key"] not in (
                self.lock.key, self.journal.key, record)], held=True)
        else:  # the record's too, without one under the lock
            kept = [v for v in listed if v["Key"] not in (self.lock.key, self.journal.key, record if stack.recorded else "")]

        # Then, so a run cut short is finished from any machine: the lock (still this run's) and
        # what is left of it, the journal, and last the record any machine finds the stack by. The
        # delete marker the release leaves goes by an ID that names it alone: ``null`` would name
        # whatever was written there since, and stays.
        marker = self.lock.release(owned=True)
        self.retained += [marker] if marker else []
        kept += self.untaken(of(self.lock.key), marker)
        kept += self.delete_listed(state, [v for v in [*of(self.lock.key), marker] if v and v["VersionId"] != "null"],
                                   held=False)
        kept += self.remove_journal(state, of(self.journal.key), held=False)
        if not stack.recorded:
            self.report_kept(kept, "unrecorded")
            return
        if kept or self.downgraded or any(v["VersionId"] == "null" for v in of(record)):  # before any of it goes
            kept += of(record)
        else:
            kept = self.delete_listed(state, of(record), held=False)
        if kept or self.downgraded:  # a downgrade seen keeps the bucket, with nothing left to name too
            self.report_kept(kept, "unversioned" if not versioned else "since" if self.downgraded else "null")
            return
        try:
            self.gate.before_delete_bucket(state)
            self.s3.delete_bucket(Bucket=stack.bucket, ExpectedBucketOwner=stack.account)
        except Kept as why:
            click.echo(str(why))
            return
        click.echo(f"Deleted the state bucket {stack.bucket}.")

    def delete_listed(self, state: StateEvidence, versions: list[dict[str, str]], *,
                      held: bool) -> list[dict[str, str]]:
        """Delete exactly ``versions``, listed under the lock, by version ID, each batch right
        after the gate (``held``: the lock is this run's still). From the first batch whose
        versioning reads otherwise, the rest is kept, at every later batch too (``downgraded``):
        what is kept."""
        kept: list[dict[str, str]] = []
        for start in range(0, len(versions), bucket.BATCH):
            batch = versions[start:start + bucket.BATCH]
            try:
                allowed, enabled = self.gate.before_version_batch(state, batch, held=held, downgraded=self.downgraded)
                bucket.delete_batch(self.s3, state.bucket, allowed)
            except bucket.PartlyDeleted as exc:  # what S3 deleted of it is gone: only the rest is retained
                self.retained = [v for v in self.retained if v not in exc.deleted]
                raise
            self.retained = [v for v in self.retained if v not in allowed]
            kept += [v for v in batch if v not in allowed]
            if not enabled:
                self.downgraded = True
                return kept + versions[start + bucket.BATCH:]
        return kept

    def forget_journal(self) -> None:
        """The journal, every version and delete marker of it, while this run holds the lock;
        then this machine's copy. What is left of it is named."""
        if self.journal.etag is not None:
            key = self.journal.key
            listed = [v for v in self.reads.object_versions(self.stack.bucket, key) if v["Key"] == key]
            self.downgraded = False
            if kept := self.remove_journal(self.state_evidence(), listed, held=True):
                self.report_kept(kept, "journal")
        self.journal.forget()

    def remove_journal(self, state: StateEvidence, listed: list[dict[str, str]], *, held: bool) -> list[dict[str, str]]:
        """The journal as the lock goes: first the object this run wrote last, only if it still is
        (its ETag, which S3 checks as it deletes; ``held``: once the lock reads this run's), so
        one another teardown wrote stops the run; then, as ``delete_listed`` deletes, each of its
        versions ``listed`` and the delete marker that left, by version ID. One gone already
        leaves its versions to go by ID alone. What is kept."""
        marker, took = None, False
        if self.journal.etag is not None:
            if held:
                self.gate.check_lock()
            try:
                marker, took = bucket.delete_if(self.s3, self.stack.bucket, self.journal.key, self.journal.etag), True
                self.retained += [marker] if marker else []
            except bucket.Conflict:
                raise Doubt(f"s3://{self.stack.bucket}/{self.journal.key} changed: another teardown of this stack is "
                            "running. Nothing more is deleted.") from None
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "NoSuchKey":
                    raise
        nulls = self.untaken(listed, marker) if took else [v for v in listed if v["VersionId"] == "null"]
        return nulls + \
            self.delete_listed(state, [v for v in [*listed, marker] if v and v["VersionId"] != "null"], held=held)

    @staticmethod
    def untaken(listed: list[dict[str, str]], marker: dict[str, str] | None) -> list[dict[str, str]]:
        """After a delete of a key that left ``marker``, what of its versions ``listed`` named by
        null is left, and that marker if named by null: a suspended or unversioned bucket's
        delete takes the key's null version; a versioned one's leaves it, under a marker."""
        took_null = marker is None or marker["VersionId"] == "null"
        return [v for v in listed if v["VersionId"] == "null" and not took_null] + \
            ([marker] if marker and marker["VersionId"] == "null" else [])

    def report_kept(self, kept: list[dict[str, str]], why: str) -> None:
        """Each version kept, with its command. ``why``: the bucket's versioning wasn't Enabled
        when its versions were listed (``unversioned``), or reads otherwise since (``since``);
        versions named by null, which no batch deletes (``null``); or
        what is left of a declined plan's journal (``journal``), the running stack's bucket; or
        no stack record names the stack (``unrecorded``)."""
        stack = self.stack
        where = f"s3://{stack.bucket}/{stack.name}/"
        lines = [{
            "unrecorded": f"The state bucket {stack.bucket} stays: {self.unrecorded()}.",
            "unversioned": f"The state bucket {stack.bucket} doesn't have versioning enabled: its version IDs (null) "
                           f"can't tell this deployment's objects from a later deploy's, so none of {where} is deleted, "
                           "only this run's lock and journal.",
            "since": f"The state bucket {stack.bucket} doesn't have versioning enabled now: its version IDs can't tell "
                     f"this deployment's objects from a later deploy's, so the rest of {where} is kept.",
            "null": f"Some versions of {where} are named only by the ID null, which names whatever is written there "
                    "next, so this run deletes none of them: each is kept, and so is the rest of the stack's record.",
            "journal": f"Some versions of s3://{stack.bucket}/{self.journal.key} are kept: the bucket's versioning "
                       "doesn't read Enabled, or they are named only by the ID null.",
        }[why] + (f" Inspect them ({self.listing()}), each by its list-object-versions command; delete each after "
                  "you verify it's yours:" if kept else f" Inspect it ({self.listing()})."),
                 *(line for v in kept for line in (f"  aws s3api {self.inspected(v)}",
                                                   f"  aws s3api delete-object {self.named(v)}"))]
        if why == "unrecorded" or stack.bucket_created and why != "journal":
            lines.append(f"Then the bucket{', which AleRTX made,' if why != 'unrecorded' else ''} if nothing else is in "
                         f"it, after you verify it's yours: `aws s3api delete-bucket --bucket {shlex.quote(stack.bucket)} "
                         f"--region {stack.region}`.")
        click.echo("\n".join(lines))

    def listing(self) -> str:
        stack = self.stack
        return f"`aws s3api list-object-versions --bucket {shlex.quote(stack.bucket)} --prefix {shlex.quote(stack.name)}/`"

    def inspected(self, version: dict[str, str]) -> str:
        """The command that shows ``version`` of the state bucket, object or delete marker: S3
        answers a versioned HEAD of a marker with 405. Quoted for the shell."""
        query = f"[Versions,DeleteMarkers][] | [?VersionId=='{version['VersionId']}']"
        quoted = f'"{query}"' if shlex.quote(version["VersionId"]) == version["VersionId"] else shlex.quote(query)
        return f"list-object-versions --bucket {shlex.quote(self.stack.bucket)} " \
               f"--prefix {shlex.quote(version['Key'])} --query {quoted}"

    def named(self, version: dict[str, str]) -> str:
        """The arguments that name ``version`` of the state bucket, each quoted for the shell."""
        return f"--bucket {shlex.quote(self.stack.bucket)} --key {shlex.quote(version['Key'])} " \
               f"--version-id {shlex.quote(version['VersionId'])}"

    def summary(self) -> None:
        lines = [f"Stack {self.stack.name} is torn down."]
        if billing := self.reservations_now(final=True):
            lines.extend(["Still billing:", *billing])
        if unjoined := self.unjoined_now():
            lines.extend(["Not in their Capacity Reservation groups:", *unjoined])
        lines.extend(f"Left out of the export: {left(lo)}" for lo in self.left_out)
        click.echo("\n".join(lines))

    def unjoined_now(self) -> list[str]:
        """A line for each group a handed-over, live Hold hadn't joined when the stack paused,
        with the command that joins it: the stopped Cycle never tries again."""
        lines: list[str] = []
        for r in sorted(self.known.values(), key=lambda r: (r.region, r.id)):
            if self.outcomes.get(r.id) != "handed over" or not r.live():
                continue
            arn = (r.described or {}).get("CapacityReservationArn") \
                or f"arn:aws:ec2:{r.region}:{self.stack.account}:capacity-reservation/{r.id}"
            lines.extend(f"  {r.id} ({r.region}): not in Capacity Reservation group {group}: the stack no longer tries "
                         f"to join it. To join it yourself: {join_command(group, arn, r.region)}" for group in r.unjoined)
        return lines

    def reservations_now(self, *, final: bool) -> list[str]:
        """A line for each reservation this run knows of, as it stands: every one that may still
        bill names the command that cancels it. ``final``: only those."""
        lines = []
        for r in sorted(self.known.values(), key=lambda r: (r.region, r.id)):
            id_, region = r.id, r.region
            decision, outcome = self.plan.get(id_) if self.approved else None, self.outcomes.get(id_)
            if outcome == "handed over" and not r.live():
                lines.append(f"  {id_} ({region}): handed over, but reads {r.state} now: it ended, and no longer bills.")
            elif outcome == "handed over":
                lines.append(f"  {id_} ({region}): handed over: it is yours now. To stop its charges: "
                             f"{cancel_command(id_, region)}")
            elif outcome is not None and r.live():  # the latest read: it ended, then read live
                lines.append(f"  {id_} ({region}): read {outcome}, but reads {r.state} now: it may bill. "
                             f"{cancel_command(id_, region)}")
            elif outcome is not None:
                if not final:
                    lines.append(f"  {id_} ({region}): {outcome}.")
            elif decision is not None and decision["action"] == "leave alive":
                lines.append(f"  {id_} ({region}): to hand over, not done yet: it may still carry AleRTX's tags, and "
                             f"bills. {cancel_command(id_, region)}")
            elif decision is not None:
                lines.append(f"  {id_} ({region}): to delete, not verified cancelled yet: it may still bill. "
                             f"{cancel_command(id_, region)}")
            elif not r.checked:
                lines.append(f"  {id_} ({region}): not described yet: it may bill. {cancel_command(id_, region)}")
            elif not r.live():
                continue
            elif id_ in self.untouched:
                lines.append(f"  {id_} ({region}): left untouched: it doesn't carry {STACK_TAG}={self.stack.name}. "
                             f"If it is yours, to stop its charges: {cancel_command(id_, region)}")
            else:
                lines.append(f"  {id_} ({region}): {r.state}, nothing done to it yet: it may bill. "
                             f"{cancel_command(id_, region)}")
        return lines


def cancel_command(id_: str, region: str) -> str:
    return f"aws ec2 cancel-capacity-reservation --region {region} --capacity-reservation-id {id_}"


def left(left_out: dict[str, str]) -> str:
    """A Request left out of the export, why, and what to do about it."""
    why = (", as the last export left it out: the state table that names its reservation is gone"
           if left_out.get("earlier") else "")
    return f"{left_out['request']}{why}. {readd(left_out)}"


def readd(left_out: dict[str, str]) -> str:
    """What to do about a Request left out of the export, by why its reservation stays alive:
    handed over (Q3c), another stack's, or not known whose."""
    id_, command = left_out["reservation"], cancel_command(left_out["reservation"], left_out["region"])
    kept = "its Request was left out because that reservation stays alive."
    if left_out["disposition"] == "handed over":
        return (f"Its reservation {id_} is now yours. Re-add the Request with `alertx request add` after you cancel "
                f"{id_} yourself (`{command}`).")
    if left_out["disposition"] == "another stack's":
        return (f"Its reservation {id_} belongs to stack {left_out.get('stack', '?')}: untouched; {kept} Re-add the "
                "Request with `alertx request add` once that reservation has ended, if you still need it.")
    return (f"Its reservation {id_} was left untouched: {left_out.get('why', 'whose it is is not known')}; {kept} If "
            f"it is yours, cancel it (`{command}`), then re-add the Request with `alertx request add`.")


def check_journal(data: Any, where: str) -> dict[str, Any]:
    """The journal at ``where`` as teardown writes it; refused otherwise, an earlier version's
    too: a teardown never acts on a guess."""

    def strings(value: Any) -> bool:
        return isinstance(value, list) and all(isinstance(v, str) for v in value)

    def table(value: Any, valid: Callable[[Any], bool]) -> bool:
        return isinstance(value, dict) and all(isinstance(k, str) and valid(v) for k, v in value.items())

    def decision(d: Any) -> bool:
        return isinstance(d, dict) and isinstance(d.get("region"), str) and d.get("action") in ACTIONS \
            and strings(d.get("owners"))

    def baseline(b: Any) -> bool:
        return isinstance(b, dict) and table(b.get("tags"), lambda v: isinstance(v, str)) \
            and strings(b.get("groups")) and all(isinstance(b.get(k), str) for k in ("owner", "type", "zone"))

    def originals(o: Any) -> bool:
        return o is None or (isinstance(o, dict) and isinstance(o.get("schedule"), str | None)
                             and table(o.get("concurrency"), lambda v: v is None or type(v) is int)
                             and type(o.get("probe_seconds")) is int and o["probe_seconds"] > 0)

    def export(e: Any) -> bool:
        return e is None or (isinstance(e, dict) and isinstance(e.get("path"), str)
                             and isinstance(e.get("digest"), str) and type(e.get("version")) is int
                             and isinstance(left_out := e.get("left_out"), list)
                             and all(table(lo, lambda v: isinstance(v, str))
                                     and {"request", "key", "reservation", "region"} <= set(lo)
                                     and lo.get("disposition") in DISPOSITIONS for lo in left_out))

    def pending(p: Any) -> bool:
        return p is None or (table(p, lambda v: isinstance(v, str)) and {"id", "region", "nonce", "at"} <= set(p)
                             and p.get("action") in PENDING)

    restore = ("set the schedule's state and each Lambda's reserved concurrency back by hand, as its `originals` "
               "say, before you remove it")
    if isinstance(data, dict) and type(data.get("version")) is int and 0 < data["version"] < JOURNAL_VERSION:
        raise click.ClickException(
            f"The teardown journal {where} is an earlier AleRTX version's (journal version {data['version']}): what "
            "its export left out isn't known. Finish this teardown with the AleRTX version that started it. Or start "
            f"afresh: keep its export file, and if you mean to keep the stack, {restore}; then remove the journal and "
            "re-run `alertx teardown`.")
    if not (isinstance(data, dict) and data.get("version") == JOURNAL_VERSION and isinstance(data.get("deployment"), dict)
            and originals(data.get("originals")) and table(data.get("decisions", {}), decision)
            and table(data.get("baselines", {}), baseline) and export(data.get("export"))
            and pending(data.get("pending"))):
        raise click.ClickException(
            f"The teardown journal is malformed, or another AleRTX version's: inspect it. If you mean to keep the stack, "
            f"{restore}; then re-run `alertx teardown` to start afresh.")
    return data


def rate_of(schedule: dict[str, Any] | None) -> int | None:
    """The seconds between the schedule's Cycles, a positive number; None if it has none."""
    rate = re.fullmatch(r"rate\((\d+) minutes?\)", (schedule or {}).get("ScheduleExpression", ""))
    return int(rate[1]) * 60 if rate and int(rate[1]) > 0 else None


def identity_of(described: dict[str, Any]) -> dict[str, str]:
    return {"owner": described["OwnerId"], "type": described["InstanceType"], "zone": described["AvailabilityZoneId"]}


def tagged_of(described: dict[str, Any]) -> TaggedReservation:
    return TaggedReservation(
        described["CapacityReservationId"], ReservationState(described["State"]),
        instance_type=described["InstanceType"], availability_zone_id=described["AvailabilityZoneId"],
        instance_count=described["TotalInstanceCount"], instance_platform=described["InstancePlatform"],
        tenancy=described["Tenancy"], placement_group_arn=described.get("PlacementGroupArn"),
        owner_id=described["OwnerId"],
    )
