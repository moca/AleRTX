"""Every test that uses an emulator, directly or through a fixture that does, is marked
``emulator``, so ``-m "not emulator"`` runs the fast tier (CONTRIBUTING.md)."""

import pytest

from emulator import Emulator
from harness import World


def test_a_test_using_the_emulator_is_marked(emulator: Emulator, request: pytest.FixtureRequest) -> None:
    assert request.node.get_closest_marker("emulator")


def test_a_test_using_it_through_a_fixture_is_marked(world: World, request: pytest.FixtureRequest) -> None:
    assert request.node.get_closest_marker("emulator")


def test_a_test_using_an_unstarted_one_is_marked(unstarted_emulator: Emulator,
                                                 request: pytest.FixtureRequest) -> None:
    assert request.node.get_closest_marker("emulator")


def test_a_test_without_it_is_not(request: pytest.FixtureRequest) -> None:
    assert request.node.get_closest_marker("emulator") is None
