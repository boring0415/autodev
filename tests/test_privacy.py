"""The model credential is only for the HTTP authorization header."""

import subprocess

import pytest

from autodev.privacy import check_public, redact
from autodev.repository import git
from autodev.sandbox.docker_runner import DockerRunner
from autodev.tools.registry import default_tools
from autodev.workspace import ToolContext

KEY = "fixture-key-only-01234"


def test_short_placeholder_does_not_corrupt_exit_or_test_words(monkeypatch):
    line = "example.cpp: exit 0. All tests passed."
    for placeholder in ("x", "test"):
        monkeypatch.setenv("LLM_API_KEY", placeholder)
        assert redact(line) == line
        assert redact("Bearer " + placeholder) == "Bearer [redacted]"
        with pytest.raises(ValueError, match="API key"):
            check_public("LLM_API_KEY=" + placeholder, "settings")


def test_tracked_key_is_blocked_even_across_snapshot_chunks(make_repo, monkeypatch):
    original = "a" * (65536 - 3) + KEY + "\n"
    repo = make_repo({"source.txt": original})
    monkeypatch.setenv("LLM_API_KEY", KEY)
    ctx = ToolContext(repo)
    tools = default_tools()
    assert not tools["read_file"].run(ctx, path="source.txt").ok
    assert not tools["search_code"].run(ctx, query="fixture").output
    assert not tools["edit_file"].run(ctx, path="new.txt", content=KEY).ok
    monkeypatch.setattr("shutil.which", lambda _: "docker")
    monkeypatch.setattr(DockerRunner, "_execute", lambda *a: pytest.fail("Docker should not start"))
    result = DockerRunner().run(["true"], repository_root=ctx)
    assert result.exit_code == 125 and "API key" in result.stderr and KEY not in result.stderr
    assert (repo / "source.txt").read_text() == original and not ctx.diff()


def test_child_environment_has_no_model_key(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_API_KEY", KEY)
    calls = []

    def child(argv, **kwargs):
        calls.append(argv[0])
        assert "LLM_API_KEY" not in kwargs["env"]
        assert "PATH" in kwargs["env"]
        return subprocess.CompletedProcess(argv, 1, stderr="test")

    monkeypatch.setattr(subprocess, "run", child)
    monkeypatch.setattr("shutil.which", lambda _: "docker")
    git(tmp_path, "status")
    DockerRunner().run(["true"], repository_root=tmp_path)
    assert calls == ["git", "docker"]
