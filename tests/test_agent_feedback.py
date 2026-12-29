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


@pytest.mark.parametrize("name", ["read_file", "search_code", "list_files"])
def test_equivalent_paths_and_defaults_cannot_repeat_the_same_observation(tmp_path, name):
    (tmp_path / "main.cpp").write_text("int main() {}")
    actions = []
    for i in range(1, 10):
        if name == "list_files":
            args = {"path": "./" * i}
        elif name == "search_code":
            args = {"path": "./" * i + "main.cpp", "query": "main", "pattern": None}
        else:
            args = {"path": "./" * i + "main.cpp", **({"start_line": 1, "end_line": None} if i % 2 else {})}
        actions.append(tool(name, **args))
    state, _ = play(tmp_path, actions)
    assert state.llm_calls <= 3 and state.current_phase == Phase.FAILED
    assert [call["tool"] for call in state.tool_history].count(name) == 1


def test_edits_retire_old_search_hits_and_patches_but_keep_other_files(tmp_path):
    (tmp_path / "source.cpp").write_text("int original = 0;\n")
    (tmp_path / "doc.md").write_text("original description\n")
    args = {"path": "source.cpp"}
    state, views = play(tmp_path, [
        tool("search_code", query="original"), tool("read_file", **args),
        tool("replace_text", **args, old="original", new="first_attempt"), tool("git_diff"),
        tool("replace_text", **args, old="first_attempt", new="final_value"), tool("git_diff"),
        SUBMIT,
    ], ToolResult(True, {"exit_code": 0}))
    assert state.verification_passed
    search, _, _, old, _, current = views[-1]["tool_history"]
    assert [hit["path"] for hit in search["result"]["output"]] == ["doc.md"]
    assert "edited" in old["result"]["output"] and "first_attempt" not in json.dumps(views[-1])
    assert "+int final_value = 0;" in current["result"]["output"]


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


def test_mixed_actions_are_rejected_before_writing_or_submitting(tmp_path):
    edit = tool("edit_file", path="new.txt", content="actual edit")
    state, views = play(tmp_path, [
        {**edit, "status": "failure"}, edit, {**SUBMIT, "tool": "read_file"}, SUBMIT,
    ], ToolResult(True, {"exit_code": 0}))
    assert views[1]["modified_files"] == [] and "only one tool" in views[1]["feedback"]
    assert "only one finish" in views[3]["feedback"]
    assert state.verification_passed and state.iteration == 4 and state.verification_runs == 1


def test_rewritten_edits_cannot_repeat_an_identical_permission_error_forever(tmp_path):
    (tmp_path / "code.cpp").write_text("original")
    edits = [tool("edit_file", path="code.cpp", content=f"candidate {i}") for i in range(10)]
    state, views = play(tmp_path, edits)
    assert state.iteration == 3 and not state.modified_files
    assert "Repeated error" in views[2]["feedback"] and "read_file" in state.summary
    assert (tmp_path / "code.cpp").read_text() == "original"


def test_missing_files_and_a_corrected_read_can_still_recover(tmp_path):
    (tmp_path / "source").write_text("old")
    state, views = play(tmp_path, [
        *[tool("read_file", path=f"missing{i}") for i in range(3)],
        tool("edit_file", path="source", content="wrong"),
        tool("edit_file", path="source", content="wrong again"),
        tool("read_file", path="source"), tool("edit_file", path="source", content="fixed"), SUBMIT,
    ], ToolResult(True, {"exit_code": 0}))
    assert state.verification_passed
    assert "missing0" in views[1]["feedback"] and str(tmp_path) not in json.dumps(views)
    assert "Repeated error" in views[5]["feedback"]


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


def test_reworded_plans_cannot_keep_an_identical_read_loop_alive(tmp_path):
    (tmp_path / "source").write_text("original")
    actions = []
    for step in range(10):
        actions.extend([tool("read_file", path="source"), {"action": "plan", "items": [f"try {step}"]}])
    state, _ = play(tmp_path, actions)
    assert state.iteration < 10 and not state.verification_passed
    assert [row["tool"] for row in state.tool_history] == ["list_files", "read_file"]


def test_rereading_a_range_restores_permission_for_a_local_edit(tmp_path):
    (tmp_path / "source").write_text("first\nsecond\n")
    first = tool("read_file", path="source", start_line=1, end_line=1)
    state, views = play(tmp_path, [
        first, tool("read_file", path="source", start_line=2),
        {"action": "plan", "items": ["Only change the first line"]}, first,
        tool("replace_text", path="source", old="first", new="changed"), SUBMIT,
    ], ToolResult(True, {"exit_code": 0}))
    assert state.verification_passed and (tmp_path / "source").read_text() == "changed\nsecond\n"
    assert "Last turn" in views[-1]["next_step"]


def test_alternating_known_failures_are_not_reexecuted(tmp_path):
    actions = [act for content in "ABABABAB" for act in (tool("edit_file", path="f", content=content), SUBMIT)]
    failed = ToolResult(False, {"exit_code": 8, "stderr": "expected C"})
    state, views = play(tmp_path, actions, failed, failed)
    assert not state.verification_passed and state.failure_phase == Phase.VERIFY
    assert state.verification_runs == 2 and state.iteration < len(actions)
    assert "already failed" in views[6]["feedback"] and "expected C" in views[6]["feedback"]


@pytest.mark.parametrize("retry", [True, False])
def test_new_strategy_can_succeed_and_timeouts_are_not_cached(tmp_path, retry):
    actions = [act for content in "ABAC" for act in (tool("edit_file", path="f", content=content), SUBMIT)]
    failure = ToolResult(False, {"exit_code": 8})
    first = ToolResult(False, {"timed_out": True}) if retry else failure
    checks = [first, failure] + ([failure] if retry else []) + [ToolResult(True, {"exit_code": 0})]
    state, _ = play(tmp_path, actions, *checks)
    assert state.verification_passed and state.verification_runs == len(checks)
    assert (tmp_path / "f").read_text() == "C"


@pytest.mark.parametrize("inconclusive", [
    ToolResult(False, {"exit_code": 125, "stderr": "Docker could not create the sandbox"}),
    ToolResult(False, {"timed_out": True}),
])
def test_temporary_failure_allows_one_explicit_retry_without_a_dummy_edit(tmp_path, inconclusive):
    edit = tool("edit_file", path="source", content="ready")
    state, views = play(tmp_path, [edit, SUBMIT, SUBMIT], inconclusive, ToolResult(True, {"exit_code": 0}))
    assert "unchanged edits once" in views[-1]["feedback"]
    assert state.verification_passed and state.verification_runs == 2 and state.iteration == 3
    assert state.modified_files == ["source"] and (tmp_path / "source").read_text() == "ready"


def test_repeated_sandbox_failure_stops_without_exhausting_the_budget(tmp_path):
    failure = ToolResult(False, {"exit_code": 125, "stderr": "mount failed"})
    state, _ = play(tmp_path, [tool("edit_file", path="source", content="ready"), SUBMIT,
                               tool("read_file", path="source"), SUBMIT, SUBMIT], failure, failure)
    assert not state.verification_passed and state.verification_runs == 2
    assert state.iteration == 4 and state.failure_phase == Phase.VERIFY and "mount failed" in state.summary


@pytest.mark.parametrize("last", [tool("read_file", path="source"), {"action": "plan", "items": ["fix"]}])
def test_budget_expiry_after_inspection_remembers_the_failed_check(tmp_path, last):
    state, _ = play(tmp_path, [tool("edit_file", path="source", content="attempt"), SUBMIT, last],
                    ToolResult(False, {"exit_code": 8, "stderr": "failed case"}))
    assert not state.verification_passed and "exit 8" in state.summary
    assert state.verification_runs == 1 and state.test_result.exit_code == 8
