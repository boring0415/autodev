"""Settings explicitly saved by the user, never loaded from the target repository."""

import os
import tomllib
from collections.abc import Callable
from pathlib import Path

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .providers.openai_compatible import OpenAICompatibleProvider, chat_endpoint
from .storage import atomic_write, home, private_directory, read_data
from .verification import CMAKE_VERIFY, cmake_verify
from .workspace import ToolContext

DEFAULT_IMAGE = "autodev-cpp-sandbox:latest"
PYTEST_VERIFY = "python -m pytest -q"


class MissingModelSettings(ValueError):
    """An optional model configuration is incomplete."""


class Project(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    image: str | None = None
    verify_command: str | None = None
    cmake_dir: str | None = None
    max_iterations: int = Field(default=16, gt=0)

    @model_validator(mode="after")
    def validate_project(self) -> "Project":
        if self.verify_command is not None and self.cmake_dir is not None:
            raise ValueError("Choose --verify-command or --cmake-dir, not both.")
        if self.image is not None and (not self.image or self.image.startswith("-")
                                       or any(c.isspace() for c in self.image)):
            raise ValueError("Provide a local Docker image name.")
        if any(text is not None and (not text or "\0" in text)
               for text in (self.image, self.verify_command, self.cmake_dir)):
            raise ValueError("Project settings must be non-empty text without NUL bytes.")
        return self


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    base_url: str | None = None
    model: str | None = None
    model_timeout: int = Field(default=60, ge=1, le=600)
    projects: dict[str, Project] = Field(default_factory=dict)

    @classmethod
    def load(cls) -> "Settings":
        path = home() / "config.json"
        if not path.exists() and not path.is_symlink():
            return cls()
        try:
            return cls.model_validate_json(read_data(path))
        except ValueError:
            raise ValueError(f"Invalid {path}. Check the JSON settings. Keep LLM_API_KEY in the environment.") from None

    def save(self) -> None:
        if self.base_url is not None:
            chat_endpoint(self.base_url)
        if self.model is not None and (not self.model.strip() or not self.model.isprintable()):
            raise ValueError("Provide a non-empty --model ID.")
        if not 1 <= self.model_timeout <= 600:
            raise ValueError("Use a --model-timeout between 1 and 600 seconds.")
        text = self.model_dump_json(indent=2, exclude_none=True) + "\n"
        key = os.environ.get("LLM_API_KEY", "").strip()
        if len(key) >= 8 and key in text:
            raise ValueError("Remove the API key from settings. Use LLM_API_KEY only in the environment.")
        atomic_write(private_directory(home()) / "config.json", text)

    def project(self, repo: Path, **overrides) -> Project:
        options = self.projects.get(str(repo), Project()).model_dump()
        if overrides.get("verify_command") is not None:
            options["cmake_dir"] = None
        if overrides.get("cmake_dir") is not None:
            options["verify_command"] = None
        options.update({name: value for name, value in overrides.items() if value is not None})
        try:
            return Project.model_validate(options)
        except ValidationError as exc:
            if "max_iterations" in exc.errors()[0]["loc"]:
                raise ValueError("Use a positive --max-iterations.") from None
            raise ValueError(exc.errors()[0]["msg"]) from None

    def provider(self, client: httpx.Client | None = None,
                 on_retry: Callable[[str], None] | None = None) -> OpenAICompatibleProvider:
        base = os.environ.get("LLM_BASE_URL", self.base_url or "").strip()
        model = os.environ.get("LLM_MODEL", self.model or "").strip()
        key = os.environ.get("LLM_API_KEY", "").strip()
        if base:
            chat_endpoint(base)
        missing = [name for name, value in (("LLM_BASE_URL", base), ("LLM_MODEL", model), ("LLM_API_KEY", key))
                   if not value or value in {"replace-me", "your-model"}]
        if missing:
            help_text = []
            if "LLM_BASE_URL" in missing or "LLM_MODEL" in missing:
                help_text.append("Save the endpoint and model with autodev init --base-url URL --model ID.")
            if "LLM_API_KEY" in missing:
                help_text.append("Set LLM_API_KEY in your shell.")
            raise MissingModelSettings("Missing " + ", ".join(missing) + ". " + " ".join(help_text))
        return OpenAICompatibleProvider(base, key, model, client, timeout=self.model_timeout, on_retry=on_retry)


def verification(repo: Path, project: Project) -> tuple[str, bool]:
    """Return the fixed command and whether to compare against a CTest baseline."""
    if project.verify_command:
        return project.verify_command, False
    context = ToolContext(repo)
    if project.cmake_dir:
        path = Path(project.cmake_dir)
        name = (path / "CMakeLists.txt").as_posix()
        if name not in context.files(name):
            raise ValueError(f"No visible tracked CMakeLists.txt in --cmake-dir {path}.")
        return cmake_verify(path.as_posix()), True
    if "CMakeLists.txt" in context.files("CMakeLists.txt"):
        return CMAKE_VERIFY, True
    files = set(context.files())
    if _pytest_project(context, files):
        if not project.image:
            raise ValueError("Detected pytest. Set a local image containing pytest and project dependencies "
                             "with autodev init --image IMAGE.")
        return PYTEST_VERIFY, False
    # Do not mistake a dependency, sample project or nested subdirectory for the application.
    ignored = {"vendor", "third_party", "deps", "_deps", "examples", "benchmarks", "tests"}
    candidates = {Path(name).parent for name in files if name.endswith("/CMakeLists.txt")
                  and not ignored.intersection(Path(name).parts)}
    roots = sorted(path for path in candidates if not candidates.intersection(path.parents))
    if len(roots) == 1:
        return cmake_verify(roots[0].as_posix()), True
    if roots:
        raise ValueError("Multiple CMake projects. Select one with --cmake-dir or autodev init --cmake-dir DIR: "
                         + ", ".join(str(path) for path in roots[:8]))
    raise ValueError("No build/test command detected. Use --verify-command or save one with "
                     "autodev init --image IMAGE --verify-command 'your test command'.")


def _pytest_project(context: ToolContext, files: set[str]) -> bool:
    if files.intersection({"pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml"}):
        return True
    if "pyproject.toml" not in files:
        return False
    try:
        tool = tomllib.loads(context.read("pyproject.toml")).get("tool")
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(tool, dict) and "pytest" in tool
