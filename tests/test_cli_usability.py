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


def test_init_without_options_is_helpful_and_read_only(cli_home, capsys):
    config = cli_home / ".autodev/config.json"
    assert app(["init"]) == 0
    first = capsys.readouterr().out
    assert "autodev init --base-url" in first and "autodev demo --build" in first
    assert not config.exists()
    assert app(["init", "--model", "saved"]) == 0
    before = config.stat()
    assert app(["init"]) == 0
    assert config.stat().st_mtime_ns == before.st_mtime_ns and config.stat().st_ino == before.st_ino


def test_doctor_finds_implicit_projects_and_reserves_strict_checks_for_explicit_use(
    make_repo, cli_home, monkeypatch, capsys,
):
    repo = make_repo({"计算 core/CMakeLists.txt": "project(hello)"})
    monkeypatch.chdir(repo / "计算 core")
    monkeypatch.setattr("autodev.diagnostics.checked", lambda _: "available")
    monkeypatch.setattr("autodev.diagnostics.check_image", lambda _: "sha256:" + "a" * 64)
    assert app(["doctor"]) == 0
    output = capsys.readouterr().out
    assert str(repo) in output and "cmake -S '计算 core'" in output
    assert "Model turn limit: 16" in output
    assert app(["doctor", "--repo", "."]) == 0
    assert "cmake -S '计算 core'" in capsys.readouterr().out
    (repo / "draft.cpp").write_text("local changes")
    assert app(["doctor"]) == 0
    optional = capsys.readouterr().out
    assert "Working tree (optional)" in optional and "draft.cpp" not in optional
    assert app(["doctor", "--repo", str(repo)]) == 1
    strict = capsys.readouterr().out
    assert "--worktree" in strict and "draft.cpp" in strict
    assert app(["doctor", "--repo", "."]) == 1
    assert "draft.cpp" in capsys.readouterr().out


def test_partial_flag_cannot_silently_override_the_verification_command(cli_home, capsys):
    assert app(["run", "fix", "--ver", "true", "--json"]) == 2
    assert "Unknown option --ver" in json.loads(capsys.readouterr().out)["error"]
    assert not (cli_home / ".autodev").exists()


def test_invalid_text_cannot_start_a_run_or_create_a_worktree(make_repo, cli_home, monkeypatch, capsys):
    repo = make_repo({"source.cpp": ""})
    monkeypatch.chdir(repo)
    assert app(["run", "task-\udcff", "--worktree", "--json"]) == 2
    assert "UTF-8" in json.loads(capsys.readouterr().out)["error"]
    assert not (cli_home / ".autodev").exists()


@pytest.mark.parametrize("args", [
    ["show", ""], ["resume", ""], ["verify", "--run="],
    ["run", "fix", "--repo", ""], ["run", "fix", "--repo="], ["init", "--repo", "", "--reset-project"],
])
def test_empty_shell_variables_do_not_select_a_project_or_task(args, make_repo, cli_home, monkeypatch, capsys):
    monkeypatch.chdir(make_repo({"source.cpp": ""}))
    assert app(args) == 2
    assert "non-empty" in capsys.readouterr().err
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


@pytest.mark.skipif(os.name != "posix", reason="POSIX pipe semantics")
def test_closed_reader_does_not_print_a_traceback_or_fail_at_shutdown(cli_home):
    record = cli_home / ".autodev/runs" / ("a" * 32)
    record.mkdir(parents=True)
    (record / "verification.txt").write_text("test output\n" * 4000)
    # Cover both a buffered write at exit and a long report that flushes immediately.
    for args in (["history", "--json"], ["show", "--verification"]):
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb") as pipe:
            result = subprocess.run([sys.executable, "-m", "autodev", *args], cwd=cli_home,
                                    stdout=pipe, stderr=subprocess.PIPE, timeout=20)
        assert result.returncode == 1 and not result.stderr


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
