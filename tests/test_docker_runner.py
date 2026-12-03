import io
import shutil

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
