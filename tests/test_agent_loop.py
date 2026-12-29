import json

import pytest

from autodev.agent import Agent
from autodev.providers import ProviderError
from autodev.state import AgentState, Phase
from autodev.tools.registry import default_tools


def test_invalid_actions_get_bounded_feedback(tmp_path, monkeypatch):
    (tmp_path / "entry.py").touch()
    monkeypatch.setenv("LLM_API_KEY", "sensitive-key")
    views = []
    actions = iter(["[]", '{"action":"tool","tool":"run_command","phase":[]}',
                    '{"action":"finish","status":"failure","summary":"blocked sensitive-key"}'])

    class Provider:
        def generate(self, messages):
            views.append(json.loads(messages[-1]["content"]))
            return next(actions)

    state = AgentState(task="fix", repository_path=str(tmp_path), max_iterations=3)
    path = tmp_path / "events.jsonl"
    result = Agent(state, Provider(), default_tools(), path, ["verify"]).run()
    assert result.current_phase is Phase.FAILED
    assert result.iteration == result.llm_calls == 3
    assert result.duration_seconds is not None
    assert "entry.py" in views[0]["tool_history"][0]["result"]["output"]
    assert views[0]["verification_command"] == ["verify"]
    assert "JSON object" in views[1]["feedback"]
    assert "phase" in views[2]["feedback"]
    assert result.summary == "blocked [redacted]"
    records = [json.loads(line) for line in path.read_text().splitlines()]
    assert records[-1]["event"] == "run_end" and records[-1]["status"] == "failed"
    assert "sensitive-key" not in path.read_text()


def test_provider_failure_is_reported_including_run_end(tmp_path):
    class Offline:
        def generate(self, messages):
            raise ProviderError("Model service returned HTTP 503.")

    path = tmp_path / "events.jsonl"
    state = AgentState(task="fix", repository_path=str(tmp_path))
    result = Agent(state, Offline(), default_tools(), path, ["verify"]).run()
    assert result.current_phase == Phase.FAILED
    assert result.failure_phase == Phase.ANALYZE
    assert result.llm_calls == 1
    assert "HTTP 503" in result.summary
    assert json.loads(path.read_text().splitlines()[-1])["event"] == "run_end"


@pytest.mark.parametrize(("blocked", "turns"), [
    ("Requesting next action", 0), ("Checking candidate 1 in Docker", 2),
])
def test_pre_call_checkpoint_failure_does_not_count_an_attempt(tmp_path, blocked, turns):
    replies = iter([{"action": "tool", "tool": "edit_file", "arguments": {"path": "f", "content": "new"}},
                    {"action": "finish", "status": "success"}])
    requests = []

    class Provider:
        def generate(self, messages):
            requests.append(messages)
            return json.dumps(next(replies))

    def checkpoint(agent):
        if agent.state.activity == blocked:
            raise OSError("out of space")

    state = AgentState(task="add file", repository_path=str(tmp_path))
    Agent(state, Provider(), default_tools(), verify_command=["check"], checkpoint=checkpoint).run()
    assert state.final_status == "failed" and "out of space" in state.summary
    assert state.llm_calls == len(requests) == turns
    assert state.verification_runs == 0 and not state.test_result


def test_interrupted_run_records_partial_edit(tmp_path):
    class Interrupted:
        def generate(self, messages):
            if (tmp_path / "draft.txt").exists():
                raise KeyboardInterrupt
            return json.dumps({"action": "tool", "tool": "edit_file",
                               "arguments": {"path": "draft.txt", "content": "work in progress"}})

    state = AgentState(task="fix", repository_path=str(tmp_path))
    record = tmp_path / "events.jsonl"
    Agent(state, Interrupted(), default_tools(), record, ["verify"]).run()
    assert state.current_phase == Phase.FAILED and state.modified_files == ["draft.txt"]
    assert (tmp_path / "draft.txt").read_text() == "work in progress"
    assert json.loads(record.read_text().splitlines()[-1])["message"] == "Interrupted by user."


@pytest.mark.parametrize("command", [None, []])
def test_missing_verification_fails_before_edits(tmp_path, command):
    state = AgentState(task="fix", repository_path=str(tmp_path))
    result = Agent(state, tools=default_tools(), verify_command=command).run()
    assert result.failure_phase == Phase.VERIFY
    assert not result.llm_calls and not result.verification_passed
