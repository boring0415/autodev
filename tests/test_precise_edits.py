"""Observable ranges, exact edits and optimistic conflict checks."""

import subprocess

import pytest

from autodev.tools.registry import default_tools
from autodev.workspace import MAX_TEXT, ToolContext


@pytest.fixture
def project(tmp_path):
    src = tmp_path / "源 文件"
    src.mkdir()
    path = src / "math.cpp"
    path.write_bytes(b"// header\r\nint plus(int n) {\r\n  return n - 1;\r\n}\r\n// end")
    (tmp_path / "other.cpp").write_text("return 42;\n", encoding="utf-8")
    for args in (["init", "-q"], ["add", "."], ["-c", "user.name=Test", "-c", "user.email=test@localhost",
                                               "commit", "-qm", "Initial source"]):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    context = ToolContext(tmp_path)
    tools = default_tools()
    return context, lambda tool, **kw: tools[tool].run(context, **kw), path


SOURCE = "源 文件/math.cpp"


def test_replace_only_one_exact_seen_span_and_preserve_newlines(project, tmp_path):
    context, run, path = project
    old = "  return n - 1;\n}"
    new = "  // 加一\n  return n + 1;\n}"
    change = dict(path=SOURCE, old=old, new=new)
    assert not run("replace_text", **change).ok
    original = path.read_bytes()
    assert run("read_file", path=SOURCE).ok
    assert run("replace_text", **change).modified_files == [SOURCE]
    assert path.read_bytes() == original.replace(old.replace("\n", "\r\n").encode(),
                                                 new.replace("\n", "\r\n").encode())
    assert run("replace_text", **change).ok is False
    subprocess.run(["git", "apply", "--reverse", "--check", "-"], cwd=tmp_path,
                   input=context.diff().encode(), check=True)
    assert run("replace_text", path=SOURCE, old=new, new=old).ok
    assert path.read_bytes() == original and context.diff() == ""


@pytest.mark.parametrize(("old", "new"), [
    ("", "fresh"), ("n", "n2"), ("missing", "fresh"), ("return", "return"),
    (True, "fresh"), ("return", None), ("return", "\0"),
])
def test_ambiguous_empty_and_noop_matches_do_not_write(project, old, new):
    context, run, path = project
    before = path.read_bytes()
    assert run("read_file", path=SOURCE).ok
    result = run("replace_text", path=SOURCE, old=old, new=new)
    assert not result.ok and result.error
    assert before == path.read_bytes() and not context.changed_files()


def test_overlapping_occurrences_are_ambiguous(tmp_path):
    context = ToolContext(tmp_path)
    (tmp_path / "a").write_text("aaaa")
    context.read("a")
    with pytest.raises(ValueError, match="unique"):
        context.replace("a", "aaa", "b")


def test_a_range_grants_only_a_local_replacement(project):
    context, run, path = project
    section = run("read_file", path=SOURCE, start_line=2, end_line=3)
    assert section.ok and section.output == {
        "start_line": 2, "end_line": 3, "total_lines": 5,
        "content": "int plus(int n) {\r\n  return n - 1;\r\n",
    }
    assert not run("edit_file", path=SOURCE, content="shortened").ok
    assert not run("replace_text", path=SOURCE, old="header", new="oops").ok
    assert run("replace_text", path=SOURCE, old="n - 1", new="n + 100").ok
    assert run("replace_text", path=SOURCE, old="n + 100", new="n + 1").ok
    assert not run("replace_text", path=SOURCE, old="// end", new="").ok
    assert path.read_bytes().endswith(b"  return n + 1;\r\n}\r\n// end")
    assert context.changed_files() == [SOURCE]


@pytest.mark.parametrize(("start", "end"), [(0, 2), (True, 3), (2, 1), ("1", 2), (1, False), (9, None)])
def test_bad_range_does_not_grant_file_access(project, start, end):
    _, run, _ = project
    assert not run("read_file", path=SOURCE, start_line=start, end_line=end).ok
    assert not run("edit_file", path=SOURCE, content="new content").ok


def test_search_can_be_scoped_and_does_not_grant_write_access(project):
    _, run, _ = project
    matches = run("search_code", query="return", path="源 文件")
    assert matches.ok and matches.output == [{"path": SOURCE, "line": 3, "text": "  return n - 1;"}]
    assert run("list_files", path="源 文件/").output == [SOURCE]
    assert not run("replace_text", path=SOURCE, old="return", new="quit").ok
    assert not run("search_code", query="return", path="../").ok


def test_replace_rechecks_external_edits(project):
    _, run, path = project
    assert run("read_file", path=SOURCE).ok
    path.write_text("unrelated work\n", encoding="utf-8")
    assert not run("replace_text", path=SOURCE, old="n - 1", new="n + 1").ok
    assert path.read_text(encoding="utf-8") == "unrelated work\n"


def test_newline_conversion_must_not_exceed_edit_limit(project):
    _, run, path = project
    assert run("read_file", path=SOURCE).ok
    assert not run("edit_file", path=SOURCE, content="\n" * (MAX_TEXT // 2 + 1)).ok
    assert path.stat().st_size < 100


def test_crlf_reply_for_lf_checkout_never_creates_an_empty_git_change(make_repo):
    repo = make_repo({".gitattributes": "source text eol=lf\n", "source": "first\nsecond\n"})
    context = ToolContext(repo)
    assert context.read("source") == "first\nsecond\n"
    with pytest.raises(ValueError, match="already"):
        context.edit("source", "first\r\nsecond\r\n")
    assert not context.changed_files() and not context.diff()
    assert not subprocess.check_output(["git", "status", "--porcelain"], cwd=repo)
    context.replace("source", "second\r\n", "third\r\nlast\r\n")
    assert (repo / "source").read_bytes() == b"first\nthird\nlast\n"
    assert "\r" not in context.diff()
    subprocess.run(["git", "apply", "--reverse", "--check", "-"], cwd=repo,
                   input=context.diff().encode(), check=True)


def test_mixed_line_endings_are_not_reformatted_as_a_side_effect(tmp_path):
    file = tmp_path / "mixed"
    file.write_bytes(b"first\nsecond\r\nthird\n")
    context = ToolContext(tmp_path)
    context.read("mixed")
    context.replace("mixed", "second", "changed")
    assert file.read_bytes() == b"first\nchanged\r\nthird\n"


def test_read_large_file_in_windows_and_edit_a_specific_line(tmp_path):
    text = "".join(f"int n{i} = {i};\n" for i in range(5000))
    (tmp_path / "large.cpp").write_text(text)
    context = ToolContext(tmp_path)
    tools = default_tools()
    first = tools["read_file"].run(context, path="large.cpp")
    assert first.ok and first.output["total_lines"] == 5000
    assert len(first.output["content"]) <= 12000
    assert not tools["edit_file"].run(context, path="large.cpp", content="just a preview").ok
    page = tools["read_file"].run(context, path="large.cpp", start_line=4999)
    assert page.output["content"].endswith("int n4999 = 4999;\n")
    context.replace("large.cpp", "n4999 = 4999", "n4999 = -1")
    assert (tmp_path / "large.cpp").read_text() == text.replace("n4999 = 4999", "n4999 = -1")


@pytest.mark.parametrize("prefix", [0, 1200])
def test_repeated_lines_stay_out_of_a_one_line_patch(make_repo, prefix):
    original = "// generated\n" * prefix + "int n = 1;\n" + "// generated\n" * 1500
    repo = make_repo({"table.cpp": original})
    context = ToolContext(repo)
    context.read_window("table.cpp", prefix + 1, prefix + 1)
    context.replace("table.cpp", "int n = 1;", "int n = 2;")
    patch = context.diff()
    assert "+int n = 2;" in patch and "-int n = 1;" in patch
    assert len(patch.splitlines()) <= 12 and "\0" not in patch
    subprocess.run(["git", "apply", "--reverse", "--check", "-"], cwd=repo, input=patch.encode(), check=True)


def test_reserved_components_and_credential_files_stay_out_of_tools(tmp_path):
    context = ToolContext(tmp_path)
    for name in ("NUL", "com1.txt", "a/Lpt².conf", "src/AUX/main.cpp", "COM1 .file", "conout$",
                 "trailing.", "bad?name", "wild*card", "a|b", "src/hello:secret", ".envrc", "id_ecdsa",
                 ".curlrc", ".bash_history", "sub/id_ed25519_sk"):
        with pytest.raises(ValueError, match="restricted path"):
            context.edit(name, "private")
    assert not list(tmp_path.iterdir())
    assert context.edit("源 文件/console.cpp", "hello") == "源 文件/console.cpp"
