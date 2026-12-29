"""Relevance and visibility on repositories larger than the model's inventory window."""

import json

from autodev.agent import Agent
from autodev.state import AgentState
from autodev.tools.registry import default_tools
from autodev.workspace import ToolContext


def test_large_inventory_highlights_task_build_and_tests(make_repo):
    files = {f"assets/test_documentation/generated_page_{i:04}.md": "doc" for i in range(200)}
    files.update({"CMakeLists.txt": "", "include/DurationParser.hpp": "", "src/duration.cpp": "",
                  "tests/test_duration.cpp": "", ".env": "private", ".ssh/key": "private"})
    repo = make_repo(files)
    views = []

    class Inspect:
        def generate(self, messages):
            views.append(json.loads(messages[-1]["content"]))
            if len(views) == 1:
                return json.dumps({"action": "tool", "tool": "list_files", "arguments": {"path": "assets"}})
            return json.dumps({"action": "finish", "status": "failure"})

    state = AgentState(task="修复 parse_duration and unit tests", repository_path=str(repo))
    Agent(state, Inspect(), default_tools(), verify_command=["check"]).run()
    first = views[0]["tool_history"][0]["result"]
    assert first["truncated"] and first["total"] == 204
    assert first["directories"] == [{"path": "assets", "files": 200}, {"path": "include", "files": 1},
                                    {"path": "src", "files": 1}, {"path": "tests", "files": 1}]
    assert {"CMakeLists.txt", "include/DurationParser.hpp", "src/duration.cpp",
            "tests/test_duration.cpp"}.issubset(first["output"])
    assert len(json.dumps(first)) < 6000
    second = views[1]["tool_history"][-1]["result"]
    assert second["directories"] == [{"path": "assets/test_documentation", "files": 200}]
    assert all(path.startswith("assets/") for path in second["output"])
    assert ".env" not in json.dumps(views) and ".ssh" not in json.dumps(views)


def test_filename_globs_narrow_both_tools_and_preserve_visibility(make_repo):
    repo = make_repo({"src/core/clock.cpp": "match", "src/time.cpp": "match", "tests/clock.cpp": "match",
                      "src/.env": "match", "src/clock.key": "match", "src/build/clock.cpp": "match"})
    (repo / "src/local-clock.cpp").write_text("match")
    ctx = ToolContext(repo)
    tools = default_tools()
    assert tools["list_files"].run(ctx, path="./", pattern="*clock*").output == [
        "src/core/clock.cpp", "tests/clock.cpp"]
    assert tools["search_code"].run(ctx, path="src", pattern="cl?ck.*", query="match").output == [
        {"path": "src/core/clock.cpp", "line": 1, "text": "match"}]
    for pattern in ("", "../*", "src/*.cpp", b"b", "x" * 257, False):
        assert not tools["list_files"].run(ctx, pattern=pattern).ok
    assert "pattern" in tools["list_files"].run(ctx, path="*.cpp").error
    assert not tools["replace_text"].run(ctx, path="src/core/clock.cpp", old="match", new="unread").ok


def test_long_line_search_shows_the_match_and_its_column(tmp_path):
    (tmp_path / "source.cpp").write_text("x" * 900 + "needle" + "y" * 900)
    result = default_tools()["search_code"].run(ToolContext(tmp_path), query="needle")
    row, = result.output
    assert row["column"] == 901 and row["truncated"]
    assert "needle" in row["text"] and len(row["text"]) == 512


def test_search_stops_at_the_match_limit_without_traversing_unrelated_files(tmp_path, monkeypatch):
    (tmp_path / "first").write_text("match\n" * 100)
    (tmp_path / "later").write_text("match\n")
    context = ToolContext(tmp_path)
    visited = []
    check = context.safe_path

    def inspect(name, **options):
        visited.append(name)
        return check(name, **options)

    monkeypatch.setattr(context, "safe_path", inspect)
    result = default_tools()["search_code"].run(context, query="match")
    assert result.ok and len(result.output) == 100 and visited == ["first"]
    assert context.files() == ["first", "later"]


def test_parent_is_checked_at_the_time_of_use(make_repo):
    repo = make_repo({"first": "ordinary", "lib/source": "ordinary"})
    context = ToolContext(repo)
    paths = context.visible_files()
    assert next(paths) == ("first", repo / "first")
    (repo / "lib" / ".git").write_text("gitdir: elsewhere\n")
    assert list(paths) == []
    assert context.files() == ["first"]
    assert list(context.search_sources("lib", None)) == []
