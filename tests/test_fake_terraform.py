"""The fake terraform's destroy waits, as the provider does, until a schedule group no longer reads
DELETING (the emulator holds it there for about 0.5 s), in short polls rather than fixed 0.5 s ones."""

import time

import boto3
import pytest

import fake_terraform
from emulator import Emulator


def test_a_destroy_returns_once_the_schedule_group_is_gone_polling_briefly(
    emulator: Emulator, monkeypatch: pytest.MonkeyPatch
) -> None:
    scheduler = boto3.client("scheduler")
    scheduler.create_schedule_group(Name="alertx")
    polls: list[float] = []
    real = time.sleep

    def sleep(seconds: float) -> None:
        polls.append(seconds)
        real(seconds)

    monkeypatch.setattr(time, "sleep", sleep)

    fake_terraform.destroy({"schedule_groups": ["alertx"]})

    with pytest.raises(scheduler.exceptions.ResourceNotFoundException):
        scheduler.get_schedule_group(Name="alertx")
    assert polls and max(polls) <= 0.05
