"""Cancel before the wrapper has heard that it may start the command."""
# ruff: noqa: F811 (imported fixtures)
import pytest

from test_paused_in_queue import before_the_answer
from test_run_retry import run, runs, world  # noqa: F401 (fixtures)


@pytest.mark.parametrize("answer", ["create_job", "request_lease"])
def test_cancel_before_the_answer_prevents_the_start(world, run, answer):
    world.free()
    before_the_answer(world, answer, world.core.cancel)
    assert run("--strict")[:2] == (1, 0)
    assert len(world.mine()) == 1
