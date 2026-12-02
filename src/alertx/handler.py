"""The Lambda handler: wires the real adapter, store and notifier, then runs one cycle.

The event is the schedule's constant input: the stack settings (see ``alertx.config``) and
the names of the state and config tables. Each Cycle reads the Requests from the config
table's document (``alertx.config_store``). The topic comes from the ``ALERTX_TOPIC_ARN``
environment variable.

``now`` is a test seam: scenario tests drive the clock through it.
"""

# terraform/main.tf runs this with reserved concurrency 1, no retries, and a timeout of
# 45/105/115 s below leases of 50/110/120 s: budget + drain + diagnostics + return + startup
# <= Lambda timeout < lease (docs/adr/0002-request-worker-lifetime.md). The Lambda runs in the
# home region, so the default session's region is the table's and the topic's.

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

import boto3

from alertx.aws import CLIENT_CONFIG, CREATE_CONFIG, Boto3Aws
from alertx.config import Config, display_key, request_id_of
from alertx.config_store import ConfigUnavailable, read_requests
from alertx.engine import run_cycle
from alertx.notifier import SnsNotifier
from alertx.store import DynamoStateStore
from alertx.timing import RETURN_SECONDS


def _reported_key(key: str) -> dict[str, str | int]:
    fields: dict[str, str | int] = {"request": display_key(key)}
    if (request_id := request_id_of(key)) is not None:
        fields["request_id"] = request_id
    return fields


def handler(event: dict[str, Any], context: Any, now: datetime | None = None) -> dict[str, Any]:
    session = _default_session()
    try:
        document = read_requests(_client(session, "dynamodb"), event["config_table"])
    except ConfigUnavailable as exc:
        # Fail closed: Recovery only, so no Probe and no retirement (docs/configuration.md).
        document = None
        kind = "config_missing" if exc.missing else "config_unavailable"
        level = "info" if exc.missing else "error"
        print(json.dumps({kind: {"level": level, "reason": exc.reason}}))
    config = Config.from_payload(event, document)
    for skipped in config.skipped_requests:
        details: dict[str, object] = {"request": skipped.name}
        if skipped.not_yet_active:
            details["not_yet_active"] = skipped.not_yet_active
        if skipped.reasons:
            details["reasons"] = skipped.reasons
        print(json.dumps({"skipped_request": details}))
    for request in config.requests:
        if zone := request.unresolved_timezone:
            print(json.dumps({"search_schedule_unresolved": {"request": display_key(request.name), "timezone": zone}}))
    aws = Boto3Aws(
        lambda region: _client(session, "ec2", region),
        lambda region: _client(session, "ec2", region, create=True),
        _client(session, "sts"),
        lambda region: _client(session, "service-quotas", region),
        lambda region: _client(session, "resource-groups", region),
    )
    store = DynamoStateStore(_client(session, "dynamodb"), event["state_table"])
    notifier = SnsNotifier(_client(session, "sns"), os.environ["ALERTX_TOPIC_ARN"])

    # Leave one second for collecting the results and returning the Lambda response.
    budget = None
    if context is not None:
        budget = context.get_remaining_time_in_millis() / 1000 - RETURN_SECONDS
    result = run_cycle(
        config, now or datetime.now(UTC), aws, store, notifier,
        cycle_budget_seconds=budget,
    )

    report: dict[str, Any] = {
        "transient_requests": [display_key(key) for key in result.transient_requests],
        "recovered_requests": [display_key(key) for key in result.recovered_requests],
        "transient_candidates": [display_key(key) for key in result.transient_candidates],
        "probes": [
            {
                **_reported_key(p.request),
                "availability_zone_id": p.availability_zone_id,
                "outcome": p.outcome.value,
                "reservation_id": p.reservation_id,
            }
            for p in result.probes
        ],
        "alerts": [{**_reported_key(a.request.name), "kind": a.kind.value} for a in result.alerts],
    }
    for field, keys in (("transient_request_ids", result.transient_requests),
                        ("recovered_request_ids", result.recovered_requests),
                        ("transient_candidate_request_ids", result.transient_candidates)):
        ids = [request_id_of(key) for key in keys]
        if any(request_id is not None for request_id in ids):
            report[field] = ids
    # The Scheduler invokes asynchronously, so the return value is logged nowhere: this
    # line is what CloudWatch Logs shows of the cycle.
    print(json.dumps({"cycle": report}))
    return report


def _default_session() -> Any:
    """boto3's default session, so anything installed on it (e.g. the test fault layer) applies."""
    if boto3.DEFAULT_SESSION is None:
        boto3.setup_default_session()
    return boto3.DEFAULT_SESSION


@lru_cache(maxsize=None)
def _client(session: Any, service: str, region: str | None = None, *, create: bool = False) -> Any:
    return session.client(service, region_name=region, config=CREATE_CONFIG if create else CLIENT_CONFIG)
