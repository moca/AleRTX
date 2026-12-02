"""Stack selection and the local account-bound stack registry."""

import fcntl
import json
import os
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

import click

from . import bucket as storage


def directory(kind: str) -> Path:
    return (
        Path(os.environ.get(f"XDG_{kind.upper()}_HOME") or Path.home() / f".{kind}")
        / "alertx"
    )


def records() -> dict[str, Any]:
    path = directory("config") / "stacks.json"
    return json.loads(path.read_text()) if path.exists() else {}


def check_account(record: dict[str, Any], account: str) -> None:
    if record["account"] != account:
        raise click.ClickException(
            f"Stack {record['name']} belongs to account {record['account']}. Current account is {account}."
        )


def _names(known: dict[str, Any], account: str) -> list[str]:
    """The stacks this machine records for ``account``, with those from before account keys."""
    return [key.split("/", 1)[-1] for key in known if key.startswith(f"{account}/") or "/" not in key]


def default_name(session: Any, region: str | None) -> str:
    known = records()
    if not known:
        return "alertx"
    account = session.client("sts", region_name=region).get_caller_identity()["Account"]
    names = _names(known, account)
    return str(names[0]) if len(names) == 1 else "alertx"


def selector(account: str, name: str) -> str:
    """The ``--stack`` option a command needs to reach stack ``name`` of ``account`` (the one
    already resolved: no AWS call): none if it is the only stack this machine records for the
    account (or, with none recorded, the default one). Only a hint: if the records cannot be
    read, the bare command."""
    try:
        names = set(_names(records(), account))
    except Exception:  # an optional hint never fails the command that shows it
        return ""
    return "" if names == {name} or (not names and name == "alertx") else f" --stack {name}"


RECORD_TYPES: dict[str, tuple[tuple[type, ...], str]] = {
    "name": ((str,), "a string"),
    "account": ((str,), "a string"),
    "region": ((str,), "a string"),
    "bucket": ((str,), "a string"),
    "bucket_created": ((bool,), "true or false"),
    "last_deploy": ((str, type(None)), "a string or null"),
    "alertx_version": ((str, type(None)), "a string or null"),
    "deployment_id": ((str, type(None)), "a string or null"),
    "outputs": ((dict,), "an object"),
    "alert_email": ((str, type(None)), "a string or null"),
    "alert_email_deploy": ((str, type(None)), "a string or null"),
}


@dataclass(frozen=True)
class Stack:
    name: str
    account: str
    region: str
    bucket: str
    bucket_created: bool
    last_deploy: str | None = None
    alertx_version: str | None = None
    deployment_id: str | None = None
    """Random, written by the deploy that first publishes the record, kept by later ones: what
    a teardown journal is bound to."""
    outputs: dict[str, str] = field(default_factory=dict)
    alert_email: str | None = None
    """The stack setting ``alert_email`` its last deploy applied, so that ``status`` needs no
    more than the record to find it; "": none configured; None: not recorded (a record from an
    earlier version). Only a fallback for the saved settings (``alert_email.configured``)."""
    alert_email_deploy: str | None = None
    """The ``last_deploy`` of the deploy that wrote ``alert_email``. An older CLI keeps both
    fields it does not know but writes its own ``last_deploy``: then they differ, and
    ``alert_email`` may be stale."""
    arn: str = ""
    exists: bool = True
    recorded: bool = True

    extra: dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def record_fields(cls) -> set[str]:
        return {f.name for f in fields(cls)} - {"arn", "exists", "recorded", "extra"}

    def to_json(self) -> dict[str, Any]:
        return self.extra | {key: getattr(self, key) for key in self.record_fields()}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "Stack":
        """The stack of a record; refused unless each field has its type: ``bucket_created``
        decides whether teardown may delete the bucket, so only a JSON boolean will do."""
        for key, (kinds, what) in RECORD_TYPES.items():
            if key in data and type(data[key]) not in kinds:
                raise click.ClickException(
                    f"The record of stack {data.get('name')!r} is malformed: {key} is not {what}. "
                    "Inspect it, in the state bucket and in this machine's stacks.json."
                )
        known = cls.record_fields()
        return cls(
            **{key: value for key, value in data.items() if key in known},
            extra={key: value for key, value in data.items() if key not in known},
        )


def check_version(record: dict[str, Any], current: str | None) -> None:
    deployed = record.get("alertx_version")
    if (
        deployed
        and current
        and tuple(map(int, deployed.split(".")[:2]))
        > tuple(map(int, current.split(".")[:2]))
    ):
        raise click.ClickException(
            f"Stack was deployed with newer AleRTX {deployed}; upgrade AleRTX {current} before applying."
        )


def resolve_stack(
    session: Any,
    name: str,
    region: str | None,
    state_bucket: str | None,
    *,
    applying_version: str | None = None,
    deployed: bool = False,
) -> Stack:
    """The stack ``name`` of the current account. ``deployed``: one that exists already,
    found with no more S3 rights than reading its record (docs/safety.md): its region from
    the local record, else its bucket's location, and its record by key, never by listing."""
    identity = session.client(
        "sts", region_name=region or session.region_name
    ).get_caller_identity()
    account = identity["Account"]
    known = records()
    if deployed:
        return replace(_deployed(session, name, account, known, state_bucket), arn=identity["Arn"])
    local = known.get(f"{account}/{name}") or known.get(name) or {}
    if local:
        check_version(local, applying_version)
        check_account(local, account)
        if region not in (None, local["region"]) or state_bucket not in (
            None,
            local["bucket"],
        ):
            raise click.ClickException(
                "The recorded stack uses a different region or state bucket."
            )
    bucket = state_bucket or local.get("bucket") or f"{name.lower()}-tfstate-{account}"
    s3 = session.client(
        "s3", region_name=region or local.get("region") or session.region_name
    )
    actual = storage.location(s3, bucket, account)
    if region and actual and actual != region:
        raise click.ClickException(
            f"Bucket {bucket} is in {actual}, requested {region}."
        )
    if not actual and (state_bucket or local):
        raise click.ClickException(f"State bucket {bucket} does not exist.")
    remote = storage.read(s3, bucket, f"{name}/stack.json") if actual else {}
    if remote:
        check_version(remote, applying_version)
        check_account(remote, account)
        if (
            remote["bucket"] != bucket
            or remote["region"] != actual
            or remote["name"] != name
        ):
            raise click.ClickException("State bucket conflicts with its stack record.")
    elif actual and not (local or state_bucket):
        raise click.ClickException(
            f"Existing bucket {bucket} has no stack record. Verify ownership and use --state-bucket to adopt it as user-owned."
        )
    record = (
        remote
        or local
        or dict(
            name=name,
            account=account,
            region=actual or region or session.region_name,
            bucket=bucket,
            bucket_created=not actual,
        )
    )
    return replace(
        Stack.from_json(record),
        arn=identity["Arn"],
        exists=bool(actual),
        recorded=bool(remote),
    )


def _deployed(session: Any, name: str, account: str, known: dict[str, Any], state_bucket: str | None) -> Stack:
    local = known.get(f"{account}/{name}") or {}
    if local:
        check_account(local, account)
    elif known.get(name, {}).get("account") == account:  # a record from before account keys
        local = known[name]  # another account's only names that account, if nothing resolves
    if state_bucket not in (None, local.get("bucket", state_bucket)):
        raise click.ClickException(f"This machine records stack {name} in the state bucket {local['bucket']}, "
                                   f"not {state_bucket}.")
    bucket = state_bucket or local.get("bucket") or f"{name.lower()}-tfstate-{account}"
    key = f"{name}/stack.json"
    region = local.get("region") or storage.region(session, bucket, account)
    if region is None:
        raise click.ClickException(
            f"Can't find the region of stack {name}'s state bucket {bucket}: it is missing, or this "
            "login may not read it (s3:GetBucketLocation). Use the machine that deployed it."
        )
    remote = storage.read_record(session.client("s3", region_name=region), bucket, key, account) if region else {}
    if remote is None and not local:
        raise click.ClickException(
            f"Can't read the record of stack {name}, s3://{bucket}/{key}: it is missing, or this "
            "login may not read it (s3:GetObject on that key)."
        )
    if remote:
        check_account(remote, account)
        if remote.get("bucket") != bucket or remote.get("name") != name:
            raise click.ClickException("State bucket conflicts with its stack record.")
    if not (remote or local):
        for key_, record in known.items():
            # Recorded only in another account: the admin is logged in to the wrong one.
            if record.get("name") == name and key_ != f"{account}/{name}":
                check_account(record, account)
        if region:  # a deploy cut short before it, or a teardown at its last step, leaves it so
            raise click.ClickException(
                f"No stack {name} in account {account}: its state bucket {bucket} is there, without a stack "
                "record (a deploy or teardown that stopped leaves it so). Deploy it with `alertx deploy`; or, if "
                f"nothing of yours is in the bucket, delete it: `aws s3api delete-bucket --bucket {bucket} "
                f"--region {region}`."
            )
        raise click.ClickException(
            f"No stack {name} in account {account}: deploy it with `alertx deploy`, "
            "or log in to its account. A stack in a state bucket you chose is found with `--bucket`."
        )
    return replace(Stack.from_json(remote or local), recorded=bool(remote))


def save(record: dict[str, Any]) -> None:
    _update(lambda stacks: stacks.__setitem__(f"{record['account']}/{record['name']}", record), record["name"])


def forget(account: str, name: str) -> None:
    """Remove this machine's record of the stack ``name`` of ``account``."""
    _update(lambda stacks: stacks.pop(f"{account}/{name}", None),
            name if records().get(name, {}).get("account") == account else None)


def _update(change: Any, legacy: str | None) -> None:
    """Apply ``change`` to the records under the lock, dropping the record from before account
    keys named ``legacy``."""
    parent = directory("config")
    parent.mkdir(parents=True, exist_ok=True)
    with (parent / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        stacks = records()
        if legacy is not None:
            stacks.pop(legacy, None)
        change(stacks)
        temp = parent / "stacks.json.new"
        temp.write_text(json.dumps(stacks, indent=2))
        temp.replace(parent / "stacks.json")
