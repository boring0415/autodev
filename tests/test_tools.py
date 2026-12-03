import os
import subprocess

import pytest

from autodev.tools.base import ToolContext
from autodev.tools.registry import default_tools


@pytest.fixture
def workspace(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_text("private/\n", encoding="utf-8")
    (tmp_path / "hello.py").write_text("print(1)\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                    "commit", "-qm", "Baseline"], cwd=tmp_path, check=True)
    ctx = ToolContext(tmp_path)
    tools = default_tools()
    return ctx, lambda tool, **args: tools[tool].run(ctx, **args)


def test_inventory_and_access_use_same_boundary(workspace, tmp_path):
    ctx, run = workspace
    (tmp_path / "private").mkdir()
    for path in ("private/ignored", ".env", "signing.key"):
        (tmp_path / path).write_text("print(secret)")
    assert run("list_files").output == [".gitignore", "hello.py"]
    assert run("search_code", query="print").output == [
        {"path": "hello.py", "line": 1, "text": "print(1)"}
    ]
    for path in ("../x", ".git/config", ".env", "signing.key", "private/ignored", "private/new"):
        assert not run("read_file", path=path).ok
        assert not run("edit_file", path=path, content="replacement").ok
    assert ctx.diff() == ""


def test_links_are_never_read_or_replaced(workspace, tmp_path):
    _, run = workspace
    try:
        os.link(tmp_path / "hello.py", tmp_path / "alias.py")
        (tmp_path / "link.py").symlink_to(tmp_path / ".env")
    except OSError as exc:
        pytest.skip(f"filesystem link support required: {exc}")
    (tmp_path / ".env").write_text("secret")
    assert run("list_files").output == [".gitignore"]
    for path in ("alias.py", "link.py"):
        assert not run("read_file", path=path).ok
        assert not run("edit_file", path=path, content="bad").ok


def test_edits_preserve_original_and_track_new_files(workspace, tmp_path):
    ctx, run = workspace
    assert not run("edit_file", path="hello.py", content="unseen").ok
    old = run("read_file", path="hello.py").output
    assert not run("edit_file", path="hello.py", content=old).ok
    assert run("edit_file", path="hello.py", content="print(2)\n").ok
    assert run("edit_file", path="new/a", content="line").modified_files == ["new/a"]
    patch = run("git_diff").output
    assert "-print(1)\n+print(2)" in patch and "--- /dev/null\n+++ b/new/a\n" in patch
    assert "\\ No newline at end of file" in patch
    assert run("edit_file", path="hello.py", content=old).ok
    assert ctx.changed_files() == ["new/a"]
    assert "hello.py" not in ctx.diff()
    assert (tmp_path / "new/a").read_text() == "line"


def test_external_edit_blocks_write_and_verification(workspace, tmp_path):
    ctx, run = workspace
    assert run("read_file", path="hello.py").ok
    assert run("edit_file", path="hello.py", content="agent").ok
    (tmp_path / "hello.py").write_text("user")
    assert not run("read_file", path="hello.py").ok
    assert not run("edit_file", path="hello.py", content="replacement").ok
    assert "concurrent change" in run("run_command", command=["true"]).error
    assert (tmp_path / "hello.py").read_text() == "user"
    assert "+agent" in ctx.diff() and "user" not in ctx.diff()


def test_bad_tool_arguments_return_errors(workspace):
    _, run = workspace
    for tool, args in [("read_file", {}), ("list_files", {"extra": 1}),
                        ("edit_file", {"path": "a", "content": []}),
                        ("search_code", {"query": ""}), ("run_command", {"command": "ls"})]:
        result = run(tool, **args)
        assert not result.ok and result.error


@pytest.mark.parametrize("name", ["hello.py", "arrived.txt"])
def test_change_before_read_cannot_be_adopted(workspace, tmp_path, name):
    _, run = workspace
    (tmp_path / name).write_text("user change")
    assert run("read_file", path=name).ok == (name == "hello.py")
    assert not run("edit_file", path=name, content="replacement").ok
    assert (tmp_path / name).read_text() == "user change"


def test_relaxing_gitignore_cannot_expose_an_untracked_file(workspace, tmp_path):
    ctx, run = workspace
    hidden = tmp_path / "private/notes"
    hidden.parent.mkdir()
    hidden.write_text("user-only contents")
    assert run("read_file", path=".gitignore").ok
    assert run("edit_file", path=".gitignore", content="").ok
    assert run("edit_file", path="agent.txt", content="agent contents").ok
    assert "agent.txt" in ctx.files() and "private/notes" not in ctx.files()
    assert not run("read_file", path="private/notes").ok
    assert not run("edit_file", path="private/notes", content="bad").ok
    assert not run("search_code", query="user-only").output


def test_git_can_apply_patch_with_unicode_line_separator(workspace, tmp_path):
    ctx, run = workspace
    assert run("edit_file", path="notes file", content="one\u2028two\n").ok
    subprocess.run(["git", "apply", "--reverse", "--check", "-"], input=ctx.diff().encode(),
                   cwd=tmp_path, check=True)
