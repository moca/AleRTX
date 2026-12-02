"""Interactive Request assessment using facts returned by the settings Lambda."""

import re
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from enum import Enum
from functools import cache
from typing import Any

import click
from botocore.exceptions import BotoCoreError, ClientError

from alertx.validation import (
    MAX_ZONE_IDS,
    check_groups,
    check_hold_tags,
    settings_errors,
    valid_name,
    validate_request,
    zone_errors,
)

from .fields import (
    candidate,
    copy_reference,
    hold_end,
    hold_end_text,
    instance_count,
    instance_type,
    set_schedule,
    tag,
    tags_text,
    zone_ids,
)


def amount(n: int, unit: str) -> str:
    return f"{n} {unit}{'' if n == 1 else 's'}"


def totals(facts: dict[str, Any], count: int) -> str:
    parts = []
    gpu = facts.get("GpuInfo", {})
    devices = gpu.get("Gpus", [])
    if devices:
        if any(d.get("GpuPartitionSize", 1) < 1 for d in devices):
            partitions = sum(d.get("LogicalGpuCount", d["Count"]) for d in devices)
            physical = sum(d.get("LogicalGpuCount", d["Count"]) * d.get("GpuPartitionSize", 1) for d in devices)
            physical_total = f"{count * physical:.1f}".removesuffix(".0")
            parts.append(f"{amount(count * partitions, 'GPU partition')} ({physical_total} physical GPUs)")
        else:
            parts.append(amount(count * sum(d["Count"] for d in devices), "GPU"))
        memory = f"{count * gpu['TotalGpuMemoryInMiB'] / 1024:.1f}".removesuffix(".0")
        parts.append(f"{memory} GiB GPU memory")
    neurons = facts.get("NeuronInfo", {}).get("NeuronDevices") or facts.get("InferenceAcceleratorInfo", {}).get(
        "Accelerators", []
    )
    for device in neurons:
        parts.append(amount(count * device["Count"], f"{device['Name']} chip"))
    if fpgas := facts.get("FpgaInfo", {}).get("Fpgas"):
        parts.append(amount(count * sum(d["Count"] for d in fpgas), "FPGA"))
    parts.append(amount(count * facts["VCpuInfo"]["DefaultVCpus"], "vCPU"))
    return ", ".join(parts)


def interactive() -> bool:
    return sys.stdin.isatty()


Increases = dict[tuple[str, str], int]
"""Quota increases to offer once the Request passes: the desired vCPUs, by (region, quota code)."""


def assess(session: Any, item: dict[str, Any], reading: dict[str, Any], offer: Increases | None) -> None:
    """Report ``item``'s quota as read; a shortfall's increase goes into ``offer``, if given, to
    be offered only once the whole Request passes (offer_increases), never filed here."""
    kind, region = item["instance_type"], item["region"]
    if not re.match(r"gr?[0-9]", kind):
        click.echo("Non-G instance type. AleRTX primarily watches G-family GPUs.")
        if re.match(r"p[0-9]", kind):
            click.echo("Consider EC2 Capacity Blocks for P-family instances.")
    facts = reading["facts"]
    if "on-demand" not in facts.get("SupportedUsageClasses", ["on-demand"]):
        raise click.UsageError(f"{kind} has no On-Demand capacity to reserve.")
    need = item["instance_count"] * facts["VCpuInfo"]["DefaultVCpus"]
    if not reading["quota"]:
        click.echo(f"No Running On-Demand vCPU quota covers {kind}.")
        return
    quota = reading["quota"][0]
    if "error" in quota:
        click.echo(f"Quota not checked in {region}: {quota['error']}")
        return
    code, value, free = quota["code"], quota["value"], quota["free"]
    if "running" in quota:
        click.echo(
            f"Family usage: {quota['running']} running On-Demand vCPUs outside reservations, {quota['reserved']} reserved vCPUs."
        )
    click.echo(f"Quota {code} in {region}: {value} vCPUs, {free} free, {need} needed.")
    if need > free:
        desired = value + need - free
        click.echo(f"Short by {need - free} vCPUs. " f"Increase {code} from {value} to {desired} vCPUs.")
        if offer is not None:
            offer[region, code] = max(desired, offer.get((region, code), 0))


def offer_increases(session: Any, increases: Increases) -> None:
    """Offer to file each increase: only for a Request that passed every check, so nothing is
    filed for one that is then refused."""
    for (region, code), desired in increases.items():
        if len(increases) > 1:
            click.echo(f"Increase {code} in {region} to {desired} vCPUs.")
        if click.prompt("File this quota increase? Type yes to file", default="no") == "yes":
            try:
                session.client("service-quotas", region_name=region).request_service_quota_increase(
                    ServiceCode="ec2", QuotaCode=code, DesiredValue=desired
                )
            except (BotoCoreError, ClientError) as exc:
                click.echo(f"Could not file the quota increase: {exc}", err=True)
            else:
                click.echo("Filed quota increase.")


def schedule_text(value: Any) -> str:
    return f"{','.join(value['days'])} {','.join(value['slots'])} {value['timezone']}" if value else "continuous"


DEADLINE_EXAMPLE = f"{datetime.now(UTC).year + 1}-01-31T18:00:00Z"
"""A Hold end deadline to show: always in the future, as the guided question requires."""
PARTIAL_FEWER = "If AWS has fewer instances than you asked for, AleRTX"


class Question(Enum):
    NAME = (
        "name", "Request name",
        "A name for this Request, for example training: 1 to 64 letters, digits, underscores, dots or hyphens.",
    )
    MODE = (
        "mode", "Mode",
        "notify: AleRTX emails you an Alert when it finds capacity, "
        "but a repeat find after the Cooldown sends no new email. "
        "hold: AleRTX also keeps the capacity for you as a Hold, which you pay for.",
    )
    END = (
        "ends", "Hold end",
        "When the Hold ends. Type a duration (for example 8h), "
        f"a future date and time with Z or an offset (for example {DEADLINE_EXAMPLE}), or open.\n"
        "AWS bills until the reservation ends: a timed Hold can bill up to about one hour after this time. "
        "open bills until you run alertx release and the cancel succeeds.",
    )
    MATCH = (
        "matching", "Instance matching",
        "open: a launch uses the Hold if its type, platform, AZ and tenancy match "
        "and its reservation preference allows open reservations. "
        "If the Hold is in a cluster placement group, the launch must be in it too.\n"
        "targeted: only a launch that names the Hold or its group.",
    )
    ADD_TAGS = (
        "tags", "Add tags to each Hold?",
        "Your workloads (for example Karpenter or EKS Auto Mode) can select a Hold by these tags. "
        "Example: workload=training",
    )
    KEEP_TAGS = "tags", "Keep these Hold tags?", "No: you enter the Hold tags again, one per prompt."
    TAGS = (
        "tags", "Hold tag (k=v; blank to finish)",
        "A tag on each Hold, as key=value, for example workload=training. Your workloads select on these.",
    )
    KEEP_GROUPS = (
        "groups", "Keep these Capacity Reservation groups?", "No: you enter the groups again, one per prompt."
    )
    GROUPS = (
        "groups", "Capacity Reservation group name or ARN each Hold joins (blank to finish)",
        "A Capacity Reservation group that each Hold joins, by name or ARN, for example gpu-training. "
        "It must exist in the region of each Candidate.",
    )
    SCHEDULE = (
        "search_schedule", "Search schedule",
        "When AleRTX may search: days, times and an IANA time zone, for example MON-FRI 09:00-18:00 Europe/Paris. "
        "Type continuous to search all the time.",
    )
    LIKE = (
        "like", "Copy a reservation you own? (blank for none)",
        {"notify": "Copy the type, platform, AZ, tenancy and placement group of a reservation you own, listed above. "
                   "Leave blank for none.",
         "hold": "Copy the type, platform, AZ, tenancy, placement group and user tags of a reservation you own, "
                 "listed above. Leave blank for none."},
    )
    PLATFORM = "platform", "Platform", "The EC2 platform of the instances, for example Linux/UNIX or Windows."
    TENANCY = "tenancy", "Tenancy", "default (shared hardware) or dedicated."
    GROUP = (
        "placement_group_arn", "Placement group ARN (- for none)",
        "A placement group for the reservation, for example "
        "arn:aws:ec2:us-east-1:123456789012:placement-group/my-cluster. Type - for none.",
    )
    ADD_COPIED_TAGS = (
        "candidate.tags", "Add tags to this Candidate's Holds?",
        "Tags for the Holds of this Candidate only, beside the Hold tags of the Request. Example: project=training",
    )
    KEEP_COPIED_TAGS = (
        "candidate.tags", "Keep these copied tags?",
        "These are the tags on the Holds of this Candidate. No: you enter them again, one per prompt.",
    )
    COPIED_TAGS = (
        "candidate.tags", "Copied tag (k=v; blank to finish)",
        "A tag on the Holds of this Candidate, as key=value, for example project=training.",
    )
    TYPE = "candidate.type", "Instance type", "The EC2 instance type, for example g6e.xlarge."
    COUNT = "candidate.count", "Instance count", "How many instances, for example 1."
    REGION = "candidate.region", "Region", "The AWS region to search, for example us-east-1."
    SPECIFIC = (
        "candidate.az_ids", "Do you need a specific AZ?",
        "An AZ ID names the same Availability Zone in every account, for example use1-az1. "
        "No: AleRTX tries every AZ ID that offers the type.",
    )
    ZONES = (
        "candidate.az_ids", "AZ IDs, comma-separated",
        "One or more AZ IDs from the list above, in the order to try, for example use1-az1,use1-az4.",
    )
    PARTIAL = (
        "candidate.partial", "Accept partial capacity for this Candidate?",
        {"notify": f"{PARTIAL_FEWER} tries halved counts down to 1, and its Alert says how many it found.",
         "hold": f"{PARTIAL_FEWER} holds a halved count, down to 1, and may grow it on later Cycles."},
    )
    ANOTHER = (
        "candidates", "Add another Candidate?",
        "A Candidate is another way to meet the same need: another type, count or region. "
        "AleRTX tries them in order.",
    )

    def __init__(self, field: str, label: str, help: str | dict[str, str]) -> None:
        self.field = field
        self.label = label
        self.help = help  # printed once, above the first prompt; by mode where that matters

    def explain(self, shown: set["Question"], mode: str | None = None) -> None:
        """Print the help line, unless ``shown`` already holds this Question."""
        if self not in shown:
            shown.add(self)
            click.echo(self.help[mode or "notify"] if isinstance(self.help, dict) else self.help)

    def prompt(self, shown: set["Question"], **options: Any) -> Any:
        self.explain(shown)
        return click.prompt(self.label, **options)

    def confirm(self, shown: set["Question"], **options: Any) -> bool:
        self.explain(shown)
        return click.confirm(self.label, **options)


def tag_answers(old: dict[str, str] | None, shown: set[Question], *, copied: bool = False) -> dict[str, str]:
    question = Question.COPIED_TAGS if copied else Question.TAGS
    keep = Question.KEEP_COPIED_TAGS if copied else Question.KEEP_TAGS
    add = Question.ADD_COPIED_TAGS if copied else Question.ADD_TAGS
    label = "Copied tag" if copied else "Hold tag"
    if old:
        click.echo(f"{label}s: {tags_text(old)}")
        if keep.confirm(shown, default=True):
            return old
    elif not add.confirm(shown, default=False):
        return {}
    else:
        shown.add(question)  # the add question explained them
    tags: dict[str, str] = {}
    while text := question.prompt(shown, default="", show_default=False):
        try:
            key, value = tag(text, label)
            if key in tags:
                raise click.BadParameter(f"{key!r} is given twice", param_hint=label)
            if errors := check_hold_tags({key: value}):
                raise click.BadParameter(", ".join(errors))
        except click.BadParameter as exc:
            click.echo(f"Error: {exc.format_message()}", err=True)
            continue
        tags[key] = value
    return tags


def group_answers(old: list[str] | None, shown: set[Question]) -> list[str]:
    """A hold Request's Capacity Reservation groups, one per prompt; or ``old``, kept."""
    if old:
        click.echo(f"Capacity Reservation groups: {', '.join(old)}")
        if Question.KEEP_GROUPS.confirm(shown, default=True):
            return old
    groups: list[str] = []
    while text := Question.GROUPS.prompt(shown, default="", show_default=False):
        if text in groups:
            click.echo(f"Error: {text!r} is given twice", err=True)
        elif errors := check_groups([*groups, text]):
            click.echo(f"Error: {', '.join(errors)}", err=True)
        else:
            groups.append(text)
    return groups


def reference_questions(
    item: dict[str, Any], before: dict[str, Any], extra: dict[str, Any], shown: set[Question], mode: str
) -> dict[str, Any]:
    """Review the reference snapshot, applying answers only to this attempt. Notify Probes carry
    no copied tags, so a notify Request keeps the snapshot's tags unasked."""
    copied = before | item
    if extra.get("like") and "placement_group_arn" not in item:
        copied.pop("placement_group_arn", None)
    for question in (Question.TYPE, Question.PLATFORM, Question.TENANCY, Question.GROUP, Question.COPIED_TAGS):
        key = "instance_type" if question is Question.TYPE else question.field.removeprefix("candidate.")
        if key in extra:
            continue
        default = copied.get(key, "")
        if question is Question.COPIED_TAGS:
            if mode == "hold":
                copied[key] = tag_answers(default or {}, shown, copied=True)
        else:
            value = question.prompt(shown, default=default)
            if value and not (question is Question.GROUP and value == "-"):
                copied[key] = value
            else:
                copied.pop(key, None)
    return copied


def collect(
    session: Any,
    stack: Any,
    alias: str,
    entries: list[Any],
    values: dict[str, Any],
    original: dict[str, Any] | None = None,
    *,
    invoke: Callable[..., dict[str, Any]],
    increases: Increases | None = None,
) -> dict[str, Any]:
    """The Request the answers make. Each Candidate's quota is assessed read-only; a shortfall's
    increase goes into ``increases``, for the caller to offer once the Request passes."""

    taken = {r["name"] for r in entries if isinstance(r, dict) and isinstance(r.get("name"), str)}
    entries = [r for r in entries if isinstance(validate_request(r), dict)]
    old = original or {}
    shown: set[Question] = set()  # each help line is printed once, above the first prompt

    def ask(
        question: Question, default: Any, choices: list[str] | None = None, convert: Callable[[str], Any] | None = None
    ) -> Any:
        if (value := values.get(question.field)) is not None:
            return convert(value) if convert else value
        return question.prompt(shown, default=default, type=click.Choice(choices) if choices else None, value_proc=convert)

    def name_answer(text: str) -> str:
        if not valid_name(text):
            raise click.BadParameter("Use 1–64 letters, digits, underscores, dots or hyphens.")
        if text in taken and original is None:
            raise click.BadParameter("This Request name is already taken.")
        return text

    default_name = next(f"request-{n}" for n in range(1, len(taken) + 2) if f"request-{n}" not in taken)
    name = ask(Question.NAME, old.get("name", default_name), convert=name_answer)
    mode = ask(Question.MODE, old.get("mode", "notify"), ["notify", "hold"])
    raw: dict[str, Any] = old | dict(name=name, mode=mode, candidates=[])
    partial = values.get("partial")
    if mode == "hold":
        # An edited Hold keeps its end (omitted is open) as the default; a new Hold has none,
        # since open bills until it is released.
        end_text = hold_end_text(old.get("hold_end") or {}) if old.get("mode") == "hold" else None

        def future_end(text: str) -> dict[str, Any]:
            end = hold_end(text)
            if errors := settings_errors({"hold_end": end}):
                raise click.BadParameter(", ".join(errors))
            if end["kind"] == "deadline" and datetime.fromisoformat(end["deadline"]) <= datetime.now(UTC):
                raise click.BadParameter("Choose a future Hold deadline.")
            return end

        raw["hold_end"] = ask(Question.END, end_text, convert=future_end)
        click.echo(
            "AleRTX keeps tracking a Hold after you remove its Request. "
            "An open-ended Hold lasts until you release it with `alertx release`."
        )
        raw["instance_match_criteria"] = ask(
            Question.MATCH, old.get("instance_match_criteria") or "open", ["open", "targeted"]
        )
        given = values.get("tags")
        if given is None:
            given = tag_answers(old.get("tags"), shown)
        raw["tags"] = given
        if not raw["tags"]:
            raw.pop("tags")
        chosen = values.get("groups")
        if chosen is None:
            chosen = group_answers(old.get("groups"), shown)
        raw["groups"] = chosen
        if not raw["groups"]:
            raw.pop("groups")
    elif values.get("ends") or values.get("matching") or values.get("tags") or values.get("groups"):
        raise click.UsageError("--ends, --matching, --tag and --group require hold mode.")
    else:
        click.echo("Notify mode has no per-Request tags: its Probes carry only the stack's extra tags and AleRTX's own.")
        raw.pop("hold_end", None)
        raw.pop("instance_match_criteria", None)
        raw.pop("tags", None)
        raw.pop("groups", None)
    previous = old if original is not None or not entries else entries[-1]

    def schedule_answer(text: str) -> str:
        set_schedule(raw, text)
        if errors := settings_errors(raw) or zone_errors(raw):
            raise click.BadParameter(", ".join(errors))
        return text

    ask(Question.SCHEDULE, schedule_text(previous.get("search_schedule")), convert=schedule_answer)

    lookup = lookup_for(session, stack, alias, invoke)
    def read(**fields: Any) -> dict[str, Any]:
        return invoke(session, stack, alias, "lookup", **fields)

    def confirm_matching(like: str, match: str) -> bool:
        return click.confirm(f"{like} uses {match} matching; use {match} for this Request?", default=False)

    def choose_reference(region: str, kind: str | None = None) -> str:
        fields = {"instance_type": kind} if kind else {}
        ids = read(region=region, references=True, **fields).get("references", [])
        if not ids:
            return ""
        click.echo(f"{region}: {', '.join(ids)}")
        Question.LIKE.explain(shown, mode)
        return str(Question.LIKE.prompt(shown, default="", show_default=False, type=click.Choice(["", *ids])))

    options = values.get("candidates") or ()
    existing = old.get("candidates", [])
    # The last explicit partial answer, not the previous Candidate's saved value: the default
    # for a later new Candidate, so a one-instance Candidate in between does not reset it.
    last_partial_answer = False
    while True:
        index = len(raw["candidates"])
        before = existing[index] if index < len(existing) else {}
        supplied = bool(options)
        defaults = before.copy()
        flags = values.get("reference_options", {}).get(index + 1, {})
        regional_offer = not supplied and not before and not flags.get("like")
        initial_like = choose_reference(stack.region) if regional_offer else ""
        while True:
            extra = dict(flags)
            if initial_like:
                extra["like"] = initial_like
            if supplied:
                item = candidate(options[index], bool(partial))
            else:
                kind = defaults.get("instance_type", "") if extra.get("like") or before.get("like") else Question.TYPE.prompt(
                    shown, default=defaults.get("instance_type", "g4dn.xlarge"), value_proc=instance_type
                )
                count = Question.COUNT.prompt(shown, default=str(defaults.get("instance_count", 1)), value_proc=instance_count)
                region = Question.REGION.prompt(shown, default=defaults.get("region", stack.region))
                item = dict(instance_type=kind, instance_count=count, region=region, partial=bool(partial))
            try:
                if not extra.get("like") and not before.get("like") and (not regional_offer or item["region"] != stack.region):
                    if selected := choose_reference(item["region"], item["instance_type"]):
                        extra["like"] = selected
                copy_reference(raw, item, extra, read, confirm_matching=confirm_matching)
                if item.get("like") or before.get("like"):
                    item = reference_questions(item, before, extra, shown, mode)
                reading = lookup(item["instance_type"], item["region"])
                assess(session, item, reading, offer=increases)
                if index == 0:
                    frequency, cooldown = reading["frequency"], reading["cooldown"]
                break
            except click.ClickException as exc:
                click.echo(exc.format_message(), err=True)
                if flags.get("like"):
                    raise
                initial_like = ""
                defaults = item
                supplied = False
        def offered_ids(text: str) -> list[str]:
            picks = zone_ids(text, "AZ IDs")
            if len(picks) > MAX_ZONE_IDS or len(set(picks)) != len(picks):
                raise click.BadParameter(f"Choose up to {MAX_ZONE_IDS} distinct AZ IDs.")
            if set(picks) - reading["zones"].keys():
                raise click.BadParameter("Choose an AZ ID from the offerings shown.")
            return picks

        zones = item.get("availability_zone_ids", before.get("availability_zone_ids") or [])
        if supplied and not item.get("like"):
            choose_zones = False
            if zones:
                try:
                    offered_ids(",".join(zones))
                except click.BadParameter as exc:
                    click.echo(exc.format_message(), err=True)
                    choose_zones = True
        else:
            choose_zones = Question.SPECIFIC.confirm(shown, default=bool(zones))
        if not choose_zones and (not supplied or item.get("like")):
            item.pop("availability_zone_ids", None)
        if choose_zones:
            click.echo(", ".join(f"{z} ({n})" for z, n in reading["zones"].items()))
            item["availability_zone_ids"] = Question.ZONES.prompt(shown, default=",".join(zones) or None, value_proc=offered_ids)
        if not supplied and values.get("partial") is None:
            # One instance is all or nothing whatever partial says: ask only when it can matter.
            # An edit keeps a one-instance Candidate's stored value, since nobody was asked.
            if item["instance_count"] > 1:
                Question.PARTIAL.explain(shown, mode)
                last_partial_answer = item["partial"] = Question.PARTIAL.confirm(
                    shown, default=before.get("partial", last_partial_answer)
                )
            else:
                item["partial"] = bool(before.get("partial", False))
        description = totals(reading["facts"], item["instance_count"])
        click.echo(f"Candidate {index+1}: {description}")
        retained = {} if item.get("like") else before.copy()
        retained.pop("availability_zone_ids", None)
        if item.get("like"):
            retained.pop("placement_group_arn", None)
        raw["candidates"].append(retained | item)
        if options:
            if index + 1 == len(options):
                break
        elif not Question.ANOTHER.confirm(shown, default=index + 1 < len(existing)):
            break
    if any(i > len(raw["candidates"]) for i in values.get("reference_options", {})):
        raise click.UsageError("Reference option names a missing Candidate")
    report(raw, entries, lookup, frequency, cooldown)
    return raw


def combined(entries: list[dict[str, Any]], lookup: Callable[[str, str], dict[str, Any]]) -> None:
    holds = [entry for entry in entries if entry.get("mode") == "hold"]
    if len(holds) < 2:
        return
    groups: dict[tuple[str, str], dict[str, int]] = {}
    available = {}
    for entry in holds:
        for item in entry["candidates"]:
            region = item["region"]
            try:
                reading = lookup(item["instance_type"], region)
            except click.ClickException as exc:
                click.echo(f"Could not check combined quota for {entry['name']}: {exc.format_message()}", err=True)
                continue
            for quota in reading["quota"]:
                if "free" not in quota:
                    continue
                key = region, quota["code"]
                needs = groups.setdefault(key, {})
                name = entry["name"]
                need = item["instance_count"] * reading["facts"]["VCpuInfo"]["DefaultVCpus"]
                needs[name] = max(needs.get(name, 0), need)
                available[key] = quota["free"]
    warnings = [
        f"{code} in {region}: {sum(needs.values())} vCPUs needed ({', '.join(needs)}), {available[region, code]} free."
        for (region, code), needs in groups.items()
        if len(needs) > 1 and sum(needs.values()) > available[region, code]
    ]
    if warnings:
        click.echo("Combined quota warning: concurrent Holds compete for quota.\n" + "\n".join(warnings))


def cost(raw: dict[str, Any], frequency: int, cooldown: int) -> None:
    click.echo("Cost formula (On-Demand rates, without cancellation delays):")
    end = raw.get("hold_end") or {}
    if raw["mode"] == "hold":
        click.echo("At most one Candidate can hold.")
    for item in raw["candidates"]:
        size = amount(item["instance_count"], "instance")
        if raw["mode"] == "notify":
            minutes = max(frequency, cooldown)
            limit = "cooldown" if cooldown > frequency else "Probe frequency"
            daily = (1440 + minutes - 1) // minutes
            formula = f"up to {daily} successful Probes/day (1440 minutes / {minutes}-minute {limit}) × {size} × 1 minute of On-Demand"
        elif "hours" in end:
            formula = f"{end['hours']} hours × {size} × hourly On-Demand rate in total"
        else:
            formula = (
                f"up to 24 hours/day × {size} × hourly On-Demand rate until {end.get('deadline', 'you release it')}"
            )
        click.echo(f"  {item['instance_type']} in {item['region']}: {formula}")


Lookup = Callable[[str, str], dict[str, Any]]


def lookup_for(session: Any, stack: Any, alias: str, invoke: Callable[..., dict[str, Any]]) -> Lookup:

    @cache
    def lookup(kind: str, region: str) -> dict[str, Any]:
        return invoke(session, stack, alias, "lookup", instance_type=kind, region=region)

    return lookup


def report(raw: dict[str, Any], entries: list[Any], lookup: Lookup, frequency: int, cooldown: int) -> None:
    descriptions = []
    for item in raw["candidates"]:
        reading = lookup(item["instance_type"], item["region"])
        descriptions.append(totals(reading["facts"], item["instance_count"]))
    click.echo("Request totals (one Candidate): " + " or ".join(descriptions))
    if raw["mode"] == "hold":
        combined(
            [r for r in entries if isinstance(validate_request(r), dict) and r["name"] != raw["name"]] + [raw], lookup
        )
    cost(raw, frequency, cooldown)


def review_fields(
    session: Any, stack: Any, alias: str, raw: dict[str, Any], *, invoke: Callable[..., dict[str, Any]]
) -> None:

    lookup = lookup_for(session, stack, alias, invoke)
    for index, item in enumerate(raw["candidates"], 1):
        try:
            reading = lookup(item["instance_type"], item["region"])
        except click.ClickException as exc:
            reason = str(exc)
            if "unknown op 'lookup'" in reason:
                reason += "; update the settings Lambda with `alertx deploy`"
            click.echo(f"Assessment unavailable: {reason}", err=True)
            return
        for zone in item.get("availability_zone_ids") or []:
            if zone not in reading["zones"]:
                offered = ", ".join(f"{z} ({name})" for z, name in reading["zones"].items())
                raise click.UsageError(
                    f"{zone} doesn't offer {item['instance_type']} in {item['region']}. Offered: {offered}."
                )
        if index == 1:
            frequency, cooldown = reading["frequency"], reading["cooldown"]
        assess(session, item, reading, offer=None)
        click.echo(f"Candidate {index}: {totals(reading['facts'], item['instance_count'])}")
    entries = []
    if raw["mode"] == "hold":
        try:
            entries = invoke(session, stack, alias, "ls")["requests"]
        except click.ClickException as exc:
            click.echo(f"Combined quota not checked: {exc.format_message()}", err=True)
    report(raw, entries, lookup, frequency, cooldown)
