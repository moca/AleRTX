"""Which reservation a Probe's Create made: the one rule the Cycle and ``alertx teardown`` share
(alertx.probe_match), with no AWS SDK."""

from __future__ import annotations

from dataclasses import replace

import pytest

from alertx.config import Mode, Request
from alertx.ports import ReservationState, TaggedReservation
from alertx.probe_match import AmbiguousReservations, InvalidToken, check_token, created_by

ACCOUNT = "000000000000"
TOKEN = "0123456789abcdef0123456789abcdef"
REQUEST = Request(name="training", instance_type="g5.xlarge", instance_count=2, region="us-east-1",
                  availability_zone_ids=("use1-az1",), mode=Mode.HOLD, request_candidates="training~1")


def reservation(id_: str = "cr-1", *, state: ReservationState = ReservationState.ACTIVE, owner: str = ACCOUNT,
                instance_type: str = "g5.xlarge", count: int = 2, zone: str = "use1-az1",
                platform: str = "Linux/UNIX", tenancy: str = "default",
                placement_group_arn: str | None = None) -> TaggedReservation:
    return TaggedReservation(id_, state, instance_type=instance_type, availability_zone_id=zone, instance_count=count,
                             instance_platform=platform, tenancy=tenancy, placement_group_arn=placement_group_arn,
                             owner_id=owner)


def test_the_reservation_as_the_create_asked_for_it_is_the_creates() -> None:
    assert created_by([reservation()], token=TOKEN, request=REQUEST, account=ACCOUNT) == reservation()


@pytest.mark.parametrize("other", [
    reservation(instance_type="g4dn.xlarge"), reservation(count=1), reservation(zone="use1-az2"),
    reservation(platform="Windows"), reservation(owner="123456789012"),
], ids=["type", "count", "AZ", "platform", "owner"])
def test_a_reservation_of_another_shape_or_owner_is_not_the_creates(other: TaggedReservation) -> None:
    assert created_by([other], token=TOKEN, request=REQUEST, account=ACCOUNT) is None


PG = "arn:aws:ec2:us-east-1:000000000000:placement-group/train"


@pytest.mark.parametrize("other", [
    reservation(tenancy="dedicated"), reservation(placement_group_arn=PG),
], ids=["tenancy", "placement group"])
def test_a_reservation_of_another_tenancy_or_placement_group_is_not_the_creates(other: TaggedReservation) -> None:
    assert created_by([other], token=TOKEN, request=REQUEST, account=ACCOUNT) is None


def test_a_like_candidates_platform_tenancy_and_placement_group_are_the_creates() -> None:
    like = replace(REQUEST, platform="Windows", tenancy="dedicated", placement_group_arn=PG)
    made = reservation(platform="Windows", tenancy="dedicated", placement_group_arn=PG)

    assert created_by([made], token=TOKEN, request=like, account=ACCOUNT) == made
    assert created_by([reservation()], token=TOKEN, request=like, account=ACCOUNT) is None


def test_two_live_matches_are_ambiguous() -> None:
    with pytest.raises(AmbiguousReservations, match=f"client token {TOKEN}: cr-1, cr-2"):
        created_by([reservation("cr-1"), reservation("cr-2")], token=TOKEN, request=REQUEST, account=ACCOUNT)


def test_an_ended_match_counts_only_when_asked_and_none_is_live() -> None:
    ended = reservation("cr-1", state=ReservationState.CANCELLED)

    assert created_by([ended], token=TOKEN, request=REQUEST, account=ACCOUNT) is None
    assert created_by([ended], token=TOKEN, request=REQUEST, account=ACCOUNT, ended=True) == ended
    assert created_by([ended, reservation("cr-2")], token=TOKEN, request=REQUEST, account=ACCOUNT, ended=True) == reservation("cr-2")


@pytest.mark.parametrize("token", ["", "a*", "a?b", "a,b", "a b", "x" * 65])
def test_a_token_that_could_widen_a_tag_filter_is_refused(token: str) -> None:
    with pytest.raises(InvalidToken):
        check_token(token)


def test_a_uuid_token_is_valid() -> None:
    assert check_token("0123456789abcdef0123456789abcdef") == "0123456789abcdef0123456789abcdef"
