import os
import shutil
import subprocess
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import IO

from ..feedback import primary_diagnostics
from ..privacy import api_key, check_public, child_env
from ..state import CommandResult as DockerResult
from ..storage import open_regular
from ..verification import CTEST_COMMAND, PYTEST_VERIFY, SuiteInventory
from ..workspace import ToolContext


def _snapshot(context: ToolContext, destination: Path) -> dict[str, os.stat_result]:
    """Publish only ordinary, visible files into the container's read-only input."""
    remaining = 128 * 1024**2
    key = api_key().encode("utf-8")
    inputs = {}
    for name, source in context.visible_files():
        if len(inputs) >= 10_000:
            raise ValueError("sandbox snapshot exceeds 10,000 files")
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with open_regular(source, source=True) as stream, target.open("wb") as copy:
            info = inputs[name] = os.fstat(stream.fileno())
            remaining -= info.st_size
            if remaining < 0:
                raise ValueError("sandbox snapshot exceeds 128 MiB")
            suffix = b""
            for chunk in iter(lambda: stream.read(65536), b""):
                if copy.tell() + len(chunk) > info.st_size:
                    raise ValueError(f"file changed during snapshot: {name}")
                if len(key) >= 8:
                    combined = suffix + chunk
                    if key in combined:
                        raise ValueError(f"Remove the API key from {name} before running Docker.")
                    suffix = combined[1 - len(key):]
                copy.write(chunk)
            if copy.tell() != info.st_size:
                raise ValueError(f"file changed during snapshot: {name}")
        target.chmod(0o755 if info.st_mode & 0o111 else 0o644)
    # Input is mounted for an unprivileged container user, even with host umask 077.
    for directory, _, _ in os.walk(destination):
        Path(directory).chmod(0o755)
    return inputs


def _check_inputs(root: Path, inputs: dict[str, os.stat_result]) -> None:
    """A passing test of stale bytes is not a passing test of the current checkout."""
    for name, before in inputs.items():
        try:
            current = (root / name).lstat()
        except OSError:
            raise ValueError(f"Cannot recheck {name} after the sandbox command. Review the working tree.") from None
        if (not os.path.samestat(before, current) or before.st_mtime_ns != current.st_mtime_ns
                or before.st_ctime_ns != current.st_ctime_ns or before.st_size != current.st_size
                or before.st_mode != current.st_mode or current.st_nlink != 1):
            raise ValueError(f"{name} changed during the sandbox command. Review your changes and recheck.")


def _capture(stream: IO[bytes], inventory: SuiteInventory | None = None) -> str:
    # Drain both pipes even after the limit so a verbose child cannot deadlock.
    limit = 16 * 1024
    tail = b""
    head = stream.read(limit)
    if inventory:
        inventory.feed(head)
    size = len(head)
    # Include the last few lines of the head, which may make room for selected errors.
    reserved = 4 * 512 + 64
    pending = head[-reserved:]
    notes: list[bytes] = []
    for chunk in iter(lambda: stream.read(limit), b""):
        if inventory:
            inventory.feed(chunk)
        if len(notes) < 4:
            window = pending + chunk
            complete = window.rpartition(b"\n")[0]
            # Keep the start of multi-line CMake errors across reads. Duplicate notes are ignored.
            pending = b"\n".join(window[-2048:].rsplit(b"\n", 4)[-4:])
            for line in primary_diagnostics(complete.decode("utf-8", errors="replace")):
                snippet = line.encode("utf-8")[:512]
                if snippet not in notes:
                    notes.append(snippet)
                if len(notes) == 4:
                    break
        size += len(chunk)
        tail = (tail + chunk)[-limit:]
    if size <= 2 * limit:
        return (head + tail).decode("utf-8", errors="replace")
    retained = b"\n".join(note for note in notes if note not in head[:-reserved] and note not in tail)
    if retained:
        retained = b"... selected diagnostics ...\n" + retained + b"\n... end diagnostics ...\n"
        head = head[:-reserved]
    data = head + b"\n... output truncated ...\n" + retained + tail
    return data.decode("utf-8", errors="replace")


def _remove(name: str) -> str:
    try:
        cleanup = subprocess.run(["docker", "rm", "-f", name], capture_output=True, env=child_env(),
                                 timeout=10, text=True, errors="replace")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"container cleanup failed for {name}: {exc}"
    if cleanup.returncode and "No such container" not in cleanup.stderr:
        return f"container cleanup failed for {name}: {cleanup.stderr.strip()}"
    return ""


class DockerRunner:
    def __init__(self, image: str = "autodev-cpp-sandbox:latest"):
        self.image = image

    def run(self, command: list[str], *, repository_root: Path | ToolContext, timeout: int = 30) -> DockerResult:
        if (not isinstance(command, list) or not command
                or any(not isinstance(part, str) or "\0" in part for part in command)
                or not command[0]):
            return DockerResult(stderr="command must be an argv array with an executable", exit_code=2)
        if type(timeout) is not int or not 1 <= timeout <= 120:
            return DockerResult(stderr="timeout must be an integer from 1 to 120 seconds", exit_code=2)
        if not self.image or self.image.startswith("-"):
            return DockerResult(stderr="invalid Docker image", exit_code=2)
        if not shutil.which("docker"):
            return DockerResult(stderr="Docker CLI unavailable; install Docker and start the engine", exit_code=127)

        name = f"autodev-{uuid.uuid4().hex}"
        try:
            check_public((command, self.image), "the sandbox command or image")
            with tempfile.TemporaryDirectory(prefix="autodev-input-") as directory:
                source = Path(directory) / "src"
                source.mkdir(mode=0o755)
                context = repository_root if isinstance(repository_root, ToolContext) else ToolContext(repository_root)
                inputs = _snapshot(context, source)
                argv = [
                    "docker", "create", "--rm", "--name", name, "--pull", "never",
                    "--network", "none", "--cpus", "1", "--memory", "512m", "--pids-limit", "128",
                    "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only",
                    "--user", "65534:65534", "--log-driver", "none", "--env", "HOME=/tmp",
                    "--tmpfs", "/tmp:rw,nosuid,nodev,exec,size=384m", "-v", f"{source}:/source:ro",
                    "-w", "/tmp", "--entrypoint", "/bin/sh", self.image, "-c",
                    'mkdir /tmp/work && cd /tmp/work && cp -R /source/. . && exec "$@"',
                    "autodev", *command,
                ]
                result = self._execute(argv, name, timeout)
                if result.succeeded:
                    _check_inputs(context.repository_root, inputs)
                return result
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            return DockerResult(stderr=str(exc), exit_code=125)

    @staticmethod
    def _execute(argv: list[str], name: str, timeout: int) -> DockerResult:
        try:
            # Killing the create client does not cancel a slow layer copy on the daemon.
            # On Ctrl+C join the bounded request before removing its container. Never start it.
            with ThreadPoolExecutor(1) as setup:
                created = setup.submit(
                    subprocess.run, argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
                    env=child_env(), text=True, errors="replace", check=False, start_new_session=os.name != "nt",
                    creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
                ).result()
            if created.returncode:
                return DockerResult(stderr=created.stderr.strip() or "Docker could not create the sandbox",
                                    exit_code=125)
            inventory = None
            if argv[-1].endswith(CTEST_COMMAND):
                inventory = SuiteInventory("CTest")
            elif argv[-1] == PYTEST_VERIFY:
                inventory = SuiteInventory("pytest")
            return DockerRunner._start(name, timeout, inventory)
        except subprocess.TimeoutExpired:
            cleanup = _remove(name)
            return DockerResult(stderr=f"Docker could not create the sandbox within 60s. Check {name}. " + cleanup,
                                timed_out=True)
        except (OSError, KeyboardInterrupt):
            _remove(name)
            raise

    @staticmethod
    def _start(name: str, timeout: int, inventory: SuiteInventory | None = None) -> DockerResult:
        with subprocess.Popen(["docker", "start", "--attach", name],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, env=child_env(),
                              stderr=subprocess.PIPE) as process, ThreadPoolExecutor(2) as readers:
            assert process.stdout is not None and process.stderr is not None
            stdout = readers.submit(_capture, process.stdout, inventory)
            stderr = readers.submit(_capture, process.stderr)
            timed_out = False
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                process.kill()
                process.wait()
            except KeyboardInterrupt:
                process.kill()
                process.wait()
                raise
            # --rm handles normal exits, but a failed start can leave a created container.
            cleanup = _remove(name) if timed_out or process.returncode else ""
            errors = [stderr.result(), f"command timed out after {timeout}s" if timed_out else "", cleanup]
            text = stdout.result()
            cases = None
            if inventory and (inventory.suite == "pytest" or "... output truncated ..." in text):
                cases = inventory.entries
            return DockerResult(stdout=text, stderr="\n".join(filter(None, errors)), test_cases=cases,
                                exit_code=None if timed_out else process.returncode, timed_out=timed_out)
