"""Bounded output and lifetime handling for Bash commands."""

import asyncio
import codecs
import os
from pathlib import Path
import signal
import subprocess
import sys

from ..utils.config import BashConfig
from ..utils.workspace import WorkspaceError


BASH_ARGS = ("--noprofile", "--norc", "-c")


class CommandOutput:
    def __init__(self, limit: int) -> None:
        self.stdout = bytearray()
        self.stderr = bytearray()
        self.remaining = limit
        self.truncated = False

    def append(self, stream: str, text: str, *, line: bool = False) -> None:
        output = self.stdout if stream == "stdout" else self.stderr
        if line and text and output and not output.endswith((b"\n", b"\r")) and text[0] not in "\r\n":
            text = "\n" + text
        data = text.encode("utf-8", errors="replace")
        kept = data[:self.remaining].decode("utf-8", errors="ignore").encode("utf-8")
        output.extend(kept)
        if len(kept) < len(data):
            self.remaining = 0
            self.truncated = True
        else:
            self.remaining -= len(kept)

    def result(self, backend: str, exit_code: int | None, error: str | None = None) -> dict:
        result = {
            "backend": backend,
            "status": error or ("completed" if exit_code == 0 else "failed"),
            "exit_code": exit_code,
            "stdout": self.stdout.decode("utf-8"),
            "stderr": self.stderr.decode("utf-8"),
            "truncated": self.truncated,
        }
        if error:
            result["error"] = error
        return result


async def _stop(process: asyncio.subprocess.Process) -> None:
    if os.name == "nt":
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
    else:
        # Kill the group even if the shell exited while a child kept its pipes open.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    await asyncio.wait_for(process.wait(), timeout=5)


async def run_process(
    argv: list[str], *, cwd: Path, env: dict[str, str], config: BashConfig,
    cancelled: asyncio.Event, backend: str, pass_fds: tuple[int, ...] = (),
) -> dict:
    output = CommandOutput(config.max_output_bytes)
    if cancelled.is_set():
        return output.result(backend, None, "cancelled")
    if os.name == "nt":
        # The supervisor joins a kill-on-close Job before it starts Bash.
        argv = [sys.executable, "-I", "-S", str(Path(__file__).with_name("_windows_job.py")), *argv]
        options = {"creationflags": subprocess.CREATE_NO_WINDOW}
    else:
        options = {"start_new_session": True, "pass_fds": pass_fds}
    try:
        process = await asyncio.create_subprocess_exec(
            *argv, cwd=cwd, env=env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **options,
        )
    except (OSError, ValueError):
        raise WorkspaceError("bash_start_failed", f"Could not start the {backend} process") from None

    async def capture(name: str, reader: asyncio.StreamReader) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        while chunk := await reader.read(8192):
            output.append(name, decoder.decode(chunk))
        output.append(name, decoder.decode(b"", final=True))

    done = asyncio.gather(
        process.wait(), capture("stdout", process.stdout), capture("stderr", process.stderr),
    )
    stop = asyncio.create_task(cancelled.wait())
    reason = None
    cleanup = "completed"
    try:
        await asyncio.wait((done, stop), timeout=config.timeout_seconds, return_when=asyncio.FIRST_COMPLETED)
        if not done.done():
            reason = "cancelled" if cancelled.is_set() else "bash_timeout"
    finally:
        stop.cancel()
        try:
            await _stop(process)
            await asyncio.wait_for(asyncio.shield(done), timeout=5)
        except (OSError, TimeoutError):
            cleanup = "unconfirmed"
            reason = reason or "bash_cleanup_failed"
        finally:
            if not done.done():
                done.cancel()
            await asyncio.gather(stop, done, return_exceptions=True)
    result = output.result(backend, process.returncode, reason)
    result["cleanup"] = cleanup
    if reason:
        result["side_effects_possible"] = True
    return result
