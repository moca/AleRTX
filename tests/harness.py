"""The fake AWS world a scenario test drives: one emulator, the stack's table and topic,
the fault layer, and a clock that moves one Probe frequency per cycle.

A scenario test configures Requests, scripts faults per cycle, runs cycles through the real
Lambda handler, and then checks only what is visible from outside: Alerts published to
the SNS topic, capacity reservations in the emulator, and the persisted state.

``World.configure`` writes the Requests document to the config table, as the settings
Lambda will. It takes v2 Requests (``request``), and also the entries of the older scenario
tests (``notify_request``, ``hold_request``): an entry is one Candidate, of a one-Candidate
Request named after it, or of the Request its ``request_candidates`` names. The World then
answers for an entry by its name: the state, Alerts and Cycle report of its Candidate
(``alertx.config.candidate_key``) read as the entry's.
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

import boto3
import pytest
from botocore.client import BaseClient

from alertx import handler, settings
from alertx.aws_faults import FaultLayer
from alertx.config import Config, candidate_key
from alertx.config_store import CONFIG_KEY, SCHEMA, read_requests, write_transaction
from alertx.store import OUTSTANDING_INDEX
from alertx.validation import CANDIDATE_FIELDS, SHARED_FIELDS

HOME_REGION = "us-east-1"


def invoke(op: str, *, now: datetime | None = None, **fields: Any) -> dict[str, Any]:
    return settings.handler({"api": 1, "op": op, "op_id": str(uuid.uuid4()), **fields}, None, now=now)


def request(
    name: str, mode: str = "notify", candidates: Iterable[dict[str, Any]] = (), **shared: Any
) -> dict[str, Any]:
    """A v2 Request as the document holds it; each Candidate defaults to the home region,
    all or nothing."""
    return {
        "name": name,
        "mode": mode,
        "candidates": [{"region": HOME_REGION, "partial": False, **c} for c in candidates],
        **shared,
    }


def notify_request(
    name: str, instance_type: str, instance_count: int, zones: str | list[str] | None, **extra: Any
) -> dict[str, Any]:
    """One Request entry, as v1's terraform.tfvars had it (``World.configure`` makes it a
    Candidate); one AZ ID ``zones`` is a one-element ``availability_zone_ids``, and None is any
    AZ ID."""
    return {
        "name": name,
        "instance_type": instance_type,
        "instance_count": instance_count,
        "region": HOME_REGION,
        "availability_zone_ids": [zones] if isinstance(zones, str) else zones,
        "mode": "notify",
        **extra,
    }


def hold_request(
    name: str,
    instance_type: str,
    instance_count: int,
    zones: str | list[str] | None,
    hold_end: dict[str, Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """One hold Request as the module's payload renders it: an omitted hold_end is open, and
    instance_match_criteria defaults to open."""
    return {
        **notify_request(name, instance_type, instance_count, zones),
        "mode": "hold",
        "hold_end": hold_end or {"kind": "open", "hours": None, "deadline": None},
        "instance_match_criteria": "open",
        **extra,
    }


def duration(hours: float) -> dict[str, Any]:
    """A hold_end a duration after the Hold's creation, as the module's payload renders it."""
    return {"kind": "duration", "hours": hours, "deadline": None}


def deadline(at: datetime) -> dict[str, Any]:
    """A hold_end at a deadline, as the module's payload renders it."""
    return {"kind": "deadline", "hours": None, "deadline": at.isoformat()}


_ENTRY_ONLY = {"name", "mode", "request_candidates"}


def document(
    requests: list[Any], candidates: list[dict[str, Any]] | None = None
) -> tuple[list[Any], dict[str, str]]:
    """The Requests document for ``requests``, v2 Requests or entries, with each entry's
    name and its Candidate's key. Entries of one Request take their Request-level fields from
    the first; v2 Requests and anything not an entry are written as they are."""
    # Flat entries predate reference snapshots. Their tags belong to the Request.
    entry_candidate_fields = CANDIDATE_FIELDS - {"tags"}
    modes = {c["name"]: c.get("mode") for c in candidates or []}
    written: list[Any] = []
    grouped: dict[tuple[str, Any], dict[str, Any]] = {}
    keys: dict[str, str] = {}
    for entry in requests:
        if not isinstance(entry, dict) or "candidates" in entry:
            written.append(entry)
            continue
        owner = entry.get("request_candidates")
        group = ("list", owner) if owner is not None else ("alone", len(written))
        if group not in grouped:
            shared = {k: v for k, v in entry.items() if k not in entry_candidate_fields | _ENTRY_ONLY}
            shared = {k: v for k, v in shared.items() if v is not None or k not in SHARED_FIELDS}
            mode = modes.get(owner, "notify") if owner is not None else entry.get("mode") or "notify"
            name = owner if owner is not None else entry.get("name")
            grouped[group] = {"name": name, "mode": mode, "candidates": [], **shared}
            written.append(grouped[group])
        target = grouped[group]
        target["candidates"].append(
            {"partial": False, **{k: v for k, v in entry.items() if k in entry_candidate_fields and v is not None}}
        )
        if all(isinstance(target.get("name"), str) and isinstance(entry.get(k), str)
               for k in ("name", "instance_type", "region")):
            key = candidate_key(target["name"], entry["instance_type"], entry["region"])
            if key not in keys.values():  # a duplicate identity: the Request is skipped
                keys[entry["name"]] = key
    return written, keys


def candidate_saves(params: dict[str, Any]) -> bool:
    """Whether a PutItem writes a Candidate's own state item, not the shared item of a
    Request's Candidates: a fault on "every save" of the older scenarios."""
    return bool(params["Item"]["pk"]["S"].startswith("request#"))


def config_of(
    requests: list[Any], candidates: list[dict[str, Any]] | None = None, **settings: Any
) -> Config:
    """The Config a Cycle builds from this document (``document``) and these settings."""
    return Config.from_payload({"name": "alertx", **settings}, document(requests, candidates)[0])


class Ec2Call(NamedTuple):
    operation: str
    params: dict[str, Any]
    region: str


@dataclass(frozen=True)
class ReceivedAlert:
    kind: str
    request: str | None
    """The Request's name; None for a ``requests_changed`` email of a restore, which has none."""
    subject: str
    message: str


class World:
    def __init__(self, faults: FaultLayer, *, name: str = "alertx", tables_created: bool = False) -> None:
        self.name = name
        self.faults = faults
        # Real time, not a fixed date: the emulator rejects reservation end dates in the past.
        self.now = datetime.now(UTC).replace(second=0, microsecond=0)
        self.cycle = 0
        self.payload: dict[str, Any] = {}
        self.ec2_calls: list[Ec2Call] = []
        """Every EC2 call the stack made, faulted ones included."""
        self.dynamodb_calls: list[tuple[str, dict[str, Any]]] = []
        """Every DynamoDB call the stack made, as (operation, parameters)."""
        self._ec2 = boto3.client("ec2")
        self._sqs = boto3.client("sqs")
        self._dynamodb = boto3.client("dynamodb")
        # The emulator holds a new table in CREATING for 3 s: create both, then wait for both.
        # With ``tables_created``, a warm spare created them while the previous test ran
        # (tests/spares.py), and most of that wait is over.
        if tables_created:
            self.table_name, self.config_table_name = f"{name}-state", f"{name}-config"
        else:
            self.table_name, self.config_table_name = create_tables(self._dynamodb, name)
        _wait_until_active(self._dynamodb, self.table_name, self.config_table_name)
        self.account = str(boto3.client("sts").get_caller_identity()["Account"])
        self.config_version = 0
        self.keys: dict[str, str] = {}
        """Each entry's Candidate key, by the entry's name, as last configured."""
        self.entries: dict[str, str] = {}
        """Each entry's name, by any Candidate key it has had."""
        self.topic_arn = boto3.client("sns").create_topic(Name=f"{name}-alerts")["TopicArn"]
        self._queue_url = _subscribe_queue(boto3.client("sns"), self._sqs, self.topic_arn, f"{name}-received")
        # Registered after the harness's own clients exist, and on an event that fires
        # before the fault layer's, so it sees exactly the stack's calls.
        boto3.DEFAULT_SESSION.events.register("provide-client-params.ec2", self._record_ec2_call)
        boto3.DEFAULT_SESSION.events.register(
            "provide-client-params.dynamodb", self._record_dynamodb_call
        )
        self.group_calls: list[Ec2Call] = []
        """Every resource-groups call the stack made, in and out of Cycles: the Cycle's and
        the settings Lambda's (not the harness's own, as the user)."""
        boto3.DEFAULT_SESSION.events.register("provide-client-params.resource-groups", self._record_group_call)
        self._recording = False

    def regional_session(self) -> Any:
        return boto3.DEFAULT_SESSION

    def _record_ec2_call(
        self, params: dict[str, Any], model: Any, context: dict[str, Any], **_: Any
    ) -> None:
        if self._recording:
            self.ec2_calls.append(Ec2Call(model.name, dict(params), context["client_region"]))

    def _record_group_call(self, params: dict[str, Any], model: Any, context: dict[str, Any], **_: Any) -> None:
        if not _GROUP_SETUP["on"]:
            self.group_calls.append(Ec2Call(model.name, dict(params), context["client_region"]))

    def _record_dynamodb_call(self, params: dict[str, Any], model: Any, **_: Any) -> None:
        if self._recording:
            self.dynamodb_calls.append((model.name, dict(params)))

    def item_calls(self, name: str, since: int = 0) -> list[str]:
        """The stack's DynamoDB operations on this Request's item, from call ``since`` on."""
        key = self.pk(name)
        return [
            operation
            for operation, params in self.dynamodb_calls[since:]
            if params.get("Key", params.get("Item", {})).get("pk", {}).get("S") == key
        ]

    def ec2_calls_of(self, operation: str) -> list[Ec2Call]:
        return [c for c in self.ec2_calls if c.operation == operation]

    @property
    def probe_attempts(self) -> int:
        """How many Probes (CreateCapacityReservation calls) the stack has sent."""
        return sum(1 for c in self.ec2_calls if c.operation == "CreateCapacityReservation")

    def configure(self, *, requests: list[Any], **settings: Any) -> None:
        """Write the Requests document (``document``) of ``requests`` and the entries'
        ``candidates`` declarations, if any, and set the other settings, which the schedule
        sends; unset settings take their defaults."""
        written, keys = document(requests, settings.pop("candidates", None))
        self.keys.update(keys)
        self.entries.update({key: name for name, key in keys.items()})
        self.write_document({"requests": written})
        self.set_settings(**settings)

    def set_settings(self, **settings: Any) -> None:
        """Set the stack settings the schedule sends; unset ones take their defaults."""
        self.payload = {
            "name": self.name,
            "home_region": HOME_REGION,
            "state_table": self.table_name,
            "config_table": self.config_table_name,
            **settings,
        }

    def write_document(self, doc: Any, *, schema: int = SCHEMA) -> None:
        """Write ``doc`` as the next version of the Requests document, with its history item,
        in one transaction, as the settings Lambda does: ``doc`` is JSON-encoded unless it is
        a string."""
        text = doc if isinstance(doc, str) else json.dumps(doc)
        self._dynamodb.transact_write_items(**write_transaction(
            self.config_table_name, text, current=self.config_version, at=self.now, schema=schema
        ))
        self.config_version += 1

    def delete_document(self) -> None:
        """Remove the current Requests document item, keeping its history."""
        self._dynamodb.delete_item(TableName=self.config_table_name, Key={"pk": {"S": CONFIG_KEY}})

    def config(self) -> Config:
        """The Config the next Cycle builds."""
        return Config.from_payload(self.payload, read_requests(self._dynamodb, self.config_table_name))

    def pk(self, name: str) -> str:
        """The state item key of the entry (or Candidate) ``name``, as alertx.store writes it."""
        return f"request#{self.keys.get(name, name)}"

    def entry(self, name: str) -> str:
        """The entry name of the Candidate key ``name``, if it is an entry's; else ``name``."""
        return self.entries.get(name, name)

    @property
    def probe_frequency(self) -> timedelta:
        return timedelta(minutes=self.payload.get("probe_frequency_minutes", 5))

    def holds_in_use(self, cycles: Iterable[int]) -> None:
        """During these cycles an instance runs in every reservation a Hold check describes:
        AWS reports one fewer available than the total."""

        def one_used(response: dict[str, Any]) -> None:
            for reservation in response.get("CapacityReservations", []):
                reservation["AvailableInstanceCount"] = reservation["TotalInstanceCount"] - 1

        self.faults.edit_response("DescribeReservationState", one_used, cycles=cycles)

    def run_cycle(self, next_after: timedelta | None = None, *, context: Any = None) -> dict[str, Any]:
        """Run one cycle through the Lambda handler, then move the clock ``next_after`` on
        (default: one Probe frequency).

        The clock moves on even if the cycle raises, as the scheduler's would."""
        self.faults.cycle = self.cycle
        self._recording = True
        try:
            with self.calling():
                return self._as_entries(handler.handler(self.payload, context, now=self.now))
        finally:
            self._recording = False
            self.faults.cycle = None
            self.cycle += 1
            self.now += next_after if next_after is not None else self.probe_frequency

    @contextmanager
    def calling(self) -> Iterator[None]:
        """While inside, calls are this stack's (its Cycle's): ``guard_groups`` checks each
        GroupResources against this stack's own stored Holds, whatever the reservation's tags say."""
        outer = _CALLER["world"]
        _CALLER["world"] = self
        try:
            yield
        finally:
            _CALLER["world"] = outer

    def _as_entries(self, report: dict[str, Any]) -> dict[str, Any]:
        """The Cycle's report, naming each entry's Candidate by the entry's name."""
        for key in ("transient_requests", "recovered_requests"):
            report[key] = [self.entry(name) for name in report[key]]
        for item in (*report["probes"], *report["alerts"]):
            item["request"] = self.entry(item["request"])
        return report

    def run_overlapping_cycle(self, second_starts_after: str) -> None:
        """Run one cycle as two overlapping invocations, as a scheduler retry can: the second
        starts once the first's first call to ``second_starts_after`` (e.g. "GetItem") on
        the state table has returned, and runs to completion before the first goes on."""
        started = False

        def start_second(**_: Any) -> None:
            nonlocal started
            if not started and self.dynamodb_calls[-1][1].get("TableName") == self.table_name:
                started = True
                handler.handler(self.payload, None, now=self.now)

        # Only clients created from now on see this hook: drop the handler's cached ones.
        event = f"after-call.dynamodb.{second_starts_after}"
        events = boto3.DEFAULT_SESSION.events
        events.register(event, start_second, unique_id="overlap")
        handler._client.cache_clear()
        try:
            self.run_cycle()
        finally:
            events.unregister(event, unique_id="overlap")
            handler._client.cache_clear()
        assert started, f"the stack made no {second_starts_after} call"

    def run_cycles_until(self, until: datetime) -> None:
        while self.now < until:
            self.run_cycle()

    def alerts(self) -> list[ReceivedAlert]:
        """Every Alert published since the last call, in publish order."""
        received: list[ReceivedAlert] = []
        while True:
            batch = self._sqs.receive_message(
                QueueUrl=self._queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=0
            ).get("Messages", [])
            if not batch:
                return received
            for m in batch:
                body = json.loads(m["Body"])
                attrs = body.get("MessageAttributes", {})
                received.append(
                    ReceivedAlert(
                        kind=attrs["alert_kind"]["Value"],
                        request=self.entry(attrs["request"]["Value"]) if "request" in attrs else None,
                        subject=body.get("Subject", ""),
                        message=body["Message"],
                    )
                )
                self._sqs.delete_message(QueueUrl=self._queue_url, ReceiptHandle=m["ReceiptHandle"])

    def stored_request(self, name: str) -> dict[str, Any]:
        """A Request's persisted item, attribute name to value."""
        key = self.keys.get(name, name)
        item = self._dynamodb.get_item(
            TableName=self.table_name, Key={"pk": {"S": f"request#{key}"}}, ConsistentRead=True
        ).get("Item", {})
        return _plain(item)

    def stored_request_candidates(self, name: str) -> dict[str, Any]:
        """The shared item for a Request’s Candidates, attribute name to value, naming each
        entry's Candidate by the entry's name."""
        item = _plain(self._dynamodb.get_item(
            TableName=self.table_name, Key={"pk": {"S": f"candidates#{name}"}}, ConsistentRead=True
        ).get("Item", {}))
        if "winner" in item:
            item["winner"] = self.entry(item["winner"])
        if "in_flight" in item:
            item["in_flight"]["candidate"] = self.entry(item["in_flight"]["candidate"])
        return item

    def is_retired(self, name: str) -> bool:
        """The Request's item is a retired tombstone: no state, not in the pending-work index,
        and no expiry: it is kept for good."""
        item = self.stored_request(name)
        return item.get("retired") is True and set(item) == {"pk", "version", "retired"}

    def is_settled(self, name: str) -> bool:
        """The Request's item is a plain one with nothing left to do: no pending work, not in
        the pending-work index, and not retired. A removed Candidate that its Request's shared
        item records in flight ends so after Recovery (docs/adr/0008-candidates.md)."""
        item = self.stored_request(name)
        pending = {"probe_intent", "pending_release", "hold", "pending_alerts", OUTSTANDING_INDEX}
        return bool(item) and "retired" not in item and not pending & set(item)

    def reservations(self, region: str | None = None) -> list[dict[str, Any]]:
        """Every capacity reservation in the emulator's home region (or ``region``), oldest first."""
        ec2 = self._ec2 if region is None else boto3.client("ec2", region_name=region)
        found: list[dict[str, Any]] = []
        for page in ec2.get_paginator("describe_capacity_reservations").paginate():
            found.extend(page["CapacityReservations"])
        return sorted(found, key=lambda r: r["CreateDate"])


def _plain(item: dict[str, Any]) -> dict[str, Any]:
    """A DynamoDB item without its type tags; maps become dicts, lists lists."""
    return {k: _plain_value(v) for k, v in item.items()}


def _plain_value(value: dict[str, Any]) -> Any:
    if "M" in value:
        return _plain(value["M"])
    if "L" in value:
        return [_plain_value(v) for v in value["L"]]
    return next(iter(value.values()))


def create_tables(dynamodb: Any, name: str) -> tuple[str, str]:
    """Create the stack ``name``'s state and config tables, without waiting for either."""
    return _create_table(dynamodb, f"{name}-state"), _create_table(dynamodb, f"{name}-config", indexed=False)


def _create_table(dynamodb: Any, table_name: str, *, indexed: bool = True) -> str:
    # Same key schema and index as the Terraform module creates (see alertx.store); the
    # config table has no index (alertx.config_store).
    index = {
        "GlobalSecondaryIndexes": [
            {
                "IndexName": OUTSTANDING_INDEX,
                "KeySchema": [{"AttributeName": OUTSTANDING_INDEX, "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "KEYS_ONLY"},
            }
        ],
    }
    dynamodb.create_table(
        TableName=table_name,
        BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            *([{"AttributeName": OUTSTANDING_INDEX, "AttributeType": "S"}] if indexed else []),
        ],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
        **(index if indexed else {}),
    )
    return table_name


def _wait_until_active(dynamodb: Any, *table_names: str) -> None:
    creating = list(table_names)
    for _ in range(200):
        creating = [
            t for t in creating if dynamodb.describe_table(TableName=t)["Table"]["TableStatus"] != "ACTIVE"
        ]
        if not creating:
            return
        time.sleep(0.05)
    raise TimeoutError(f"tables {creating} never became ACTIVE")


def _subscribe_queue(sns: Any, sqs: Any, topic_arn: str, queue_name: str) -> str:
    """Subscribe an SQS queue to the topic so tests can read published Alerts back."""
    queue_url: str = sqs.create_queue(QueueName=queue_name)["QueueUrl"]
    queue_arn = sqs.get_queue_attributes(QueueUrl=queue_url, AttributeNames=["QueueArn"])[
        "Attributes"
    ]["QueueArn"]
    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "sns.amazonaws.com"},
                "Action": "sqs:SendMessage",
                "Resource": queue_arn,
                "Condition": {"ArnEquals": {"aws:SourceArn": topic_arn}},
            }
        ],
    }
    sqs.set_queue_attributes(QueueUrl=queue_url, Attributes={"Policy": json.dumps(policy)})
    sns.subscribe(TopicArn=topic_arn, Protocol="sqs", Endpoint=queue_arn)
    return queue_url


def guard_reference(reference_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reject writes to the reference through any session, including fresh CLI sessions."""
    send = BaseClient._make_api_call

    def guarded(client: Any, operation: str, params: dict[str, Any]) -> Any:
        # Lambda payloads, stored documents and alerts carry the reference ID as data.
        # Resource arguments on other services include ResourceArns on GroupResources.
        targets = params if client.meta.service_model.service_name == "ec2" else {
            k: v for k, v in params.items() if "resource" in k.lower() or "arn" in k.lower()
        }
        if not operation.startswith(("Describe", "Get", "List")) and reference_id in str(targets):
            raise AssertionError(f"{operation} targeted reference {reference_id}")
        return send(client, operation, params)

    monkeypatch.setattr(BaseClient, "_make_api_call", guarded)


POOL_CONFIGURATION = [
    {"Type": "AWS::EC2::CapacityReservationPool"},
    {"Type": "AWS::ResourceGroups::Generic",
     "Parameters": [{"Name": "allowed-resource-types", "Values": ["AWS::EC2::CapacityReservation"]}]},
]
"""A Capacity Reservation group's configuration, as AWS documents it."""

_GROUP_SETUP = {"on": False}
"""On while the harness itself calls resource-groups: as the user, outside the stack."""


@contextmanager
def user_setup() -> Iterator[None]:
    """While inside, resource-groups calls are the user's own, outside AleRTX: ``guard_groups``
    lets them through."""
    outer = _GROUP_SETUP["on"]
    _GROUP_SETUP["on"] = True
    try:
        yield
    finally:
        _GROUP_SETUP["on"] = outer


def capacity_group(name: str, region: str = HOME_REGION, configuration: list[Any] | None = None) -> str:
    """Create the user's Capacity Reservation group ``name``, as the user would outside AleRTX
    (``guard_groups`` lets only this through): its ARN."""
    with user_setup():
        group = boto3.client("resource-groups", region_name=region).create_group(
            Name=name, Configuration=POOL_CONFIGURATION if configuration is None else configuration)
    return str(group["Group"]["GroupArn"])


def group_members(group: str, region: str = HOME_REGION) -> list[str]:
    """The resource ARNs in the group, as ListGroupResources reports them on AWS: without a
    cancelled reservation, which AWS removes from its groups at once
    (docs/research/v2-spike-cr-groups.md) and the emulator keeps."""
    _GROUP_SETUP["on"] = True
    try:
        page = boto3.client("resource-groups", region_name=region).list_group_resources(Group=group)
    finally:
        _GROUP_SETUP["on"] = False
    members = [r["Identifier"]["ResourceArn"] for r in page["Resources"]]
    states = {
        r["CapacityReservationArn"]: r["State"]
        for r in boto3.Session().client("ec2", region_name=region).describe_capacity_reservations()["CapacityReservations"]
    }
    return [arn for arn in members if states.get(arn) != "cancelled"]


_RESERVATION_ARN = re.compile(r"arn:aws:ec2:(?P<region>[a-z0-9-]+):(?P<account>[0-9]{12}):capacity-reservation/(?P<id>cr-[0-9a-f]+)")


_JOINING = threading.local()
"""The Hold the port call on this thread means to join (``joining``): its Request key and ID."""


@contextmanager
def joining(request: str, hold_id: str) -> Iterator[None]:
    """While inside, a GroupResources on this thread is meant for the Hold ``hold_id`` stored
    under the Request (Candidate) key ``request``: what the engine passes the port."""
    outer = getattr(_JOINING, "hold", None)
    _JOINING.hold = (request, hold_id)
    try:
        yield
    finally:
        _JOINING.hold = outer


def guard_groups(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Fail any call that creates, deletes or leaves a user's group, and any GroupResources
    unless it is sent by a stack's Cycle (``World.calling``) through the port, which names the
    Hold it means to join (``joining``), and every resource it names is that very Hold: its
    reservation ID the expected Hold ID, stored under the expected Request in that very
    stack's table, created by AleRTX in this account, in hold mode, whose Request's groups (as
    the Hold snapshotted them, a name resolved in the Hold's region and this account) are that
    very group, by its whole ARN; by any session (the Cycle's, the settings Lambda's, the
    CLI's): EC2 checks nothing on the reservation a group join names, so only AleRTX's own
    code can keep the join to its Holds. The stack is the caller, and the Hold is the one the
    caller means, read from its table: never chosen by the reservation's tags or the ARN sent.
    The violations, kept also for the test's end: code under test may catch the failure."""
    from alertx.aws import Boto3Aws

    send = BaseClient._make_api_call
    violations: list[str] = []
    port = Boto3Aws.group_resources

    def bound(aws: Any, region: str, group_arn: str, reservation_arn: str, *, hold_id: str, request: str) -> Any:
        with joining(request, hold_id):
            return port(aws, region, group_arn, reservation_arn, hold_id=hold_id, request=request)

    monkeypatch.setattr(Boto3Aws, "group_resources", bound)

    def guarded(client: Any, operation: str, params: dict[str, Any]) -> Any:
        try:
            if client.meta.service_model.service_name == "resource-groups":
                if operation in ("CreateGroup", "DeleteGroup", "UngroupResources", "UpdateGroup",
                                 "PutGroupConfiguration") and not _GROUP_SETUP["on"]:
                    raise AssertionError(f"{operation} changes a user's group")
                if operation == "GroupResources" and not _GROUP_SETUP["on"]:
                    destination = _group_arn(params["Group"], client.meta.region_name, _account())
                    for arn in params.get("ResourceArns", []):
                        # No fault layer: what AWS has.
                        _assert_own_hold(boto3.Session(), arn, destination, getattr(_JOINING, "hold", None))
        except AssertionError as exc:
            violations.append(str(exc))
            raise
        return send(client, operation, params)

    monkeypatch.setattr(BaseClient, "_make_api_call", guarded)
    return violations


_CALLER: dict[str, World | None] = {"world": None}
"""The stack whose Cycle is running (``World.calling``): the one ``guard_groups`` checks."""


def _account() -> str:
    world = _CALLER["world"]
    return world.account if world is not None else ""


def _group_arn(group: str, region: str, account: str) -> str:
    """A group's whole ARN, from its ARN or its name in ``region`` and ``account``: a name is
    unique there, so two groups of one name elsewhere have different ARNs."""
    return group if group.startswith("arn:") else f"arn:aws:resource-groups:{region}:{account}:group/{group}"


def _stored_hold(session: Any, table: str, request: str) -> dict[str, Any] | None:
    """The Hold the state table ``table`` stores under the Request (Candidate) key ``request``."""
    item = session.client("dynamodb").get_item(
        TableName=table, Key={"pk": {"S": f"request#{request}"}}, ConsistentRead=True).get("Item", {})
    hold = _plain(item).get("hold")
    return dict(hold) if isinstance(hold, dict) else None


def _assert_own_hold(session: Any, arn: str, group_arn: str, expected: tuple[str, str] | None) -> None:
    match = _RESERVATION_ARN.fullmatch(arn)
    if match is None:
        raise AssertionError(f"GroupResources named {arn}, not a capacity reservation")
    try:
        found = session.client("ec2", region_name=match["region"]).describe_capacity_reservations(
            CapacityReservationIds=[match["id"]])["CapacityReservations"]
    except Exception as exc:
        raise AssertionError(f"GroupResources named {arn}, which EC2 doesn't know") from exc
    tags = {t["Key"]: t["Value"] for r in found for t in r.get("Tags", [])}
    if [r["OwnerId"] for r in found] != [match["account"]] or tags.get("ManagedBy") != "AleRTX":
        raise AssertionError(f"GroupResources named {arn}, not a Hold AleRTX created in this account")
    world = _CALLER["world"]
    if world is None:
        raise AssertionError(f"GroupResources sent {arn} outside any stack's Cycle")
    if match["account"] != world.account:
        raise AssertionError(f"GroupResources named {arn}, not a Hold stack {world.name!r} stores")
    if expected is None:
        raise AssertionError(f"GroupResources sent {arn} without naming the Hold it means to join")
    request, hold_id = expected
    if match["id"] != hold_id:
        raise AssertionError(f"GroupResources named {arn}, not the Hold {hold_id} of {request!r} it means to join")
    hold = _stored_hold(session, world.table_name, request)
    if (hold is None or hold.get("reservation_id") != hold_id or hold["request"].get("mode") != "hold"
            or hold["request"]["region"] != match["region"]):
        raise AssertionError(f"GroupResources named {arn}, not a Hold stack {world.name!r} stores")
    named = [_group_arn(g, match["region"], world.account) for g in hold["request"].get("groups", [])]
    if group_arn not in named:
        raise AssertionError(f"GroupResources sent {arn} to {group_arn!r}, which its Hold's Request doesn't name")
