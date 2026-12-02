"""Start and stop one AWS Emulator process for a test.

Each test gets a fresh process on an OS-picked port (``-p 0``) with its own HOME, so
its per-run credentials, config and CA never mix with another test's or with ``~/.aws``.
The binary comes from ``ALERTX_EMULATOR_BIN`` (default: ``aws-emulator`` on PATH).
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import ssl
import subprocess
import urllib.request
from collections.abc import Callable
from pathlib import Path
from time import monotonic, sleep
from typing import IO, Any

from botocore.exceptions import SSLError

DEFAULT_BIN = "aws-emulator"
REGION = "us-east-1"
TLS_ALERT_ATTEMPTS = 4
"""Attempts per call when the emulator answers with a TLS alert."""
TLS_DECODE_ALERT = "TLSV1_ALERT_DECODE_ERROR"
"""The one TLS alert the emulator was seen to send."""
READ_OPERATIONS = ("Describe", "Get", "List", "Query", "Scan")
"""Operation-name prefixes safe to resend: a lost reply can't make a read happen twice."""


def retry_tls_alerts(session: Any) -> None:
    """Make every client of this boto3 session resend a read the emulator answered with a
    ``TLSV1_ALERT_DECODE_ERROR`` alert, at once and up to ``TLS_ALERT_ATTEMPTS`` times.
    The emulator sent one now and then; the stack's clients never retry, so
    without this one alert fails a test. Only reads (``READ_OPERATIONS``) are resent: a
    write whose reply was lost may already have happened. Every other error, and every
    write, still reaches the stack unchanged."""

    def needs_retry(
        event_name: str, attempts: int, caught_exception: Exception | None = None, **_: Any
    ) -> int | None:
        operation = event_name.rsplit(".", 1)[-1]
        if (
            isinstance(caught_exception, SSLError)
            and TLS_DECODE_ALERT in str(caught_exception)
            and operation.startswith(READ_OPERATIONS)
            and attempts < TLS_ALERT_ATTEMPTS
        ):
            return 0  # resend now
        return None

    session.events.register("needs-retry", needs_retry)


def emulator_bin() -> str:
    configured = os.environ.get("ALERTX_EMULATOR_BIN", DEFAULT_BIN)
    found = shutil.which(configured)
    if found is None:
        raise RuntimeError(
            f"AWS Emulator binary {configured!r} not found; set ALERTX_EMULATOR_BIN "
            "to the aws-emulator executable"
        )
    return found


class Emulator:
    def __init__(self, home: Path, idle_timeout_s: int = 600) -> None:
        self.home = home
        self.idle_timeout_s = idle_timeout_s
        self.proc: subprocess.Popen[bytes] | None = None
        self.endpoint = ""
        self.port = 0
        self._log: IO[str] | None = None
        self.stack_tables: str | None = None
        """The stack whose tables a warm spare created in it before its test (tests/spares.py)."""

    def start(self, timeout_s: float = 60) -> Emulator:
        deadline = monotonic() + timeout_s
        self.launch()
        try:
            self.serving(wait_until_serving(self.home, deadline, self.exited))
        except BaseException:
            self.stop()
            raise
        return self

    def launch(self) -> None:
        """Start the process, without waiting for it to serve (``start`` does, as does a warm
        spare's starter, tests/spare_start.py)."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
        env.update(HOME=str(self.home), EMULATOR_TELEMETRY="off")
        self._log = open(self.home / "emulator.log", "w+")
        self.proc = subprocess.Popen(
            [emulator_bin(), "-t", "off", "-p", "0", "--idle-timeout", str(self.idle_timeout_s)],
            stdout=self._log,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,
        )

    def exited(self) -> bool:
        return self.proc is not None and self.proc.poll() is not None

    def serving(self, endpoint: str) -> None:
        """The process serves at ``endpoint``."""
        self.endpoint = endpoint
        self.port = int(endpoint.rsplit(":", 1)[1])

    def decode_error(self) -> ssl.SSLError:
        """A real ``TLSV1_ALERT_DECODE_ERROR`` from this emulator: the alert its TLS listener
        sends when bytes on a connection do not parse as a TLS record."""
        ctx = ssl.create_default_context(cafile=str(self.config_dir / "ca.pem"))
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as raw:
            with ctx.wrap_socket(raw, server_hostname="127.0.0.1") as tls:
                os.write(tls.fileno(), b"not a TLS record")  # beneath the TLS layer
                try:
                    tls.recv(1)
                except ssl.SSLError as e:
                    return e
        raise AssertionError("the emulator answered a malformed record without an alert")

    @property
    def config_dir(self) -> Path:
        return config_dir(self.home, self.port)

    def env(self) -> dict[str, str]:
        """The AWS_* variables that point boto3 (and the AWS CLI) at this emulator."""
        d = self.config_dir
        return {
            "AWS_ENDPOINT_URL": self.endpoint,
            "AWS_CONFIG_FILE": str(d / "config"),
            "AWS_SHARED_CREDENTIALS_FILE": str(d / "emulator_credentials"),
            "AWS_CA_BUNDLE": str(d / "ca.pem"),
            "AWS_EC2_METADATA_DISABLED": "true",
            "AWS_DISABLE_HOST_PREFIX_INJECTION": "true",
            "AWS_REGION": REGION,
            "AWS_DEFAULT_REGION": REGION,
        }

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        if self._log is not None:
            self._log.close()


def config_dir(home: Path, port: int) -> Path:
    """Where the emulator on ``port`` keeps its per-run credentials, config and CA."""
    return home / ".aws" / "emulator" / str(port)


def wait_until_serving(home: Path, deadline: float, exited: Callable[[], bool]) -> str:
    """The endpoint of the emulator whose HOME is ``home``, once it answers its health check."""
    endpoint = _wait_for_endpoint(home, deadline, exited)
    _wait_for_health(endpoint, config_dir(home, int(endpoint.rsplit(":", 1)[1])), deadline)
    return endpoint


def _wait_for_endpoint(home: Path, deadline: float, exited: Callable[[], bool]) -> str:
    with open(home / "emulator.log") as log:
        while monotonic() < deadline:
            log.seek(0)
            for line in log:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                fields = record.get("fields", {}) if isinstance(record, dict) else {}
                if fields.get("message") == "emulator server information":
                    return str(fields["endpoint_url"])
            if exited():
                raise RuntimeError("emulator exited early:\n" + (home / "emulator.log").read_text())
            sleep(0.02)
    raise TimeoutError("emulator printed no endpoint")


def _wait_for_health(endpoint: str, run_dir: Path, deadline: float) -> None:
    ctx = ssl.create_default_context(cafile=str(run_dir / "ca.pem"))
    while monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{endpoint}/__admin/health", context=ctx, timeout=2) as r:
                if r.read() == b"ok":
                    return
        except OSError:
            pass
        sleep(0.02)
    raise TimeoutError("emulator never became healthy")
