"""The add and edit check of a hold Request's Capacity Reservation groups, with the admin's own
login: the settings role has no Resource Groups right (docs/adr/0011-holds-reach-workloads-
through-tags-and-groups.md). AleRTX only reads a user's group here, never changes it."""

from __future__ import annotations

import re
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from alertx.validation import GROUP_ARN, candidate_regions

POOL = {"Type": "AWS::EC2::CapacityReservationPool"}
ALLOWED_TYPES = ("allowed-resource-types", ["AWS::EC2::CapacityReservation"])


AUTHORIZATION_ERRORS = frozenset({"AccessDenied", "AccessDeniedException", "UnauthorizedException", "ForbiddenException"})
"""The error codes that mean only: this login may not read the group."""


class Unchecked(Exception):
    """The login may not read some groups, and nothing else is wrong with them: each reason;
    ``arn``, the group's ARN if GetGroup read it before a later read was denied."""

    def __init__(self, reasons: list[str], arn: str | None = None) -> None:
        super().__init__("; ".join(reasons))
        self.reasons = reasons
        self.arn = arn


def group_errors(session: Any, request: dict[str, Any], account: str) -> list[str]:
    """Why the hold ``request``'s groups can't be joined in each Candidate's region: a group
    missing there, not a Capacity Reservation group, or in an account other than ``account``.
    A name is found in each Candidate's region; an ARN in the one it names. Every ARN's account
    is checked before any call, and every group is read: a definite failure is always returned.
    Only when there is none and the login may not read some groups, raises Unchecked naming
    just those."""
    regions = sorted(candidate_regions(request) or ())
    groups = list(request.get("groups") or [])
    errors, unchecked, reads = [], [], []
    for group in groups:
        match = re.fullmatch(GROUP_ARN, group, re.ASCII)
        if match and match.group("account") != account:
            errors.append(f"groups: {group!r} is in account {match.group('account')}, not this stack's {account}")
        else:
            reads += [(group, region) for region in ([match.group("region")] if match else regions)]
    resolved: dict[str, str] = {}  # each group ARN read, by the entry that first named it
    for group, region in reads:
        try:
            found, arn = _region_errors(session, group, region)
        except Unchecked as exc:
            unchecked += exc.reasons
            # Its identity stands, whatever may be read: GetGroup's ARN, or a name's own in this
            # region and account (where a name is unique), or an ARN itself.
            match = re.fullmatch(GROUP_ARN, group, re.ASCII)
            found, arn = [], exc.arn or (group if match else f"arn:aws:resource-groups:{region}:{account}:group/{group}")
        errors.extend(found)
        first = resolved.setdefault(arn, group) if arn else group
        if first != group:  # a name and its ARN: the same group, joined once
            errors.append(f"groups: {group!r} is {first!r} again, listed twice")
    if unchecked and not errors:
        raise Unchecked(unchecked)
    return errors


def _region_errors(session: Any, group: str, region: str) -> tuple[list[str], str | None]:
    """Why ``group`` can't be joined in ``region``, and its ARN, if read."""
    arn = None
    try:
        groups = session.client("resource-groups", region_name=region)
        arn = groups.get_group(Group=group).get("Group", {}).get("GroupArn")
        configuration = groups.get_group_configuration(Group=group).get("GroupConfiguration", {})
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code == "NotFoundException":
            return [f"groups: no group {group!r} in {region}"], None
        if code in AUTHORIZATION_ERRORS:
            raise Unchecked([f"{group!r} in {region}: {exc}"], arn) from exc
        return [f"groups: {group!r} in {region} could not be read: {exc}"], None
    except BotoCoreError as exc:
        return [f"groups: {group!r} in {region} could not be read: {exc}"], None
    if not _is_pool(configuration.get("Configuration") or []):
        return [f"groups: {group!r} in {region} is not a Capacity Reservation group "
                "(its configuration needs AWS::EC2::CapacityReservationPool, "
                "with AWS::ResourceGroups::Generic allowed-resource-types AWS::EC2::CapacityReservation)"], arn
    return [], arn


def _is_pool(configuration: list[dict[str, Any]]) -> bool:
    """Whether a group's configuration is the one AWS documents for Capacity Reservations."""
    types = {item.get("Type"): item.get("Parameters") or [] for item in configuration}
    generic = {p.get("Name"): p.get("Values") for p in types.get("AWS::ResourceGroups::Generic", [])}
    return POOL["Type"] in types and generic.get(ALLOWED_TYPES[0]) == ALLOWED_TYPES[1]
