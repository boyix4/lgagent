"""Linux process isolation for workspace commands."""

import asyncio
import ctypes as ct
import errno
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryFile

from ..utils.config import BashConfig
from ..utils.workspace import Workspace, WorkspaceError
from ._command import BASH_ARGS, run_process


def _network_filter(fd: int) -> None:
    # Network namespaces isolate IP networking. Blocking socket creation also
    # keeps filesystem sockets and WSL's host interop unavailable to the command.
    lib = ct.CDLL("libseccomp.so.2")
    lib.seccomp_init.argtypes = (ct.c_uint32,)
    lib.seccomp_init.restype = ct.c_void_p
    lib.seccomp_release.argtypes = (ct.c_void_p,)
    lib.seccomp_release.restype = None
    lib.seccomp_syscall_resolve_name.argtypes = (ct.c_char_p,)
    lib.seccomp_rule_add.argtypes = (ct.c_void_p, ct.c_uint32, ct.c_int, ct.c_uint)
    lib.seccomp_export_bpf.argtypes = (ct.c_void_p, ct.c_int)
    allow, deny = 0x7FFF0000, 0x00050000 | errno.EPERM
    ctx = lib.seccomp_init(allow)
    if not ctx:
        raise OSError("Could not initialize seccomp")
    try:
        for syscall in (b"socket", b"socketcall", b"io_uring_setup", b"io_uring_enter", b"io_uring_register"):
            number = lib.seccomp_syscall_resolve_name(syscall)
            if number >= 0 and lib.seccomp_rule_add(ctx, deny, number, 0) < 0:
                raise OSError("Could not add seccomp rule")
        if lib.seccomp_export_bpf(ctx, fd) < 0:
            raise OSError("Could not export seccomp rules")
    finally:
        lib.seccomp_release(ctx)


async def run_bubblewrap(
    workspace: Workspace, config: BashConfig, cancelled: asyncio.Event, command: str,
) -> dict | None:
    """Return None only when the isolation profile cannot be used before dispatch."""
    if sys.platform != "linux":
        return None
    executable = shutil.which("bwrap", path=os.defpath)
    if not executable or Path(executable).resolve().is_relative_to(workspace.root):
        return None

    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": "/tmp",
        "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1",
    }
    argv = [
        executable, "--die-with-parent", "--new-session", "--unshare-user",
        "--unshare-pid", "--unshare-ipc", "--unshare-net", "--unshare-uts",
        "--cap-drop", "ALL", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
        "--bind", str(workspace.root), "/workspace", "--chdir", "/workspace", "--clearenv",
    ]
    for path in ("/usr", "/bin", "/lib", "/lib64", "/etc/ld.so.cache"):
        argv.extend(("--ro-bind-try", path, path))
    for key, value in env.items():
        argv.extend(("--setenv", key, value))

    with TemporaryFile() as rules:
        try:
            _network_filter(rules.fileno())
            rules.seek(0)
            argv.extend(("--seccomp", str(rules.fileno()), "--", "/bin/bash", *BASH_ARGS))
            options = {
                "cwd": workspace.root, "env": env, "cancelled": cancelled,
                "backend": "bubblewrap", "pass_fds": (rules.fileno(),),
            }
            probe = await run_process(
                [*argv, "true"], config=BashConfig(timeout_seconds=5, max_output_bytes=1024), **options,
            )
        except (OSError, AttributeError, WorkspaceError):
            return None
        if probe["status"] != "completed":
            return None
        rules.seek(0)
        return await run_process([*argv, command], config=config, **options)
