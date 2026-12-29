"""CLI record lifecycle using a real Git repository and deterministic in-process transports."""

import json
import os
import stat
import subprocess
from contextlib import contextmanager
from pathlib import Path

import pytest

from autodev.cli import app
from autodev.logging import JsonlLogger
from autodev.providers import ProviderError
from autodev.providers.openai_compatible import OpenAICompatibleProvider
from autodev.records import RunRecord, run_directories
from autodev.sandbox.docker_runner import DockerRunner
from autodev.state import CommandResult
from autodev.storage import atomic_write, workspace_lock


def tool(name, **args):
    return {"action": "tool", "tool": name, "arguments": args}


READ = tool("read_file", path="source.txt")
EDIT = tool("replace_text", path="source.txt", old="original", new="candidate")
FINISH = {"action": "finish", "status": "success", "summary": "ready"}
KEY = "pretend-key-not-real"


@pytest.fixture
def project(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "示例 repo"
    repo.mkdir()
    (repo / "source.txt").write_text("original\n")
    for args in (["init", "-q"], ["add", "."], ["-c", "user.name=Test", "-c", "user.email=test@localhost",
                                              "commit", "-qm", "initial"]):
        subprocess.run(["git", *args], cwd=repo, check=True)
    monkeypatch.chdir(repo)
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setenv("LLM_API_KEY", KEY)
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("LLM_MODEL", "mock")
    monkeypatch.setattr("autodev.cli.check_image", lambda _: "sha256:1234")
    actions, views, checks = [], [], []

    def generate(self, messages):
        views.append(json.loads(messages[-1]["content"]))
        self.usage.requests += 1
        item = actions.pop(0)
        if isinstance(item, BaseException):
            raise item
        return json.dumps(item)

    def verify(self, command, **kwargs):
        assert self.image == "sha256:1234"
        assert command == ["sh", "-lc", "check"]
        return checks.pop(0)

    monkeypatch.setattr(OpenAICompatibleProvider, "generate", generate)
    monkeypatch.setattr(DockerRunner, "run", verify)

    def cli(*args, code=0):
        rc = app(list(args))
        captured = capsys.readouterr()
        assert rc == code, captured
        assert KEY not in captured.out + captured.err
        return captured.out + captured.err

    return repo, cli, actions, views, checks


def test_failed_run_review_and_cumulative_resume(project, tmp_path):
    repo, cli, actions, views, checks = project
    actions.extend([{"action": "plan", "items": ["Fix source and add text"]}, READ, EDIT,
                    tool("edit_file", path="new file.txt", content="new\n"), FINISH])
    checks.append(CommandResult(exit_code=5, stderr="error: unexpected value"))
    failed = json.loads(cli("run", "修复值", "--max-iterations", "5", "--verify-command", "check", "--json", code=1))
    assert failed["phase"] == "VERIFY" and failed["status"] == "failed"
    assert failed["modified_files"] == ["source.txt", "new file.txt"]
    assert failed["usage"]["requests"] == 5 and failed["exit_code"] == 5
    directory = Path(failed["directory"])
    assert directory.name == failed["id"]
    if os.name != "nt":
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        assert stat.S_IMODE((directory / "run.json").stat().st_mode) == 0o600
    events = [json.loads(row) for row in (directory / "run.jsonl").read_text().splitlines()]
    assert {event["run_id"] for event in events} == {failed["id"]}
    assert events[-1]["status"] == "failed"
    for entry in directory.iterdir():
        assert KEY.encode() not in entry.read_bytes()
    before = {entry.name: entry.read_bytes() for entry in directory.iterdir()}
    prefix = failed["id"][:8]
    assert "error: unexpected value" in cli("show", prefix, "--verification")
    assert "candidate" in cli("show", "--diff")
    assert "5/5" in cli("show", prefix)
    assert "Plan: Fix source and add text" in cli("show", prefix)
    assert json.loads(cli("show", "--json")) == failed
    assert "修复值" in cli("history")
    assert json.loads(cli("history", "--json"))[0]["id"] == failed["id"]
    assert json.loads(cli("history", "--repo", str(tmp_path), "--json")) == []

    actions.extend([tool("edit_file", path="source.txt", content="unseen"), READ,
                    tool("replace_text", path="source.txt", old="candidate", new="verified"), FINISH])
    checks.append(CommandResult(exit_code=0, stdout="all passed"))
    success = json.loads(cli("resume", "--max-iterations", "4", "--json"))
    assert success["parent_id"] == failed["id"] and success["id"] != failed["id"]
    assert success["verified"] and success["model_turns"] == 4
    assert views[5]["plan"] == ["Fix source and add text"]
    assert views[5]["tool_history"][-1]["tool"] == "git_diff" and "unexpected value" in views[5]["feedback"]
    assert "read" in views[6]["feedback"] and not checks and not actions
    assert before == {entry.name: entry.read_bytes() for entry in directory.iterdir()}
    assert (repo / "source.txt").read_text() == "verified\n"
    assert len(json.loads(cli("history", "--json"))) == 2
    patch = tmp_path / "导出 patch.diff"
    assert "saved" in cli("show", "--patch", str(patch))
    assert b"-original" in patch.read_bytes() and b"+verified" in patch.read_bytes()
    assert b"+new" in patch.read_bytes() and b"candidate" not in patch.read_bytes()
    subprocess.run(["git", "apply", "--reverse", "--check", str(patch)], cwd=repo, check=True)
    saved = patch.read_bytes()
    assert "already exists" in cli("show", prefix, "--patch", str(patch), code=1)
    assert saved == patch.read_bytes()
    assert "already verified" in cli("resume", code=1)


@pytest.mark.parametrize("interruption", [KeyboardInterrupt(), ProviderError("offline")])
def test_interrupt_and_user_edit_are_preserved(project, interruption):
    repo, cli, actions, _, _ = project
    actions.extend([READ, EDIT, interruption])
    cli("run", "--repo", str(repo), "--task", "change", "--verify-command", "check", code=1)
    record = RunRecord.read(run_directories()[0])
    assert record.status == ("interrupted" if isinstance(interruption, KeyboardInterrupt) else "failed")
    assert record.files.keys() == {"source.txt"}
    assert "candidate" in cli("show", "--diff")
    (repo / "source.txt").write_text("user's changes\n")
    assert "preserved" in cli("resume", record.state.run_id[:6], code=1)
    assert len(run_directories()) == 1
    assert (repo / "source.txt").read_text() == "user's changes\n"


def test_workspace_lock_blocks_concurrent_runs(project):
    repo, cli, *_ = project
    with workspace_lock(repo):
        assert "active" in cli("run", "task", "--verify-command", "check", code=1)
    assert not run_directories()


def test_failed_run_without_edits_can_continue_after_provider_recovery(project, monkeypatch):
    repo, cli, actions, _, checks = project
    actions.append(ProviderError("temporary failure"))
    cli("run", "fix", "--verify-command", "check", code=1)
    assert "No changes" in cli("show", "--diff")
    assert "no changes" in cli("show", "--patch", "empty.diff", code=1)
    assert not (repo / "empty.diff").exists()
    first, = run_directories()
    monkeypatch.chdir(repo.parent)
    actions.extend([READ, EDIT, FINISH])
    checks.append(CommandResult(exit_code=0))
    assert "Task completed" in cli("resume", first.name[:8])
    assert (repo / "source.txt").read_text() == "candidate\n"


def test_history_from_subdirectories_and_missing_projects(project, monkeypatch):
    repo, cli, actions, *_ = project
    actions.append(ProviderError("unavailable"))
    failed = json.loads(cli("run", "fix", "--verify-command", "check", "--json", code=1))
    nested = repo / "源码 core"
    nested.mkdir()
    monkeypatch.chdir(nested)
    row, = json.loads(cli("history", "--repo", ".", "--json"))
    assert row["id"] == failed["id"] and row["status"] == "failed"
    assert row["repository"] == str(repo) and row["scripted"] is False
    assert "diagnostic" not in row and "usage" not in row
    monkeypatch.chdir(repo.parent)
    repo.rename(repo.with_name("moved"))
    assert json.loads(cli("history", "--repo", str(repo), "--json")) == [row]


def test_read_only_commands_tolerate_old_or_corrupt_runs(project, tmp_path):
    _, cli, *_ = project
    assert "No runs" in cli("history")
    legacy = tmp_path / ".autodev" / "runs" / ("aaaa" + "0" * 28)
    legacy.mkdir(parents=True)
    (legacy / "summary.txt").write_text("old summary\x1b[31m")
    (legacy / "final.diff").write_bytes(b"line\r\n")
    corrupt = legacy.with_name("aaaa" + "1" * 28)
    corrupt.mkdir()
    (corrupt / "run.json").write_text('{"private":"' + KEY + '"}')
    assert "legacy" in cli("history") and "unreadable" in cli("history")
    assert "Ambiguous" in cli("show", "aaaa", code=1)
    assert "old summary" in cli("show", "aaaa0") and "\x1b" not in cli("show", "aaaa0")
    assert "invalid checkpoint" in cli("show", "aaaa1", code=1)
    assert "invalid checkpoint" in cli("resume", "aaaa0", code=1)
    assert "hexadecimal" in cli("show", "../../", code=1)
    patch = tmp_path / "output.patch"
    cli("show", "aaaa0", "--patch", str(patch))
    assert patch.read_bytes() == b"line\r\n"


def test_read_only_commands_refuse_linked_evidence(project, tmp_path):
    _, cli, *_ = project
    record = tmp_path / ".autodev" / "runs" / ("b" * 32)
    record.mkdir(parents=True)
    secret = tmp_path / "private"
    secret.write_text("private data")
    try:
        (record / "final.diff").symlink_to(secret)
        (record / "summary.txt").symlink_to(secret)
    except OSError:
        pytest.skip("symlinks unavailable")
    assert "unsafe" in cli("show", "--diff", code=1)
    assert "unsafe" in cli("show", code=1)


def test_dirty_worktree_isolation_and_continuation_use_only_head(project, tmp_path):
    repo, cli, actions, views, checks = project
    cli("init", "--image", "tests:local", "--verify-command", "check")
    source = repo / "source.txt"
    source.write_text("staged\n")
    subprocess.run(["git", "add", "source.txt"], cwd=repo, check=True)
    source.write_text("user's unfinished work\n")
    (repo / "notes.txt").write_text("untracked")
    hook = repo / ".git/hooks/post-checkout"
    hook.write_text("#!/bin/sh\ntouch hook-ran\n")
    hook.chmod(0o755)

    def original_state():
        return (source.read_bytes(), (repo / "notes.txt").read_bytes(),
                subprocess.check_output(["git", "diff", "--cached"], cwd=repo),
                subprocess.check_output(["git", "status", "--porcelain"], cwd=repo),
                subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo))

    before = original_state()
    assert "--worktree" in cli("run", "fix", code=1)
    assert not run_directories()
    actions.extend([READ, EDIT, KeyboardInterrupt()])
    first = json.loads(cli("run", "fix", "--worktree", "--json", code=1))
    isolated = Path(first["repository"])
    assert isolated != repo and isolated.is_relative_to(tmp_path / ".autodev/worktrees")
    assert first["source_repository"] == str(repo) and first["image"] == "tests:local"
    assert views[1]["tool_history"][-1]["result"]["output"] == "original\n"
    assert (isolated / "source.txt").read_text() == "candidate\n"
    assert not (isolated / "notes.txt").exists() and not (isolated / "hook-ran").exists()
    assert subprocess.check_output(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=isolated) == b"HEAD\n"
    assert before == original_state()

    actions.extend([READ, tool("replace_text", path="source.txt", old="candidate", new="done"), FINISH])
    checks.append(CommandResult(exit_code=0))
    second = json.loads(cli("resume", "--json"))
    assert second["repository"] == str(isolated) and second["verified"]
    assert before == original_state() and (isolated / "source.txt").read_text() == "done\n"
    assert f"{repo.name} [worktree]" in cli("history")
    assert len(json.loads(cli("history", "--repo", str(repo), "--json"))) == 2
    assert "-original\n+done" in cli("show", "--diff")


def test_suggested_patch_export_keeps_the_callers_tree_clean(project, tmp_path):
    repo, cli, actions, _, checks = project
    actions.extend([READ, EDIT, FINISH])
    checks.append(CommandResult(exit_code=0))
    output = cli("run", "fix", "--verify-command", "check", "--worktree")
    run_id = run_directories()[0].name[:10]
    filename = f"autodev-{run_id}.patch"
    assert f"autodev show {run_id} --patch ~/{filename}" in output
    cli("show", run_id, "--patch", f"~/{filename}")
    assert "-original\n+candidate" in (tmp_path / filename).read_text()
    assert not subprocess.check_output(["git", "status", "--porcelain"], cwd=repo)


def test_cli_and_log_show_ranges_and_failures_but_not_private_queries(project):
    _, cli, actions, _, checks = project
    actions.extend([tool("search_code", query="not-for-log"),
                    tool("read_file", path="source.txt", start_line=1, end_line=1),
                    tool("replace_text", path="source.txt", old="original", new="edit-body"), FINISH])
    checks.append(CommandResult(exit_code=2, stderr="source.txt:1:2: error: missing value\nmake: Error 2"))
    output = cli("run", "repair", "--verify-command", "check", "--max-iterations", "4", code=1)
    assert "Read source.txt lines 1..1" in output
    assert "Verification exit 2 · source.txt:1:2: error: missing value" in output
    log = (run_directories()[0] / "run.jsonl").read_text()
    assert "not-for-log" not in output + log and "edit-body" not in log
    assert cli("show").count("source.txt:1:2: error: missing value") == 1


def test_generic_model_failure_keeps_the_verifier_diagnostic_for_review_and_resume(project):
    _, cli, actions, views, checks = project
    error = "source.txt:42: error: missing initializer"
    actions.extend([READ, EDIT, FINISH, {"action": "finish", "status": "failure", "summary": "unable to fix"}])
    checks.append(CommandResult(exit_code=2, stderr=error))
    saved = json.loads(cli("run", "fix", "--verify-command", "check", "--json", code=1))
    assert saved["diagnostic"] == error and not saved["activity"]
    assert cli("show").count(error) == 1
    actions.append(ProviderError("temporary failure"))
    cli("resume", code=1)
    assert error in views[-1]["feedback"] and "unable to fix" in views[-1]["feedback"]


def test_isolated_preflight_failure_has_no_extra_checkout(project, monkeypatch):
    repo, cli, *_ = project

    def worktrees():
        return subprocess.check_output(["git", "worktree", "list", "--porcelain"], cwd=repo)

    initial = worktrees()
    assert "--verify-command" in cli("run", "fix", "--worktree", code=1)
    assert worktrees() == initial
    monkeypatch.delenv("LLM_API_KEY")
    assert "LLM_API_KEY" in cli("run", "fix", "--worktree", "--verify-command", "check", code=1)
    assert worktrees() == initial and not run_directories()


def test_removed_isolated_worktree_cannot_redirect_resume_or_verification(project):
    repo, cli, actions, views, checks = project
    actions.append(ProviderError("temporary outage"))
    failed = json.loads(cli("run", "fix", "--worktree", "--verify-command", "check", "--json", code=1))
    isolated = Path(failed["repository"])
    subprocess.run(["git", "worktree", "remove", str(isolated)], cwd=repo, check=True)
    try:
        isolated.symlink_to(repo, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks unavailable")
    actions.extend([READ, EDIT, FINISH])
    checks.append(CommandResult(exit_code=0))
    assert "points elsewhere" in cli("verify", "--run", failed["id"], code=1)
    assert "points elsewhere" in cli("resume", failed["id"], code=1)
    assert (repo / "source.txt").read_text() == "original\n"
    assert len(views) == len(checks) == 1 and len(run_directories()) == 1
    assert json.loads(cli("show", failed["id"], "--json")) == failed


def test_credential_in_task_or_verification_is_rejected_before_work(project):
    repo, cli, actions, views, _ = project
    for args in (("run", "fix " + KEY, "--verify-command", "check"),
                 ("run", "fix", "--verify-command", "echo " + KEY),
                 ("init", "--verify-command", "echo " + KEY)):
        assert "API key" in cli(*args, code=1)
    assert not run_directories() and not views and not actions
    assert (repo / "source.txt").read_text() == "original\n"


def test_echoed_credentials_do_not_reach_model_context_json_edits_or_commands(project):
    repo, cli, actions, views, checks = project
    actions.extend([{"action": "plan", "items": ["private " + KEY]}, READ,
                    tool("edit_file", path="source.txt", content=KEY),
                    tool("run_command", command=["echo", KEY]), EDIT, FINISH,
                    {"action": "finish", "status": "failure", "summary": "failed " + KEY}])
    checks.append(CommandResult(exit_code=1, stderr="error: " + KEY, stdout="echo " + KEY))
    result = json.loads(cli("run", "fix", "--json", "--verify-command", "check", code=1))
    assert result["plan"] == ["private [redacted]"]
    assert (repo / "source.txt").read_text() == "candidate\n"
    assert "API key" in views[3]["feedback"] and "API key" in views[4]["feedback"]
    assert "[redacted]" in views[-1]["test_result"]["stderr"]
    assert KEY not in json.dumps(views)
    assert not checks and not actions
    for entry in Path(result["directory"]).iterdir():
        assert KEY.encode() not in entry.read_bytes()
    cli("show", "--verification")
    cli("show", "--json")
    cli("history", "--json")


def test_recheck_uses_recorded_inputs_including_new_files_and_preserves_evidence(project, monkeypatch):
    repo, cli, actions, _, checks = project
    actions.extend([READ, EDIT, tool("edit_file", path="generated.h", content="made by agent\n"), FINISH])
    checks.append(CommandResult(exit_code=0))
    initial = json.loads(cli("run", "add file", "--verify-command", "check", "--worktree", "--json"))
    run_id = initial["id"][:8]
    tree = Path(initial["repository"])
    directory = Path(initial["directory"])
    before = {f.name: f.read_bytes() for f in directory.iterdir()}
    assert "Untracked" in cli("verify", "--repo", str(tree), code=1)
    cli("init", "--image", "other", "--verify-command", "exit 1")
    monkeypatch.delenv("LLM_API_KEY")
    called = []

    def recheck(self, command, *, repository_root, timeout):
        called.append(command)
        assert self.image == initial["image_id"] and timeout == 120
        assert repository_root.repository_root == tree
        assert repository_root.files() == ["generated.h", "source.txt"]
        return CommandResult(exit_code=0)

    monkeypatch.setattr(DockerRunner, "run", recheck)
    monkeypatch.chdir(repo.parent)
    assert "Verification passed" in cli("verify", "--run", run_id)
    for override in ("--image", "--verify-command", "--cmake-dir", "--repo"):
        assert "cannot" in cli("verify", "--run", run_id, override, "x", code=1)
    (tree / "generated.h").write_text("modified by user\n")
    assert "preserved" in cli("verify", "--run", run_id, code=1)
    assert (tree / "generated.h").read_text() == "modified by user\n"
    assert called == [["sh", "-lc", "check"]]
    assert before == {f.name: f.read_bytes() for f in directory.iterdir()}
    assert run_directories() == [directory]


def test_recheck_never_upgrades_a_failed_run_or_switches_images(project, monkeypatch):
    repo, cli, actions, _, checks = project
    actions.extend([READ, EDIT, FINISH])
    checks.extend([CommandResult(exit_code=1), CommandResult(exit_code=0)])
    failed = json.loads(cli("run", "fix", "--verify-command", "check", "--max-iterations", "3", "--json", code=1))
    run_id = failed["id"]
    assert "Verification passed" in cli("verify", "--run", run_id)
    assert json.loads(cli("show", "--json")) == failed
    with workspace_lock(repo):
        assert "active" in cli("verify", "--run", run_id, code=1)
    monkeypatch.setattr("autodev.cli.check_image", lambda _: "different")
    assert "image has changed" in cli("verify", "--run", run_id, code=1)


def test_inconsistent_completed_records_are_unreadable_instead_of_claiming_success(project):
    _, cli, actions, _, checks = project
    actions.extend([READ, EDIT, FINISH])
    checks.append(CommandResult(exit_code=0))
    saved = json.loads(cli("run", "fix", "--verify-command", "check", "--json"))
    path = Path(saved["directory"]) / "run.json"
    original = path.read_text()
    for field, value in (("started_at", 1e300), ("started_at", float("nan")), ("final_status", "failed"),
                         ("test_result", None), ("test_result", {"exit_code": 6}), ("verification_passed", False),
                         ("current_phase", "FAILED"), ("verification_runs", 0)):
        checkpoint = json.loads(original)
        checkpoint["state"][field] = value
        path.write_text(json.dumps(checkpoint))
        assert "unreadable" in cli("history")
        assert "error" in json.loads(cli("show", "--json", code=1))
        assert "error" in json.loads(cli("resume", "--json", code=1))
    path.write_text(original)
    assert json.loads(cli("show", "--json")) == saved


def test_ambiguous_checkpoint_cannot_supply_a_verification_command(project):
    _, cli, actions, _, checks = project
    actions.extend([READ, EDIT, FINISH])
    checks.append(CommandResult(exit_code=0))
    saved = json.loads(cli("run", "fix", "--verify-command", "check", "--json"))
    path = Path(saved["directory"]) / "run.json"
    record = path.read_text().strip()
    for bad in (record[:-1] + ',"verify_command":"other"}', '{"state":' + '[' * 1500 + ']}'):
        path.write_text(bad)
        assert "unreadable" in cli("history")
        assert "error" in json.loads(cli("show", "--json", code=1))
        assert "invalid checkpoint" in cli("verify", "--run", saved["id"], code=1)
        assert path.read_text() == bad


def test_patch_export_leaves_no_partial_file_after_disk_failure(project, tmp_path, monkeypatch):
    _, cli, actions, _, checks = project
    actions.extend([READ, EDIT, FINISH])
    checks.append(CommandResult(exit_code=0))
    cli("run", "fix", "--verify-command", "check")
    output = tmp_path / "change.patch"
    before = set(tmp_path.iterdir())
    fdopen = os.fdopen

    @contextmanager
    def short_write(fd, mode):
        with fdopen(fd, mode) as stream:
            if mode == "wb":
                stream.write(b"diff")
                raise OSError("out of space")
            yield stream

    with monkeypatch.context() as patch:
        patch.setattr(os, "fdopen", short_write)
        assert "out of space" in cli("show", "--patch", str(output), code=1)
    assert set(tmp_path.iterdir()) == before
    cli("show", "--patch", str(output))
    assert output.read_bytes() == (run_directories()[0] / "final.diff").read_bytes()


def test_changed_evidence_cannot_be_displayed_or_exported_as_the_original(project, tmp_path):
    _, cli, actions, _, checks = project
    actions.extend([READ, EDIT, FINISH])
    checks.append(CommandResult(exit_code=0, stdout="original checks"))
    cli("run", "fix", "--verify-command", "check")
    directory, = run_directories()
    output = tmp_path / "export.diff"
    for name, option in (("verification.txt", "--verification"), ("final.diff", "--diff")):
        (directory / name).write_text("tampered\n")
        assert "differs" in cli("show", option, code=1)
    assert "differs" in cli("show", "--patch", str(output), code=1)
    assert not output.exists()


def test_evidence_written_only_after_completed_checks(project, monkeypatch):
    _, cli, actions, _, checks = project
    writes = []

    def track(path, text):
        if path.name == "verification.txt":
            writes.append(text)
        return atomic_write(path, text)

    monkeypatch.setattr("autodev.records.atomic_write", track)
    actions.extend([READ, EDIT, FINISH, READ, tool("replace_text", path="source.txt", old="candidate", new="done"),
                    FINISH])
    checks.extend([CommandResult(exit_code=2, stderr="build failed"), CommandResult(exit_code=0)])
    cli("run", "fix", "--verify-command", "check")
    assert len(writes) == 2
    assert "exit 2" in writes[0] and "exit 0" not in writes[0]
    assert "exit 2" in writes[1] and "exit 0" in writes[1]


@pytest.mark.parametrize("broken", ["run.jsonl", "final.diff", "summary.txt", "verification.txt", "run.json"])
def test_report_write_failure_after_edit_never_claims_success(project, monkeypatch, broken):
    repo, cli, actions, _, checks = project
    actions.extend([READ, EDIT, FINISH])
    checks.append(CommandResult(exit_code=0))
    event = JsonlLogger.event

    def fail_when_edited(path):
        if path.name == broken and (repo / "source.txt").read_text() == "candidate\n":
            raise OSError("out of space")

    def write(path, text):
        fail_when_edited(path)
        atomic_write(path, text)

    def log(self, **fields):
        fail_when_edited(self.path)
        event(self, **fields)

    monkeypatch.setattr("autodev.records.atomic_write", write)
    monkeypatch.setattr(JsonlLogger, "event", log)
    output = cli("run", "fix", "--verify-command", "check", code=1)
    assert "out of space" in output and "Task completed" not in output
    assert (repo / "source.txt").read_text() == "candidate\n" and "+candidate" in output
    directory, = run_directories()
    record = RunRecord.read(directory)
    if broken == "run.json":
        assert "may be stale" in output and "autodev resume" not in output
        assert record.status == "interrupted"
        assert "differs" in cli("resume", code=1)
    else:
        assert record.status == "failed" and record.files.keys() == {"source.txt"}
        assert broken not in record.evidence
        if broken == "final.diff":
            assert "differs" in cli("show", "--diff", code=1)
        else:
            assert "+candidate" in cli("show", "--diff")
        if broken != "run.jsonl":
            last = json.loads((directory / "run.jsonl").read_text().splitlines()[-1])
            assert last["status"] == "failed" and not last["verified"]


def test_json_distinguishes_stale_checkpoint_from_saved_failure(project, monkeypatch):
    _, cli, actions, _, _ = project
    actions.extend([READ, EDIT])

    def refuse(path, text):
        if path.name == "run.json":
            raise OSError("read only")
        atomic_write(path, text)

    monkeypatch.setattr("autodev.records.atomic_write", refuse)
    response = json.loads(cli("run", "fix", "--verify-command", "check", "--json", code=1))
    assert not response["checkpoint_saved"] and not response["verified"]
    assert response["model_turns"] == 0 and "may be stale" in response["summary"]


@pytest.mark.parametrize("recovery", [True, False])
def test_success_report_is_not_published_ahead_of_the_final_checkpoint(project, monkeypatch, recovery):
    repo, cli, actions, _, checks = project
    actions.extend([READ, EDIT, FINISH])
    checks.append(CommandResult(exit_code=0))

    def refuse_final(path, text):
        if path.name == "run.json":
            status = json.loads(text)["state"]["final_status"]
            if status == "verified" or (not recovery and status == "failed"):
                raise OSError("disk full")
        atomic_write(path, text)

    monkeypatch.setattr("autodev.records.atomic_write", refuse_final)
    response = json.loads(cli("run", "fix", "--verify-command", "check", "--json", code=1))
    assert not response["verified"] and "disk full" in response["summary"]
    directory, = run_directories()
    report = directory / "summary.txt"
    assert "Task completed" not in cli("show")
    assert not report.exists() or "Task completed" not in report.read_text()
    if recovery:
        assert "disk full" in report.read_text() and "Task failed" in report.read_text()
    assert (repo / "source.txt").read_text() == "candidate\n"


def test_verified_checkpoint_survives_a_key_matching_ctest_syntax(project, monkeypatch):
    _, cli, actions, _, _ = project
    monkeypatch.setenv("LLM_API_KEY", "tests")
    monkeypatch.setattr("autodev.cli.verification", lambda *args: ("check", "CTest"))
    stdout = "1/1 Test #1: add ....   Passed  0.01 sec\n100% tests passed, 0 tests failed out of 1"
    monkeypatch.setattr(DockerRunner, "run", lambda *a, **kw: CommandResult(exit_code=0, stdout=stdout))
    actions.extend([READ, EDIT, FINISH])
    saved = json.loads(cli("run", "fix", "--json"))
    assert saved["verified"] and json.loads(cli("show", "--json")) == saved
    path = Path(saved["directory"]) / "run.json"
    data = json.loads(path.read_text())
    data["state"]["test_result"]["stdout"] = stdout.replace("Passed", "Failed")
    path.write_text(json.dumps(data))
    assert "Inconsistent" in cli("show", code=1)
