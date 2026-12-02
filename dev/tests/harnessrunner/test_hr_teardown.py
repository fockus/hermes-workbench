"""A background step never outlives its test (G10): the test's isolated home is torn down only after every
Background call ended, so nothing it writes lands in the real ~/.hermes the teardown restores."""

import time

import pytest
from hr_steps import Background, join_background


def test_join_background_waits_for_every_running_call():
    finished = []
    Background(lambda: (time.sleep(0.5), finished.append(True)))

    join_background(10)

    assert finished == [True]


def test_join_background_fails_loudly_for_a_call_that_does_not_end():
    Background(time.sleep, 1.5)

    with pytest.raises(AssertionError, match="outlived"):
        join_background(0.2)
    join_background(10)
