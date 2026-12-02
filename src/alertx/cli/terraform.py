"""Prepare the installed configuration and invoke the local Terraform CLI."""

import fcntl
import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import click

from . import bucket, stacks


def data_directory() -> Path:
    package = Path(__file__).resolve().parents[1]
    data = package / "cli/data"
    if not data.exists():  # editable installation
        data = package.parents[1]
    return data


def check_version() -> None:
    constraint = (data_directory() / "terraform/versions.tf").read_text()
    match = re.search(r'required_version\s*=\s*">= (\d+\.\d+)"', constraint)
    if not match:
        raise click.ClickException("Missing Terraform version requirement.")
    floor = match[1]
    try:
        output = subprocess.check_output(["terraform", "version", "-json"], text=True)
        version = json.loads(output)["terraform_version"].split("-")[0].split(".")
        if tuple(map(int, version[:2])) >= tuple(map(int, floor.split("."))):
            return
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError):
        pass
    raise click.ClickException(
        f"Terraform {floor} or newer is required for S3 state locking."
    )


def prepare(work: Path) -> Path:
    package = Path(__file__).resolve().parents[1]
    data = data_directory()
    for directory in ("terraform", "deploy/default"):
        shutil.copytree(
            data / directory,
            work / directory,
            ignore=shutil.ignore_patterns(
                "tests",
                ".terraform",
                ".build",
                "*.tfstate*",
                "*.tfvars",
                "*.tfvars.json",
            ),
        )
    engine = work / "src/alertx"
    engine.mkdir(parents=True, exist_ok=True)
    for source in package.glob("*.py"):
        shutil.copyfile(source, engine / source.name)
    root = work / "deploy/default"
    (root / "backend_override.tf").write_text('terraform {\n  backend "s3" {}\n}\n')
    return root


@contextmanager
def staged_plan(
    work: Path, backend: dict[str, str], settings: dict[str, Any], *, destroy: bool = False
) -> Iterator[Path]:
    """The staged root, initialized on ``backend`` and planned as ``deploy.tfplan``: a plan
    that destroys every resource if ``destroy``."""
    work.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=work) as staging:
        root = prepare(Path(staging))
        (root / "terraform.tfvars.json").write_text(json.dumps(settings))
        config = [f"-backend-config={key}={value}" for key, value in backend.items()]
        plugins = work.parent / "plugins"
        plugins.mkdir(exist_ok=True)
        # Terraform's plugin installer can race when two stacks share a cache.
        with (plugins / ".init.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            subprocess.run(
                ["terraform", "init", "-input=false", *config],
                cwd=root,
                check=True,
                env=os.environ | {"TF_PLUGIN_CACHE_DIR": str(plugins)},
            )
        subprocess.run(["terraform", "validate"], cwd=root, check=True)
        subprocess.run(
            ["terraform", "plan", "-input=false", *(["-destroy"] if destroy else []), "-out=deploy.tfplan"],
            cwd=root,
            check=True,
        )
        try:
            yield root
        finally:
            # Terraform writes recovery state locally if publication to S3 fails.
            recovery = root / "errored.tfstate"
            if recovery.exists():
                destination = work / f"{Path(staging).name}-errored.tfstate"
                recovery.replace(destination)
                click.echo(f"Terraform recovery state saved in {destination}", err=True)


def destructive_changes(root: Path) -> list[tuple[str, str]]:
    plan = json.loads(
        subprocess.check_output(
            ["terraform", "show", "-json", "deploy.tfplan"], cwd=root
        )
    )
    changes = []
    for change in plan.get("resource_changes", []):
        actions = change["change"]["actions"]
        if "delete" in actions:
            operation = "replace" if "create" in actions else "delete"
            changes.append((operation, change["address"]))
    return changes


class Staged:
    """A stack's staged root with its saved plan, ``deploy.tfplan``: inspected, then applied."""

    def __init__(self, root: Path, s3: Any, stack: "stacks.Stack", *, destroy: bool) -> None:
        self.root, self.s3, self.stack, self.destroy = root, s3, stack, destroy

    def changes(self) -> list[dict[str, Any]]:
        plan = json.loads(subprocess.check_output(["terraform", "show", "-json", "deploy.tfplan"], cwd=self.root))
        return list(plan.get("resource_changes", []))

    def destroyed(self) -> list[str]:
        """What the destroy plan deletes, sorted: each address with its physical identity.
        Refused unless every change deletes one of this module's resources, of this stack's own
        name (``physical``) in its account and region (``bound``), or does nothing; a data
        source may only be read."""
        managed = module_addresses(self.root)
        deleted, wrong = [], []
        for change in self.changes():
            actions, address = change["change"]["actions"], change["address"]
            if change.get("mode", "managed") != "managed":
                if actions not in (["read"], ["no-op"]):
                    wrong.append(f"{address} ({', '.join(actions)})")
                continue
            if actions == ["no-op"]:
                continue
            resource = re.sub(r"\[[^\]]*\]$", "", address)
            if actions != ["delete"] or resource not in managed:
                wrong.append(f"{address} ({', '.join(actions)})")
                continue
            before = change["change"].get("before") or {}
            expected = physical(resource, self.stack)
            found = {key: before.get(key) for key in expected or {}}
            if expected is None or found != expected or not bound(before, resource, self.stack):
                wrong.append(f"{address} (delete of {json.dumps(found or before.get('arn'))}"
                             f"{'' if before.get('arn') is None else ' ' + str(before['arn'])}, "
                             f"not stack {self.stack.name}'s)")
            elif resource.endswith("aws_sns_topic_subscription.alert_email"):  # by its own ARN, and its address
                deleted.append(f"{address} ({before['arn']}, email to {before.get('endpoint')})")
            else:
                deleted.append(f"{address} ({next(iter(expected.values()))})")
        if wrong:
            raise click.ClickException(
                f"The destroy plan does more than delete this stack's resources: {', '.join(wrong)}. "
                "Inspect the stack's Terraform state."
            )
        return sorted(deleted)

    def state(self) -> list[str]:
        """The addresses the stack's Terraform state still holds."""
        listed = subprocess.check_output(["terraform", "state", "list"], cwd=self.root, text=True)
        return [line for line in listed.splitlines() if line.strip()]

    @contextmanager
    def applying(self, before: Callable[[], None] | None = None, started: datetime | None = None) -> Iterator[None]:
        """Apply the saved plan under the stack's deploy lock (``started`` then, else now), after
        ``before()``, then run the block, still under it."""
        stack = self.stack
        with bucket.deploy_lock(self.s3, stack.bucket, stack.name, stack.arn, started):
            if not self.destroy:  # one that started since checks this lock: see bucket.refuse_during_teardown
                bucket.refuse_during_teardown(self.s3, stack.bucket, stack.name)
            if before is not None:
                before()
            subprocess.run(["terraform", "apply", "-input=false", "deploy.tfplan"], cwd=self.root, check=True)
            yield


@contextmanager
def apply_staged(s3: Any, stack: "stacks.Stack", settings: dict[str, Any], *, destroy: bool = False) -> Iterator[Staged]:
    """The staged root of ``stack``, initialized on its own state key and planned (every
    resource destroyed, if ``destroy``) with the provider pinned to the stack's account: for
    ``alertx deploy`` and ``alertx teardown`` alike. The caller inspects the plan, and applies it
    with ``Staged.applying``."""
    backend = dict(bucket=stack.bucket, key=f"{stack.name}/terraform.tfstate", region=stack.region,
                   encrypt="true", use_lockfile="true")
    work = stacks.directory("cache") / f"{stack.account}-{stack.name}"
    with staged_plan(work, backend, settings | {"allowed_account_ids": [stack.account]}, destroy=destroy) as root:
        yield Staged(root, s3, stack, destroy=destroy)


def physical(resource: str, stack: "stacks.Stack") -> dict[str, str] | None:
    """The attributes that name ``resource`` (its address without an index) of ``stack`` in
    AWS, as the module names it (terraform/*.tf, from ``var.name``); None for a resource this
    doesn't know, which a destroy is refused. The alert subscription is the stack's topic's
    ``email`` one, whatever its address: a deploy whose apply failed saved no settings, or
    other ones."""
    return physical_names(stack).get(resource.removeprefix("module.alertx."))


def physical_names(stack: "stacks.Stack") -> dict[str, dict[str, str]]:
    """The attributes that name each of the module's resources of ``stack``, by its address
    in the module: ``physical``'s table, which alertx.cli.resources looks each up by too."""
    n = stack.name
    return {
        "aws_iam_role.cycle": {"name": f"{n}-cycle"},
        "aws_iam_role.scheduler": {"name": f"{n}-scheduler"},
        "aws_iam_role.settings": {"name": f"{n}-settings"},
        "aws_iam_role_policy.cycle": {"role": f"{n}-cycle", "name": "cycle"},
        "aws_iam_role_policy.scheduler": {"role": f"{n}-scheduler", "name": "invoke-cycle"},
        "aws_iam_role_policy.settings": {"role": f"{n}-settings", "name": "settings"},
        "aws_dynamodb_table.state": {"name": f"{n}-state"},
        "aws_dynamodb_table.config": {"name": f"{n}-config"},
        "aws_sns_topic.alerts": {"name": f"{n}-alerts"},
        "aws_sns_topic_subscription.alert_email": {
            "topic_arn": f"arn:aws:sns:{stack.region}:{stack.account}:{n}-alerts", "protocol": "email"},
        "aws_cloudwatch_log_group.cycle": {"name": f"/aws/lambda/{n}-cycle"},
        "aws_cloudwatch_log_group.settings": {"name": f"/aws/lambda/{n}-settings"},
        "aws_lambda_function.cycle": {"function_name": f"{n}-cycle"},
        "aws_lambda_function.settings": {"function_name": f"{n}-settings"},
        "aws_lambda_function_event_invoke_config.cycle": {"function_name": f"{n}-cycle", "qualifier": ""},
        "aws_lambda_alias.settings_live": {"function_name": f"{n}-settings", "name": "live"},
        "aws_cloudwatch_metric_alarm.cycle_errors": {"alarm_name": f"{n}-cycle-errors"},
        "aws_scheduler_schedule_group.this": {"name": n},
        "aws_scheduler_schedule.cycle": {"name": f"{n}-cycle", "group_name": n},
    }


ARNS = {"aws_iam_role": "iam", "aws_dynamodb_table": "dynamodb", "aws_sns_topic": "sns",
        "aws_sns_topic_subscription": "sns", "aws_cloudwatch_log_group": "logs", "aws_lambda_function": "lambda",
        "aws_lambda_alias": "lambda", "aws_cloudwatch_metric_alarm": "cloudwatch",
        "aws_scheduler_schedule_group": "scheduler", "aws_scheduler_schedule": "scheduler"}
"""The service in the ARN of each kind of the module's resources that has one."""
GLOBAL = ("aws_iam_role", "aws_iam_role_policy")
"""The kinds IAM keeps: in no region."""


def bound(before: dict[str, Any], resource: str, stack: "stacks.Stack") -> bool:
    """Whether the state of ``resource`` records it in ``stack``'s account and region: its
    ARN, which a kind that has one must record, of the ``aws`` partition, its service, the
    stack's region (none for IAM) and account; and the provider's ``region``, if recorded, the
    stack's. A regional kind without an ARN must record that region."""
    kind = resource.removeprefix("module.alertx.").split(".")[0]
    region = "" if kind in GLOBAL else stack.region
    if kind in ARNS:
        arn = before.get("arn")
        if not isinstance(arn, str) or arn.split(":", 5)[:5] != ["arn", "aws", ARNS[kind], region, stack.account]:
            return False
    elif kind not in GLOBAL and before.get("region") != region:
        return False
    return kind in GLOBAL or before.get("region", region) == region


def module_addresses(root: Path) -> set[str]:
    """The address of each resource the staged module declares, as the root holds it."""
    found = set()
    for source in (root.parents[1] / "terraform").glob("*.tf"):
        for kind, name in re.findall(r'^resource\s+"([^"]+)"\s+"([^"]+)"', source.read_text(), re.MULTILINE):
            found.add(f"module.alertx.{kind}.{name}")
    return found


def outputs(root: Path, keys: tuple[str, ...]) -> dict[str, str]:
    raw = json.loads(
        subprocess.check_output(["terraform", "output", "-json"], cwd=root)
    )
    return {
        key: output["value"] for key in keys if (output := raw.get(key)) is not None
    }
