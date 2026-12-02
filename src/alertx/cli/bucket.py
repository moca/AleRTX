"""State bucket bootstrap and stack metadata."""

import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import click
from botocore import exceptions as botocore_errors
from botocore.exceptions import BotoCoreError, ClientError


UNCERTAIN = (botocore_errors.ConnectionError, botocore_errors.HTTPClientError)
"""A call whose outcome is unknown: it timed out, or its connection failed, so AWS may still
have done it (a read or connect timeout, a connection error); unlike a ClientError, an answer."""


def location(s3: Any, bucket: str, account: str) -> str | None:
    try:
        s3.head_bucket(Bucket=bucket, ExpectedBucketOwner=account)
    except ClientError as exc:
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
            return None
        raise click.ClickException(
            f"Cannot access bucket {bucket} as owner {account}: {exc}"
        ) from exc
    return _region_of(s3.get_bucket_location(Bucket=bucket, ExpectedBucketOwner=account))


def region(session: Any, bucket: str, account: str) -> str | None:
    """The region of ``bucket``, an empty one if it doesn't exist, or None if this login may
    not read it: with GetBucketLocation only, unlike ``location``."""
    s3 = session.client("s3", region_name=session.region_name or "us-east-1")
    try:
        response = s3.get_bucket_location(Bucket=bucket, ExpectedBucketOwner=account)
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "NoSuchBucket":
            return ""
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] == 403:
            return None
        raise click.ClickException(f"Cannot find the region of bucket {bucket}: {exc}") from exc
    return _region_of(response)


def _region_of(location: dict[str, Any]) -> str:
    """The region of a GetBucketLocation answer: S3 gives none for us-east-1, and ``EU`` for eu-west-1."""
    value = location.get("LocationConstraint")
    return "eu-west-1" if value == "EU" else str(value or "us-east-1")


def read_record(s3: Any, bucket: str, key: str, account: str) -> dict[str, Any] | None:
    """The record at ``key``, {} if it or its bucket doesn't exist, or None if this login may
    not read it. Without s3:ListBucket, S3 answers a missing key AccessDenied too."""
    try:
        body = s3.get_object(Bucket=bucket, Key=key, ExpectedBucketOwner=account)["Body"].read()
    except ClientError as exc:
        if exc.response["Error"]["Code"] in ("NoSuchKey", "NoSuchBucket"):
            return {}
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] == 403:
            return None
        raise click.ClickException(f"Cannot read s3://{bucket}/{key}: {exc}") from exc
    return dict(json.loads(body))


RELEASE_SECONDS = 900
"""How long ``create`` waits for S3 to release the name of a recently deleted bucket."""
sleep = time.sleep
monotonic = time.monotonic


def create(s3: Any, bucket: str, region: str) -> None:
    """Create ``bucket``. A name deleted moments ago (a teardown, then deploy again) is queued
    for deletion, and S3 answers OperationAborted until it releases it: retry for up to 15
    minutes. https://repost.aws/knowledge-center/s3-conflicting-conditional-operation"""
    options = (
        {}
        if region == "us-east-1"
        else {"CreateBucketConfiguration": {"LocationConstraint": region}}
    )
    advice = "To skip the wait, deploy with `--state-bucket <an existing versioned bucket>`"
    deadline = monotonic() + RELEASE_SECONDS
    delay, told = 5.0, False
    while True:
        try:
            s3.create_bucket(Bucket=bucket, ObjectOwnership="BucketOwnerEnforced", **options)
            return
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "OperationAborted":
                raise
            if (left := deadline - monotonic()) <= 0:
                raise click.ClickException(
                    f"S3 is still releasing the name of the recently deleted state bucket {bucket} after "
                    f"15 min. {advice}."
                ) from exc
            if not told:
                told = True
                click.echo(
                    f"S3 is still releasing the name of the recently deleted state bucket {bucket}; "
                    f"retrying (up to 15 min). {advice}",
                    err=True,
                )
            sleep(min(delay, left))
            delay = min(delay * 2, 60.0)


def secure(s3: Any, bucket: str, tags: dict[str, str]) -> None:
    s3.put_public_access_block(
        Bucket=bucket,
        PublicAccessBlockConfiguration=dict.fromkeys(
            [
                "BlockPublicAcls",
                "IgnorePublicAcls",
                "BlockPublicPolicy",
                "RestrictPublicBuckets",
            ],
            True,
        ),
    )
    s3.put_bucket_ownership_controls(
        Bucket=bucket,
        OwnershipControls={"Rules": [{"ObjectOwnership": "BucketOwnerEnforced"}]},
    )
    s3.put_bucket_versioning(
        Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
    )
    s3.put_bucket_encryption(
        Bucket=bucket,
        ServerSideEncryptionConfiguration={
            "Rules": [
                {"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}
            ]
        },
    )
    s3.put_bucket_tagging(
        Bucket=bucket,
        Tagging={
            "TagSet": [
                {"Key": key, "Value": value}
                for key, value in (tags | {"ManagedBy": "AleRTX"}).items()
            ]
        },
    )


def versioned(s3: Any, bucket: str, account: str) -> bool:
    """Whether ``bucket`` has versioning Enabled now: only then does a version ID name one
    object's contents (an unversioned or suspended bucket's writes are all ``null``)."""
    return bool(s3.get_bucket_versioning(Bucket=bucket, ExpectedBucketOwner=account).get("Status") == "Enabled")


def created(s3: Any, bucket: str) -> datetime | None:
    """When ``bucket`` of this login's account was made (ListBuckets): a bucket deleted and made
    again under its name reads later. None if it can't be read (an error, no answer at all, or
    an answer without the date), or there is none."""
    try:
        for page in s3.get_paginator("list_buckets").paginate(Prefix=bucket):
            for found in page.get("Buckets", []):
                if found["Name"] == bucket:
                    return found.get("CreationDate")  # type: ignore[no-any-return]
    except (ClientError, BotoCoreError):
        return None
    return None


def require_versioning(s3: Any, bucket: str, account: str) -> None:
    """Refuse a bucket the admin chose unless its versioning is Enabled; never change it."""
    if not versioned(s3, bucket, account):
        raise click.ClickException(
            f"The state bucket {bucket} must have versioning enabled (aws s3api put-bucket-versioning "
            f"--bucket {bucket} --versioning-configuration Status=Enabled)."
        )


def read(s3: Any, bucket: str, key: str) -> dict[str, Any]:
    try:
        return dict(json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read()))
    except s3.exceptions.NoSuchKey:
        return {}


def write(s3: Any, bucket: str, key: str, value: dict[str, Any]) -> None:
    s3.put_object(
        Bucket=bucket,
        Key=key,
        Body=json.dumps(value).encode(),
        ContentType="application/json",
    )


class Conflict(Exception):
    """A conditional put found the object other than expected."""


def put_if(s3: Any, bucket: str, key: str, body: bytes, etag: str | None) -> str:
    """Put ``body`` at ``key`` only if the object is still ``etag`` (None: only if there is
    none), and answer the new ETag; raises Conflict otherwise."""

    # Earlier supported botocore models omit IfNoneMatch and IfMatch from PutObject.
    # Sign the conditional header on this request with every SDK version.
    def conditional(request: Any, **_: Any) -> None:
        if etag is None:
            request.headers["If-None-Match"] = "*"
        else:
            request.headers["If-Match"] = etag

    event = "before-sign.s3.PutObject"
    s3.meta.events.register(event, conditional)
    try:
        return str(s3.put_object(Bucket=bucket, Key=key, Body=body)["ETag"])
    except ClientError as exc:
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] in (409, 412):
            raise Conflict(key) from exc
        raise
    finally:
        s3.meta.events.unregister(event, conditional)


def delete_if(s3: Any, bucket: str, key: str, etag: str) -> dict[str, str] | None:
    """Delete ``key`` only if the object is still ``etag``; raises Conflict otherwise. The
    delete marker it leaves in a versioned bucket, by key and version ID; None if none."""

    def conditional(request: Any, **_: Any) -> None:  # as put_if: signed with every SDK version
        request.headers["If-Match"] = etag

    event = "before-sign.s3.DeleteObject"
    s3.meta.events.register(event, conditional)
    try:
        answer = s3.delete_object(Bucket=bucket, Key=key)
        return {"Key": key, "VersionId": answer["VersionId"]} if answer.get("DeleteMarker") else None
    except ClientError as exc:
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] in (409, 412):
            raise Conflict(key) from exc
        raise
    finally:
        s3.meta.events.unregister(event, conditional)


@contextmanager
def deploy_lock(s3: Any, bucket: str, name: str, arn: str, started: datetime | None = None) -> Iterator[None]:
    """Extend mutual exclusion through publication of the applied settings; ``started``: when
    (now, if None)."""
    key = f"{name}/deploy.lock"
    body = json.dumps({"identity": arn, "started": (started or datetime.now(UTC)).isoformat()}).encode()
    try:
        put_if(s3, bucket, key, body, None)
    except Conflict as exc:
        raise click.ClickException(
            f"Deploy in progress. Inspect s3://{bucket}/{key}. "
            "If the recorded deploy stopped, remove the lock and retry."
        ) from exc
    failed: BaseException | None = None
    try:
        yield
    except BaseException as exc:
        failed = exc
    try:
        s3.delete_object(Bucket=bucket, Key=key)
        cleanup = None
    except UNCERTAIN as exc:
        cleanup = LockNotReleased(f"The deploy lock s3://{bucket}/{key} may not be released ({exc}). Check "
                                  "whether it still exists before you remove it.", uncertain=True)
        cleanup.__cause__ = exc
    except (ClientError, BotoCoreError) as exc:
        cleanup = LockNotReleased(f"The deploy lock s3://{bucket}/{key} was not released ({exc}).")
        cleanup.__cause__ = exc
    if failed is not None:  # the block's own failure is the one to report; the lock's, on one line
        if cleanup is not None:
            click.echo(cleanup.message, err=True)
        raise failed
    if cleanup is not None:
        raise cleanup


class LockNotReleased(click.ClickException):
    """The deploy lock's release failed after the block it guarded succeeded."""

    def __init__(self, message: str, uncertain: bool = False) -> None:
        super().__init__(message)
        self.uncertain = uncertain
        """Whether the delete may have taken effect: its reply was lost."""


def exists(s3: Any, bucket: str, key: str) -> bool:
    try:
        s3.head_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
            return False
        raise
    return True


def refuse_during_teardown(s3: Any, bucket: str, name: str) -> None:
    """Refuse to deploy stack ``name`` while its teardown lock or journal is in the bucket: a
    deploy would lift the teardown's fence (docs/teardown.md)."""
    if any(exists(s3, bucket, f"{name}/{key}") for key in ("teardown.lock", "teardown.json")):
        raise click.ClickException(
            f"A teardown of stack {name} is in progress; finish it with `alertx teardown`."
        )


def stack_names(s3: Any, bucket: str, account: str) -> list[str]:
    """The stacks whose record ``<name>/stack.json`` is in ``bucket`` now: by its key alone, so a
    record this login can't read, or an empty one, still counts."""
    names = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, ExpectedBucketOwner=account):
        for entry in page.get("Contents", []):
            name, _, rest = entry["Key"].partition("/")
            if rest == "stack.json":
                names.append(name)
    return names


def empty(s3: Any, bucket: str, account: str) -> bool:
    """Whether ``bucket`` holds no object version and no delete marker at all."""
    found = s3.list_object_versions(Bucket=bucket, MaxKeys=1, ExpectedBucketOwner=account)
    return not (found.get("Versions") or found.get("DeleteMarkers"))


def versions(s3: Any, bucket: str, prefix: str) -> list[dict[str, str]]:
    """Each version and delete marker under ``prefix``, by key and version ID."""
    found: list[dict[str, str]] = []
    for page in s3.get_paginator("list_object_versions").paginate(Bucket=bucket, Prefix=prefix):
        for kind in ("Versions", "DeleteMarkers"):
            found.extend({"Key": entry["Key"], "VersionId": entry["VersionId"]} for entry in page.get(kind, []))
    return found


BATCH = 1000
"""The most versions one DeleteObjects takes."""


class PartlyDeleted(click.ClickException):
    """A batch S3 answered with errors for some of its versions: ``deleted``, the rest, which it
    deleted."""

    def __init__(self, message: str, deleted: list[dict[str, str]]) -> None:
        super().__init__(message)
        self.deleted = deleted


def delete_batch(s3: Any, bucket: str, batch: list[dict[str, str]]) -> None:
    """Delete exactly the versions ``batch`` names, at most BATCH, by version ID: never one a
    writer put since they were listed. One already gone is deleted. Raises PartlyDeleted if S3
    answers an error for any other (quiet: it names only the errors; any it names deleted too)."""
    if not batch:
        return
    answer = s3.delete_objects(Bucket=bucket, Delete={"Objects": batch, "Quiet": True})
    if errors := [e for e in answer.get("Errors", []) if e.get("Code") not in ("NoSuchVersion", "NoSuchKey")]:
        failed, gone = errors[0], [(d.get("Key"), d.get("VersionId")) for d in answer.get("Deleted", [])]

        def refused(v: dict[str, str]) -> bool:  # an error without a version ID refuses each of its key's
            return (v["Key"], v["VersionId"]) not in gone and any(
                e.get("Key") == v["Key"] and e.get("VersionId") in (None, v["VersionId"]) for e in errors)

        raise PartlyDeleted(
            f"Could not delete s3://{bucket}/{failed['Key']} ({failed.get('Code')}: {failed.get('Message')}).",
            [v for v in batch if not refused(v)],
        )
