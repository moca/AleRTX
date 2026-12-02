"""Every `alertx` command shown in README.md and docs/examples.md passes the CLI's own checks.

Seam: the `alertx` click command, in-process. `alertx request add` with a Candidate runs its
flag path: it parses the flags, builds the Candidates, the Hold end and the search schedule,
applies the per-Candidate reference options (`--like`, `--platform N=…`), and checks the
Request with the CLI's validator and time zone check. The test gives it a stack that answers
only a `--like` lookup, with a local reference, and a boto3 session that refuses every use,
so no AWS call is possible: the first call that needs AWS ends the check. Every other command
is parsed by click only: an unknown flag, a missing argument or a bad choice fails. Catches a
renamed or removed flag, a bad Candidate, `--ends` or `--schedule`, and a reference option
for a missing Candidate. Misses what only AWS can check: quota, offered AZ IDs, groups, and
whether a real `--like` reference exists and fits.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import boto3
import click
import pytest
from click.testing import CliRunner

from alertx.cli import main, requests

ROOT = Path(__file__).resolve().parent.parent
PAGES = ["README.md", "docs/examples.md"]
PLACEHOLDERS = {
    "<name>": "dev",
    "<AZ ID>": "euc1-az1",
    "<group>": "dev-gpu",
    "<file>": "alertx-requests-alertx-2026-11-30.yaml",
    "cr-…": "cr-0123456789abcdef0",
}
"""A valid value for each placeholder the docs use in an `alertx` command."""


class ReachedAws(Exception):
    """The command passed its offline checks and opened its first AWS session."""


def commands(page: str) -> list[tuple[int, str]]:
    """The `alertx` command lines in the fenced code blocks of ``page``, with ``\\``
    continuations joined, each with its first line number."""
    found: list[tuple[int, str]] = []
    fenced = False
    pending: tuple[int, str] | None = None
    for number, line in enumerate((ROOT / page).read_text().splitlines(), 1):
        text = line.strip()
        if text.startswith("```"):
            fenced, pending = not fenced, None
            continue
        if not fenced:
            continue
        if pending is not None:
            start, joined = pending
            joined += " " + text.removesuffix("\\")
            pending = (start, joined) if text.endswith("\\") else None
            if pending is None:
                found.append((start, joined))
            continue
        text = text.removeprefix("$ ")
        if text.startswith("alertx "):
            if text.endswith("\\"):
                pending = (number, text.removesuffix("\\"))
            else:
                found.append((number, text))
    return found


def filled(command: str) -> list[str]:
    """``command`` as arguments after `alertx`, with each placeholder filled in."""
    for placeholder, value in PLACEHOLDERS.items():
        command = command.replace(placeholder, value)
    assert not re.search(r"<[^>]+>|…", command), f"add a value for the placeholder in: {command}"
    return shlex.split(command, comments=True)[1:]


def parse(args: list[str]) -> None:
    """Parse ``args`` as click does, down to the subcommand, without running it."""
    command: click.Command = main
    context = click.Context(main, info_name="alertx")
    while isinstance(command, click.Group) and args and not args[0].startswith("-"):
        name, *args = args
        found = command.get_command(context, name)
        if found is None:
            raise click.UsageError(f"No such command {name!r}.")
        command = found
        context = click.Context(command, info_name=name, parent=context)
    try:
        command.make_context(context.info_name, list(args), parent=context.parent)
    except click.exceptions.Exit as exit:  # an eager option, such as --version
        assert exit.exit_code == 0


class NoAws:
    """A boto3 session that refuses every use."""

    def __getattr__(self, name: str) -> Any:
        raise ReachedAws


ZONES = {"us-east-1": "use1-az1", "us-east-2": "use2-az1", "us-west-2": "usw2-az1", "eu-central-1": "euc1-az1"}
"""The AZ ID that a reference reservation in each region of the docs is in."""


def stack_without_aws(args: list[str]) -> Any:
    """The settings Lambda, as far as the flag path's local checks need it: a `--like`
    reference reads as one the caller owns, of its Candidate's type, in that region. Any
    other call is the first one that needs AWS."""
    candidates = [value.split(":") for flag, value in zip(args, args[1:]) if flag == "--candidate"]
    types = {parts[2]: parts[0] for parts in candidates if len(parts) > 2}

    def invoke(*_: Any, **fields: Any) -> dict[str, Any]:
        if "like" not in fields:
            raise ReachedAws
        region = fields["region"]
        return {"reference": {"like": fields["like"], "platform": "Linux/UNIX", "tenancy": "default",
                              "instance_type": types[region], "availability_zone_ids": [ZONES[region]],
                              "tags": {}},
                "matching": "open"}

    return invoke


def check(args: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """Raise unless ``args`` passes the CLI's own offline checks."""
    if args[:2] != ["request", "add"] or "--candidate" not in args:
        parse(args)
        return
    monkeypatch.setattr(boto3, "Session", NoAws)
    monkeypatch.setattr(requests, "deployed", lambda *_: (SimpleNamespace(account="111122223333"), "alias"))
    monkeypatch.setattr(requests, "invoke", stack_without_aws(args))
    result = CliRunner().invoke(main, args)
    if not isinstance(result.exception, ReachedAws):
        raise AssertionError(f"exit {result.exit_code}: {result.output}{result.exception!r}")


def shown() -> list[Any]:
    return [pytest.param(command, id=f"{page}:{line}")
            for page in PAGES if (ROOT / page).exists() for line, command in commands(page)]


@pytest.mark.parametrize("page", PAGES)
def test_the_page_shows_alertx_commands(page: str) -> None:
    assert commands(page)


@pytest.mark.parametrize("command", shown())
def test_each_shown_command_passes_the_clis_offline_checks(command: str, monkeypatch: pytest.MonkeyPatch) -> None:
    check(filled(command), monkeypatch)


GOOD = "alertx request add --name dev --mode hold --ends 9h --schedule 'MON-FRI 08:00-10:00 Europe/Paris' " \
       "--candidate g6e.xlarge:1:eu-central-1:euc1-az1 --yes"


def test_a_good_command_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    check(filled(GOOD), monkeypatch)


@pytest.mark.parametrize("command", [
    pytest.param(GOOD.replace("--ends", "--end"), id="unknown flag"),
    pytest.param("alertx release dev --force", id="unknown flag, another command"),
    pytest.param("alertx request edit", id="missing argument"),
    pytest.param(GOOD.replace("g6e.xlarge:1:", "g6e.xlarge:one:"), id="bad Candidate count"),
    pytest.param(GOOD.replace("g6e.xlarge:1:eu-central-1:euc1-az1", "g6e.xlarge:1"), id="bad Candidate format"),
    pytest.param(GOOD.replace("--ends 9h", "--ends 9hours"), id="bad --ends"),
    pytest.param(GOOD.replace("--ends 9h", "--ends 2027-01-31"), id="--ends deadline without a time"),
    pytest.param(GOOD.replace(" Europe/Paris'", "'"), id="--schedule without a time zone"),
    pytest.param(GOOD.replace("08:00-10:00", "08:00-25:00"), id="--schedule with a bad slot"),
    pytest.param(GOOD.replace("MON-FRI", "MON-FRY"), id="--schedule with a bad day"),
    pytest.param(GOOD.replace("Europe/Paris", "Europe/Atlantis"), id="--schedule with an unknown time zone"),
    pytest.param(GOOD + " --platform 999=Windows", id="reference option for a missing Candidate"),
    pytest.param(GOOD + " --like 2=cr-0123456789abcdef0", id="--like for a missing Candidate"),
    pytest.param(GOOD.replace("--ends 9h", "--ends 9hours") + " --platform 1=Windows",
                 id="bad --ends beside a reference option"),
])
def test_a_bad_command_fails(command: str, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises((click.ClickException, AssertionError)):
        check(filled(command), monkeypatch)
