"""Check shell behavior from outside the checkout, including encodings and usage errors."""

import json
import os
import subprocess
import sys

import pytest

from autodev import __version__
from autodev.cli import app
from autodev.config import Settings


def test_no_arguments_shows_a_starting_point_and_typos_suggest_commands(cli_home, capsys):
    assert app([]) == 0
    usage = capsys.readouterr().out
    assert "autodev demo --build" in usage and "autodev run" in usage
    assert app(["histroy"]) == 2
    assert "autodev history" in capsys.readouterr().err
    assert app(["run", "--json"]) == 2
    assert 'autodev run "' in json.loads(capsys.readouterr().out)["error"]
    assert not (cli_home / ".autodev").exists()


@pytest.mark.parametrize("args", [
    ["--api-key", "fake-key-on-cli"], ["--api-key=fake-key-on-cli"], ["--secret", "fake-key-on-cli"],
])
def test_usage_error_does_not_echo_secrets_passed_as_options(cli_home, capsys, args):
    assert app(["init", *args]) == 2
    result = capsys.readouterr()
    assert "fake-key-on-cli" not in result.out + result.err
    if args[0].startswith("--api-key"):
        assert "LLM_API_KEY" in result.err


def test_console_and_module_entry_points_and_ascii_stdout(cli_home):
    def invoke(*args):
        return subprocess.run([sys.executable, "-m", "autodev", *args], cwd=cli_home,
                              env={**os.environ, "PYTHONIOENCODING": "ascii"},
                              timeout=20, text=True, capture_output=True)

    for args in (["version"], ["--version"]):
        result = invoke(*args)
        assert result.returncode == 0 and result.stdout.strip() == __version__
    result = invoke("run", "修复", "--repo", "找不到的目录🚀", "--json")
    assert result.returncode == 1 and "找不到的目录🚀" in json.loads(result.stdout)["error"]


def test_saved_project_is_discovered_by_doctor_and_can_be_reset(make_repo, cli_home, monkeypatch, capsys):
    project = make_repo({"pytest.ini": "[pytest]\n", "src/main.py": ""})
    second = make_repo({"source.cpp": ""}, "another")
    monkeypatch.chdir(project / "src")
    monkeypatch.setenv("LLM_MODEL", "from-environment")
    monkeypatch.setenv("LLM_API_KEY", "fake-dummy-secret")
    assert app(["init", "--base-url", "https://example.test/v1", "--model", "stored",
                "--image", "python:local", "--max-iterations", "5"]) == 0
    assert "take precedence" in capsys.readouterr().out
    assert app(["init", "--repo", str(second), "--image", "other:local"]) == 0
    capsys.readouterr()
    monkeypatch.setattr("autodev.diagnostics.checked", lambda command: "available")
    monkeypatch.setattr("autodev.diagnostics.check_image", lambda image: "sha256:" + "a" * 64)
    assert app(["doctor"]) == 0
    output = capsys.readouterr().out
    assert "python:local" in output and "python -m pytest" in output
    assert "from-environment at example.test" in output and "no request sent" in output
    assert "fake-dummy-secret" not in output
    assert app(["init", "--reset-project", "--image", "fresh:local"]) == 0
    updated = Settings.load().project(project)
    assert updated.image == "fresh:local" and updated.max_iterations == 16
    assert app(["init", "--reset-project"]) == 0
    saved = Settings.load()
    assert str(project) not in saved.projects and saved.model == "stored"
    assert saved.project(second).image == "other:local"
