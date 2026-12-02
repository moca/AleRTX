"""The maintainers' sandbox inputs for the live smoke: from the environment, else ``smoke/local.env``.

``smoke/local.env`` is gitignored; copy ``smoke/local.env.example`` (AWS's documented example
account and neutral names) and fill in your sandbox's values. A variable set in the environment
wins over the file, even when it is empty. A missing input stops the run before any AWS call, naming the variable.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

LOCAL_ENV = Path(__file__).resolve().parent / "local.env"
EXAMPLE = LOCAL_ENV.with_name("local.env.example")

REQUIRED = {
    "SMOKE_ACCOUNT_ID": "the sandbox account's 12-digit ID",
    "SMOKE_PROJECT_ROLE_ARN": "the role the smoke runs as (the fixture principal)",
    "SMOKE_PERMISSIONS_BOUNDARY_ARN": "the boundary every role the smoke creates must carry",
    "SMOKE_IAM_PATH": "the IAM path for those roles and policies, e.g. /example/",
    "SMOKE_PROJECT_TAG": "the Project tag value on everything the smoke creates",
}
OPTIONAL = {"SMOKE_SESSION_PREFIX": ""}


@dataclass(frozen=True)
class Inputs:
    account: str
    project_role_arn: str
    boundary_arn: str
    iam_path: str
    project_tag: str
    session_prefix: str = ""

    @property
    def project_role_name(self) -> str:
        """The role's name, as an assumed-role ARN shows it (without the role's path)."""
        return self.project_role_arn.rsplit("/", 1)[-1]

    def assumed_role_prefix(self) -> str:
        return f"arn:aws:sts::{self.account}:assumed-role/{self.project_role_name}/{self.session_prefix}"

    def sandbox(self) -> dict[str, str]:
        """The run's sandbox identity, by input name, as the ledger records it at the start. The
        Project tag isn't a sandbox, but cleanup finds the run's FIS experiment by it."""
        return {
            "SMOKE_ACCOUNT_ID": self.account,
            "SMOKE_PROJECT_ROLE_ARN": self.project_role_arn,
            "SMOKE_PERMISSIONS_BOUNDARY_ARN": self.boundary_arn,
            "SMOKE_IAM_PATH": self.iam_path,
            "SMOKE_PROJECT_TAG": self.project_tag,
        }

    def admin_role_arn(self, stack: str) -> str:
        return f"arn:aws:iam::{self.account}:role{self.iam_path}smoke-admin-{stack}"


def parse(text: str) -> dict[str, str]:
    """``KEY=value`` lines; blank lines and ``#`` comments are skipped, as is an ``export``."""
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.removeprefix("export ").partition("=")
        if not sep:
            raise ValueError(f"Not KEY=value in {LOCAL_ENV.name}: {line}")
        values[key.strip()] = value.strip().strip("'\"")
    return values


def load(env: Mapping[str, str] | None = None, file: Path = LOCAL_ENV) -> Inputs:
    env = os.environ if env is None else env
    values = parse(file.read_text()) if file.exists() else {}
    # Set counts, even when empty: an empty variable beats the file (and a required one then fails).
    values |= {k: env[k] for k in (*REQUIRED, *OPTIONAL) if k in env}
    missing = [k for k in REQUIRED if not values.get(k)]
    if missing:
        raise SystemExit(
            f"Missing smoke input {', '.join(missing)}: set it in smoke/local.env "
            "(copy smoke/local.env.example) or in the environment. "
            "See docs/maintainers/smoke-test.md."
        )
    path = values["SMOKE_IAM_PATH"]
    if not (path.startswith("/") and path.endswith("/")):
        raise SystemExit(f"SMOKE_IAM_PATH must start and end with /: {path}")
    return from_values(values)


def from_values(values: Mapping[str, str]) -> Inputs:
    return Inputs(
        account=values["SMOKE_ACCOUNT_ID"],
        project_role_arn=values["SMOKE_PROJECT_ROLE_ARN"],
        boundary_arn=values["SMOKE_PERMISSIONS_BOUNDARY_ARN"],
        iam_path=values["SMOKE_IAM_PATH"],
        project_tag=values["SMOKE_PROJECT_TAG"],
        session_prefix=values.get("SMOKE_SESSION_PREFIX", ""),
    )


def placeholders() -> dict[str, str]:
    """The tracked placeholders of ``smoke/local.env.example``, which the offline tests run with."""
    return parse(EXAMPLE.read_text())
