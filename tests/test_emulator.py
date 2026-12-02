"""The emulator helper: it never leaves a process behind, and its TLS alerts fail no test."""

import ssl
from typing import Any

import boto3
import pytest
from botocore.awsrequest import AWSPreparedRequest
from botocore.exceptions import SSLError
from botocore.httpsession import URLLib3Session

from emulator import Emulator
from harness import World, notify_request


def test_a_start_that_times_out_leaves_no_emulator_running(unstarted_emulator: Emulator) -> None:
    emu = unstarted_emulator

    with pytest.raises(TimeoutError):
        emu.start(timeout_s=0)

    assert emu.proc is not None
    assert emu.proc.poll() is not None


def test_the_emulator_answers_bytes_that_are_not_a_tls_record_with_decode_error(
    emulator: Emulator,
) -> None:
    assert "TLSV1_ALERT_DECODE_ERROR" in str(emulator.decode_error())


def test_a_cycle_survives_one_emulator_tls_alert_on_a_stack_call(
    world: World, emulator: Emulator
) -> None:
    """The emulator now and then answers a connection with a fatal TLS alert.
    The stack's clients never retry, so one alert must not fail a scenario test."""
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    alert = emulator.decode_error()
    sent: list[str] = []

    def one_alert(request: AWSPreparedRequest, **_: Any) -> None:
        sent.append(request.url)
        if len(sent) == 1:
            raise SSLError(endpoint_url=request.url, error=alert)

    boto3.DEFAULT_SESSION.events.register("before-send.dynamodb.GetItem", one_alert)
    result = world.run_cycle()

    assert len(sent) >= 2, "the alert was never retried"
    assert result["transient_requests"] == []
    assert [(a.kind, a.request) for a in world.alerts()] == [("available", "g4dn")]


def test_a_publish_whose_accepted_reply_is_lost_to_a_tls_alert_is_not_resent(
    world: World, emulator: Emulator
) -> None:
    """A write the emulator accepted must not be replayed: the stack sees the error once."""
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    alert = emulator.decode_error()
    wire = URLLib3Session(verify=str(emulator.config_dir / "ca.pem"))
    sent: list[int] = []

    def accept_then_lose_reply(request: AWSPreparedRequest, **_: Any) -> None:
        sent.append(wire.send(request).status_code)
        raise SSLError(endpoint_url=request.url, error=alert)

    boto3.DEFAULT_SESSION.events.register("before-send.sns.Publish", accept_then_lose_reply)
    result = world.run_cycle()

    assert sent == [200], "the accepted Publish was resent"
    assert result["transient_requests"] == ["g4dn"]
    assert [(a.kind, a.request) for a in world.alerts()] == [("available", "g4dn")]


def test_a_read_that_fails_with_another_tls_error_is_not_resent(world: World) -> None:
    """Only the emulator's decode alert is retried; e.g. a failed certificate check is real."""
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    unverified = ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")
    sent: list[bytes] = []

    def bad_certificate(request: AWSPreparedRequest, **_: Any) -> None:
        if world.table_name.encode() not in request.body:
            return  # the Requests document's read
        sent.append(request.body)
        raise SSLError(endpoint_url=request.url, error=unverified)

    boto3.DEFAULT_SESSION.events.register("before-send.dynamodb.GetItem", bad_certificate)
    result = world.run_cycle()

    # The Request's shared item, then its Candidate's item for the diagnostic: each read once.
    assert sent and len(sent) == len(set(sent)), "the certificate failure was retried"
    assert result["transient_requests"] == ["g4dn"]
    assert world.alerts() == []
