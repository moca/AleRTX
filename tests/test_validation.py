import json
from pathlib import Path
from typing import Any

import pytest

from alertx.config import Config
from alertx.validation import validate_request

CANDIDATE = dict(instance_type="g5.xlarge", instance_count=1, region="us-east-2", partial=False)


def request(**fields: Any) -> dict[str, Any]:
    return {"name": "training", "mode": "notify", "candidates": [CANDIDATE.copy()], **fields}


def test_candidate_identity_survives_count_edits() -> None:
    valid = request()
    assert validate_request(valid) == valid
    valid["candidates"].append({**CANDIDATE, "instance_count": 2})
    errors = validate_request(valid)
    assert isinstance(errors, list) and any("training" in e and "duplicate" in e for e in errors)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("instance_type", "mac2.metal"),
        ("instance_type", "g5"),
        ("instance_count", 0),
        ("instance_count", True),
        ("instance_count", 1.5),
        ("region", "us-east-2a"),
        ("partial", "false"),
        ("availability_zone_ids", []),
        ("availability_zone_ids", ["use2-az1"] * 2),
        ("availability_zone_ids", ["us-east-2a"]),
        ("availability_zone_ids", ["use1-az1"]),
        ("availability_zone_id", "use2-az1"),
        ("like", "cr-123"),
        ("platform", "Solaris"),
        ("tenancy", "host"),
        ("placement_group_arn", "arn:aws:ec2:us-east-1:123456789012:placement-group/cross-region"),
        ("tags", {"AWS:reserved": "x"}),
        ("tags", {"alertx:stack": "x"}),
        ("tags", {"ManagedBy": "x"}),
        ("tags", {"project": 7}),
    ],
)
def test_invalid_candidate(field: str, value: Any) -> None:
    result = validate_request(request(candidates=[{**CANDIDATE, field: value}]))
    assert isinstance(result, list) and any("training" in e and field in e for e in result)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("mode", "probe"),
        ("name", "bad name"),
        ("candidates", []),
        ("tags", []),
        ("tags", {"team": 1}),
        ("hold_end", {"kind": "deadline", "deadline": "tomorrow"}),
        ("hold_end", {"kind": "duration", "hours": 0}),
        ("hold_end", {"kind": "forever"}),
        ("hold_end", {"kind": "open", "hours": 1}),
        ("instance_match_criteria", "any"),
        ("search_schedule", {"timezone": "Unknown", "days": ["MON"], "slots": ["09:00-10:00"]}),
        ("search_schedule", {"timezone": "UTC", "days": ["mon"], "slots": ["09:00-10:00"]}),
        ("search_schedule", {"timezone": "UTC", "days": [], "slots": ["09:00-10:00"]}),
        ("search_schedule", {"timezone": "UTC", "days": ["SUN"], "slots": []}),
        ("search_schedule", {"timezone": "UTC", "days": ["SUN"], "slots": ["24:00-01:00"]}),
        ("search_schedule", {"timezone": "UTC", "days": ["SUN"], "slots": ["01:00-01:00"]}),
    ],
)
def test_invalid_request_field(field: str, value: Any) -> None:
    result = validate_request({**request(mode="hold"), field: value})
    assert isinstance(result, list) and any(field in e for e in result)


@pytest.mark.parametrize(
    "fields", [dict(instance_match_criteria="targeted"), dict(hold_end={"kind": "open"}), dict(tags={"team": "ml"})]
)
def test_notify_refuses_hold_settings(fields: dict[str, Any]) -> None:
    assert isinstance(validate_request(request(**fields)), list)


REQUEST_CASES = json.loads((Path(__file__).parent / "request_cases.json").read_text())
"""The validator's case table: documents of v2 Requests, each accepted whole or with a
Request skipped. Kept from the v1 table that Terraform shared; the v1-only rules (entries
that disagree, an unknown list) are there as the v2 Requests a v1 habit would write."""


@pytest.mark.parametrize("case", REQUEST_CASES)
def test_request_cases(case: str) -> None:
    fixture = REQUEST_CASES[case]
    config = Config.from_payload({"name": "alertx"}, fixture["requests"])
    assert bool(config.skipped_requests) == (fixture["verdict"] == "reject")
    if fixture["verdict"] == "accept":
        assert len(config.candidates) == len(fixture["requests"])


@pytest.mark.parametrize(
    "entry",
    [
        None,
        [],
        "bad",
        {"name": {}},
        request(candidates=[{**CANDIDATE, "instance_type": []}]),
        request(mode="hold", hold_end=[]),
        request(candidates=[{**CANDIDATE, "availability_zone_ids": [{}]}]),
        request(candidates=[None]),
        request(mode="hold", groups=["pool"], candidates=[{**CANDIDATE, "region": []}]),
        request(mode="hold", groups=["arn:aws:resource-groups:us-east-2:123456789012:group/pool"],
                candidates=[{**CANDIDATE, "region": {}}]),
        request(mode="hold", groups=[["pool"]], candidates=[CANDIDATE]),
    ],
)
def test_malformed_json_requests_never_stop_a_sibling(entry: Any) -> None:
    config = Config.from_payload({"name": "alertx"}, [entry, request(name="healthy")])
    assert [r.name for r in config.requests] == ["healthy/g5.xlarge@us-east-2"]
    assert config.skipped_requests[0].reasons


def test_an_empty_document_runs_no_request_and_skips_none() -> None:
    config = Config.from_payload({"name": "alertx"}, [])
    assert (config.requests, config.skipped_requests, config.recovery_only) == ((), (), False)


def test_an_unreadable_document_runs_recovery_only() -> None:
    config = Config.from_payload({"name": "alertx"}, None)
    assert (config.requests, config.recovery_only) == ((), True)
    assert not config.retires("removed/g5.xlarge@us-east-2")


def test_a_request_named_twice_is_skipped_once_and_never_retired() -> None:
    config = Config.from_payload({"name": "alertx"}, [request(), request(mode="hold"), request(name="other")])
    assert [c.name for c in config.candidates] == ["other"]
    (skipped,) = config.skipped_requests
    assert skipped.name == "training" and any("duplicated" in r for r in skipped.reasons)
    assert not config.retires("training/g5.xlarge@us-east-2")
    assert config.retires("removed/g5.xlarge@us-east-2")


def test_every_candidate_is_keyed_by_its_request_type_and_region_with_the_requests_settings() -> None:
    schedule = {"timezone": "UTC", "days": ["MON"], "slots": ["09:00-17:00"]}
    config = Config.from_payload({"name": "alertx"}, [request(
        mode="hold", hold_end={"kind": "duration", "hours": 2}, instance_match_criteria="targeted",
        search_schedule=schedule,
        candidates=[CANDIDATE, {**CANDIDATE, "instance_type": "g6.xlarge", "region": "us-west-2", "partial": True}],
    )])
    assert [(r.name, r.request_candidates, r.mode, r.hold_end.hours, r.instance_match_criteria, r.partial)
            for r in config.requests] == [
        ("training/g5.xlarge@us-east-2", "training", "hold", 2, "targeted", False),
        ("training/g6.xlarge@us-west-2", "training", "hold", 2, "targeted", True),
    ]
    assert all(r.search_schedule is not None and r.search_schedule.days == {"MON"} for r in config.requests)
    assert [(c.name, c.mode) for c in config.candidates] == [("training", "hold")]


def test_unrepresentable_duration_is_local_to_request() -> None:
    bad = request(name="bad", mode="hold", hold_end={"kind": "duration", "hours": 10**310})
    config = Config.from_payload({"name": "alertx"}, [bad, request(name="good")])
    assert [c.name for c in config.candidates] == ["good"]
    assert "hours" in config.skipped_requests[0].reasons[0]


@pytest.mark.parametrize(("fields", "reasons"), [
    ({"name": "bad name"}, ["name must be 1–64 letters, digits, underscores, dots or hyphens"]),
    ({"mode": "wrong"}, ["mode must be notify or hold"]),
    ({"search_schedule": []}, ["search_schedule: must be an object"]),
    ({"candidates": [{**CANDIDATE, "zzz": 1, "aaa": 2}]}, ["candidates[0].aaa: unknown field", "candidates[0].zzz: unknown field"]),
    ({"candidates": [{**CANDIDATE, "availability_zone_id": "use2-az1"}]}, ['candidates[0].availability_zone_id was renamed: use availability_zone_ids = ["use2-az1"]']),
])
def test_a_skipped_request_reports_actionable_reasons(fields: dict[str, Any], reasons: list[str]) -> None:
    entry = request(**fields)
    (skipped,) = Config.from_payload({"name": "alertx"}, [entry]).skipped_requests
    assert list(skipped.reasons) == [f"Request {entry['name']!r} {reason}" for reason in reasons]


@pytest.mark.parametrize(("hours", "accepted"), [(876000, True), (876001, False), (24 * 365 * 10000, False)])
def test_hold_duration_has_a_supported_maximum(hours: int, accepted: bool) -> None:
    result = validate_request(request(mode="hold", hold_end={"kind": "duration", "hours": hours}))
    assert isinstance(result, dict) == accepted


@pytest.mark.parametrize("payload", [{}, {"name": None}, {"name": "1gpu"}, {"name": "a_b"}, {"name": "a" * 33}])
def test_stack_name_is_required_and_valid(payload: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="name"):
        Config.from_payload(payload, [])


def test_a_candidate_that_grows_an_existing_reservation_is_refused() -> None:
    grows = request(mode="hold", candidates=[{**CANDIDATE, "grow_capacity_reservation_id": "cr-0123456789abcdef0"}])
    (skipped,) = Config.from_payload({"name": "alertx"}, [grows]).skipped_requests
    assert any("growing an existing reservation was removed in v2 (ADR 0011)" in r for r in skipped.reasons)


@pytest.mark.parametrize(("deadline", "accepted"), [
    ("2000-01-01T00:00:00Z", True),
    ("9999-12-31T00:00:00Z", True),
    ("1999-12-31T23:59:59Z", False),
    ("2000-01-01T00:30:00+01:00", False),  # 1999 in UTC
    ("9999-12-31T23:59:59-23:59", False),  # past datetime's range in UTC: OverflowError
    ("0001-01-01T00:00:00+23:59", False),
    ("2027-02-30T00:00:00Z", False),
])
def test_a_deadline_must_fall_in_the_years_2000_to_9999_in_utc(deadline: str, accepted: bool) -> None:
    result = validate_request(request(mode="hold", hold_end={"kind": "deadline", "deadline": deadline}))
    assert isinstance(result, dict) == accepted
    if not accepted:
        assert result in (
            ["Request 'training' hold_end.deadline must fall in the years 2000 to 9999, in UTC"],
            ["Request 'training' hold_end.deadline must be a valid calendar timestamp"],
        )


def schedule(**fields: Any) -> dict[str, Any]:
    return request(search_schedule={"timezone": "UTC", "days": ["MON"], "slots": ["09:00-10:00"], **fields})


def candidates(count: int) -> list[dict[str, Any]]:
    return [{**CANDIDATE, "instance_type": f"g{n}.xlarge"} for n in range(count)]


def zones(count: int) -> list[str]:
    return [f"use2-az{n}" for n in range(1, count + 1)]


WEEK = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]


@pytest.mark.parametrize(("at_limit", "past_limit", "reason"), [
    (schedule(timezone="A/" + "b" * 62), schedule(timezone="A/" + "b" * 63),
     "search_schedule.timezone must be an IANA time zone name of at most 64 characters"),
    (schedule(days=WEEK), schedule(days=["MON", "MON"]),
     "search_schedule.days must list distinct weekdays MON through SUN"),
    (schedule(slots=[f"{h:02}:00-{h:02}:30" for h in range(24)]), schedule(slots=["09:00-10:00"] * 25),
     "search_schedule.slots must list 1 to 24 HH:MM-HH:MM intervals with distinct endpoints"),
    (request(candidates=[{**CANDIDATE, "availability_zone_ids": zones(16)}]),
     request(candidates=[{**CANDIDATE, "availability_zone_ids": zones(17)}]),
     "candidates[0].availability_zone_ids must list 1 to 16 distinct AZ IDs in the Candidate region"),
    (request(candidates=candidates(20)), request(candidates=candidates(21)),
     "candidates must list 1 to 20 Candidates"),
    (request(candidates=[{**CANDIDATE, "instance_type": "g5." + "x" * 253}]),
     request(candidates=[{**CANDIDATE, "instance_type": "g5." + "x" * 254}]),
     "candidates[0].instance_type must be an EC2 instance type"),
])
def test_sizes_are_bounded(at_limit: dict[str, Any], past_limit: dict[str, Any], reason: str) -> None:
    assert validate_request(at_limit) == at_limit
    assert validate_request(past_limit) == [f"Request 'training' {reason}"]


def test_hold_tags_are_kept_as_written() -> None:
    tagged = request(mode="hold", tags={"team": "ml", "karpenter-pool": "gpu", "note": "", "a b+-._:/@": "x",
                                        "k#,;é中": "a=b, c d", "cost": "€42"})
    assert validate_request(tagged) == tagged


@pytest.mark.parametrize(
    "key",
    ["aws:cloudformation:stack-name", "AWS:x", "Aws:x", "alertx:stack", "alertx:", "ManagedBy",
     "managedby", "MANAGEDBY", "AlertX:stack", "ALERTX:x"],
)
def test_reserved_hold_tag_keys_are_refused_in_any_case(key: str) -> None:
    assert validate_request(request(mode="hold", tags={key: "AleRTX"})) == [
        f"Request 'training' tags: key {key!r} is reserved: aws:*, alertx:* and ManagedBy, in any case, "
        "belong to AWS and AleRTX"
    ]


@pytest.mark.parametrize("tags", [None, [], "team=ml", 1])
def test_hold_tags_must_be_a_map_even_when_null_or_empty_looking(tags: Any) -> None:
    assert validate_request(request(mode="hold", tags=tags)) == [
        "Request 'training' tags: must map tag keys to string values"
    ]


@pytest.mark.parametrize("tags", [None, {}, {"team": "ml"}])
def test_a_notify_request_with_tags_is_refused_even_null_or_empty(tags: Any) -> None:
    assert validate_request(request(tags=tags)) == ["Request 'training' Hold tags apply to hold Requests only"]


@pytest.mark.parametrize(
    ("tags", "reason"),
    [
        ({"": "v"}, "tags: keys must be 1–128 characters"),
        ({"k" * 129: "v"}, "tags: keys must be 1–128 characters"),
        ({"k": "v" * 257}, "tags: values must be at most 256 characters"),
        ({"a=b": "c"}, "tags: a key may not contain ="),
        ({" k": "v"}, "tags: keys and values may not start or end with whitespace"),
        ({"k\t": "v"}, "tags: keys and values may not start or end with whitespace"),
        ({"k": " v"}, "tags: keys and values may not start or end with whitespace"),
        ({"k": "v\n"}, "tags: keys and values may not start or end with whitespace"),
        ({f"k{n}": "v" for n in range(41)}, "tags: at most 40 tags"),
    ],
)
def test_hold_tags_are_bounded(tags: dict[str, str], reason: str) -> None:
    assert validate_request(request(mode="hold", tags=tags)) == [f"Request 'training' {reason}"]


def test_hold_tags_at_their_limits_are_kept() -> None:
    tags = {f"{n:02}" + "k" * 126: "v" * 256 for n in range(40)}
    assert validate_request(request(mode="hold", tags=tags)) == request(mode="hold", tags=tags)


@pytest.mark.parametrize("text", ['{"team": "\\ud800"}', '{"\\udfff": "ml"}', '{"team": "a\\ud800b"}'])
def test_hold_tags_with_a_lone_surrogate_are_refused(text: str) -> None:
    tags = json.loads(text)  # as a JSON document escapes it: not encodable as UTF-8
    assert validate_request(request(mode="hold", tags=tags)) == [
        "Request 'training' tags: keys and values must be valid Unicode (no lone surrogates)"
    ]


def test_hold_tags_keep_supplementary_characters() -> None:
    tags = json.loads('{"\\ud83d\\ude80": "\\ud834\\udd1e"}')  # a surrogate pair each: 🚀 and 𝄞
    assert tags == {"🚀": "𝄞"}
    assert validate_request(request(mode="hold", tags=tags)) == request(mode="hold", tags=tags)


def test_a_long_unknown_field_is_named_short() -> None:
    [reason] = validate_request(request(**{"k" * 100_000: 1}))
    assert reason == f"Request 'training' {'k' * 64}…: unknown field"


@pytest.mark.parametrize("level", ["request", "candidate", "stack"])
def test_management_tag_is_reserved_regardless_of_case(level: str) -> None:
    tags = {"mANagedBY": "other"}
    if level == "stack":
        with pytest.raises(ValueError, match="reserved"):
            Config.from_payload({"name": "lab", "extra_tags": {"aWs:test": "no"}}, [])
        return
    raw = request(mode="hold")
    (raw if level == "request" else raw["candidates"][0])["tags"] = tags
    errors = validate_request(raw)
    assert isinstance(errors, list) and "reserved" in str(errors)


@pytest.mark.parametrize(("request_keys", "copied_keys"), [(40, 1), (0, 41)])
def test_copied_tags_have_no_separate_40_key_limit(request_keys: int, copied_keys: int) -> None:
    raw = request(mode="hold", tags={f"r{i}": "v" for i in range(request_keys)})
    raw["candidates"][0]["tags"] = {f"c{i}": "v" for i in range(copied_keys)}
    assert validate_request(raw) == raw


def test_placement_group_name_allows_255_ascii_characters() -> None:
    prefix = "arn:aws:ec2:us-east-2:123456789012:placement-group/"
    raw = request()
    for name, valid in [("+" * 255, True), ("x" * 256, False), ("é", False)]:
        raw["candidates"][0]["placement_group_arn"] = prefix + name
        assert (validate_request(raw) == raw) is valid


def test_candidate_keeps_copied_tag_values_separate_from_request_tags() -> None:
    raw = request(mode="hold", tags={"team": "request"}, candidates=[CANDIDATE | {"tags": {"team": "copied"}}])
    config = Config.from_payload({"name": "lab"}, [raw])
    [candidate] = config.requests
    assert dict(candidate.hold_tags) == {"team": "request"}
    assert dict(candidate.copied_tags) == {"team": "copied"}
    from dataclasses import replace
    assert config.create_tags(replace(candidate, hold_tags=(("team", "edited"),)))["team"] == "edited"
    assert config.create_tags(candidate)["team"] == "request"


GROUP_ARN = "arn:aws:resource-groups:us-east-2:123456789012:group/gpu-pool"


def test_hold_groups_are_kept_as_written() -> None:
    grouped = request(mode="hold", groups=["gpu-pool", "team_a.b-c", GROUP_ARN.replace("gpu-pool", "other")])
    assert validate_request(grouped) == grouped


def test_hold_groups_at_their_limits_are_kept() -> None:
    groups = [f"{n}" + "g" * 299 for n in range(9)] + ["arn:aws:resource-groups:us-east-2:123456789012:group/" + "x" * 300]
    assert validate_request(request(mode="hold", groups=groups)) == request(mode="hold", groups=groups)


@pytest.mark.parametrize("groups", [None, [], ["gpu-pool"]])
def test_a_notify_request_with_groups_is_refused_even_null_or_empty(groups: Any) -> None:
    assert validate_request(request(groups=groups)) == [
        "Request 'training' Capacity Reservation groups apply to hold Requests only"
    ]


@pytest.mark.parametrize(
    ("groups", "reason"),
    [
        (None, "groups: must list 1 to 10 group names or ARNs"),
        ([], "groups: must list 1 to 10 group names or ARNs"),
        ("gpu-pool", "groups: must list 1 to 10 group names or ARNs"),
        ([f"g{n}" for n in range(11)], "groups: must list 1 to 10 group names or ARNs"),
        (["gpu-pool", "gpu-pool"], "groups: 'gpu-pool' is listed twice"),
        ([GROUP_ARN, GROUP_ARN], f"groups: {GROUP_ARN!r} is listed twice"),
        ([7], "groups: 7 is not a group name or ARN"),
        (["gpu pool"], "groups: 'gpu pool' is not a group name or ARN"),
        (["g" * 301], f"groups: {'g' * 64 + '…'!r} is not a group name or ARN"),
        (["AWS-pool"], "groups: 'AWS-pool' is not a group name or ARN"),
        (["aWs"], "groups: 'aWs' is not a group name or ARN"),
        (["arn:aws:resource-groups:us-east-2:1234:group/x"],
         "groups: 'arn:aws:resource-groups:us-east-2:1234:group/x' is not a group name or ARN"),
        (["arn:aws-us-gov:resource-groups:us-east-2:123456789012:group/x"],
         "groups: 'arn:aws-us-gov:resource-groups:us-east-2:123456789012:group/x' is not a group name or ARN"),
        (["arn:aws-cn:resource-groups:us-east-2:123456789012:group/x"],
         "groups: 'arn:aws-cn:resource-groups:us-east-2:123456789012:group/x' is not a group name or ARN"),
        (["arn:aws:ec2:us-east-2:123456789012:group/x"],
         "groups: 'arn:aws:ec2:us-east-2:123456789012:group/x' is not a group name or ARN"),
        ([GROUP_ARN.replace("us-east-2", "us-west-2")],
         f"groups: {GROUP_ARN.replace('us-east-2', 'us-west-2')!r} is in us-west-2, "
         "not in every Candidate's region"),
    ],
)
def test_hold_groups_are_checked(groups: Any, reason: str) -> None:
    assert validate_request(request(mode="hold", groups=groups)) == [f"Request 'training' {reason}"]


def test_a_group_arn_must_be_in_every_candidate_region() -> None:
    raw = request(mode="hold", groups=[GROUP_ARN], candidates=[CANDIDATE, {**CANDIDATE, "region": "us-west-2"}])
    assert validate_request(raw) == [
        f"Request 'training' groups: {GROUP_ARN!r} is in us-east-2, not in every Candidate's region"
    ]
    assert validate_request({**raw, "groups": ["gpu-pool"]}) == {**raw, "groups": ["gpu-pool"]}
