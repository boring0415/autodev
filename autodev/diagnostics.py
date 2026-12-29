"""Local preflight checks. No model requests, downloads or project commands."""

import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from .config import DEFAULT_IMAGE, MissingModelSettings, Settings, verification
from .logging import terminal_text
from .privacy import check_public, child_env
from .providers.openai_compatible import model_client
from .repository import clean_repository, repository_root


def checked(command: list[str]) -> str:
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False, env=child_env(),
                                encoding="utf-8", errors="replace", timeout=20)
    except FileNotFoundError as exc:
        raise ValueError(f"Install {command[0]} and ensure it is on PATH.") from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"{command[0]} did not respond within 20 seconds.") from exc
    if result.returncode:
        raise ValueError(result.stderr.strip()[:1000] or f"{command[0]} exited {result.returncode}")
    return result.stdout.strip()


def check_image(image: str) -> str:
    check_public(image, "the Docker image name")
    if not image or image.startswith("-") or any(c.isspace() for c in image):
        raise ValueError("Provide a Docker image name.")
    try:
        image_id = checked(["docker", "image", "inspect", "--format", "{{.Id}}", image])
    except ValueError as exc:
        if "no such image" in str(exc).lower():
            hint = ("Run autodev demo --build or build it from the AutoDev checkout with "
                    "docker build -f Dockerfile.sandbox.cpp -t autodev-cpp-sandbox:latest ."
                    if image == DEFAULT_IMAGE else "Build the image locally or check the image tag.")
            raise ValueError(f"Docker image {image} was not found. {hint}") from exc
        raise ValueError(f"{exc} Start Docker Desktop or Docker Engine, then run docker info.") from exc
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
        raise ValueError("Docker did not return a single local image ID. Check the image name.")
    return image_id


def doctor(image: str | None = None, repo: Path | None = None, require_model: bool = False) -> int:
    settings = Settings.load()
    print(f"Python {sys.version.split()[0]}")
    failures = 0

    def probe(name, check, *, required=True):
        nonlocal failures
        try:
            result = check()
            print(terminal_text(f"{name}: {result}"))
            return result
        except (OSError, ValueError) as exc:
            label = name if required else f"{name} (optional)"
            message = str(exc) if required else str(exc).partition("\n")[0]
            print(terminal_text(f"{label}: {message}"))
            failures += int(required)
            return None

    git_available = probe("Git", lambda: checked(["git", "--version"]))
    root = None
    if git_available and repo is None:
        try:
            root = repository_root(Path.cwd(), discover=True)
        except (ValueError, OSError):
            pass  # Outside a project, only check the environment.
    elif git_available and repo is not None:
        root = probe("Git project", lambda: repository_root(repo, discover=True))
    if root:
        strict = repo is not None or str(root) in settings.projects
        if repo is None:
            print(terminal_text(f"Git project: {root}"))
        project = settings.project(root, image=image)
        image = project.image
        probe("Working tree", lambda: "clean" if clean_repository(root) else "", required=strict)
        probe("Verification", lambda: verification(root, project)[0], required=strict)
        print(f"Model turn limit: {project.max_iterations}")
    engine = probe("Docker Engine", lambda: checked([
        "docker", "info", "--format", "{{.ServerVersion}} (cgroups: {{.CgroupDriver}})"
    ]))
    if engine:
        if "(cgroups: none)" in engine:
            print("Warning: Docker cannot enforce CPU, memory or PID limits here. "
                  "Use a Docker Engine with cgroups for resource isolation.")
        selected = image or DEFAULT_IMAGE
        probe("Sandbox image", lambda: f"{selected} ({check_image(selected)[7:19]})")
    else:
        print("Start Docker Desktop or Docker Engine and run docker info before checking the image.")
    try:
        provider = settings.provider()
        model_client().close()
        server = urlsplit(provider.endpoint).netloc
        print(terminal_text(f"Model configuration: {provider.model} at {server} · "
                            f"{settings.model_timeout}s timeout (no request sent)"))
    except ValueError as exc:
        print(terminal_text(f"Model configuration: {exc}"))
        if require_model or not isinstance(exc, MissingModelSettings):
            failures += 1
        else:
            print("The scripted demo does not require a model key.")
    return int(bool(failures))
