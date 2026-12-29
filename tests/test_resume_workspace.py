"""Recovery never writes files, checks out branches or touches the user's index."""

import os
import stat
import subprocess

import pytest

from autodev.repository import changes, clean_repository, repository_root
from autodev.workspace import ToolContext


def git(repo, *args):
    return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@localhost",
                                    *args], cwd=repo)


@pytest.fixture
def saved(tmp_path):
    path = tmp_path / "中文 工程"
    path.mkdir()
    git(path, "init", "-q")
    (path / ".gitattributes").write_text("entry.cpp text eol=crlf\n")
    (path / "entry.cpp").write_bytes(b"first\r\nsecond\r\n")
    (path / "other").write_text("original")
    git(path, "add", ".")
    git(path, "commit", "-qm", "Baseline")
    context = ToolContext(clean_repository(path))
    context.read("entry.cpp")
    context.replace("entry.cpp", "second", "candidate")
    context.edit("src/新增 file.cpp", "new\n")
    return context


def test_restore_requires_fresh_reads_and_keeps_one_cumulative_patch(saved):
    repo = saved.repository_root
    checkpoint = saved.checkpoint()
    assert "candidate" not in str(checkpoint)
    assert changes(repo) == {"entry.cpp": " M", "src/新增 file.cpp": "??"}
    assert repository_root(repo / "src", discover=True) == repo
    with pytest.raises(ValueError, match="root"):
        repository_root(repo / "src")
    resumed = ToolContext(repo)
    resumed.restore(saved.base_commit, checkpoint)
    assert resumed.diff() == saved.diff()
    assert resumed.checkpoint() == checkpoint
    for name in checkpoint:
        with pytest.raises(ValueError):
            resumed.edit(name, "unseen")
        with pytest.raises(ValueError):
            resumed.replace(name, "new", "unseen")
    assert resumed.read("entry.cpp") == "first\r\ncandidate\r\n"
    resumed.replace("entry.cpp", "candidate", "fixed")
    assert resumed.read("src/新增 file.cpp") == "new\n"
    resumed.edit("src/新增 file.cpp", "finished\n")
    patch = resumed.diff()
    assert "-second\r\n+fixed\r\n" in patch and "+finished" in patch and "candidate" not in patch
    subprocess.run(["git", "apply", "--reverse", "--check", "-"], cwd=repo, input=patch.encode(), check=True)
    assert not git(repo, "diff", "--cached")


@pytest.mark.parametrize("conflict", [
    "edited", "deleted", "staged", "untracked", "another_file", "new_file_edited", "new_file_staged",
    "other_commit", "assume_unchanged", "skip_worktree", "symlink", "mode", "corrupt_before", "corrupt_after",
])
def test_resume_refuses_workspace_drift_without_writing(saved, conflict):
    repo = saved.repository_root
    record = saved.checkpoint()
    entry, extra = repo / "entry.cpp", repo / "src/新增 file.cpp"
    if conflict == "edited":
        entry.write_bytes(b"user\r\n")
    elif conflict == "deleted":
        entry.unlink()
    elif conflict == "staged":
        git(repo, "add", "entry.cpp")
    elif conflict == "untracked":
        (repo / "local note").write_text("do not touch")
    elif conflict == "another_file":
        (repo / "other").write_text("changed")
    elif conflict == "new_file_edited":
        extra.write_text("user")
    elif conflict == "new_file_staged":
        git(repo, "add", "src")
    elif conflict == "other_commit":
        git(repo, "commit", "--allow-empty", "-qm", "New HEAD")
    elif conflict in ("assume_unchanged", "skip_worktree"):
        git(repo, "update-index", "--" + conflict.replace("_", "-"), "other")
    elif conflict == "symlink":
        extra.unlink()
        try:
            extra.symlink_to(entry)
        except OSError:
            pytest.skip("symlinks unavailable")
    elif conflict == "mode":
        if os.name == "nt":
            pytest.skip("Unix permissions required")
        entry.chmod(stat.S_IMODE(entry.stat().st_mode) ^ stat.S_IXUSR)
    elif conflict == "corrupt_before":
        record["entry.cpp"].before = "bad hash"
    elif conflict == "corrupt_after":
        record["entry.cpp"].after = "bad hash"

    def snapshot():
        files = {p: (p.read_bytes(), p.lstat().st_mode) for p in repo.rglob("*")
                 if ".git" not in p.parts and p.is_file()}
        return files, git(repo, "ls-files", "--stage"), git(repo, "rev-parse", "HEAD")

    before = snapshot()
    with pytest.raises(ValueError):
        ToolContext(repo).restore(saved.base_commit, record)
    assert snapshot() == before


def test_external_tracked_edit_must_not_contribute_to_verification(saved):
    (saved.repository_root / "other").write_text("user's simultaneous change")
    with pytest.raises(ValueError, match="concurrent change"):
        saved.check_edits()


def test_staging_a_prior_agent_edit_prevents_further_writes(saved):
    repo = saved.repository_root
    git(repo, "add", "entry.cpp")
    before = git(repo, "diff", "--cached")
    with pytest.raises(ValueError, match="concurrent change"):
        saved.replace("entry.cpp", "candidate", "overwritten")
    with pytest.raises(ValueError, match="concurrent change"):
        saved.edit("another.cpp", "more edits")
    assert not (repo / "another.cpp").exists()
    assert git(repo, "diff", "--cached") == before and not git(repo, "diff")


def test_unrelated_git_environment_cannot_redirect_checks(saved, tmp_path, monkeypatch):
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    git(foreign, "init", "-q")
    monkeypatch.setenv("GIT_DIR", str(foreign / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(foreign))
    monkeypatch.setenv("GIT_INDEX_FILE", str(foreign / ".git/index"))
    assert repository_root(saved.repository_root) == saved.repository_root
    saved.check_edits()


@pytest.mark.skipif(os.name == "nt", reason="control characters are invalid in Windows paths")
@pytest.mark.parametrize("suffix", ["\n", "\r", "\r\n", "\t", "\x1b", "\udcff"])
def test_discovery_never_trims_one_project_name_into_another(tmp_path, suffix):
    for name in ("project", "project" + suffix):
        repo = tmp_path / name
        try:
            (repo / "src").mkdir(parents=True)
        except (UnicodeError, OSError):
            pytest.skip("filesystem does not accept this directory name")
        git(repo, "init", "-q")
    with pytest.raises(ValueError, match="working tree path"):
        repository_root(repo / "src", discover=True)


def test_discovery_rejects_git_pointing_at_a_separate_project(make_repo):
    repo = make_repo({"a": "one"})
    other = make_repo({"b": "two"}, name="other")
    git(repo, "config", "core.worktree", str(other))
    with pytest.raises(ValueError, match="outside"):
        repository_root(repo, discover=True)
