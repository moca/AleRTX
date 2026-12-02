"""Warm spares: while tests run, their worker keeps up to ``DEPTH`` new emulators starting for the
tests to come, with the stack's tables already created in them when those tests use a World.

Every test still gets a new emulator of its own, never one that another test used: the emulator
has no reset or snapshot route, and a cancelled capacity reservation still reads, so a shared one
can't be put back as it was. What a spare saves is the wait: the process start, and the 3 s the
emulator holds a new table in CREATING, pass while earlier tests run. Each spare starts in a
process of its own (tests/spare_start.py), so it shares no botocore state with the running test
(tests/test_spares.py, tests/test_isolation.py).

A test that finds no spare of its kind (the first one, one after a change of kind, a spare that
failed to start, took over ``START_TIMEOUT_S`` to, or idled out) starts its own, as before.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path
from time import monotonic, sleep

import pytest

from emulator import Emulator

STACK = "alertx"
"""The stack whose tables a spare creates: the World fixture's."""
DEPTH = 2
"""Spares a worker keeps starting. Each is an emulator process (about 10 tasks and 350 MB); with
a 0.5 s test, 2 hide all but about a second of the 3.5 s a World's emulator takes to be ready."""
IDLE_TIMEOUT_S = 120
"""A spare's emulator exits after this long without a request, so a worker killed before it
stops its spares leaves none for long: a spare is taken within seconds, or not at all. It holds for
the test that takes it too, which a debugger's prompt can outlast (CONTRIBUTING.md)."""
START_TIMEOUT_S = 60
"""How long a spare's starter may take, from its launch, before the test that would take the spare
stops both and starts its own: as ``Emulator.start``'s."""
STARTER = Path(__file__).with_name("spare_start.py")
log = logging.getLogger("spares")


class _Spare:
    """An emulator process, and the starter (tests/spare_start.py) that waits for it to serve
    and creates the stack's tables in it, in a process of its own."""

    def __init__(self, emulator: Emulator, tables: bool) -> None:
        self.emulator = emulator
        self.tables = tables
        self.ready: bool | None = None
        """Whether it started, once its starter has ended."""
        self.starter: subprocess.Popen[bytes] | None = None
        self.deadline = monotonic() + START_TIMEOUT_S
        self.timed_out = False
        """Whether its starter outran ``START_TIMEOUT_S``, and was stopped."""
        try:
            emulator.launch()
            env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_") and k != "PYTEST_ADDOPTS"}
            env.update(AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
                       AWS_EC2_METADATA_DISABLED="true")
            with open(emulator.home / "starter.log", "w") as log:
                self.starter = subprocess.Popen(
                    [sys.executable, str(STARTER), str(emulator.home), STACK if tables else ""],
                    stdout=subprocess.PIPE, stderr=log, stdin=subprocess.DEVNULL, env=env)
        except Exception:  # the test starts its own instead, and meets any real error there
            self.stop()

    def wait(self) -> bool:
        """Wait until it has started or failed to: whether it serves."""
        if self.ready is None:
            self.ready = self.starter is not None and self._started(self.starter)
            if not self.ready:
                self.stop()
        return self.ready

    def _started(self, starter: subprocess.Popen[bytes]) -> bool:
        while starter.poll() is None:
            self.timed_out = monotonic() >= self.deadline
            if self.emulator.exited() or self.timed_out:
                starter.kill()
                starter.wait()
                break
            sleep(0.02)
        assert starter.stdout is not None
        endpoint = starter.stdout.read().decode().strip()
        starter.stdout.close()
        if starter.returncode != 0 or self.emulator.exited():
            return False
        self.emulator.serving(endpoint)
        self.emulator.stack_tables = STACK if self.tables else None
        return True

    def stop(self) -> None:
        if self.starter is not None and self.starter.poll() is None:
            self.starter.kill()
            self.starter.wait()
        if self.starter is not None and self.starter.stdout is not None:
            self.starter.stdout.close()
        self.emulator.stop()


class Spares:
    """One worker's spares, oldest first."""

    def __init__(self, tmp_path_factory: pytest.TempPathFactory, depth: int = DEPTH) -> None:
        self._homes = tmp_path_factory
        self._depth = depth
        self._spares: list[_Spare] = []
        self._said_timed_out = False

    def prepare(self, *, tables: bool) -> list[Emulator]:
        """Keep ``depth`` spares starting for tests that need the stack's tables (``tables``) or
        none: stop the spares of the other kind, and start new ones. The ones started."""
        for spare in [s for s in self._spares if s.tables != tables]:
            self._spares.remove(spare)
            spare.stop()
        started = []
        while len(self._spares) < self._depth:
            spare = _Spare(Emulator(self._homes.mktemp("spare"), idle_timeout_s=IDLE_TIMEOUT_S), tables)
            self._spares.append(spare)
            started.append(spare.emulator)
        return started

    def take(self, *, tables: bool) -> Emulator | None:
        """The oldest spare of this kind, started, now the caller's own; None if there is none."""
        spare = next((s for s in self._spares if s.tables == tables), None)
        if spare is None:
            return None
        ready = spare.wait()  # still the pool's, which stops it if this wait is interrupted
        self._spares.remove(spare)
        if ready and not spare.emulator.exited():
            return spare.emulator
        spare.stop()  # it failed to start, or idled out
        if spare.timed_out and not self._said_timed_out:
            self._said_timed_out = True  # once: the spares after it most likely hang too
            log.warning("a spare's starter took over %s s; the test starts its own (log: %s)",
                        START_TIMEOUT_S, spare.emulator.home / "starter.log")
        return None

    def settle(self) -> None:
        """Wait until every spare has started, or failed to."""
        for spare in self._spares:
            spare.wait()

    def done(self, emu: Emulator) -> None:
        """The test that took ``emu`` has ended: stop it."""
        emu.stop()

    def close(self) -> None:
        while self._spares:
            self._spares.pop().stop()
