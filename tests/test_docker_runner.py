import io
import os
import shutil
import subprocess
from concurrent.futures import Future
from threading import Event

import pytest

from autodev.feedback import command_view, diagnosis
from autodev.sandbox.docker_runner import DockerRunner, _capture
from autodev.state import CommandResult
from autodev.tools.registry import default_tools
from autodev.workspace import ToolContext


def test_invalid_arguments_and_missing_engine(tmp_path, monkeypatch):
    runner = DockerRunner()
    for command, timeout in [([], 1), ("ls", 1), ([1], 1), (["true"], True), (["true"], 121)]:
        assert runner.run(command, repository_root=tmp_path, timeout=timeout).exit_code == 2
    monkeypatch.setattr(shutil, "which", lambda _: None)
    result = runner.run(["true"], repository_root=tmp_path)
    assert result.exit_code == 127 and "Docker CLI" in result.stderr


def test_output_is_bounded_with_failure_tail():
    captured = _capture(io.BytesIO(b"start\n" + 40000 * b"x" + b"\nerror"))
    assert captured.startswith("start\n") and captured.endswith("\nerror")
    assert "truncated" in captured and len(captured) < 33000


@pytest.mark.parametrize("boundary", [16384, 32768])
def test_middle_diagnostic_survives_in_log_and_observation(boundary, tmp_path, monkeypatch):
    error = "源.cpp:251:2: error: missing RATE_MS"
    # Split a multi-byte character across stream chunks, surrounded by warnings.
    noise = b"setting is deprecated\n"
    before = noise * ((boundary - 1) // len(noise))
    data = before.ljust(boundary - 2) + b"\n" + error.encode() + b"\n" + noise * 2000 + b"gmake: Error 2\n"
    captured = _capture(io.BytesIO(data))
    assert captured.count(error) == 1 and captured.endswith("gmake: Error 2\n")
    assert len(captured.encode()) < 33000
    failed = CommandResult(exit_code=2, stderr=captured)
    assert diagnosis(failed) == error and command_view(failed)["diagnostic"] == error
    monkeypatch.setattr(DockerRunner, "run", lambda *a, **kw: failed)
    result = default_tools()["run_command"].run(ToolContext(tmp_path), command=["make"])
    assert result.error == error


def test_small_output_unchanged_and_many_errors_bounded():
    line = b"file.cc:4: error: something is wrong\n"
    assert _capture(io.BytesIO(line * 800)) == (line * 800).decode()
    data = b"line\n" * 4000 + b"".join(line.strip() + str(i).encode() + b"\n" for i in range(1000))
    output = _capture(io.BytesIO(data + b"tail\n" * 4000))
    assert output.count("error:") == 4 and len(output.encode()) < 33000


@pytest.mark.parametrize(("cause", "expected"), [
    ("b.cpp:1: multiple definition of 'fee()'; a.cpp:1: first defined here", "b.cpp:1"),
    ("/usr/bin/ld: cannot find -lprice: No such file or directory", "-lprice"),
    ("ld: duplicate symbol '_fee' in libprice.a", "_fee"),
    ("price.cpp:3: error: no declaration matches 'long Price::fee()'\n"
     "price.hpp:9:6: note: candidate is: 'int Price::fee()'", "price.hpp:9:6"),
])
def test_first_link_or_declaration_error_reaches_the_model(cause, expected):
    noise = "deprecated setting\n" * 1500
    message = cause + "\ncollect2: error: ld returned 1 exit status\n"
    problem = CommandResult(exit_code=1, stderr=_capture(io.BytesIO((noise + message + noise).encode())))
    assert expected in diagnosis(problem)
    assert expected in command_view(problem)["diagnostic"]


def test_cmake_missing_file_across_log_chunks():
    header = b"CMake Error at CMakeLists.txt:5 (add_library):\n  Cannot find source file:\n"
    # The actual path can be two lines below the header, in a different read.
    before = (b"progress\n" * 2000).ljust(32768 - len(header) - 1) + b"\n"
    data = before + header + b"\n    src/cost.cpp\n\n" + b"more progress\n" * 2000
    problem = CommandResult(exit_code=1, stderr=_capture(io.BytesIO(data)))
    reason = diagnosis(problem)
    assert "CMakeLists.txt:5" in reason and "Cannot find source file" in reason and "src/cost.cpp" in reason
    assert "progress" not in reason and "src/cost.cpp" in command_view(problem)["diagnostic"]


def test_container_creation_preserves_the_isolation_flags(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _: "docker")
    commands = []

    def create(argv, **kwargs):
        commands.append(argv)
        assert kwargs["timeout"] == 60
        return subprocess.CompletedProcess(argv, 1, stderr="image not available")

    monkeypatch.setattr(subprocess, "run", create)
    result = DockerRunner().run(["true"], repository_root=tmp_path, timeout=1)
    assert result.exit_code == 125 and result.stderr == "image not available"
    argv, = commands
    assert argv[:3] == ["docker", "create", "--rm"]
    for option, value in {
        "--network": "none", "--user": "65534:65534", "--cpus": "1", "--pids-limit": "128",
        "--memory": "512m", "--cap-drop": "ALL", "--security-opt": "no-new-privileges",
        "--log-driver": "none", "--pull": "never",
    }.items():
        assert argv[argv.index(option) + 1] == value
    assert "--read-only" in argv and argv[argv.index("-v") + 1].endswith(":/source:ro")


@pytest.mark.parametrize("failure", ["timeout", "interrupted", "start_failed"])
def test_cleanup_of_incomplete_container_lifecycle(monkeypatch, failure):
    commands = []

    def run(argv, **kwargs):
        commands.append(argv)
        if argv[1] == "create":
            if failure == "timeout":
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            if failure == "interrupted":
                raise KeyboardInterrupt
        return subprocess.CompletedProcess(argv, 0, stderr="")

    def start(argv, **kwargs):
        assert argv == ["docker", "start", "--attach", "temporary"]
        raise OSError("could not start Docker")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "Popen", start)
    create = ["docker", "create", "--name", "temporary"]
    if failure == "timeout":
        result = DockerRunner._execute(create, "temporary", 4)
        assert result.timed_out and result.exit_code is None and "create" in result.stderr
    else:
        with pytest.raises(KeyboardInterrupt if failure == "interrupted" else OSError):
            DockerRunner._execute(create, "temporary", 4)
    assert commands == [create, ["docker", "rm", "-f", "temporary"]]


def test_cancel_during_slow_docker_create_waits_for_publication_before_cleanup(monkeypatch):
    in_progress, cancelled = Event(), Event()
    events = []

    def run(argv, **kwargs):
        if argv[1] == "create":
            assert kwargs["start_new_session"] if os.name != "nt" else kwargs["creationflags"]
            in_progress.set()
            assert cancelled.wait(5)
            events.append("created")
        else:
            assert argv == ["docker", "rm", "-f", "owned"]
            events.append("removed")
        return subprocess.CompletedProcess(argv, 0, stderr="")

    def interrupt(_):
        assert in_progress.wait(5)
        events.append("cancel")
        cancelled.set()
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(Future, "result", interrupt)
    with pytest.raises(KeyboardInterrupt):
        DockerRunner._execute(["docker", "create", "--name", "owned"], "owned", 1)
    assert events == ["cancel", "created", "removed"]
