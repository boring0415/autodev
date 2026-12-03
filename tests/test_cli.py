"""Exercise CLI preflight and the installed product's HTTP-to-Docker path."""

import json
import os
import shutil
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest

from autodev.cli import clean_repository


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "project"
    path.mkdir()
    (path / "value.txt").write_text("old\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", path], check=True)
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                    "commit", "-qm", "Baseline"], cwd=path, check=True)
    return path


@pytest.mark.parametrize("change", ["unstaged", "staged", "untracked", "hidden"])
def test_preflight_preserves_existing_work(repo, change):
    assert clean_repository(repo) == repo.resolve()
    target = repo / ("new.txt" if change == "untracked" else "value.txt")
    target.write_text("important\n", encoding="utf-8")
    if change == "staged":
        subprocess.run(["git", "add", target.name], cwd=repo, check=True)
    if change == "hidden":
        subprocess.run(["git", "update-index", "--assume-unchanged", target.name], cwd=repo, check=True)
    with pytest.raises(ValueError):
        clean_repository(repo)
    assert target.read_text(encoding="utf-8") == "important\n"


@pytest.mark.integration
@pytest.mark.parametrize("passes", [True, False], ids=["verified", "unfinished"])
def test_cli_http_to_docker(repo, tmp_path, passes):
    if not shutil.which("docker") or subprocess.run(
        ["docker", "info"], capture_output=True, timeout=20
    ).returncode:
        pytest.skip("Docker engine unavailable")
    actions = iter([
        {"action": "tool", "tool": "read_file", "arguments": {"path": "value.txt"}},
        {"action": "plan", "items": ["Update value.txt"]},
        {"action": "tool", "tool": "edit_file", "arguments": {"path": "value.txt", "content": "ready\n"}},
        {"action": "finish", "status": "success", "summary": "Updated value.txt"},
    ])

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/v1/chat/completions"
            assert self.headers["Authorization"] == "Bearer fake-test-key"
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert request["model"] == "script"
            action = next(actions, {"action": "finish", "status": "failure", "summary": "Unexpected call"})
            body = json.dumps({"choices": [{"message": {"content": json.dumps(action)}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path),
                   LLM_BASE_URL=f"http://127.0.0.1:{server.server_port}/v1",
                   LLM_API_KEY="fake-test-key", LLM_MODEL="script")
        try:
            result = subprocess.run(
                [sys.executable, "-m", "autodev.cli", "run", "--repo", str(repo),
                 "--task", "Update the value to ready", "--max-iterations", "4",
                 "--verify-command", "grep -Fx ready value.txt" if passes else "grep -Fx expected value.txt"],
                capture_output=True, text=True, timeout=90, env=env)
        finally:
            server.shutdown()
            thread.join()
    assert result.returncode == (0 if passes else 1), result.stdout + result.stderr
    if passes:
        assert "Task completed" in result.stdout and "exit 0" in result.stdout
    else:
        assert "Task failed during VERIFY" in result.stdout
        assert "Unfinished changes" in result.stdout and "exit 1" in result.stdout
    run_dir, = (tmp_path / ".autodev" / "runs").iterdir()
    assert "+ready" in (run_dir / "final.diff").read_text()
    assert ("exit 0" if passes else "exit 1") in (run_dir / "verification.txt").read_text()
    assert "fake-test-key" not in (run_dir / "run.jsonl").read_text()
    assert (repo / "value.txt").read_text() == "ready\n"
