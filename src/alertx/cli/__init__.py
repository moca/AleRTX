"""Admin commands for AleRTX stacks."""

import json
import subprocess
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from importlib.metadata import version
from typing import Any

import boto3
import click
from botocore.exceptions import BotoCoreError, ClientError

from . import alert_email, backup, bucket, questions, stacks, terraform
from .teardown import teardown_command
from .holds import release, status
from .requests import request
from .settings import answer, collect, validate_location


@click.group()
@click.version_option(package_name="alertx")
def main() -> None:
    """Manage AleRTX stacks and capacity requests."""


def confirm(question: str) -> None:
    response = click.prompt(
        question,
        type=click.Choice(["y", "yes", "n", "no"], case_sensitive=False),
        default="n",
    )
    if response.lower() in ("n", "no"):
        raise click.Abort()


@main.command()
@click.option("--name", "--stack")
@click.option("--home-region")
@click.option("--alert-email")
@click.option("--probe-frequency-minutes", type=str)
@click.option("--notify-cooldown-minutes", type=str)
@click.option("--unused-hold-grace-minutes", type=str)
@click.option("--unused-hold-repeat-hours", type=float)
@click.option("--extra-tags", help="Extra stack tags as a JSON object.")
@click.option(
    "--reserved-concurrency", help="Positive integer, or null for unreserved."
)
@click.option("--log-retention-days", type=str)
@click.option("--iam-role-path")
@click.option("--permissions-boundary-arn")
@click.option("--state-bucket", help="Use an existing bucket owned by this account.")
@click.option(
    "--allow-destroy", is_flag=True, help="Permit deletes and replacements with --yes."
)
@click.option("--yes", is_flag=True, help="Accept defaults and apply the saved plan.")
@click.option(
    "--dry-run", is_flag=True, help="Plan only. An existing state bucket is required."
)
def deploy(
    name: str | None,
    home_region: str | None,
    state_bucket: str | None,
    yes: bool,
    dry_run: bool,
    allow_destroy: bool,
    **flags: Any,
) -> None:
    """Install a stack or update its settings."""
    terraform.check_version()
    try:
        _deploy(
            name,
            home_region,
            state_bucket,
            yes=yes,
            dry_run=dry_run,
            allow_destroy=allow_destroy,
            flags=flags,
        )
    except (
        BotoCoreError,
        ClientError,
        OSError,
        ValueError,
        subprocess.CalledProcessError,
    ) as exc:
        raise click.ClickException(str(exc)) from exc


def _deploy(
    name: str | None,
    home_region: str | None,
    state_bucket: str | None,
    yes: bool,
    dry_run: bool,
    allow_destroy: bool,
    flags: dict[str, Any],
) -> None:
    session = boto3.Session()
    current = version("alertx")
    applying_version = None if dry_run else current
    name = str(
        answer(
            "name",
            name,
            name or stacks.default_name(session, home_region),
            yes,
        )
    )
    validate_location("name", name)
    if home_region:
        validate_location("home_region", home_region)
    try:
        stack = stacks.resolve_stack(
            session, name, home_region, state_bucket, applying_version=applying_version
        )
    except stacks.NeedsHomeRegion:
        # Nothing to offer as the default: ask, now that no record or bucket tells the region.
        if yes:
            raise click.UsageError(
                "This login has no default region: supply --home-region with --yes, or set AWS_DEFAULT_REGION."
            ) from None
        home_region = str(answer("home_region", None, None, yes))
        validate_location("home_region", home_region)
        stack = stacks.resolve_stack(
            session, name, home_region, state_bucket, applying_version=applying_version
        )
    region = answer("home_region", home_region, stack.region, yes)
    validate_location("home_region", region)
    if region != stack.region:
        stack = stacks.resolve_stack(
            session, name, region, state_bucket, applying_version=applying_version
        )
    # The deployment a teardown journal is bound to: named once, kept by every later deploy.
    stack = replace(stack, deployment_id=stack.deployment_id or uuid.uuid4().hex)
    account, storage, exists = stack.account, stack.bucket, stack.exists
    click.echo(f"Account {account}\nARN {stack.arn}\nRegion {region}")
    if not yes:
        confirm("Deploy with this identity?")
    if not exists and dry_run:
        raise click.ClickException(f"State bucket {storage} does not exist.")
    s3 = session.client("s3", region_name=region)
    if exists:
        bucket.refuse_during_teardown(s3, storage, name)
        if not stack.bucket_created:  # AleRTX's own bucket is versioned by secure()
            bucket.require_versioning(s3, storage, account)
    key = f"{name}/terraform.tfvars.json"
    settings = collect(flags, bucket.read(s3, storage, key) if exists else {}, yes)
    settings.update(name=name, home_region=region)
    click.echo(json.dumps(settings, indent=2))
    if not exists:
        bucket.create(s3, storage, region)
    if stack.bucket_created and not dry_run:
        bucket.secure(s3, storage, settings["extra_tags"])
    if not stack.recorded and not dry_run:
        try:  # only if there is none: of two first deploys, the first to publish names the deployment
            bucket.put_if(s3, storage, f"{name}/stack.json", json.dumps(stack.to_json()).encode(), None)
        except bucket.Conflict:
            published = bucket.read(s3, storage, f"{name}/stack.json")
            if (published.get("name"), published.get("bucket")) != (name, storage) or not isinstance(
                    published.get("deployment_id"), str):
                raise click.ClickException(
                    f"s3://{storage}/{name}/stack.json was published by another deploy meanwhile, and isn't "
                    "this stack's: inspect it."
                ) from None
            stack = replace(stack, deployment_id=published["deployment_id"])
        click.echo(
            "The state bucket and stack record now exist for the Terraform backend, even if you decline apply."
        )
    with terraform.apply_staged(s3, stack, settings) as staged:
        destructive = terraform.destructive_changes(staged.root)
        subscribing = alert_email.subscribing(staged.changes())
        for operation, address in destructive:
            click.secho(f"WARNING: {operation} {address}", bold=True, err=True)
        if dry_run:
            return
        if destructive and yes and not allow_destroy:
            raise click.ClickException(
                "Destructive plan requires --allow-destroy with --yes."
            )
        if destructive and not yes:
            if (
                click.prompt("Type yes to apply this destructive plan", default="no")
                != "yes"
            ):
                raise click.Abort()
        elif not yes:
            confirm("Apply this plan?")
        configured = settings.get("alert_email") or None
        resend = (not yes and not subscribing and configured is not None and questions.interactive()
                  and _ask_resend(session, stack, configured))
        sent: Resent | None = None
        try:
            with staged.applying():
                bucket.write(s3, storage, key, settings)
                outputs = terraform.outputs(
                    staged.root,
                    (
                        "config_table_name",
                        "state_table_name",
                        "alert_topic_arn",
                        "function_name",
                        "settings_function_name",
                        "settings_alias_arn",
                    ),
                )
                record = replace(
                    stack,
                    last_deploy=datetime.now(UTC).isoformat(),
                    outputs=outputs,
                    alertx_version=current,
                ).to_json()
                bucket.write(s3, storage, f"{name}/stack.json", record)
                stacks.save(record)
                if resend and configured:  # under the same lock, for the address this deploy applied
                    sent = _resend(session, replace(stack, outputs=outputs), configured)
        except bucket.LockNotReleased as exc:
            _report_alert_email(session, replace(stack, outputs=outputs), configured, subscribing, sent)
            advice = "" if exc.uncertain else " If no deploy is running, remove the lock."
            raise click.ClickException(f"{exc.message} The apply succeeded.{advice}") from exc
    _report_alert_email(session, replace(stack, outputs=outputs), configured, subscribing, sent)
    click.echo(
        "Confirm the SNS email subscription: open the link in the email from AWS Notifications, then click "
        "Confirm subscription on the page; the page then says 'Subscription confirmed!'.\n"
        "run: alertx request add"
    )


OFFERED = ("pending", "missing")
"""The alert email states that deploy offers to subscribe: SNS sends a confirmation email."""


@dataclass(frozen=True)
class Resent:
    """What the re-send under the deploy lock found and did, apart from the lock's release."""
    email: alert_email.AlertEmail
    """The configured address's state, read under the lock after the apply."""
    result: str
    """The line that says what was sent, or why nothing was."""
    stale: bool = False
    """Whether the Subscribe was sent (a missing address subscribed, or an uncertain reply): the
    state read before it then no longer holds."""


def _ask_resend(session: Any, stack: stacks.Stack, configured: str) -> bool:
    """With the plan confirmation, before the apply: if the address this deploy applies is
    pending or missing, ask whether to send its confirmation email again after the apply. SNS
    deletes an unconfirmed subscription after 48 hours, and Terraform need not re-create it.
    The end of input declines."""
    if alert_email.read(session, stack, configured).state not in OFFERED:
        return False
    try:
        return click.confirm(f"If {configured} is still not confirmed after the apply, send the confirmation "
                             "email again?", default=True)
    except click.Abort:  # the end of input: this question is optional, so it declines
        click.echo()
        return False


def _resend(session: Any, stack: stacks.Stack, configured: str) -> Resent:
    """Under the deploy lock, after the apply: read the topic's subscriptions once, and if
    ``configured`` is still pending or missing, subscribe it once. Never raises: the apply
    succeeded."""
    email = alert_email.read(session, stack, configured)
    if email.state == "unknown":
        return Resent(email, "The confirmation email was not sent again: the subscriptions of the alert topic "
                             "could not be read after the apply.")
    if email.state not in OFFERED:
        return Resent(email, f"Alert email: {configured} is confirmed now: the confirmation email was not sent again.")
    try:
        alert_email.resend(session, stack, email)
    except bucket.UNCERTAIN as exc:  # SNS may have subscribed it
        return Resent(email, f"The alert email subscription could not be verified ({exc}). Run alertx status to "
                             "check it.", stale=True)
    except (BotoCoreError, ClientError) as exc:
        not_sent = "The alert email was not subscribed" if email.state == "missing" else \
            "The confirmation email was not sent again"
        return Resent(email, f"{not_sent}: {exc}")
    if email.state == "missing":
        return Resent(email, f"Subscribed {configured} to the alert topic: AWS sent the confirmation email.\n"
                             "Click Confirm subscription in the email from AWS Notifications.", stale=True)
    return Resent(email, f"Confirmation email sent again to {configured}.")


def _report_alert_email(session: Any, stack: stacks.Stack, configured: str | None, subscribing: bool,
                        sent: Resent | None) -> None:
    """After the apply: warn while the configured alert email is unconfirmed or missing, as SNS
    delivers no Alert to it meanwhile, then say what the re-send did. An apply that just
    subscribed it has just sent the confirmation email. A failed read is said, never raised."""
    if subscribing and configured:
        click.echo(f"Alert email: AWS sent the confirmation email to {configured}.")
        return
    email = sent.email if sent else alert_email.read(session, stack, configured)
    if sent and sent.stale:  # the state read before the Subscribe no longer holds
        click.echo(sent.result)
        return
    if email.line("alertx deploy") is not None:  # only then the --stack hint
        click.secho(email.line(f"alertx deploy{stacks.selector(stack.account, stack.name)}"),
                    bold=email.state in OFFERED)
    if sent:
        click.echo(sent.result)


main.add_command(request)
main.add_command(release)
main.add_command(status)
main.add_command(backup.export_command)
main.add_command(backup.restore_command)
main.add_command(teardown_command)
