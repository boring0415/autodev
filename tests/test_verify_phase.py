import json

import pytest

from autodev.agent import Agent
from autodev.state import AgentState, Phase
from autodev.tools.base import ToolResult
from autodev.tools.registry import default_tools


VERIFY = ["ctest", "--output-on-failure"]
FINISH = {"action": "finish", "status": "success", "summary": "Fixed both files"}


def tool(name, **arguments):
    return {"action": "tool", "tool": name, "arguments": arguments}


def run(tmp_path, actions, result=None):
    class Provider:
        def generate(self, messages):
            return json.dumps(actions.pop(0))

    class Runner:
        def run(self, context, *, command, timeout):
            calls.append(command)
            return result if result is not None else ToolResult(True, {"exit_code": 0})

    state = AgentState(task="fix", repository_path=str(tmp_path), max_iterations=len(actions))
    calls = []
    tools = default_tools()
    tools["run_command"] = Runner()
    return Agent(state, Provider(), tools, verify_command=VERIFY).run(), calls


def test_multiple_edits_finish_then_verify_on_final_turn(tmp_path):
    state, calls = run(tmp_path, [tool("edit_file", path="a", content="first"),
                                  tool("edit_file", path="b", content="second"), FINISH])
    assert calls == [VERIFY]
    assert state.iteration == 3 and state.modified_files == ["a", "b"]
    assert state.test_result.exit_code == 0 and state.verification_runs == 1
    assert state.verification_passed and state.current_phase == Phase.FINISH
    assert (tmp_path / "a").read_text() == "first"
    assert (tmp_path / "b").read_text() == "second"


@pytest.mark.parametrize("response", [
    ToolResult(True, {"exit_code": 0, "timed_out": True}),
    ToolResult(True, {"exit_code": False}),
    ToolResult(False, {"exit_code": 0}),
    ToolResult(False, error="Docker unavailable"),
])
def test_untrustworthy_command_result_cannot_pass(tmp_path, response):
    state, calls = run(tmp_path, [tool("edit_file", path="a", content="fix"), FINISH], response)
    assert calls == [VERIFY]
    assert not state.verification_passed and state.failure_phase == Phase.VERIFY
    assert state.modified_files == ["a"]
    assert "Iteration limit" in state.summary


def test_zero_exit_cannot_overrule_a_runner_rejection(tmp_path):
    state, _ = run(tmp_path, [tool("edit_file", path="a", content="fix"), FINISH],
                   ToolResult(False, {"exit_code": 0}, "snapshot changed"))
    assert not state.verification_passed and state.verification_issue == "snapshot changed"
    assert "snapshot changed" in state.summary and "exited 0" not in state.summary


@pytest.mark.parametrize("attempt", [
    FINISH,
    {"action": "finish", "status": "verified"},
    {"action": "tool", "phase": "FINISH", "tool": "run_command"},
])
def test_model_cannot_choose_success(tmp_path, attempt):
    state, calls = run(tmp_path, [attempt])
    assert not calls and not state.verification_passed and state.current_phase == Phase.FAILED


def test_edit_reverted_to_original_is_not_a_fix(tmp_path):
    (tmp_path / "a").write_text("old")
    state, calls = run(tmp_path, [tool("read_file", path="a"), tool("edit_file", path="a", content="new"),
                                  tool("edit_file", path="a", content="old"), FINISH])
    assert not calls and not state.modified_files and not state.verification_passed


def test_model_command_cannot_supply_verification_evidence(tmp_path):
    state, calls = run(tmp_path, [tool("edit_file", path="a", content="fix"),
                                  tool("run_command", command=["true"], timeout=30)])
    assert calls == [["true"]] and state.test_result is None
    assert not state.verification_passed and state.current_phase == Phase.FAILED


def test_new_edit_invalidates_previous_failure_result(tmp_path):
    state, calls = run(tmp_path, [tool("edit_file", path="a", content="wrong"), FINISH,
                                  tool("edit_file", path="a", content="fix")],
                       ToolResult(False, {"exit_code": 8, "stdout": "failed"}))
    assert calls == [VERIFY] and state.test_result is None
    assert state.verification_runs == 1 and not state.verification_passed
