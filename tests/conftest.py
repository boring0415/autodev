"""Temporary repositories and CLI homes that cannot consume a developer's model settings."""

import subprocess

import pytest


@pytest.fixture
def make_repo(tmp_path):
    def create(files, name="project"):
        repo = tmp_path / name
        repo.mkdir()
        for relative, content in files.items():
            file = repo / relative
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
        for args in (["init", "-q"], ["add", "."], ["-c", "user.name=Test", "-c", "user.email=test@localhost",
                                                   "commit", "-qm", "Baseline"]):
            subprocess.run(["git", *args], cwd=repo, check=True)
        return repo.resolve()

    return create


@pytest.fixture
def cli_home(tmp_path, monkeypatch):
    directory = tmp_path / "home"
    directory.mkdir()
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(directory))
    for key in ("LLM_API_KEY", "LLM_MODEL", "LLM_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    return directory
