"""One OpenSandbox instance per command, with explicit file exchange."""

import asyncio
import base64
from datetime import timedelta
from pathlib import PurePosixPath
from secrets import token_urlsafe

from ..utils.config import BashConfig, RemoteSandboxConfig
from ..utils.workspace import Workspace, WorkspaceError
from ._command import BASH_ARGS, CommandOutput


_ROOT = PurePosixPath("/workspace")
_USER = 65534
_SCRUBBED_ENV = {"EXECD_ACCESS_TOKEN": ""}
_PREPARE_WORKSPACE = """
if [ "${EXECD_INIT_AUTH:-}" != true ]; then
    exit 78
fi
exec install -d -m 0750 -o 65534 -g 65534 -- "$@"
"""
_READ_ARTIFACT = """
import base64
from contextlib import ExitStack
import os
import stat
import sys

root, relative, size = sys.argv[1:]
limit = int(size)
parts = relative.split("/")
if any(part in ("", ".", "..") for part in parts):
    sys.exit(3)
flags = os.O_RDONLY | os.O_NOFOLLOW
try:
    with ExitStack() as stack:
        directory = os.open(root, flags | os.O_DIRECTORY)
        stack.callback(os.close, directory)
        for part in parts[:-1]:
            directory = os.open(part, flags | os.O_DIRECTORY, dir_fd=directory)
            stack.callback(os.close, directory)
        fd = os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                sys.exit(3)
            data = source.read(limit + 1)
except FileNotFoundError:
    sys.exit(2)
except OSError:
    sys.exit(3)
if len(data) > limit:
    sys.exit(4)
for start in range(0, len(data), 6144):
    print(base64.b64encode(data[start:start + 6144]).decode("ascii"))
"""


def _prepare_files(workspace: Workspace, inputs: list[str], outputs: list[str]) -> tuple[dict, dict]:
    uploads = {}
    versions = {}
    remaining = workspace.max_file_bytes
    for path in inputs:
        relative = workspace.resolve(path).relative_to(workspace.root).as_posix()
        if relative in uploads:
            continue
        uploads[relative] = workspace.read_bytes(relative, limit=remaining)
        remaining -= len(uploads[relative])
    for path in outputs:
        relative = workspace.resolve(path).relative_to(workspace.root).as_posix()
        versions[relative] = workspace.file_version(relative)
    return uploads, versions


async def _read_artifact(sandbox, path: str, limit: int) -> bytes:
    from opensandbox.models.execd import ExecutionHandlers, RunCommandOpts

    encoded = bytearray()
    max_encoded = 4 * ((limit + 2) // 3)
    overflow = False

    async def collect(message) -> None:
        nonlocal overflow
        if overflow:
            return
        data = "".join(message.text.split()).encode("utf-8")
        if len(encoded) + len(data) > max_encoded:
            overflow = True
        else:
            encoded.extend(data)

    # Open each component without following links. Metadata lookup followed by a
    # separate download would leave the path open to changes between those calls.
    result = await sandbox.commands.run(
        ["python3", "-I", "-S", "-c", _READ_ARTIFACT, str(_ROOT), path, str(limit)],
        opts=RunCommandOpts(timeout=timedelta(seconds=15), uid=_USER, gid=_USER, envs=_SCRUBBED_ENV),
        handlers=ExecutionHandlers(on_stdout=collect, skip_accumulation=True),
    )
    if overflow or result.exit_code == 4:
        raise WorkspaceError("content_too_large", "Artifact exceeds the file transfer limit")
    if result.exit_code == 2:
        raise WorkspaceError("artifact_missing", "The declared artifact was not created")
    if result.exit_code != 0:
        raise WorkspaceError("invalid_artifact", "Expected a regular artifact within the sandbox workspace")
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise WorkspaceError("invalid_artifact", "Invalid artifact data from the sandbox") from None
    if len(data) > limit:
        raise WorkspaceError("content_too_large", "Artifact exceeds the file transfer limit")
    return data


async def run_remote(
    workspace: Workspace, config: BashConfig, remote: RemoteSandboxConfig, cancelled: asyncio.Event,
    command: str, inputs: list[str], outputs: list[str],
) -> dict:
    try:
        from opensandbox.config import ConnectionConfig
        from opensandbox.exceptions import SandboxException
        from opensandbox.models.execd import ExecutionHandlers, RunCommandOpts
        from opensandbox.models.filesystem import WriteEntry
        from opensandbox.models.sandboxes import NetworkPolicy
        from opensandbox.sandbox import Sandbox
        from opensandbox.transport import RetryPolicy
    except ImportError:
        raise WorkspaceError("remote_unavailable", "Install lgagent[sandbox] to use OpenSandbox") from None

    uploads, versions = await asyncio.to_thread(_prepare_files, workspace, inputs, outputs)
    output = CommandOutput(config.max_output_bytes)
    if cancelled.is_set():
        return output.result("remote", None, "cancelled")
    artifacts = {}
    phase = "create"
    sandbox = None
    exit_code = None
    error = None
    message = None
    cleanup = "unconfirmed"

    async def stdout(event) -> None:
        output.append("stdout", event.text, line=True)

    async def stderr(event) -> None:
        output.append("stderr", event.text, line=True)

    async def execute() -> None:
        nonlocal sandbox, phase, exit_code, error
        token = token_urlsafe(32)
        connection = ConnectionConfig(
            domain=str(remote.url), protocol=remote.url.scheme,
            api_key=remote.api_key.get_secret_value() if remote.api_key else None,
            headers={"X-EXECD-ACCESS-TOKEN": token},
            request_timeout=timedelta(seconds=max(30, config.timeout_seconds + 5)),
            retry_policy=RetryPolicy.disabled(), disable_metrics=True,
        )
        async with asyncio.timeout(60):
            sandbox = await Sandbox.create(
                image=remote.image, timeout=timedelta(seconds=config.timeout_seconds + 180),
                env={"EXECD_ACCESS_TOKEN": token}, network_policy=NetworkPolicy(default_action="deny"),
                connection_config=connection,
            )
            phase = "upload"
            dirs = {_ROOT}
            for path in uploads:
                dirs.update(parent for parent in (_ROOT / path).parents if parent.is_relative_to(_ROOT))
            setup = await sandbox.commands.run(
                ["/bin/bash", *BASH_ARGS, _PREPARE_WORKSPACE, "prepare", *map(str, sorted(dirs))],
                opts=RunCommandOpts(timeout=timedelta(seconds=10)),
            )
            if setup.exit_code == 78:
                raise WorkspaceError("remote_setup_failed", "Set EXECD_INIT_AUTH=true in the Docker sandbox environment")
            if setup.exit_code != 0:
                raise WorkspaceError("remote_setup_failed", "Could not prepare the remote workspace")
            if uploads:
                await sandbox.files.write_files([
                    WriteEntry(path=str(_ROOT / path), mode=666, data=data)
                    for path, data in uploads.items()
                ])

        phase = "execute"
        async with asyncio.timeout(config.timeout_seconds + 5):
            execution = await sandbox.commands.run(
                [
                    "env", "-i", "PATH=/usr/local/bin:/usr/bin:/bin", "HOME=/workspace", "LANG=C.UTF-8",
                    "PYTHONIOENCODING=utf-8", "PYTHONUNBUFFERED=1", "/bin/bash", *BASH_ARGS, command,
                ],
                opts=RunCommandOpts(
                    working_directory=str(_ROOT), timeout=timedelta(seconds=config.timeout_seconds),
                    uid=_USER, gid=_USER, envs=_SCRUBBED_ENV,
                ),
                handlers=ExecutionHandlers(on_stdout=stdout, on_stderr=stderr, skip_accumulation=True),
            )
        exit_code = execution.exit_code
        if execution.error is not None and execution.error.name == "CommandTimeout":
            error = "bash_timeout"
        elif exit_code is None:
            error = "execution_outcome_unknown"
        if exit_code != 0 or error:
            return

        phase = "download"
        remaining = workspace.max_file_bytes
        async with asyncio.timeout(60):
            for path, version in versions.items():
                try:
                    data = await _read_artifact(sandbox, path, remaining)
                    remaining -= len(data)
                    artifacts[path] = workspace.write_artifact(path, data, expected_version=version)
                except WorkspaceError as failure:
                    code = "file_changed" if failure.code == "file_exists" else failure.code
                    artifacts[path] = {"error": code, "message": str(failure)}
                except (OSError, SandboxException):
                    artifacts[path] = {"error": "artifact_transfer_failed"}

    work = asyncio.create_task(execute())
    stop = asyncio.create_task(cancelled.wait())
    try:
        await asyncio.wait((work, stop), return_when=asyncio.FIRST_COMPLETED)
        if work.done():
            await work
        else:
            error = "cancelled"
    except WorkspaceError as failure:
        error, message = failure.code, str(failure)
    except TimeoutError:
        error = {"execute": "bash_timeout", "download": "artifact_transfer_timeout"}.get(phase, "remote_timeout")
    except SandboxException:
        if phase == "execute":
            error = "execution_outcome_unknown"
            message = "The remote command outcome could not be confirmed"
        else:
            error = "remote_unavailable"
            message = "OpenSandbox could not prepare the execution environment"
    finally:
        stop.cancel()
        work.cancel()
        await asyncio.gather(stop, work, return_exceptions=True)
        if sandbox is not None:
            try:
                await asyncio.wait_for(sandbox.kill(), timeout=5)
                cleanup = "completed"
            except (TimeoutError, SandboxException):
                pass  # The remote TTL will reclaim the sandbox if the server is unreachable.
            finally:
                try:
                    await asyncio.wait_for(sandbox.close(), timeout=5)
                except (TimeoutError, SandboxException):
                    pass
    result = output.result("remote", exit_code, error)
    result.update(artifacts=artifacts, cleanup=cleanup)
    if message:
        result["message"] = message
    if error and phase in ("execute", "download"):
        result["side_effects_possible"] = True
    return result
