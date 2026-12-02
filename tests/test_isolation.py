"""No test sees the stack the previous one left, through the suite's real fixtures, and a warm
spare's start shares nothing with the running test's process (tests/spares.py)."""

from pathlib import Path

import pytest

pytest_plugins = ["pytester"]

TESTS = Path(__file__).parent


@pytest.mark.emulator  # its run's tests start emulators
def test_tests_run_in_order_see_nothing_of_each_other(pytester: pytest.Pytester,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTEST_ADDOPTS", "")  # one worker: no -n from the environment
    root = TESTS.parent
    result = pytester.runpytest_subprocess(
        str(TESTS / "in_order.py"), "-p", "no:xdist", "-p", "no:cacheprovider", "-o", "addopts=",
        "-c", str(root / "pyproject.toml"), "--rootdir", str(root), "-v")

    result.assert_outcomes(passed=3)
    assert [line.split("::")[1].split()[0] for line in result.outlines if "PASSED" in line] == [
        "test_a_test_leaves_a_bucket_a_cancelled_reservation_and_an_item",
        "test_the_next_test_sees_none_of_it",
        "test_a_spare_starts_in_a_process_of_its_own",
    ]
