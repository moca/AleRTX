"""pytest fixtures: a fresh AWS Emulator per test, the fault layer, and the scenario World."""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import boto3
import pytest

import botocore.session

from alertx import config, handler
from alertx.aws_faults import FaultLayer
from emulator import Emulator, retry_tls_alerts
from harness import World, guard_groups
from spares import Spares

GUARD = Path(__file__).with_name("guard")
"""tests/guard/sitecustomize.py: the same refusal in every child interpreter."""
sys.path.insert(0, str(GUARD))
from sitecustomize import RealAwsRefused, guard, refuse_real_aws  # noqa: E402,F401

CLOSED = "https://127.0.0.1:9"
"""A local port nothing listens on: the endpoint of every client the emulator doesn't serve."""


def no_aws(patch: pytest.MonkeyPatch) -> None:
    """No AWS_* variable of the environment the suite runs in: fake credentials, no profile, no
    instance metadata service, and every endpoint the closed local port, for this interpreter
    and every child one."""
    for key in list(os.environ):
        if key.startswith("AWS_"):
            patch.delenv(key)
    patch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    patch.setenv("AWS_ACCESS_KEY_ID", "testing")
    patch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    patch.setenv("AWS_CONFIG_FILE", os.devnull)
    patch.setenv("AWS_SHARED_CREDENTIALS_FILE", os.devnull)
    patch.setenv("AWS_ENDPOINT_URL", CLOSED)


@pytest.fixture(autouse=True, scope="session")
def no_real_aws() -> Iterator[None]:
    """Every test: no_aws's environment, and every botocore session, in this interpreter and
    every child one (tests/guard on PYTHONPATH), refuses to send to a host that isn't local
    (tests/test_no_real_aws.py)."""
    with pytest.MonkeyPatch.context() as patch:
        no_aws(patch)
        patch.setenv("PYTHONPATH", os.pathsep.join(filter(None, [str(GUARD), os.environ.get("PYTHONPATH")])))
        guard(botocore.session.Session)
        boto3.DEFAULT_SESSION = None
        yield


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Every test that uses an emulator, directly or through another fixture, is marked
    ``emulator``: ``-m "not emulator"`` is the fast tier (CONTRIBUTING.md). Every emulator a
    test uses comes from ``unstarted_emulator``."""
    for item in items:
        if "unstarted_emulator" in getattr(item, "fixturenames", ()):
            item.add_marker(pytest.mark.emulator)


@pytest.fixture
def unstarted_emulator(tmp_path: Path) -> Iterator[Emulator]:
    """An emulator for this test only, not started yet: stopped after the test if it was."""
    home = tmp_path / "emulator-home"
    home.mkdir()
    emu = Emulator(home)
    try:
        yield emu
    finally:
        emu.stop()


UPCOMING: dict[str, pytest.Item | None] = {"item": None}
"""The test this worker runs after the current one, if it knows it yet."""


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: pytest.Item | None) -> Iterator[None]:
    UPCOMING["item"] = nextitem
    return (yield)


@pytest.fixture(scope="session")
def spares(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Spares]:
    """This worker's warm spares (tests/spares.py)."""
    pool = Spares(tmp_path_factory)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def emulator(unstarted_emulator: Emulator, spares: Spares, monkeypatch: pytest.MonkeyPatch,
             request: pytest.FixtureRequest) -> Iterator[Emulator]:
    """A fresh emulator for this test only; no real AWS credentials or endpoints reachable. It is
    a warm spare of this worker's if one of its kind is ready (with the World's tables or none);
    then the test keeps spares starting for the tests to come."""
    for key in list(os.environ):
        if key.startswith("AWS_"):
            monkeypatch.delenv(key)
    emu = spares.take(tables="world" in request.fixturenames) or unstarted_emulator
    try:
        if emu.proc is None:
            emu.start()
        upcoming = getattr(UPCOMING["item"], "fixturenames", ())
        spares.prepare(tables="world" in (upcoming if "emulator" in upcoming else request.fixturenames))
        for key, value in emu.env().items():
            monkeypatch.setenv(key, value)
        # boto3's cached default session keeps the previous emulator's per-start keys
        # (AccessDenied); start every test with a new one.
        boto3.DEFAULT_SESSION = None
        yield emu
    finally:
        spares.done(emu)
        boto3.DEFAULT_SESSION = None
        # The handler caches clients by session, and each test has its own: dropped, they
        # free its session and service models. Kept, they grow a worker to gigabytes, whose
        # garbage collections then pause every thread for seconds mid-test.
        handler._client.cache_clear()


@pytest.fixture
def faults(emulator: Emulator) -> FaultLayer:
    """The fault layer, installed on the default boto3 session the handler uses."""
    layer = FaultLayer()
    session = boto3.Session()
    retry_tls_alerts(session)
    layer.install(session)
    boto3.DEFAULT_SESSION = session
    return layer


@pytest.fixture(autouse=True)
def groups_guarded(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Iterator[list[str]]:
    """Every test: AleRTX never changes a user's group, and joins only its own Holds, even
    where the code under test catches the guard's failure. Its violations, for a test marked
    ``expects_group_violations`` to read."""
    violations = guard_groups(monkeypatch)
    yield violations
    if "expects_group_violations" not in request.keywords:
        assert violations == [], violations


@pytest.fixture
def world(faults: FaultLayer, emulator: Emulator, monkeypatch: pytest.MonkeyPatch) -> World:
    # The emulator starts GPU family quotas at zero. Ordinary scenarios have ample quota.
    def raised_quota(page: dict[str, Any]) -> None:
        for quota in page["Quotas"]:
            quota["Value"] = 100000

    faults.edit_response("ListServiceQuotas", raised_quota, cycles=range(1000))
    w = World(faults, tables_created=emulator.stack_tables == "alertx")
    monkeypatch.setenv("ALERTX_TOPIC_ARN", w.topic_arn)
    return w


@pytest.fixture
def holds_in_use(world: World) -> None:
    """Opt-in for scenarios about a Hold's lifecycle, not its use: an instance runs in every
    Hold, so no unused-Hold Alert joins their Alert lists (tests/test_unused_hold.py covers
    those)."""
    world.holds_in_use(cycles=range(1000))


STAND_IN_FEATURE = "Stand-in feature"


@pytest.fixture
def stand_in_feature(monkeypatch: pytest.MonkeyPatch) -> str:
    """Every feature of the contract is active, so scenarios about Requests skipped as not yet
    active register a stand-in one: a payload Request with ``stand_in`` set uses it."""
    monkeypatch.setitem(
        config.NOT_YET_ACTIVE, STAND_IN_FEATURE, lambda raw: raw.get("stand_in") is not None
    )
    return STAND_IN_FEATURE
