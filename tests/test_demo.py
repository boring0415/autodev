"""Installed demo flow, independent of the caller's working directory."""

import json
import subprocess
from pathlib import Path

import pytest

from autodev import demo
from autodev.cli import app
from autodev.records import RunRecord, run_directories
from autodev.sandbox.docker_runner import DockerRunner
from autodev.state import CommandResult


def test_demo_uses_only_packaged_assets_and_offline_replies(tmp_path, cli_home, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "Dockerfile.sandbox.cpp").write_text("UNTRUSTED")
    (tmp_path / "pyproject.toml").touch()
    real = subprocess.run
    recipes = []
    snapshots = []

    def build(argv, **kwargs):
        if argv[:2] == ["docker", "build"]:
            assert argv[-1] == "-"
            recipes.append(kwargs["stdin"].read())
            return subprocess.CompletedProcess(argv, 0)
        return real(argv, **kwargs)

    def run(self, command, **kwargs):
        assert self.image == "pinned"
        root = kwargs["repository_root"]
        repo = root if isinstance(root, Path) else root.repository_root
        contents = (repo / "average.cpp").read_text(encoding="utf-8")
        snapshots.append(contents)
        success = demo.FIXED in contents
        summary = ("100% tests passed, 0 tests failed out of 1" if success
                   else "fractional: expected 1.5, got 1\n0% tests passed, 1 tests failed out of 1")
        output = "1/1 Test #1: fractional ... " + ("Passed" if success else "***Failed") + "\n" + summary
        return CommandResult(stdout=output, exit_code=0 if success else 8)

    monkeypatch.setattr(subprocess, "run", build)
    monkeypatch.setattr(demo, "check_image", lambda _: "pinned")
    monkeypatch.setattr(DockerRunner, "run", run)
    assert app(["demo", "--build"]) == 0
    output = capsys.readouterr().out
    assert "no model API calls" in output
    assert "VERIFY  Checking candidate 1 in Docker" in output and "Verification exit 8" in output
    assert "fractional: expected 1.5, got 1" in output
    assert output.count("baseline: exit") == 1 and "Before edits:" not in output
    assert "read_file" not in output and "Read average.cpp" in output
    assert recipes == [(demo.assets() / "Dockerfile.sandbox.cpp").read_bytes()]
    assert recipes[0] != b"UNTRUSTED"
    assert len(snapshots) == 4 and demo.WRONG in snapshots[1] and snapshots[2] == snapshots[3]
    directory, = run_directories()
    record = RunRecord.read(directory)
    assert record.model == "scripted" and record.verified and record.usage.requests == 0
    assert record.state.verification_runs == 2 and record.state.llm_calls == 8
    assert app(["history"]) == 0 and "demo [scripted]" in capsys.readouterr().out
    assert app(["show", "--diff"]) == 0
    assert demo.FIXED in capsys.readouterr().out
    assert json.loads((directory / "independent-verification.json").read_text())["exit_code"] == 0


def test_prepare_refuses_an_existing_destination(tmp_path, cli_home, monkeypatch):
    monkeypatch.setattr(demo, "check_image", lambda _: "pinned")
    target = tmp_path / "already here"
    target.mkdir()
    (target / "original").write_text("user")
    assert app(["demo", "--prepare", str(target)]) == 1
    assert list(target.iterdir()) == [target / "original"]
    assert (target / "original").read_text() == "user"


def test_missing_assets_are_an_actionable_error(tmp_path, monkeypatch):
    monkeypatch.setattr(demo, "__file__", str(tmp_path / "site-packages/autodev/demo.py"))
    monkeypatch.setattr(demo, "files", lambda _: [])
    with pytest.raises(ValueError, match="Reinstall"):
        demo.assets()
