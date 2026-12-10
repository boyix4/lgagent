"""Register the workspace shell and select one execution backend per call."""

import asyncio
import os
from pathlib import Path
import shutil
from typing import Annotated

from pydantic import Field, validate_call

from ..utils.config import BashConfig, SandboxConfig
from ..utils.context import RunContext
from ..utils.workspace import Workspace, WorkspaceError
from ._bubblewrap import run_bubblewrap
from ._command import BASH_ARGS, run_process
from ._remote import run_remote
from .core import Tool


BASH_SCHEMA = {
    "type": "function",
    "function": {
        "name": "bash",
        "description": (
            "Run a Bash command from the workspace. Each invocation starts a new shell "
            "and returns the backend, exit code and bounded output."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "minLength": 1},
                "inputs": {"type": "array", "items": {"type": "string"}, "maxItems": 128, "default": []},
                "outputs": {"type": "array", "items": {"type": "string"}, "maxItems": 128, "default": []},
            },
            "required": ["command"],
            "additionalProperties": False,
        },
    },
}

Paths = Annotated[list[str], Field(max_length=128)]


def bash_tool(workspace: Workspace, config: BashConfig, sandbox: SandboxConfig) -> Tool:
    async def invoke(context: RunContext, arguments: dict) -> dict:
        return await run_bash(workspace, config, sandbox, context["cancelled"], **arguments)

    if sandbox.remote is not None:
        execution = (
            "This runner is configured for remote execution in OpenSandbox. Use workspace-relative "
            "paths to list required files in inputs and generated files to copy back in outputs."
        )
    else:
        execution = (
            "This runner is configured for local execution. Use workspace files directly "
            "and omit inputs and outputs."
        )
    function = BASH_SCHEMA["function"].copy()
    function["description"] += f" {execution}"
    return Tool({**BASH_SCHEMA, "function": function}, invoke)


def _host_bash(workspace: Workspace, configured: Path | None) -> Path:
    if configured:
        candidates = [configured]
    elif os.name == "nt":
        # System32's bash.exe may be the WSL launcher. Discover Git Bash via Git or its install path.
        git = shutil.which("git.exe")
        candidates = [Path(git).parent.parent / "bin/bash.exe"] if git else []
        candidates.extend(Path(os.environ[key]) / "Git/bin/bash.exe"
                          for key in ("ProgramFiles", "ProgramFiles(x86)") if key in os.environ)
    else:
        found = shutil.which("bash", path=os.defpath)
        candidates = [Path(found)] if found else []
    for candidate in candidates:
        resolved = candidate.resolve()
        if not resolved.is_relative_to(workspace.root) and resolved.is_file() and os.access(resolved, os.X_OK):
            return resolved
    raise WorkspaceError("bash_unavailable", "Configure a trusted Bash executable outside the workspace")


@validate_call(config={"strict": True, "arbitrary_types_allowed": True})
async def run_bash(
    workspace: Workspace, config: BashConfig, sandbox: SandboxConfig, cancelled: asyncio.Event,
    command: str, inputs: Paths | None = None, outputs: Paths | None = None,
) -> dict:
    if not command.strip() or "\0" in command:
        raise WorkspaceError("invalid_command", "Use a non-empty Bash command without NUL characters")
    if cancelled.is_set():
        return {"error": "cancelled"}
    if sandbox.remote is not None:
        return await run_remote(workspace, config, sandbox.remote, cancelled, command, inputs or [], outputs or [])

    result = await run_bubblewrap(workspace, config, cancelled, command)
    if result is not None:
        return result
    if cancelled.is_set():
        return {"error": "cancelled"}
    if not sandbox.allow_host_execution:
        raise WorkspaceError("sandbox_unavailable", "No configured remote sandbox or usable Bubblewrap")

    executable = _host_bash(workspace, sandbox.bash_path)
    keys = ("PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG", "LC_ALL")
    env = {key: os.environ[key] for key in keys if key in os.environ}
    env.update(PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    result = await run_process(
        [str(executable), *BASH_ARGS, command], cwd=workspace.root,
        env=env, config=config, cancelled=cancelled, backend="host",
    )
    result["isolated"] = False
    return result
