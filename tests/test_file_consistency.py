"""An operation only covers the files present when it began."""

import os
import subprocess
from pathlib import Path

import pytest

from autodev.cli import app
from autodev.sandbox.docker_runner import DockerRunner
from autodev.state import CommandResult
from autodev.storage import open_regular, read_data
from autodev.workspace import ToolContext


@pytest.mark.parametrize("operation", ["read", "search", "snapshot", "create"])
def test_replaced_parent_must_not_supply_sources_or_receive_new_folders(tmp_path, monkeypatch, operation):
    repo = tmp_path / "repo"
    folder = repo / "src"
    folder.mkdir(parents=True)
    (folder / "unit.cpp").write_text("project")
    other = tmp_path / "other"
    other.mkdir()
    (other / "unit.cpp").write_text("unrelated")
    ctx = ToolContext(repo)
    select = ctx.safe_path

    def replaced(*args, **kwargs):
        chosen = select(*args, **kwargs)
        folder.rename(repo / "previous")
        try:
            folder.symlink_to(other, target_is_directory=True)
        except OSError:
            pytest.skip("directory links unavailable")
        return chosen

    monkeypatch.setattr(ctx, "safe_path", replaced)
    if operation == "read":
        with pytest.raises(ValueError):
            ctx.read("src/unit.cpp")
    elif operation == "search":
        assert list(ctx.search_sources(None, None)) == []
    elif operation == "snapshot":
        monkeypatch.setattr("shutil.which", lambda _: "docker")
        monkeypatch.setattr(DockerRunner, "_execute", lambda *a: pytest.fail("unexpected snapshot"))
        assert DockerRunner().run(["true"], repository_root=ctx).exit_code == 125
    else:
        with pytest.raises(ValueError):
            ctx.edit("src/generated/output.cpp", "new")
        assert not (other / "generated").exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows may prevent replacement of an open file")
def test_atomic_editor_save_during_a_source_read_is_detected(tmp_path, monkeypatch):
    ctx = ToolContext(tmp_path)
    target = tmp_path / "main.cpp"
    target.write_text("before")
    replacement = tmp_path / "new"
    replacement.write_text("after")
    fstat = os.fstat

    def save_when_opened(fd):
        result = fstat(fd)
        if replacement.exists() and os.path.samestat(result, target.stat()):
            replacement.replace(target)
        return result

    monkeypatch.setattr(os, "fstat", save_when_opened)
    with pytest.raises(ValueError, match="changed during read"):
        ctx.read("main.cpp")
    assert ctx.read("main.cpp") == "after"


@pytest.mark.parametrize("link", ["soft", "hard"])
def test_links_are_refused_even_after_path_selection(tmp_path, link, monkeypatch):
    outside = tmp_path / "other"
    outside.write_text("private")
    repo = tmp_path / "repo"
    repo.mkdir()
    source = repo / "module.cpp"
    source.write_text("original")
    context = ToolContext(repo)
    select = context._target

    def replaced(path):
        result = select(path)
        source.unlink()
        try:
            if link == "soft":
                source.symlink_to(outside)
            else:
                source.hardlink_to(outside)
        except OSError:
            pytest.skip("links unavailable on this filesystem")
        return result

    monkeypatch.setattr(context, "_target", replaced)
    with pytest.raises(ValueError, match="unsafe"):
        context.read(source.name)
    with pytest.raises(ValueError, match="unsafe"):
        read_data(source)
    assert not context.diff()


def test_file_replaced_or_edited_during_read_is_not_adopted(tmp_path, monkeypatch):
    target = tmp_path / "file"
    target.write_text("original")
    replacement = tmp_path / "replacement"
    replacement.write_text("user contents")
    real_open = os.open

    def replaced(path, flags):
        if Path(path) == target:
            replacement.replace(target)
        return real_open(path, flags)

    with monkeypatch.context() as swap:
        swap.setattr(os, "open", replaced)
        with pytest.raises(ValueError, match="changed before opening"):
            read_data(target)
    with pytest.raises(ValueError, match="changed during read"), open_regular(target) as reader:
        assert reader.read() == b"user contents"
        target.write_text("user update")
    assert read_data(target) == b"user update"


def test_replaced_checkout_root_cannot_be_written_even_with_identical_files(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "source").write_text("before")
    context = ToolContext(repo)
    context.read("source")
    repo.rename(tmp_path / "old")
    repo.mkdir()
    (repo / "source").write_text("before")
    with pytest.raises(ValueError, match="root changed"):
        context.edit("source", "after")
    with pytest.raises(ValueError, match="root changed"):
        context.check_edits()
    assert (repo / "source").read_text() == (tmp_path / "old" / "source").read_text() == "before"


@pytest.mark.parametrize("change", ["content", "replacement", "deletion", "add"])
def test_verify_does_not_accept_an_outdated_docker_snapshot(
    make_repo, cli_home, monkeypatch, capsys, change,
):
    repo = make_repo({"source.cpp": "before"})
    file = repo / "source.cpp"
    file.write_text("first")  # The standalone verify command accepts tracked local changes.
    monkeypatch.chdir(repo)
    monkeypatch.setattr("autodev.cli.check_image", lambda _: "local")
    monkeypatch.setattr("shutil.which", lambda _: "docker")

    def execute(argv, name, timeout):
        snapshot = Path(argv[argv.index("-v") + 1].removesuffix(":/source:ro"))
        assert (snapshot / file.name).read_text() == "first"
        if change == "add":
            (repo / "new.cpp").write_text("user")
            subprocess.run(["git", "add", "new.cpp"], cwd=repo, check=True)
        elif change == "deletion":
            file.unlink()
        elif change == "replacement":
            other = repo / "updated"
            other.write_text("other")
            other.replace(file)
        else:
            file.write_text("other")
            os.utime(file, (100, 100))
        return CommandResult(exit_code=0, stdout="passed in the container")

    monkeypatch.setattr(DockerRunner, "_execute", staticmethod(execute))
    assert app(["verify", "--verify-command", "check"]) == 1
    output = capsys.readouterr()
    assert "Verification passed" not in output.out and "Traceback" not in output.err
    if change == "add":
        assert (repo / "new.cpp").read_text() == "user" and "working tree changed" in output.err
    elif change == "deletion":
        assert not file.exists()
    else:
        assert file.read_text() == "other"
