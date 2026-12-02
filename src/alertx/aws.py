"""The AWS adapter: ``Boto3Aws``, the boto3 implementation of ``alertx.ports.Aws``.

It keeps regional EC2 clients for Create and for release operations. Errors are classified here so the engine never handles
botocore exceptions.
"""

from __future__ import annotations

import json
import logging
import time
from functools import wraps
from collections.abc import Callable, Mapping
from typing import Any

from botocore.config import Config as ClientConfig
from botocore.exceptions import ClientError, ConnectTimeoutError, ReadTimeoutError

from alertx.ports import (
    CreatedReservation,
    CreateReadTimeout,
    CreateRejected,
    InventoryKind,
    QuotaLimit,
    UncertainCreate,
    Retryable,
    ReferenceReservation,
    ReservationReading,
    CreateReservationParameters,
    ReservationState,
    TaggedReservation,
)

from alertx.timing import CONNECT_SECONDS, CREATE_READ_SECONDS, MAX_WORKERS, READ_SECONDS

CLIENT_CONFIG = ClientConfig(
    connect_timeout=CONNECT_SECONDS, read_timeout=READ_SECONDS,
    retries={"mode": "standard", "max_attempts": 0}, max_pool_connections=MAX_WORKERS,
)

CREATE_CONFIG = CLIENT_CONFIG.merge(ClientConfig(read_timeout=CREATE_READ_SECONDS))

INSUFFICIENT_CAPACITY = "InsufficientInstanceCapacity"
RESERVATION_NOT_FOUND = "InvalidCapacityReservationId.NotFound"
CREATE_ERRORS: dict[str, type[RuntimeError] | None] = {
    INSUFFICIENT_CAPACITY: None,
    "VcpuLimitExceeded": QuotaLimit,
    "InstanceLimitExceeded": QuotaLimit,
    "CapacityReservationLimitExceeded": QuotaLimit,
    "ResourceLimitExceeded": QuotaLimit,
    "MaxOnDemandInstanceCountExceeded": QuotaLimit,
    "RequestLimitExceeded": Retryable,
    "TooManyRequestsException": Retryable,
    "Throttling": Retryable,
    "InvalidParameterValue": CreateRejected,
    "IdempotentParameterMismatch": CreateRejected,
    "InternalError": UncertainCreate,
    "InternalFailure": UncertainCreate,
    "ServerInternal": UncertainCreate,
    "ServiceUnavailable": UncertainCreate,
}


def error_code(e: ClientError) -> str | None:
    """The AWS error code of a failed call, e.g. "InsufficientInstanceCapacity"."""
    code = e.response.get("Error", {}).get("Code")
    return str(code) if code is not None else None


def _classification(exc: ClientError) -> type[RuntimeError] | None:
    code = error_code(exc) or ""
    if code.startswith("Throttling"):
        code = "Throttling"
    if code.startswith("InstanceLimitExceeded."):
        code = "InstanceLimitExceeded"
    if code in CREATE_ERRORS:
        return CREATE_ERRORS[code]
    if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0) >= 500:
        return UncertainCreate
    return RuntimeError


def _read[**P, T](fn: Callable[P, T]) -> Callable[P, T]:
    @wraps(fn)
    def read(*args: P.args, **kwargs: P.kwargs) -> T:
        try:
            return fn(*args, **kwargs)
        except (ConnectTimeoutError, ReadTimeoutError) as exc:
            raise Retryable(str(exc)) from exc
        except ClientError as exc:
            if _classification(exc) in (Retryable, UncertainCreate):
                raise Retryable(str(exc)) from exc
            raise

    return read


class Boto3Aws:

    def __init__(
        self,
        regional_client: Callable[[str], Any],
        create_client: Callable[[str], Any] | None = None,
        sts: Any = None,
        quota_client: Callable[[str], Any] | None = None,
        groups_client: Callable[[str], Any] | None = None,
    ) -> None:
        self._regional_client = regional_client
        self._groups_client = groups_client
        self._partition = "aws"
        self._create_client = create_client
        self._quota_client = quota_client
        self._quotas: dict[str, Any] = {}
        self._sts = sts
        self._account_id: str | None = None
        self._create_clients: dict[str, Any] = {}
        self._clients: dict[str, Any] = {}
        self._group_clients: dict[str, Any] = {}
        self._failures: dict[str, Exception] = {}
        self._group_failures: dict[str, Exception] = {}
        """A region's Resource Groups client that could not be made: only its group calls fail;
        EC2 (probes, Holds, their ends) goes on."""

    def prepare_region(self, region: str) -> None:
        if region in self._clients or region in self._failures:
            return
        try:
            if self._quota_client:
                self._quotas[region] = self._quota_client(region)
            self._clients[region] = self._regional_client(region)
            self._create_clients[region] = (
                self._create_client(region) if self._create_client else self._clients[region]
            )
        except Exception as exc:
            self._failures[region] = exc
            return
        if self._groups_client:
            try:
                # Made here, on the invocation thread, as the EC2 clients are: never in a worker.
                self._group_clients[region] = self._groups_client(region)
            except Exception as exc:
                self._group_failures[region] = exc

    def _ec2(self, region: str, *, create: bool = False) -> Any:
        if region in self._failures:
            raise RuntimeError(f"EC2 client setup failed for {region}") from self._failures[region]
        return (self._create_clients if create else self._clients)[region]

    def reference_reservations(self, region: str, like: str | None, kind: str | None) -> list[ReferenceReservation]:
        """Read an explicit reservation or list active reservations matching the optional type."""
        client = self._ec2(region)
        if like:
            pages = [client.describe_capacity_reservations(CapacityReservationIds=[like])]
        else:
            filters = [{"Name": "state", "Values": ["active"]}]
            if kind:
                filters.append({"Name": "instance-type", "Values": [kind]})
            pages = client.get_paginator("describe_capacity_reservations").paginate(Filters=filters)
        return [
            ReferenceReservation(
                reservation_id=r["CapacityReservationId"],
                owner_id=r["OwnerId"],
                state=r["State"],
                instance_type=r["InstanceType"],
                platform=r["InstancePlatform"],
                tenancy=r["Tenancy"],
                zone_id=r["AvailabilityZoneId"],
                placement_group_arn=r.get("PlacementGroupArn"),
                matching=r["InstanceMatchCriteria"],
                tags={t["Key"]: t["Value"] for t in r.get("Tags", [])},
            )
            for page in pages
            for r in page["CapacityReservations"]
        ]

    def create_capacity_reservation(
        self, parameters: CreateReservationParameters
    ) -> CreatedReservation | None:
        end: dict[str, Any] = (
            {"EndDateType": "limited", "EndDate": parameters.end_date}
            if parameters.end_date is not None
            else {"EndDateType": "unlimited"}
        )
        client = self._ec2(parameters.region, create=True)
        started = time.monotonic()
        try:
            response = client.create_capacity_reservation(
                InstanceType=parameters.instance_type,
                InstancePlatform=parameters.platform,
                Tenancy=parameters.tenancy,
                **({"PlacementGroupArn": parameters.placement_group_arn} if parameters.placement_group_arn else {}),
                InstanceCount=parameters.instance_count,
                AvailabilityZoneId=parameters.availability_zone_id,
                InstanceMatchCriteria=parameters.instance_match_criteria.value,
                **end,
                ClientToken=parameters.client_token,
                TagSpecifications=[
                    {
                        "ResourceType": "capacity-reservation",
                        "Tags": [{"Key": k, "Value": v} for k, v in sorted(parameters.tags.items())],
                    }
                ],
            )
        except (ConnectTimeoutError, ReadTimeoutError, ClientError) as exc:
            if "SmokeRun" in parameters.tags and isinstance(exc, ClientError) and error_code(exc) == INSUFFICIENT_CAPACITY:
                sample = {
                    "run": parameters.tags["SmokeRun"],
                    "region": parameters.region,
                    "az": parameters.availability_zone_id,
                    "seconds": time.monotonic() - started,
                }
                print(json.dumps({"smoke_ice": sample}))
            _raise_classified(exc, "CreateCapacityReservation", parameters.region)
            return None
        reservation = response["CapacityReservation"]
        return _created(reservation)

    def modify_capacity_reservation(
        self, region: str, reservation_id: str, instance_count: int
    ) -> bool:
        try:
            self._ec2(region, create=True).modify_capacity_reservation(
                CapacityReservationId=reservation_id, InstanceCount=instance_count
            )
        except (ConnectTimeoutError, ReadTimeoutError, ClientError) as exc:
            if isinstance(exc, ClientError) and error_code(exc) in {
                "UnauthorizedOperation",
                "AccessDenied",
                "AccessDeniedException",
            }:
                raise PermissionError(error_code(exc)) from exc
            _raise_classified(exc, "ModifyCapacityReservation", region)
            return False
        return True

    def cancel_capacity_reservation(self, region: str, reservation_id: str) -> None:
        try:
            self._ec2(region).cancel_capacity_reservation(CapacityReservationId=reservation_id)
        except ClientError as e:
            if error_code(e) != RESERVATION_NOT_FOUND:
                raise

    def capacity_reservation_state(
        self, region: str, reservation_id: str
    ) -> ReservationState | None:
        reading = self.capacity_reservation(region, reservation_id)
        return reading.state if reading is not None else None

    def capacity_reservation(
        self, region: str, reservation_id: str
    ) -> ReservationReading | None:
        try:
            response = self._ec2(region).describe_capacity_reservations(
                CapacityReservationIds=[reservation_id]
            )
        except ClientError as e:
            if error_code(e) == RESERVATION_NOT_FOUND:
                return None
            raise
        reservation = response["CapacityReservations"][0]
        return ReservationReading(
            ReservationState(reservation["State"]),
            total_instance_count=int(reservation["TotalInstanceCount"]),
            available_instance_count=int(reservation["AvailableInstanceCount"]),
            tags={t["Key"]: t["Value"] for t in reservation.get("Tags", [])},
            arn=reservation.get("CapacityReservationArn"),
        )

    def capacity_reservations_tagged(
        self, region: str, tags: Mapping[str, str], next_token: str | None = None
    ) -> tuple[list[TaggedReservation], str | None]:
        response = self._ec2(region).describe_capacity_reservations(
            Filters=[{"Name": f"tag:{key}", "Values": [value]} for key, value in tags.items()],
            **({"NextToken": next_token} if next_token is not None else {}),
        )
        return [
            TaggedReservation(
                r["CapacityReservationId"],
                ReservationState(r["State"]),
                start_date=r.get("StartDate"),
                instance_type=r["InstanceType"],
                availability_zone_id=r["AvailabilityZoneId"],
                instance_count=r["TotalInstanceCount"],
                instance_platform=r["InstancePlatform"],
                tenancy=r["Tenancy"],
                placement_group_arn=r.get("PlacementGroupArn"),
                owner_id=r["OwnerId"],
            )
            for r in response["CapacityReservations"]
        ], response.get("NextToken")

    @_read
    def inventory_page(
        self, region: str, kind: InventoryKind, token: str | None
    ) -> tuple[list[dict[str, Any]], str | None]:
        paging = {"NextToken": token} if token else {}
        if kind in ("applied", "defaults"):
            client = self._quotas[region]
            fetch = (
                client.list_service_quotas
                if kind == "applied"
                else client.list_aws_default_service_quotas
            )
            page = fetch(ServiceCode="ec2", MaxResults=100, **paging)
            key = "Quotas"
        elif kind == "reservations":
            page = self._ec2(region).describe_capacity_reservations(
                Filters=[
                    {
                        "Name": "state",
                        "Values": ["active", "pending", "assessing", "scheduled", "delayed"],
                    }
                ],
                **paging,
            )
            key = "CapacityReservations"
        else:
            page = self._ec2(region).describe_instances(
                Filters=[{"Name": "instance-state-name", "Values": ["running"]}], **paging
            )
            key = "Reservations"
        return page[key], page.get("NextToken")

    @_read
    def quota_value(self, region: str, code: str) -> float | None:
        try:
            return float(
                self._quotas[region].get_service_quota(ServiceCode="ec2", QuotaCode=code)["Quota"][
                    "Value"
                ]
            )
        except ClientError as exc:
            if error_code(exc) == "NoSuchResourceException":
                return None
            raise

    @_read
    def instance_facts(self, region: str, kind: str) -> dict[str, Any]:
        page = self._ec2(region).describe_instance_types(InstanceTypes=[kind])
        return dict(page["InstanceTypes"][0])

    def vcpus(self, region: str, kind: str) -> int:
        count = int(self.instance_facts(region, kind)["VCpuInfo"]["DefaultVCpus"])
        if count < 1:
            raise ValueError(f"Invalid vCPU count for {kind} in {region}")
        return count

    @_read
    def offering_page(
        self, region: str, instance_type: str, token: str | None
    ) -> tuple[list[str], str | None]:
        page = self._ec2(region).describe_instance_type_offerings(
            LocationType="availability-zone-id",
            Filters=[{"Name": "instance-type", "Values": [instance_type]}],
            **({"NextToken": token} if token else {}),
        )
        return [item["Location"] for item in page["InstanceTypeOfferings"]], page.get("NextToken")

    @_read
    def zone_names(self, region: str) -> Mapping[str, str]:
        zones = self._ec2(region).describe_availability_zones()["AvailabilityZones"]
        return {z["ZoneId"]: z["ZoneName"] for z in zones}

    @_read
    def account_id(self) -> str:
        # GetCallerIdentity needs no IAM permission; the answer never changes, so it is asked once.
        if self._account_id is None:
            if self._sts is None:
                raise RuntimeError("No STS client to tell the account")
            identity = self._sts.get_caller_identity()
            self._account_id = str(identity["Account"])
            if isinstance(arn := identity.get("Arn"), str) and arn.count(":") >= 1:
                self._partition = arn.split(":")[1]
        return self._account_id

    def reservation_arn(self, region: str, reservation_id: str) -> str:
        account = self.account_id()
        return f"arn:{self._partition}:ec2:{region}:{account}:capacity-reservation/{reservation_id}"

    @_read
    def group_arn(self, region: str, group: str) -> str | None:
        """GetGroup: the ARN of the group named ``group`` (or the ARN itself) in ``region``;
        None if there is none."""
        try:
            return str(self._groups(region).get_group(Group=group)["Group"]["GroupArn"])
        except ClientError as exc:
            if error_code(exc) == "NotFoundException":
                return None
            raise

    @_read
    def group_members_page(
        self, region: str, group_arn: str, token: str | None
    ) -> tuple[list[str], str | None]:
        """ListGroupResources, one page: its members' ARNs and the next page's token."""
        page = self._groups(region).list_group_resources(Group=group_arn, **({"NextToken": token} if token else {}))
        members = [str(r["Identifier"]["ResourceArn"]) for r in page.get("Resources", [])
                   if r.get("Identifier", {}).get("ResourceArn")]
        return members, page.get("NextToken") or None

    @_read
    def group_resources(
        self, region: str, group_arn: str, reservation_arn: str, *, hold_id: str, request: str
    ) -> str | None:
        """GroupResources with only ``reservation_arn``, the Hold ``hold_id`` of ``request``:
        None if AWS says it succeeded, else why not."""
        try:
            answer = self._groups(region).group_resources(Group=group_arn, ResourceArns=[reservation_arn])
        except ClientError as exc:
            if error_code(exc) == "NotFoundException":
                return f"no such group in {region}"
            if _classification(exc) in (Retryable, UncertainCreate):
                raise
            return f"{error_code(exc)}: {exc.response.get('Error', {}).get('Message', '')}"
        if reservation_arn in answer.get("Succeeded", []):
            return None
        for failed in answer.get("Failed", []):
            if failed.get("ResourceArn") == reservation_arn:
                return f"{failed.get('ErrorCode', 'Failed')}: {failed.get('ErrorMessage', '')}"
        return "the join is still pending"

    def _groups(self, region: str) -> Any:
        failure = self._group_failures.get(region) or self._failures.get(region)
        if failure is not None:
            raise RuntimeError(f"Resource Groups client setup failed for {region}") from failure
        if region not in self._group_clients:
            raise RuntimeError(f"No Resource Groups client prepared for {region}")
        return self._group_clients[region]


def _raise_classified(exc: Exception, operation: str, region: str) -> None:
    """Raise the port's error for a failed Create or Modify; return if AWS had no capacity."""
    if isinstance(exc, ConnectTimeoutError):
        raise Retryable(str(exc)) from exc
    if isinstance(exc, ReadTimeoutError):
        logging.getLogger(__name__).warning("%s read timeout in %s", operation, region)
        raise CreateReadTimeout(str(exc)) from exc
    assert isinstance(exc, ClientError)
    classification = _classification(exc)
    if classification is None:
        return
    if classification is RuntimeError:
        raise exc
    raise classification(error_code(exc)) from exc


def _created(reservation: dict[str, Any]) -> CreatedReservation:
    return CreatedReservation(
        reservation["CapacityReservationId"],
        ReservationState(reservation["State"]),
        start_date=reservation.get("StartDate"),
    )
