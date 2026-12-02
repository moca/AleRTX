"""Hold tags (GLOSSARY): a hold Request's own tags go on each Hold at its Create, and never
on a Notify Probe.

Seam: the Cycle on the emulator, read back as the reservations' tags and the EC2 calls made.
Catches tags missing from a Create, sent by a later CreateTags, let onto a Notify Probe,
overriding AleRTX's own tags, or lost on a replay or a partial Hold's growth. Misses whether
real EC2 and IAM accept them (terraform/tests asserts the policy; smoke covers live EC2).
"""

from __future__ import annotations

from typing import Any

import pytest

from harness import World, candidate_saves, hold_request, notify_request, request

TAGS = {"team": "ml", "karpenter.sh/pool": "gpu", "note": ""}


def tags_of(reservation: dict[str, Any]) -> dict[str, str]:
    return {t["Key"]: t["Value"] for t in reservation["Tags"]}


def own_tags(world: World, token: str) -> dict[str, str]:
    return {"ManagedBy": "AleRTX", "alertx:stack": world.name, "alertx:client-token": token}


def test_a_hold_carries_its_requests_tags_from_its_create(world: World) -> None:
    world.configure(requests=[request("train", "hold", [{"instance_type": "g5.xlarge", "instance_count": 1,
                                                         "availability_zone_ids": ["use1-az1"]}], tags=TAGS)])

    world.run_cycle()

    [hold] = world.reservations()
    [create] = world.ec2_calls_of("CreateCapacityReservation")
    assert hold["State"] == "active"
    assert tags_of(hold) == TAGS | own_tags(world, create.params["ClientToken"])
    assert world.ec2_calls_of("CreateTags") == []


def test_a_notify_probe_carries_only_alertxs_tags_beside_a_tagged_hold(world: World) -> None:
    world.configure(requests=[
        request("train", "hold", [{"instance_type": "g5.xlarge", "instance_count": 1,
                                   "availability_zone_ids": ["use1-az1"]}], tags=TAGS),
        notify_request("watch", "g4dn.xlarge", 1, "use1-az1"),
    ])

    world.run_cycle()

    probes = {r["InstanceType"]: r for r in world.reservations()}
    tokens = {c.params["InstanceType"]: c.params["ClientToken"] for c in world.ec2_calls_of("CreateCapacityReservation")}
    assert probes["g4dn.xlarge"]["State"] == "cancelled"
    assert tags_of(probes["g4dn.xlarge"]) == own_tags(world, tokens["g4dn.xlarge"])
    assert tags_of(probes["g5.xlarge"]) == TAGS | own_tags(world, tokens["g5.xlarge"])


def test_extra_tags_and_request_tags_merge_with_the_request_winning(world: World) -> None:
    world.configure(
        requests=[request("train", "hold", [{"instance_type": "g5.xlarge", "instance_count": 1,
                                             "availability_zone_ids": ["use1-az1"]}],
                          tags={"Project": "train", "team": "ml"})],
        extra_tags={"Project": "llm", "CostCenter": "42"},
    )

    world.run_cycle()

    [hold] = world.reservations()
    [create] = world.ec2_calls_of("CreateCapacityReservation")
    assert tags_of(hold) == {"Project": "train", "team": "ml", "CostCenter": "42"} | own_tags(
        world, create.params["ClientToken"])


def test_a_partial_hold_keeps_its_tags_as_it_grows(world: World, holds_in_use: None) -> None:
    world.configure(requests=[hold_request("train", "g4dn.xlarge", 4, "use1-az1", partial=True, tags=TAGS)])
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", count=4, cycles=[0])

    world.run_cycle()  # holds 2 of 4
    world.run_cycle()  # grows to 4

    assert [a.kind for a in world.alerts()] == ["hold", "hold_grown"]
    [hold] = world.reservations()
    assert hold["TotalInstanceCount"] == 4 and world.ec2_calls_of("ModifyCapacityReservation")
    [_, create] = world.ec2_calls_of("CreateCapacityReservation")  # 4 not free, then 2 held
    assert tags_of(hold) == TAGS | own_tags(world, create.params["ClientToken"])
    assert world.ec2_calls_of("CreateTags") == []


def test_a_replayed_create_sends_the_hold_tags_it_was_first_sent_with(world: World) -> None:
    candidate = {"instance_type": "g5.xlarge", "instance_count": 1, "availability_zone_ids": ["use1-az1"]}
    world.configure(requests=[request("train", "hold", [candidate], tags={"team": "old"})])
    world.faults.error("PutItem", "InternalError", cycles=[0], when=candidate_saves)
    assert world.run_cycle()["transient_requests"]
    world.configure(requests=[request("train", "hold", [candidate], tags={"team": "new"})])

    world.run_cycle()

    [hold] = world.reservations()
    first, replay = world.ec2_calls_of("CreateCapacityReservation")
    assert replay.params == first.params
    assert hold["State"] == "active" and tags_of(hold)["team"] == "old"


EXTRA = {f"cost{n}": "x" for n in range(10)}
"""The stack's extra_tags: with AleRTX's own 3, 13 of a reservation's 50 tags."""


def numbered(count: int, prefix: str = "t") -> dict[str, str]:
    return {f"{prefix}{n}": "v" for n in range(count)}


def test_a_hold_of_exactly_50_distinct_tags_is_created(world: World) -> None:
    overlapping = numbered(37) | {"cost0": "mine", "cost1": "mine"}  # a key on two levels counts once
    world.configure(requests=[hold_request("train", "g5.xlarge", 1, "use1-az1", tags=overlapping)], extra_tags=EXTRA)

    world.run_cycle()

    [hold] = world.reservations()
    assert len(tags_of(hold)) == 50 and tags_of(hold)["cost0"] == "mine"
    stored = world.stored_request("train")
    assert "hold" in stored and "last_error" not in stored


def test_a_hold_over_50_distinct_tags_sends_no_create_and_says_why(world: World) -> None:
    world.configure(requests=[hold_request("train", "g5.xlarge", 1, "use1-az1", tags=numbered(38))], extra_tags=EXTRA)

    world.run_cycle()
    world.run_cycle()

    assert world.ec2_calls_of("CreateCapacityReservation") == []
    assert world.stored_request("train")["last_error"] == (
        "Request 'train' Candidate g5.xlarge in us-east-1 would carry 51 tags; EC2 allows 50 "
        "(AleRTX's own 3, the stack's extra_tags and the Request's tags, each key once)"
    )


def test_a_hand_written_request_with_a_reserved_tag_key_is_skipped_and_never_created(
    world: World, capsys: Any
) -> None:
    import json

    candidate = {"instance_type": "g5.xlarge", "instance_count": 1, "availability_zone_ids": ["use1-az1"]}
    world.configure(requests=[])
    world.write_document({"requests": [  # as by hand: no CLI or settings Lambda check
        request("train", "hold", [candidate], tags={"Alertx:Stack": "other"}),
        request("ok", "hold", [candidate | {"instance_type": "g6.xlarge"}], tags={"team": "ml"}),
    ]})

    world.run_cycle()

    skipped = [json.loads(line)["skipped_request"] for line in capsys.readouterr().out.splitlines()
               if line.startswith('{"skipped_request"')]
    assert skipped == [{"request": "train", "reasons": [
        "Request 'train' tags: key 'Alertx:Stack' is reserved: "
        "aws:*, alertx:* and ManagedBy, in any case, belong to AWS and AleRTX",
    ]}]
    assert [c.params["InstanceType"] for c in world.ec2_calls_of("CreateCapacityReservation")] == ["g6.xlarge"]


def test_a_notify_probe_with_47_stack_tags_is_created_with_50(world: World) -> None:
    world.configure(requests=[notify_request("watch", "g4dn.xlarge", 1, "use1-az1")], extra_tags=numbered(47, "s"))

    world.run_cycle()

    [create] = world.ec2_calls_of("CreateCapacityReservation")
    assert len(create.params["TagSpecifications"][0]["Tags"]) == 50
    assert "last_error" not in world.stored_request("watch")


def test_notify_copied_tags_fit_alongside_47_stack_keys(world: World) -> None:
    watch = request("watch", "notify", [{"instance_type": "g4dn.xlarge", "instance_count": 1,
                                         "availability_zone_ids": ["use1-az1"], "tags": {"team": "copied"}}])
    world.configure(requests=[watch], extra_tags=numbered(47, "s"))
    world.run_cycle()
    [probe] = world.reservations()
    assert len(tags_of(probe)) == 50
    assert "team" not in tags_of(probe)


def test_a_notify_probe_over_50_tags_sends_no_create_and_says_why(world: World, monkeypatch: Any) -> None:
    from alertx import config

    # The payload check refuses 48 stack keys (below): past it, the Create's own guard holds.
    monkeypatch.setattr(config, "stack_tag_errors", lambda _: [])
    world.configure(requests=[notify_request("watch", "g4dn.xlarge", 1, "use1-az1")], extra_tags=numbered(48, "s"))

    world.run_cycle()
    world.run_cycle()

    assert world.ec2_calls_of("CreateCapacityReservation") == []
    assert world.stored_request("watch")["last_error"] == (
        "Request 'watch' Candidate g4dn.xlarge in us-east-1 would carry 51 tags; EC2 allows 50 "
        "(AleRTX's own 3, the stack's extra_tags and the Request's tags, each key once)"
    )


def test_a_saved_create_over_50_tags_is_never_resent_and_says_why(world: World) -> None:
    from alertx import engine

    # A review's reproduction: a Create saved over budget (as before the fresh-intent check),
    # kept across a failed state write, then the stack tags removed and the check restored.
    held = hold_request("train", "g5.xlarge", 1, "use1-az1", tags=numbered(40))
    world.configure(requests=[held], extra_tags=numbered(8, "s"))
    patched = pytest.MonkeyPatch()
    patched.setattr(engine, "tag_budget_error", lambda *_: None)
    world.faults.error("PutItem", "InternalError", cycles=[0], when=candidate_saves)
    assert world.run_cycle()["transient_requests"]
    assert "probe_intent" in world.stored_request("train")
    patched.undo()
    world.configure(requests=[held])
    sent = len(world.ec2_calls_of("CreateCapacityReservation"))

    world.run_cycle()

    assert len(world.ec2_calls_of("CreateCapacityReservation")) == sent
    stored = world.stored_request("train")
    assert "probe_intent" not in stored
    assert stored["last_error"] == (
        "Request 'train' Candidate g5.xlarge in us-east-1 would carry 51 tags; EC2 allows 50 "
        "(AleRTX's own 3, the stack's extra_tags and the Request's tags, each key once); "
        "its saved Create was not resent"
    )

    world.run_cycle()  # probes afresh, as configured now

    [*_, fresh] = world.ec2_calls_of("CreateCapacityReservation")
    assert len(fresh.params["TagSpecifications"][0]["Tags"]) == 43
    assert world.stored_request("train")["hold"]


def test_a_saved_create_over_50_tags_is_never_resent_and_says_why_with_copied_tags(world: World) -> None:
    from alertx import engine

    # A review's reproduction: a Create saved over budget (as before the fresh-intent check),
    # kept across a failed state write, then the stack tags removed and the check restored.
    held = request("train", "hold", [{"instance_type": "g5.xlarge", "instance_count": 1,
                                      "availability_zone_ids": ["use1-az1"], "tags": {"copied": "gpu"}}],
                   tags=numbered(39))
    world.configure(requests=[held], extra_tags=numbered(8, "s"))
    candidate_key = "train/g5.xlarge@us-east-1"
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(engine, "tag_budget_error", lambda *_: None)
        world.faults.error("PutItem", "InternalError", cycles=[0], when=candidate_saves)
        assert world.run_cycle()["transient_requests"]
        assert "probe_intent" in world.stored_request(candidate_key)
    world.configure(requests=[held])
    sent = len(world.ec2_calls_of("CreateCapacityReservation"))

    world.run_cycle()

    assert len(world.ec2_calls_of("CreateCapacityReservation")) == sent
    stored = world.stored_request(candidate_key)
    [alert] = world.alerts()
    assert "its saved Create was not resent" in alert.message
    assert "probe_intent" not in stored
    assert stored["last_error"] == (
        "Request 'train' Candidate g5.xlarge in us-east-1 would carry 51 tags; EC2 allows 50 "
        "(AleRTX's own 3, the stack's extra_tags and the Candidate and Request tags, each key once); "
        "its saved Create was not resent"
    )

    world.run_cycle()  # probes afresh, as configured now

    [*_, fresh] = world.ec2_calls_of("CreateCapacityReservation")
    assert len(fresh.params["TagSpecifications"][0]["Tags"]) == 43
    assert world.stored_request(candidate_key)["hold"]


@pytest.mark.parametrize(
    ("extra_tags", "reason"),
    [
        ({"a=b": "gpu"}, "extra_tags: a key may not contain ="),
        ({"team": " gpu "}, "extra_tags: keys and values may not start or end with whitespace"),
        ({"team": "\ud800"}, "extra_tags: keys and values must be valid Unicode (no lone surrogates)"),
        ({"team": 1}, "extra_tags: must map tag keys to string values"),
        (numbered(48, "s"), "extra_tags: at most 47 keys"),
    ],
)
def test_a_cycle_payload_with_invalid_stack_tags_sends_no_create(
    world: World, extra_tags: dict[str, Any], reason: str
) -> None:
    world.configure(requests=[notify_request("watch", "g4dn.xlarge", 1, "use1-az1")])
    world.payload["extra_tags"] = extra_tags  # as a hand-edited Scheduler target input

    with pytest.raises(ValueError) as refused:
        world.run_cycle()

    assert reason in str(refused.value)
    assert world.ec2_calls_of("CreateCapacityReservation") == []


def test_a_cycle_payload_keeps_equals_in_a_stack_tag_value(world: World) -> None:
    world.configure(requests=[notify_request("watch", "g4dn.xlarge", 1, "use1-az1")], extra_tags={"sel": "a=b"})

    world.run_cycle()

    [create] = world.ec2_calls_of("CreateCapacityReservation")
    assert {"Key": "sel", "Value": "a=b"} in create.params["TagSpecifications"][0]["Tags"]


def test_expired_candidate_drops_oversized_saved_create_without_tag_alert(world: World) -> None:
    from alertx import engine
    from harness import deadline

    held = hold_request("train", "g5.xlarge", 1, "use1-az1", tags=numbered(40))
    world.configure(requests=[held], extra_tags=numbered(8, "s"))
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(engine, "tag_budget_error", lambda *_: None)
        world.faults.error("PutItem", "InternalError", cycles=[0], when=candidate_saves)
        assert world.run_cycle()["transient_requests"]
    sent = world.probe_attempts
    held["hold_end"] = deadline(world.now)
    world.configure(requests=[held])
    world.run_cycle()
    world.run_cycle()
    assert [alert.kind for alert in world.alerts()] == ["deadline_passed"]
    assert world.probe_attempts == sent
    assert "probe_intent" not in world.stored_request("train")
