"""Run workspace Python files locally, with bounded output and process cleanup."""

import asyncio
import codecs
import os
from pathlib import Path
import signal
import subprocess
import sys

from pydantic import validate_call

from ..utils.config import ScriptConfig
from ..utils.context import RunContext
from ..utils.workspace import Workspace, WorkspaceError
from .core import Tool


PYTHON_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "run_python_script",
        "description": (
            "Run an existing workspace-relative .py file with the current Python interpreter. "
            "The working directory is workspace. Arguments are passed literally without a shell. "
            "Returns exit_code, stdout, stderr and truncated. This runs locally with host permissions, "
            "not in an isolated environment. Timeout or cancellation does not undo file changes."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "args": {"type": "array", "items": {"type": "string"}, "default": []},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
}


def python_tool(workspace: Workspace, config: ScriptConfig) -> Tool:
    async def invoke(context: RunContext, arguments: dict) -> dict:
        return await run_python_script(workspace, config, context["cancelled"], **arguments)

    return Tool(PYTHON_TOOL_SCHEMA, invoke)


async def _stop_process(process: asyncio.subprocess.Process) -> None:
    """Stop the managed process tree; never interpret a shell command."""
    if os.name == "nt":
        command = Path(os.environ["SystemRoot"]) / "System32/taskkill.exe"
        killer = await asyncio.create_subprocess_exec(
            str(command), "/PID", str(process.pid), "/T", "/F",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            await asyncio.wait_for(killer.wait(), timeout=5)
        finally:
            if killer.returncode is None:
                killer.kill()
                await killer.wait()
        if killer.returncode != 0 and process.returncode is None:
            process.kill()
            raise WorkspaceError("script_cleanup_failed", "Could not terminate the process tree")
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    await asyncio.wait_for(process.wait(), timeout=5)


@validate_call(config={"strict": True, "arbitrary_types_allowed": True})
async def run_python_script(
    workspace: Workspace, config: ScriptConfig, cancelled: asyncio.Event,
    path: str, args: list[str] | None = None,
) -> dict:
    """Each call owns its process; Runner already owns and waits for the calling task."""
    script = workspace.resolve(path)
    if script.suffix != ".py" or not script.is_file():
        raise WorkspaceError("invalid_script", "An existing regular .py file is required")
    if cancelled.is_set():
        return {"error": "cancelled"}
    options = {"env": {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}}
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    else:
        options["start_new_session"] = True
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable, str(script), *(args or []), cwd=workspace.root,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **options,
        )
    except OSError as error:
        raise WorkspaceError("script_start_failed", str(error)) from error

    stdout, stderr = bytearray(), bytearray()
    remaining = config.max_output_bytes
    truncated = False

    async def capture(reader, output):
        nonlocal remaining, truncated
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        while True:
            chunk = await reader.read(8192)
            encoded = decoder.decode(chunk, final=not chunk).encode("utf-8")
            kept = encoded[:remaining].decode("utf-8", errors="ignore").encode("utf-8")
            output.extend(kept)
            remaining -= len(kept)
            truncated |= len(kept) < len(encoded)
            if not chunk:
                break

    completed = asyncio.gather(
        process.wait(), capture(process.stdout, stdout), capture(process.stderr, stderr),
    )
    stop = asyncio.create_task(cancelled.wait())
    reason = None
    try:
        await asyncio.wait((completed, stop), timeout=config.timeout_seconds, return_when=asyncio.FIRST_COMPLETED)
        if not completed.done():
            reason = "cancelled" if cancelled.is_set() else "script_timeout"
            await _stop_process(process)
        await asyncio.wait_for(asyncio.shield(completed), timeout=5)
    finally:
        stop.cancel()
        try:
            if process.returncode is None:
                await _stop_process(process)
        finally:
            if not completed.done():
                completed.cancel()
            await asyncio.gather(stop, completed, return_exceptions=True)
    result = {
        "path": str(path), "exit_code": process.returncode,
        "stdout": stdout.decode("utf-8", errors="replace"),
        "stderr": stderr.decode("utf-8", errors="replace"), "truncated": truncated,
        "status": reason or ("completed" if process.returncode == 0 else "failed"),
    }
    if reason:
        result.update(error=reason, side_effects_possible=True)
    return result
