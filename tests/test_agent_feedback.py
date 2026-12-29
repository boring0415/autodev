import json

import pytest

from autodev.agent import Agent
from autodev.state import AgentState, Phase
from autodev.tools.base import ToolResult
from autodev.tools.registry import default_tools

SUBMIT = {"action": "finish", "status": "success"}


def tool(name, **arguments):
    return {"action": "tool", "tool": name, "arguments": arguments}


def play(root, actions, *results):
    views = []
    replies = iter(actions)
    checks = iter(results)

    class Script:
        def generate(self, messages):
            views.append(json.loads(messages[-1]["content"]))
            item = next(replies)
            return item if isinstance(item, str) else json.dumps(item)

    class Runner:
        def run(self, context, *, command, timeout):
            assert command == ["fixed"]
            return next(checks)

    tools = default_tools()
    tools["run_command"] = Runner()
    state = AgentState(repository_path=str(root), task="fix", max_iterations=len(actions))
    agent = Agent(state, Script(), tools, verify_command=["fixed"])
    return agent.run(), views


def test_repeated_read_stops_early_and_does_not_fill_history(tmp_path):
    (tmp_path / "main.cpp").write_text("int main() {}")
    state, views = play(tmp_path, [tool("read_file", path="main.cpp")] * 12)
    assert 2 < state.llm_calls < 12 and state.current_phase == Phase.FAILED
    assert "repeat" in state.summary.lower() and "repeat" in views[2]["feedback"].lower()
    assert [call["tool"] for call in state.tool_history] == ["list_files", "read_file"]


def test_cycles_do_not_consume_the_entire_budget(tmp_path):
    pair = [tool("search_code", query="nothing"), tool("list_files")]
    state, _ = play(tmp_path, pair * 7)
    assert state.llm_calls < 14 and not state.verification_passed


def test_repeated_submit_requires_a_new_edit_but_can_recover(tmp_path):
    state, views = play(tmp_path, [
        tool("edit_file", path="f", content="wrong"), SUBMIT,
        {**SUBMIT, "summary": "trust me"}, tool("read_file", path="f"),
        tool("replace_text", path="f", old="wrong", new="fixed"), SUBMIT,
    ], ToolResult(False, {"exit_code": 8, "stdout": "expected 1.5"}), ToolResult(True, {"exit_code": 0}))
    assert state.verification_passed and state.verification_runs == 2
    assert "edit" in views[3]["feedback"].lower() and views[3]["test_result"]["exit_code"] == 8
    assert views[-1]["test_result"] is None
    assert "wrong" not in json.dumps(views[-1]["tool_history"])
    assert (tmp_path / "f").read_text() == "fixed"


def test_unchanged_failed_code_is_not_reverified_after_an_intervening_plan(tmp_path):
    state, views = play(tmp_path, [
        tool("edit_file", path="f", content="wrong"), SUBMIT,
        {"action": "plan", "items": ["I'll try again"]}, SUBMIT,
    ], ToolResult(False, {"exit_code": 8}))
    assert state.verification_runs == 1 and state.failure_phase == Phase.VERIFY
    assert "edit" in state.summary.lower() and not state.verification_passed


def test_recovery_after_invalid_json_and_a_single_fenced_action(tmp_path):
    edit = tool("edit_file", path="ok.txt", content="change")
    state, views = play(tmp_path, ["not json", "```json\n" + json.dumps(edit) + "\n```", SUBMIT],
                        ToolResult(True, {"exit_code": 0}))
    assert "Invalid action" in views[1]["feedback"]
    assert state.verification_passed and state.iteration == 3


def test_a_correction_of_an_invalid_phase_is_not_a_duplicate(tmp_path):
    edit = tool("edit_file", path="f", content="change")
    state, _ = play(tmp_path, [{**edit, "phase": "FINISH"}, edit, SUBMIT],
                    ToolResult(True, {"exit_code": 0}))
    assert state.verification_passed and state.modified_files == ["f"]


def test_persistent_invalid_actions_fail_without_using_the_entire_budget(tmp_path):
    state, _ = play(tmp_path, ["broken"] * 10)
    assert state.llm_calls == 3 and "Invalid action" in state.summary
    assert not state.verification_runs and not state.modified_files


@pytest.mark.parametrize("reply", [
    'prefix {"action":"tool","tool":"edit_file","arguments":{"path":"x","content":"unsafe"}}',
    '{"action":"bad","action":"tool","tool":"edit_file","arguments":{"path":"x","content":"unsafe"}}',
    '{"action":"tool","tool":"edit_file","arguments":{"path":"x","content":"unsafe"},"n":NaN}',
    r'{"action":"plan","items":["\ud800"]}',
])
def test_bad_actions_cannot_mutate_or_poison_the_next_prompt(tmp_path, reply):
    state, views = play(tmp_path, [reply, {"action": "finish", "status": "failure"}])
    assert not state.modified_files and not (tmp_path / "x").exists()
    assert "Invalid action" in views[-1]["feedback"]
    json.dumps(views, ensure_ascii=False).encode("utf-8")


def test_search_context_is_structured_and_retains_the_first_diagnostic(tmp_path):
    (tmp_path / "lib.cpp").write_text(("return " + "x" * 500 + "\n") * 200)
    diagnostic = "src/lib.cpp:123:4: error: no matching function"
    stderr = diagnostic + "\n" + "unhelpful detail\n" * 1000 + "build failed"
    state, views = play(tmp_path, [
        tool("search_code", query="return"), tool("read_file", path="lib.cpp", start_line=120, end_line=125),
        tool("edit_file", path="new.txt", content="candidate"), SUBMIT,
        {"action": "finish", "status": "failure"},
    ], ToolResult(False, {"exit_code": 2, "stderr": stderr}, "exit 2"))
    search = views[1]["tool_history"][-1]["result"]
    assert isinstance(search["output"], list) and search["output"][0]["line"] == 1
    assert len(json.dumps(search)) < 7000 and search["truncated"]
    assert diagnostic in views[-1]["feedback"] and diagnostic in views[-1]["test_result"]["stderr"]
    assert "build failed" in views[-1]["test_result"]["stderr"]
    assert not state.verification_passed
