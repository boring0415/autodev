import io
import shutil
import subprocess

import pytest

from autodev.sandbox.docker_runner import DockerRunner, _capture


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
