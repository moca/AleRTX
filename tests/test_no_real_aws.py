"""The suite never reaches real AWS: tests/conftest.py fakes the credentials, disables the
instance metadata service, points every endpoint at a closed local port, and refuses, before it
is sent, any request to a host that isn't the emulator or a test-local fake: in its own
interpreter, and through tests/guard/sitecustomize.py in every child one."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore.httpsession import URLLib3Session


def test_a_client_made_without_the_emulator_fails_closed_before_it_sends(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []

    def send(self: Any, request: Any) -> None:
        sent.append(request.url)
        raise AssertionError(f"sent {request.url}")

    monkeypatch.setattr(URLLib3Session, "send", send)
    session = boto3.Session()

    with pytest.raises(Exception, match="sent https://127.0.0.1:9/"):
        session.client("sts", region_name="us-east-1").get_caller_identity()
    with pytest.raises(Exception, match="real AWS"):
        session.client("sts", region_name="us-east-1", endpoint_url="https://sts.amazonaws.com").get_caller_identity()

    assert sent == ["https://127.0.0.1:9/"]  # neither STS nor the instance metadata service
    credentials = session.get_credentials()
    assert credentials is not None and credentials.method == "env"
    assert credentials.access_key == "testing"


def child(code: str, **env: str) -> subprocess.CompletedProcess[str]:
    """``code`` in a child interpreter, its environment the suite's."""
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=os.environ | env,
                          timeout=60)


def test_a_child_interpreters_client_fails_closed_before_it_sends() -> None:
    result = child("import boto3; boto3.client('sts', region_name='us-east-1').get_caller_identity()")

    assert result.returncode != 0
    assert 'Could not connect to the endpoint URL: "https://127.0.0.1:9/"' in result.stderr, result.stderr


def test_a_child_whose_endpoint_names_real_aws_is_refused_before_it_sends() -> None:
    result = child("import boto3; boto3.client('sts', region_name='us-east-1').get_caller_identity()",
                   AWS_ENDPOINT_URL="https://sts.amazonaws.com")

    assert result.returncode != 0
    assert "refused to send to real AWS: https://sts.amazonaws.com" in result.stderr, result.stderr


def test_the_fake_terraforms_destroy_without_the_emulator_fails_closed(tmp_path: Path) -> None:
    fake = Path(__file__).with_name("fake_terraform.py")
    (tmp_path / "deploy.tfplan").write_text('["-destroy"]')
    (tmp_path / "terraform.tfvars.json").write_text('{"allowed_account_ids": ["000000000000"]}')

    result = subprocess.run(
        [sys.executable, str(fake), "apply", "-input=false", "deploy.tfplan"], cwd=tmp_path, capture_output=True,
        text=True, timeout=60, env=os.environ | {"TF_LOGFILE": str(tmp_path / "calls"),
                                                 "FAKE_APPLY_ACCOUNT": "000000000000", "FAKE_PLAN": "{}",
                                                 "FAKE_DESTROY": '{"tables": ["alertx-state"]}',
                                                 "AWS_DEFAULT_REGION": "us-east-1"})

    assert result.returncode != 0
    assert 'Could not connect to the endpoint URL: "https://127.0.0.1:9/"' in result.stderr, result.stderr


@pytest.mark.expects_group_violations
def test_resource_groups_calls_reach_neither_real_aws_nor_its_endpoint_beside_the_group_guard(
    monkeypatch: pytest.MonkeyPatch, groups_guarded: list[str]
) -> None:
    """The group guard (``groups_guarded``, every test) checks a call before botocore builds
    it; the real-AWS refusal runs after, on what would be sent: a call the group guard lets
    through still never leaves for real AWS, and one it fails is never sent at all."""
    sent: list[str] = []

    def send(self: Any, request: Any) -> None:
        sent.append(request.url)
        raise AssertionError(f"sent {request.url}")

    monkeypatch.setattr(URLLib3Session, "send", send)
    real = boto3.Session().client("resource-groups", region_name="us-east-1",
                                  endpoint_url="https://resource-groups.us-east-1.amazonaws.com")

    with pytest.raises(Exception, match="refused to send to real AWS"):
        real.list_group_resources(Group="pool")
    with pytest.raises(AssertionError, match="which EC2 doesn't know"):  # its own read: the closed port
        real.group_resources(Group="pool", ResourceArns=[
            "arn:aws:ec2:us-east-1:000000000000:capacity-reservation/cr-0123456789abcdef0"])
    with pytest.raises(Exception, match="sent https://127.0.0.1:9/"):
        boto3.Session().client("resource-groups", region_name="us-east-1").get_group(Group="pool")

    # The guard's own EC2 read, then GetGroup: both to the closed local port.
    assert sent == ["https://127.0.0.1:9/", "https://127.0.0.1:9/get-group"]
    assert len(groups_guarded) == 1
