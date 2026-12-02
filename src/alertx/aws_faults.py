"""Fault layer: scripted AWS failures the AWS Emulator cannot produce, for tests only.

The emulator (v1.0.553) never returns InsufficientInstanceCapacity, and cannot simulate failed or
ignored calls. This layer hooks the boto3 session the AWS adapter uses and,
for the operations and cycles a test scripts, raises an error client-side before the
API call is built, answers success without sending the call, or rewrites the response.
Every other call still reaches the emulator. Delete this module once the emulator can
produce these failures.
"""

# terraform/package.tf keeps this module out of the Lambda package.

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from botocore.awsrequest import AWSResponse
from botocore.exceptions import ClientError, ReadTimeoutError
from botocore.httpsession import URLLib3Session

from alertx.aws import INSUFFICIENT_CAPACITY, RESERVATION_NOT_FOUND
from alertx.ports import CLIENT_TOKEN_TAG


@dataclass(frozen=True)
class _NoCapacity:
    instance_type: str
    availability_zone_id: str
    count: int | None
    cycles: frozenset[int]

    def matches(self, params: dict[str, Any], cycle: int | None) -> bool:
        return (
            cycle in self.cycles
            and params.get("InstanceType") == self.instance_type
            and params.get("AvailabilityZoneId") == self.availability_zone_id
            and (self.count is None or params.get("InstanceCount") == self.count)
        )


@dataclass(frozen=True)
class _Rule:
    operation: str
    cycles: frozenset[int]
    error_code: str = ""

    def matches(self, operation: str, cycle: int | None) -> bool:
        return operation == self.operation and cycle in self.cycles


@dataclass
class _ReportedStates:
    rule: _Rule
    states: list[str | None]
    """Still to report, in turn; None: the reservation is not found."""


class FaultLayer:
    def __init__(self) -> None:
        self.cycle: int | None = None
        """The current cycle number (0-based), or None between cycles; the test harness
        sets it around each cycle."""
        self._no_capacity: list[_NoCapacity] = []
        self._no_modify_capacity: list[tuple[int | None, frozenset[int]]] = []
        self._scripts: list[tuple[_Rule, Callable[[dict[str, Any]], None]]] = []
        self._errors: list[tuple[_Rule, Callable[[dict[str, Any]], bool] | None]] = []
        self._no_ops: list[_Rule] = []
        self._lost_responses: list[_Rule] = []
        self._lost_replies: list[tuple[_Rule, Callable[[dict[str, Any]], bool] | None]] = []
        self._lost_first_replies: list[tuple[_Rule, Callable[[dict[str, Any]], bool] | None]] = []
        self._first_reply = threading.local()
        """Whether the call this thread is making loses its first attempt's reply."""
        self._http: URLLib3Session | None = None
        self._reported_states: list[_ReportedStates] = []
        self._edits: list[tuple[_Rule, Callable[[dict[str, Any]], None]]] = []

    def no_capacity(
        self,
        instance_type: str,
        availability_zone_id: str,
        *,
        cycles: Iterable[int],
        count: int | None = None,
    ) -> None:
        """Answer InsufficientInstanceCapacity to CreateCapacityReservation for this type and
        AZ ID during these cycles; ``count=None`` means any instance count."""
        self._no_capacity.append(
            _NoCapacity(instance_type, availability_zone_id, count, frozenset(cycles))
        )

    def no_capacity_to_modify(self, *, cycles: Iterable[int], count: int | None = None) -> None:
        """Answer InsufficientInstanceCapacity to ModifyCapacityReservation to this instance
        count during these cycles; ``count=None`` means any instance count."""
        self._no_modify_capacity.append((count, frozenset(cycles)))

    def before_call(
        self, operation: str, script: Callable[[dict[str, Any]], None], *, cycles: Iterable[int]
    ) -> None:
        """Run a scenario's delay or failure against the matching API parameters."""
        self._scripts.append((_Rule(operation, frozenset(cycles)), script))

    def error(
        self,
        operation: str,
        error_code: str,
        *,
        cycles: Iterable[int],
        when: Callable[[dict[str, Any]], bool] | None = None,
    ) -> None:
        """Fail every call to this AWS operation (e.g. "Publish") whose parameters ``when``
        matches, if set, with this error code during these cycles."""
        self._errors.append((_Rule(operation, frozenset(cycles), error_code), when))

    def no_op(self, operation: str, *, cycles: Iterable[int]) -> None:
        """Answer every call to this AWS operation with an empty success during these cycles,
        without sending it: e.g. a cancel that AWS accepts but that does not take effect."""
        self._no_ops.append(_Rule(operation, frozenset(cycles)))

    def response_lost(self, operation: str, *, cycles: Iterable[int]) -> None:
        """Let the first attempt of every call to this AWS operation reach AWS, but make the
        SDK retry it as if the response never arrived, during these cycles."""
        self._lost_responses.append(_Rule(operation, frozenset(cycles)))

    def reply_lost(
        self,
        operation: str,
        *,
        cycles: Iterable[int],
        when: Callable[[dict[str, Any]], bool] | None = None,
        sdk_retries: bool = False,
    ) -> None:
        """Let every call to this AWS operation (whose parameters ``when`` matches, if set)
        reach AWS and take effect, then fail it with a read timeout as if its reply never
        arrived, during these cycles. With ``sdk_retries``, only the call's first HTTP
        attempt loses its reply, and the client's own retry policy sees it, as a real read
        timeout: a client that retries sends the call again."""
        if sdk_retries:
            self._lost_first_replies.append((_Rule(operation, frozenset(cycles)), when))
        else:
            self._lost_replies.append((_Rule(operation, frozenset(cycles)), when))

    def report_state(
        self, operation: str, states: Iterable[str | None], *, cycles: Iterable[int]
    ) -> None:
        """Let calls to this AWS operation (CreateCapacityReservation or
        DescribeCapacityReservations) reach AWS, but report these reservation states in
        their responses, one per call, then the real ones, during these cycles. None
        answers InvalidCapacityReservationId.NotFound instead."""
        self._reported_states.append(
            _ReportedStates(_Rule(operation, frozenset(cycles)), list(states))
        )

    def edit_response(
        self, operation: str, edit: Callable[[dict[str, Any]], None], *, cycles: Iterable[int]
    ) -> None:
        """Let calls to this AWS operation reach AWS, then apply ``edit`` to each parsed
        response, during these cycles: e.g. a read that doesn't see a write yet."""
        self._edits.append((_Rule(operation, frozenset(cycles)), edit))

    def install(self, session: Any) -> None:
        session.events.register("before-parameter-build", self._before_build)
        session.events.register("before-call", self._before_call)
        session.events.register("before-send", self._before_send)
        session.events.register("needs-retry", self._needs_retry)
        session.events.register("after-call", self._after_call)

    def _before_build(
        self, params: dict[str, Any], model: Any, context: dict[str, Any], **_: Any
    ) -> None:
        # Scripts can target a reservation's state read without affecting inventory reads.
        if model.name == "DescribeCapacityReservations":
            if "CapacityReservationIds" in params:
                context["fault_scope"] = "DescribeReservationState"
            elif any(f["Name"] == f"tag:{CLIENT_TOKEN_TAG}" for f in params.get("Filters", [])):
                context["fault_scope"] = "DescribeByClientTokenTag"
        if (model.name == "CreateCapacityReservation" and any(
            rule.matches(params, self.cycle) for rule in self._no_capacity
        )) or (model.name == "ModifyCapacityReservation" and any(
            self.cycle in cycles and count in (None, params.get("InstanceCount"))
            for count, cycles in self._no_modify_capacity
        )):
            raise ClientError(
                {
                    "ResponseMetadata": {"HTTPStatusCode": 500},
                    "Error": {
                        "Code": INSUFFICIENT_CAPACITY,
                        "Message": "There is insufficient capacity for the requested instance type.",
                    }
                },
                model.name,
            )
        if any(
            rule.matches(model.name, self.cycle) and (when is None or when(params))
            for rule, when in self._lost_replies
        ):
            context["reply_lost"] = True
        self._first_reply.lost = any(
            rule.matches(model.name, self.cycle) and (when is None or when(params))
            for rule, when in self._lost_first_replies
        )
        for rule, script in self._scripts:
            if rule.matches(model.name, self.cycle) or rule.matches(
                context.get("fault_scope", ""), self.cycle
            ):
                script(params)
        for rule, when in self._errors:
            if (rule.matches(model.name, self.cycle) or rule.matches(
                context.get("fault_scope", ""), self.cycle
            )) and (when is None or when(params)):
                raise ClientError(
                    {
                        "Error": {"Code": rule.error_code, "Message": "Scripted by the fault layer."},
                        "ResponseMetadata": {"HTTPStatusCode": {
                            INSUFFICIENT_CAPACITY: 500, "RequestLimitExceeded": 503,
                            "InternalError": 500, "InternalFailure": 500,
                            "ServerInternal": 500, "ServiceUnavailable": 503,
                        }.get(rule.error_code, 400)},
                    },
                    model.name,
                )

    def _before_call(self, model: Any, **_: Any) -> tuple[AWSResponse, dict[str, Any]] | None:
        if any(rule.matches(model.name, self.cycle) for rule in self._no_ops):
            return AWSResponse("", 200, {}, None), {}
        return None

    def _before_send(self, request: Any, **_: Any) -> None:
        # Each HTTP attempt passes here, on the thread that made the call.
        if not getattr(self._first_reply, "lost", False):
            return
        self._first_reply.lost = False
        if self._http is None:
            self._http = URLLib3Session(verify=os.environ.get("AWS_CA_BUNDLE", True))
        self._http.send(request)  # it reaches AWS and takes effect
        raise ReadTimeoutError(endpoint_url="scripted by the fault layer")

    def _needs_retry(self, operation: Any, attempts: int, **_: Any) -> int | None:
        if attempts == 1 and any(
            rule.matches(operation.name, self.cycle) for rule in self._lost_responses
        ):
            return 0  # retry at once
        return None

    def _after_call(
        self, parsed: dict[str, Any], model: Any, context: dict[str, Any], **_: Any
    ) -> None:
        if context.pop("reply_lost", False):
            raise ReadTimeoutError(endpoint_url="scripted by the fault layer")
        for rule, edit in self._edits:
            if rule.matches(model.name, self.cycle) or rule.matches(
                context.get("fault_scope", ""), self.cycle
            ):
                edit(parsed)
        for reported in self._reported_states:
            if reported.states and (
                reported.rule.matches(model.name, self.cycle)
                or reported.rule.matches(context.get("fault_scope", ""), self.cycle)
            ):
                state = reported.states.pop(0)
                if state is None:
                    raise ClientError(
                        {"Error": {"Code": RESERVATION_NOT_FOUND, "Message": "Scripted."}},
                        model.name,
                    )
                if "CapacityReservation" in parsed:
                    parsed["CapacityReservation"]["State"] = state
                for reservation in parsed.get("CapacityReservations", []):
                    reservation["State"] = state
                return
