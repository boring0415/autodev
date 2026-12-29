import json
import os
import shlex
import stat
import subprocess

import pytest

from autodev.cli import app
from autodev.config import CMAKE_VERIFY, PYTEST_VERIFY, Project, Settings, verification
from autodev.providers.openai_compatible import OpenAICompatibleProvider
from autodev.sandbox.docker_runner import DockerRunner
from autodev.state import CommandResult

URL = "https://model.example/v1"
SECRET = "private-model-token"


@pytest.mark.skipif(os.name == "nt", reason="Windows trims trailing spaces from paths")
def test_project_paths_keep_significant_whitespace_on_reload_and_reset(make_repo, cli_home):
    plain = make_repo({"a": ""}, "project")
    spaced = make_repo({"a": ""}, "project ")
    for repo, tag in ((plain, "ordinary"), (spaced, "space")):
        assert app(["init", "--repo", str(repo), "--image", tag, "--verify-command", f"test-{tag}"]) == 0
    settings = Settings.load()
    assert settings.project(plain).verify_command == "test-ordinary"
    assert settings.project(spaced).verify_command == "test-space"
    assert app(["init", "--repo", str(spaced), "--reset-project"]) == 0
    assert set(Settings.load().projects) == {str(plain)}


@pytest.mark.parametrize("text", [
    '{"model":"one","model":"two"}',
    '{"projects":{"p":{"verify_command":"one","verify_command":"two"}}}',
    r'{"model":"\ud800"}',
])
def test_init_does_not_overwrite_ambiguous_or_unencodable_settings(cli_home, text, capsys):
    config = cli_home / ".autodev/config.json"
    config.parent.mkdir()
    config.write_text(text)
    assert app(["init", "--model-timeout", "23"]) == 1
    assert "config.json" in capsys.readouterr().err
    assert config.read_text() == text


def test_init_and_reuse_saved_settings_without_touching_the_repo(make_repo, cli_home, monkeypatch, capsys):
    repo = make_repo({"src/x": "source", ".env": "LLM_MODEL=untrusted", "autodev.json": '{"image": "untrusted"}'})
    monkeypatch.chdir(repo)
    monkeypatch.setenv("LLM_API_KEY", SECRET)
    assert app(["init", "--base-url", URL, "--model", "saved", "--model-timeout", "23"]) == 0
    assert app(["init", "--image", "tests:local", "--verify-command", "tool check", "--max-iterations", "3"]) == 0
    config = cli_home / ".autodev/config.json"
    saved = json.loads(config.read_text())
    assert saved["model"] == "saved" and saved["projects"][str(repo)]["image"] == "tests:local"
    assert SECRET not in config.read_text() + capsys.readouterr().out
    if os.name != "nt":
        assert stat.S_IMODE(config.stat().st_mode) == 0o600
    assert not subprocess.check_output(["git", "status", "--porcelain"], cwd=repo)
    observations = []

    def generate(self, messages):
        state = json.loads(messages[-1]["content"])
        observations.append((self.endpoint, self.model, self.timeout.read, state["verification_command"]))
        assert ".env" not in state["tool_history"][0]["result"]["output"]
        return '{"action":"finish","status":"failure","summary":"test stop"}'

    images = []

    def check_image(image):
        images.append(image)
        return "sha256:local"

    monkeypatch.setattr(OpenAICompatibleProvider, "generate", generate)
    monkeypatch.setattr("autodev.cli.check_image", check_image)
    monkeypatch.chdir(repo / "src")
    assert app(["run", "fix", "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["repository"] == str(repo) and result["max_iterations"] == 3
    assert observations == [(URL + "/chat/completions", "saved", 23, ["sh", "-lc", "tool check"])]
    monkeypatch.setenv("LLM_MODEL", "other")
    monkeypatch.setenv("LLM_BASE_URL", "https://override.example")
    assert app(["run", "--task", "try", "--image", "another", "--verify-command", "custom",
                "--max-iterations", "7", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["max_iterations"] == 7
    assert observations[-1] == ("https://override.example/chat/completions", "other", 23, ["sh", "-lc", "custom"])
    assert images == ["tests:local", "another"]
    assert json.loads(config.read_text()) == saved


def test_invalid_or_secret_settings_are_never_written(make_repo, cli_home, monkeypatch, capsys):
    repo = make_repo({"file": "data"})
    monkeypatch.chdir(repo)
    monkeypatch.setenv("LLM_API_KEY", SECRET)
    assert app(["init", "--model", "first"]) == 0
    config = cli_home / ".autodev/config.json"
    before = config.read_bytes()
    for args in (["--base-url", f"https://user:{SECRET}@service"], ["--model-timeout", "0"],
                 ["--max-iterations", "-1"], ["--verify-command", "  "], ["--image", "-"],
                 ["--verify-command", "echo " + SECRET], ["--cmake-dir", "../outside"]):
        assert app(["init", *args]) == 1
        assert config.read_bytes() == before
    config.write_text(json.dumps({"api_key": SECRET}))
    assert app(["init", "--model", "other"]) == 1
    assert json.loads(config.read_text())["api_key"] == SECRET
    out = capsys.readouterr()
    assert SECRET not in out.out + out.err


def test_model_settings_need_an_explicit_endpoint_and_environment_key(cli_home, monkeypatch):
    settings = Settings(model="foo")
    with pytest.raises(ValueError, match="LLM_BASE_URL"):
        settings.provider()
    settings.base_url = URL
    for key in ("", "   ", "replace-me"):
        monkeypatch.setenv("LLM_API_KEY", key)
        with pytest.raises(ValueError, match="LLM_API_KEY"):
            settings.provider()


def test_project_choices_are_unambiguous_and_use_only_tracked_inputs(make_repo):
    repo = make_repo({"应用 模块/CMakeLists.txt": "", "应用 模块/sub/CMakeLists.txt": "",
                      "third_party/lib/CMakeLists.txt": "", "examples/test/CMakeLists.txt": ""})
    (repo / "CMakeLists.txt").touch()
    command, compare = verification(repo, Project())
    assert compare and shlex.split(command)[:3] == ["cmake", "-S", "应用 模块"]
    multi = make_repo({"a/CMakeLists.txt": "", "b/CMakeLists.txt": ""}, "multi")
    with pytest.raises(ValueError, match="--cmake-dir"):
        verification(multi, Project())
    assert verification(multi, Project(cmake_dir="b"))[0].startswith("cmake -S b ")
    assert verification(multi, Project(verify_command="custom")) == ("custom", None)
    top = make_repo({"CMakeLists.txt": "", "sub/CMakeLists.txt": ""}, "top")
    assert verification(top, Project()) == (CMAKE_VERIFY, "CTest")


def test_cmake_dir_is_one_shell_argument(make_repo):
    folder = "a; echo 'untrusted'"
    repo = make_repo({f"{folder}/CMakeLists.txt": ""})
    command, _ = verification(repo, Project(cmake_dir=folder))
    assert shlex.split(command)[:4] == ["cmake", "-S", folder, "-B"]
    for invalid in ("../unsafe", "/tmp", "missing", ".git"):
        with pytest.raises(ValueError):
            verification(repo, Project(cmake_dir=invalid))


@pytest.mark.parametrize("folder", [" core", "\u3000core"])
def test_saved_cmake_selection_cannot_switch_to_a_similarly_named_project(folder, make_repo, cli_home):
    repo = make_repo({"core/CMakeLists.txt": "", f"{folder}/CMakeLists.txt": ""})
    assert app(["init", "--repo", str(repo), "--cmake-dir", folder]) == 0
    options = Settings.load().project(repo)
    assert options.cmake_dir == folder
    assert shlex.split(verification(repo, options)[0])[:3] == ["cmake", "-S", folder]
    assert verification(repo, Project(verify_command=f" {CMAKE_VERIFY} ")) == (CMAKE_VERIFY, "CTest")


@pytest.mark.parametrize(("command", "suite"), [
    (CMAKE_VERIFY, "CTest"), (PYTEST_VERIFY, "pytest"), ("python -m pytest --color=no", "pytest"),
])
def test_explicit_builtin_command_still_requires_test_evidence(make_repo, cli_home, monkeypatch, command, suite):
    repo = make_repo({"source": "original"})
    monkeypatch.chdir(repo)
    monkeypatch.setattr("autodev.cli.check_image", lambda _: "local")
    monkeypatch.setattr(DockerRunner, "run", lambda *args, **kwargs: CommandResult(exit_code=0))
    assert verification(repo, Project(verify_command=command)) == (command, suite)
    assert app(["verify", "--verify-command", command]) == 1
    assert app(["verify", "--verify-command", "make check"]) == 0


def test_pytest_requires_an_explicit_image_and_real_marker(make_repo):
    repo = make_repo({"pyproject.toml": "[tool.pytest.ini_options]\n", "tests/test_a.py": "pass"})
    with pytest.raises(ValueError, match="pytest"):
        verification(repo, Project())
    assert verification(repo, Project(image="python-tests")) == ("python -m pytest --color=no -rfEp", "pytest")
    unknown = make_repo({"pyproject.toml": "# [tool.pytest] is not configured\n"}, "unknown")
    with pytest.raises(ValueError, match="--verify-command"):
        verification(unknown, Project())


@pytest.mark.parametrize(("filename", "section"), [("setup.cfg", "tool:pytest"), ("tox.ini", "pytest")])
def test_pytest_in_shared_ini_files_needs_an_actual_section(make_repo, filename, section):
    body = f"[{section}]\ntestpaths = spec\n"
    repo = make_repo({filename: body, "spec/test_price.py": "def test_price(): assert True"})
    assert verification(repo, Project(image="tests")) == (PYTEST_VERIFY, "pytest")
    absent = make_repo({filename: "[metadata]\n# " + body}, "without")
    with pytest.raises(ValueError, match="--verify-command"):
        verification(absent, Project(image="tests"))


@pytest.mark.parametrize("test_path", ["test_example.py", "tests/test_value.py", "test/unit/value_test.py"])
def test_python_test_names_can_select_pytest_without_project_config(make_repo, test_path):
    repo = make_repo({test_path: "def test_value(): assert True"})
    with pytest.raises(ValueError, match="--image"):
        verification(repo, Project())
    assert verification(repo, Project(image="tests")) == (PYTEST_VERIFY, "pytest")


def test_inferred_python_tests_do_not_override_cmake_or_use_unrelated_files(make_repo):
    mixed = make_repo({"tests/test_tools.py": "", "native/CMakeLists.txt": ""})
    assert verification(mixed, Project(image="tests"))[1] == "CTest"
    other = make_repo({"examples/test_a.py": "", "vendor/lib/test_x.py": "", "lib/testing.py": ""}, "other")
    (other / "test_local.py").touch()
    with pytest.raises(ValueError, match="--verify-command"):
        verification(other, Project(image="tests"))


def test_pytest_image_missing_tool_stops_before_model_call(make_repo, cli_home, monkeypatch, capsys):
    repo = make_repo({"pytest.ini": "[pytest]\n"})
    monkeypatch.chdir(repo)
    monkeypatch.setenv("LLM_API_KEY", SECRET)
    monkeypatch.setenv("LLM_MODEL", "test")
    monkeypatch.setenv("LLM_BASE_URL", URL)
    monkeypatch.setattr("autodev.cli.check_image", lambda image: "local")
    monkeypatch.setattr(DockerRunner, "run", lambda *a, **kw: CommandResult(
        exit_code=1, stderr="/usr/bin/python: No module named pytest\n"))
    monkeypatch.setattr("autodev.providers.openai_compatible.OpenAICompatibleProvider.generate",
                        lambda *args: pytest.fail("Should not request a model"))
    assert app(["run", "fix", "--image", "python-base", "--json"]) == 1
    record = json.loads(capsys.readouterr().out)
    assert record["model_turns"] == 0 and record["phase"] == "VERIFY"
    assert "Install pytest" in record["summary"]


@pytest.mark.parametrize(("marker", "code", "error", "hint"), [
    ("CMakeLists.txt", 8, "No tests were found!!!", "enable_testing()"),
    ("CMakeLists.txt", 127, "cmake: not found", "demo --build"),
    ("pytest.ini", 5, "", "tests/test_*.py"),
    ("pytest.ini", 127, "python: not found", "Install pytest"),
])
def test_verify_explains_missing_tools_and_empty_suites(make_repo, cli_home, monkeypatch, capsys,
                                                      marker, code, error, hint):
    repo = make_repo({marker: ""})
    monkeypatch.chdir(repo)
    monkeypatch.setattr("autodev.cli.check_image", lambda _: "local")
    monkeypatch.setattr(DockerRunner, "run", lambda *args, **kwargs: CommandResult(exit_code=code, stderr=error))
    assert app(["verify", "--image", "local"]) == 1
    assert hint in capsys.readouterr().out


@pytest.mark.parametrize("failure", ["daemon", "image", "missing-cli"])
def test_doctor_provides_specific_local_repairs(cli_home, monkeypatch, capsys, failure):
    def checked(command):
        if command[0] == "git":
            return "git version"
        if failure == "missing-cli":
            raise ValueError("Install docker and ensure it is on PATH.")
        if failure == "daemon":
            assert "inspect" not in command
            raise ValueError("Cannot connect to Docker daemon")
        if "inspect" in command:
            raise ValueError("No such image: autodev-cpp-sandbox:latest")
        return "engine"

    monkeypatch.setattr("autodev.diagnostics.checked", checked)
    assert app(["doctor"]) == 1
    output = capsys.readouterr().out
    assert ("docker build" if failure == "image" else "docker info") in output
    assert "LLM_API_KEY" in output


def test_doctor_distinguishes_optional_model_and_cgroup_limits(cli_home, monkeypatch, capsys):
    def checked(command):
        if "inspect" in command:
            return "sha256:" + "a" * 64
        return "engine (cgroups: none)" if "docker" in command else "git version"

    monkeypatch.setattr("autodev.diagnostics.checked", checked)
    assert app(["doctor"]) == 0
    assert "cannot enforce" in capsys.readouterr().out
    assert app(["doctor", "--require-model"]) == 1
    monkeypatch.setenv("LLM_BASE_URL", URL)
    monkeypatch.setenv("LLM_API_KEY", SECRET)
    monkeypatch.setenv("LLM_MODEL", "hello")
    assert app(["doctor", "--require-model"]) == 0
    with monkeypatch.context() as bad_transport:
        bad_transport.setenv("SSL_CERT_FILE", "/missing/dummy-cert.pem")
        assert app(["doctor", "--require-model"]) == 1
        assert "SSL_CERT_FILE" in capsys.readouterr().out
    monkeypatch.setenv("LLM_BASE_URL", f"https://service/v1?token={SECRET}")
    assert app(["doctor"]) == 1
    assert SECRET not in capsys.readouterr().out


@pytest.mark.parametrize(("result", "expected"), [
    (CommandResult(stdout="1/1 Test #1: smoke ....   Passed  0.01 sec\n100% tests passed, 0 tests failed out of 1",
                   exit_code=0), 0),
    (CommandResult(stdout="1/1 Test #1: smoke ....***Skipped  0.01 sec\n100% tests passed, 0 tests failed out of 1",
                   exit_code=0), 1),
    (CommandResult(stderr="No tests were found!", exit_code=8), 1),
    (CommandResult(timed_out=True), 1),
])
def test_verify_only_needs_no_key_and_writes_no_files(make_repo, cli_home, monkeypatch, result, expected):
    repo = make_repo({"CMakeLists.txt": "enable_testing()\n", "source": "start"})
    monkeypatch.chdir(repo)
    monkeypatch.setattr("autodev.cli.check_image", lambda _: "sha256:fixture")
    calls = []

    def execute(self, command, **kwargs):
        calls.append(command)
        assert self.image == "sha256:fixture" and kwargs["repository_root"] == repo
        return result

    monkeypatch.setattr(DockerRunner, "run", execute)
    (repo / "source").write_text("my work")
    assert app(["verify"]) == expected
    assert (repo / "source").read_text() == "my work"
    (repo / "untracked").touch()
    assert app(["verify"]) == 1
    assert calls == [["sh", "-lc", CMAKE_VERIFY]]
    assert not (cli_home / ".autodev/runs").exists()
