"""Kill a real CLI between turns and finish in a new process against a loopback model."""

import json
import os
import shutil
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread

import pytest


@pytest.mark.integration
def test_process_crash_keeps_a_safe_checkpoint_and_pinned_verification(tmp_path):
    if not shutil.which("docker") or subprocess.run(
        ["docker", "info"], capture_output=True, timeout=20, check=False
    ).returncode:
        pytest.skip("Docker engine unavailable")
    repo = tmp_path / "恢复 project"
    repo.mkdir()
    target = repo / "v.txt"
    target.write_bytes(b"old\n")
    for args in (["init", "-q"], ["add", "."], ["-c", "user.name=Test", "-c", "user.email=test@localhost",
                                               "commit", "-qm", "baseline"]):
        subprocess.run(["git", *args], cwd=repo, check=True)
    received, release = Event(), Event()
    views = []

    def tool(name, **args):
        return {"action": "tool", "tool": name, "arguments": {"path": "v.txt", **args}}

    actions = iter([
        503, tool("read_file"), tool("replace_text", old="old", new="draft"), "interrupt",
        tool("read_file"), tool("replace_text", old="draft", new="ready"),
        {"action": "finish", "status": "success", "summary": "updated"},
    ])

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/v1/chat/completions"
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            views.append(json.loads(request["messages"][-1]["content"]))
            action = next(actions, {"action": "finish", "status": "failure", "summary": "unexpected request"})
            if action == 503:
                self.send_response(503)
                self.send_header("Retry-After", "0")
                self.end_headers()
                return
            if action == "interrupt":
                received.set()
                release.wait(30)
                return
            body = json.dumps({"choices": [{"message": {"content": json.dumps(action)}}],
                               "usage": {"prompt_tokens": 20, "completion_tokens": 3}}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    cli = [sys.executable, "-m", "autodev.cli"]
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path), LLM_API_KEY="fake-crash-key",
                   LLM_MODEL="fixture", LLM_BASE_URL=f"http://127.0.0.1:{server.server_port}/v1/chat/completions/")

        def invoke(*args, code=0):
            proc = subprocess.run([*cli, *args, "--json"], env=env, cwd=repo, capture_output=True,
                                  text=True, timeout=120, check=False)
            assert proc.returncode == code, proc.stdout + proc.stderr
            return json.loads(proc.stdout)

        first = subprocess.Popen([*cli, "run", "更新值", "--verify-command", "grep -Fx ready v.txt"],
                                 cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            assert received.wait(25), "CLI did not reach the interrupted turn"
            active, = invoke("history")
            assert active["status"] == "running" and active["modified_files"] == ["v.txt"]
            progress = invoke("show")
            assert progress["activity"] == "Requesting next action"
            assert progress["tool_calls"] >= 3 and progress["duration_seconds"] >= 0
            assert "active" in invoke("resume", code=1)["error"]
            assert target.read_bytes() == b"draft\n"
            first.kill()
            first.communicate(timeout=10)
            release.set()
            interrupted = invoke("show")
            assert interrupted["status"] == "interrupted" and interrupted["usage"]["retries"] == 1
            assert interrupted["usage"]["total_tokens"] == 46
            completed = invoke("resume")
        finally:
            release.set()
            if first.poll() is None:
                first.kill()
                first.communicate(timeout=10)
            server.shutdown()
            thread.join(timeout=10)
    assert completed["verified"] and completed["parent_id"] == interrupted["id"]
    assert completed["verification_runs"] == 1 and completed["exit_code"] == 0
    assert completed["image_id"] == interrupted["image_id"]
    assert completed["verify_command"] == "grep -Fx ready v.txt"
    assert target.read_bytes() == b"ready\n"
    assert views[0] == views[1] and views[4]["modified_files"] == ["v.txt"]
    assert completed["usage"]["total_tokens"] == 69
    patch = (Path(completed["directory"]) / "final.diff").read_bytes()
    assert b"-old\n+ready\n" in patch and b"draft" not in patch
    for directory in (tmp_path / ".autodev" / "runs").iterdir():
        assert all(b"fake-crash-key" not in path.read_bytes() for path in directory.iterdir())
