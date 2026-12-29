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


@pytest.mark.parametrize(("unavailable", "hint"), [
    ("git", "install git"), ("docker", "install docker"), ("engine", "start docker"),
])
def test_first_run_reports_missing_dependencies(cli_home, monkeypatch, capsys, unavailable, hint):
    calls = []

    def command(argv, **kwargs):
        calls.append(argv[0])
        if argv[0] == unavailable:
            raise FileNotFoundError(argv[0])
        if argv[0] == "docker":
            raise subprocess.CalledProcessError(1, argv)
        return subprocess.CompletedProcess(argv, 0, stdout="git version")

    monkeypatch.setattr(subprocess, "run", command)
    assert app(["demo", "--build"]) == 1
    assert hint in capsys.readouterr().err.lower()
    if unavailable == "git":
        assert calls == ["git"]
    assert not run_directories()


def test_demo_tracks_its_own_build_file_despite_global_git_ignores(tmp_path, monkeypatch):
    ignore = tmp_path / "ignored files"
    ignore.write_text("*.txt\n")
    config = tmp_path / "gitconfig"
    config.write_text(f'[core]\n  excludesfile = "{ignore.as_posix()}"\n[commit]\n  gpgsign = true\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    folder = tmp_path / "demo"
    demo._checkout(folder)
    repo = folder / "repo"
    tracked = subprocess.check_output(["git", "ls-files"], cwd=repo, text=True)
    assert set(tracked.splitlines()) == set(demo.SOURCE_FILES)
    assert not subprocess.check_output(["git", "status", "--porcelain"], cwd=repo)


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
    assert app(["show", "--verification"]) == 0
    assert "Independent verification: exit 0" in capsys.readouterr().out
    assert app(["show", "--diff"]) == 0
    assert demo.FIXED in capsys.readouterr().out
    assert json.loads((directory / "independent-verification.json").read_text())["exit_code"] == 0


def test_demo_with_an_aliased_home_is_still_recognized_as_scripted(cli_home, tmp_path, monkeypatch, capsys):
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(cli_home, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks unavailable")
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(alias))
    monkeypatch.setattr(demo, "check_image", lambda _: "local")
    monkeypatch.setattr(DockerRunner, "run", lambda *args, **kwargs: CommandResult(exit_code=125))
    assert app(["demo"]) == 1
    record = RunRecord.read(run_directories()[0])
    assert record.scripted
    assert app(["resume", record.state.run_id]) == 1
    assert "scripted demo" in capsys.readouterr().err


@pytest.mark.parametrize(("failure", "expected"), [
    ("baseline", "failed"), ("interrupt", "interrupted"), ("regression", "failed"),
])
def test_scripted_failures_have_readable_evidence_and_cannot_start_a_model(
    cli_home, monkeypatch, capsys, failure, expected,
):
    monkeypatch.setattr(demo, "check_image", lambda _: "pinned")
    attempts = []

    def run(self, command, **kwargs):
        live = RunRecord.read(run_directories()[0])
        assert live.status == "running" and not live.verified
        attempts.append(live.state.activity)
        if failure == "baseline":
            return CommandResult(exit_code=125, stderr="cannot mount snapshot")
        if failure == "interrupt" and len(attempts) == 3:
            raise KeyboardInterrupt
        if len(attempts) == 3:
            return CommandResult(stdout="1/1 Test #1: fractional ...   Passed\n"
                                        "100% tests passed, 0 tests failed out of 1", exit_code=0)
        return CommandResult(stdout="1/1 Test #1: fractional ...***Failed\nfractional: expected 1.5, got 1\n"
                                    "0% tests passed, 1 tests failed out of 1", exit_code=8)

    monkeypatch.setattr(DockerRunner, "run", run)
    assert app(["demo"]) == 1
    output = capsys.readouterr()
    directory, = run_directories()
    record = RunRecord.read(directory)
    assert record.status == expected and not record.verified and record.scripted
    assert record.usage.requests == 0
    assert json.loads((directory / "run.jsonl").read_text().splitlines()[-1])["status"] == expected
    assert app(["show", "--verification"]) == 0
    evidence = capsys.readouterr().out
    if failure == "baseline":
        assert "cannot mount snapshot" in output.err and "cannot mount snapshot" in evidence
    if failure == "regression":
        assert len(attempts) == 4 and "independent" in attempts[-1]
        assert "Independent verification: exit 8" in evidence
    assert app(["resume", directory.name]) == 1
    assert "autodev demo" in capsys.readouterr().err


def test_prepare_refuses_an_existing_destination(tmp_path, cli_home, monkeypatch):
    monkeypatch.setattr(demo, "check_image", lambda _: "pinned")
    target = tmp_path / "already here"
    target.mkdir()
    (target / "original").write_text("user")
    assert app(["demo", "--prepare", str(target)]) == 1
    assert list(target.iterdir()) == [target / "original"]
    assert (target / "original").read_text() == "user"


def test_prepare_refuses_a_dangling_link_before_building_an_image(tmp_path, cli_home, monkeypatch):
    link = tmp_path / "destination"
    try:
        link.symlink_to(tmp_path / "other", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("Build should not start"))
    assert app(["demo", "--prepare", str(link), "--build"]) == 1
    assert link.is_symlink() and not (tmp_path / "other").exists()


def test_legacy_repair_does_not_replace_an_existing_patch_or_append_to_a_link(tmp_path):
    patch = tmp_path / "final.diff"
    patch.write_text("my unfinished patch")
    with pytest.raises(ValueError, match="existing repair outputs"):
        demo.repair(tmp_path, "pinned")
    assert patch.read_text() == "my unfinished patch"
    root = tmp_path / "prepared"
    root.mkdir()
    try:
        (root / "report.txt").hardlink_to(patch)
    except OSError:
        pytest.skip("hard links unavailable")
    with pytest.raises(ValueError, match="unsafe"):
        demo.repair(root, "pinned")
    assert patch.read_text() == "my unfinished patch"


def test_missing_assets_are_an_actionable_error(tmp_path, monkeypatch):
    monkeypatch.setattr(demo, "__file__", str(tmp_path / "site-packages/autodev/demo.py"))
    monkeypatch.setattr(demo, "files", lambda _: [])
    with pytest.raises(ValueError, match="Reinstall"):
        demo.assets()


@pytest.mark.parametrize("malformed", [
    '{"exit_code":8,"stdout":null}', '{"exit_code":"private-value"}',
    '{"exit_code":8,"exit_code":5}', 'null', '{"truncated":',
])
def test_legacy_resume_rejects_invalid_evidence_before_editing(tmp_path, malformed):
    folder = tmp_path / "prepared"
    demo._checkout(folder)
    original = (folder / "repo/average.cpp").read_bytes()
    (folder / "baseline.json").write_text(malformed)
    with pytest.raises(RuntimeError, match="baseline.json") as exc:
        demo.repair(folder, "pinned")
    assert "private-value" not in str(exc.value)
    assert not (folder / "run.jsonl").exists()
    assert (folder / "repo/average.cpp").read_bytes() == original
