import pytest

from autodev.agent import Agent
from autodev.state import AgentState, CommandResult


def test_agent_respects_max_iterations():
    state = AgentState(task="fix", repository_path=".", iteration=2, max_iterations=2)
    assert not Agent(state).can_iterate()


def test_max_iterations_must_be_positive():
    with pytest.raises(ValueError):
        AgentState(task="fix", repository_path=".", max_iterations=0)


def test_earlier_ctest_inventories_can_still_be_loaded():
    result = CommandResult.model_validate_json('{"exit_code":0,"ctest_cases":[["old regression","Passed"]]}')
    assert result.test_cases == [("old regression", "Passed")]
    assert CommandResult.model_validate(result.model_dump()) == result
