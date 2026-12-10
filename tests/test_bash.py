import asyncio
import os
from pathlib import Path
import shlex
import shutil
import socket
import sys
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, patch

from pydantic import ValidationError

from lgagent import BashConfig, SandboxConfig
from lgagent.tool._bubblewrap import run_bubblewrap
from lgagent.tool.bash import _host_bash, run_bash
from lgagent.utils.workspace import Workspace, WorkspaceError


class BashTests(IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Workspace(directory.name)
        self.bash = BashConfig()
        self.cancelled = asyncio.Event()

    async def test_remote_failure_stays_on_remote(self):
        sandbox = SandboxConfig(remote={"url": "https://sandbox.example.com"})
        with (
            patch("lgagent.tool.bash.run_remote", return_value={"error": "remote_unavailable"}) as remote,
            patch("lgagent.tool.bash.run_bubblewrap") as bubblewrap,
            patch("lgagent.tool.bash._host_bash") as host,
        ):
            result = await run_bash(self.workspace, self.bash, sandbox, self.cancelled, "false")
        self.assertEqual(result["error"], "remote_unavailable")
        remote.assert_awaited_once()
        bubblewrap.assert_not_awaited()
        host.assert_not_called()

    async def test_local_unavailable_without_host_authorization_and_bad_arguments(self):
        with (
            patch("lgagent.tool.bash.run_bubblewrap", return_value=None) as bubblewrap,
            patch("lgagent.tool.bash._host_bash") as host,
        ):
            with self.assertRaises(ValidationError):
                await run_bash(self.workspace, self.bash, SandboxConfig(), self.cancelled, 1)
            bubblewrap.assert_not_awaited()
            with self.assertRaises(WorkspaceError) as failure:
                await run_bash(self.workspace, self.bash, SandboxConfig(), self.cancelled, "true")
        self.assertEqual(failure.exception.code, "sandbox_unavailable")
        host.assert_not_called()

    async def test_bubblewrap_probes_then_runs_command_once_even_if_it_fails(self):
        with (
            patch("lgagent.tool._bubblewrap.sys.platform", "linux"),
            patch("lgagent.tool._bubblewrap.shutil.which", return_value="/usr/bin/bwrap"),
            patch("lgagent.tool._bubblewrap._network_filter"),
            patch("lgagent.tool._bubblewrap.run_process", side_effect=[
                {"backend": "bubblewrap", "status": "completed", "exit_code": 0},
                {"backend": "bubblewrap", "status": "failed", "exit_code": 1},
            ]) as process,
            patch("lgagent.tool.bash._host_bash") as host,
        ):
            result = await run_bash(
                self.workspace, self.bash, SandboxConfig(allow_host_execution=True), self.cancelled, "false",
            )
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual([call.args[0][-1] for call in process.await_args_list], ["true", "false"])
        argv = process.await_args_list[-1].args[0]
        self.assertIn("--unshare-net", argv)
        self.assertIn("--seccomp", argv)
        self.assertIn("--clearenv", argv)
        self.assertEqual(argv[argv.index("--bind") + 1], str(self.workspace.root))
        host.assert_not_called()

    def _host_config(self):
        try:
            executable = _host_bash(self.workspace, None)
        except WorkspaceError:
            self.skipTest("Host Bash is unavailable")
        return SandboxConfig(allow_host_execution=True, bash_path=executable)

    async def test_host_command_reports_exit_cwd_and_filtered_environment(self):
        config = self._host_config()
        with (
            patch.dict(os.environ, {"LGAGENT_TEST_HOST_SECRET": "hidden"}),
            patch("lgagent.tool.bash.run_bubblewrap", return_value=None),
        ):
            result = await run_bash(
                self.workspace, self.bash, config, self.cancelled,
                'printf "%s" "${LGAGENT_TEST_HOST_SECRET-unset}" > result.txt; cat result.txt; '
                "printf problem >&2; exit 7",
            )
        self.assertEqual(result["backend"], "host", result)
        self.assertFalse(result["isolated"])
        self.assertEqual(result["exit_code"], 7, result)
        self.assertEqual(result["stdout"], "unset", result)
        self.assertEqual(result["stderr"], "problem", result)
        self.assertEqual((self.workspace.root / "result.txt").read_text(), "unset")

    async def test_utf8_output_limit_and_timeout_keep_partial_output(self):
        config = self._host_config()
        python = shlex.quote(Path(sys.executable).as_posix())
        self.workspace.write_file(
            "timeout.py",
            "import time\nprint('READY🙂' + 'a' * 20000, flush=True)\ntime.sleep(30)\n",
        )
        with patch("lgagent.tool.bash.run_bubblewrap", return_value=None):
            result = await run_bash(
                self.workspace, BashConfig(timeout_seconds=2, max_output_bytes=16),
                config, self.cancelled, f"{python} timeout.py & wait",
            )
        self.assertEqual(result["error"], "bash_timeout", result)
        self.assertEqual(result["cleanup"], "completed", result)
        self.assertTrue(result["truncated"], result)
        self.assertTrue(result["stdout"].startswith("READY🙂"), result)
        self.assertLessEqual(len(result["stdout"].encode("utf-8")), 16)

    @skipUnless(sys.platform == "linux" and shutil.which("bwrap"), "Requires Linux and Bubblewrap")
    async def test_bubblewrap_local_file_access_and_network(self):
        with (
            TemporaryDirectory() as outside,
            socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener,
            patch.dict(os.environ, {"LGAGENT_TEST_HOST_SECRET": "host-only"}),
        ):
            private = Path(outside, "private.txt")
            private.write_text("outside")
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            with socket.create_connection(("127.0.0.1", port), timeout=1), listener.accept()[0]:
                pass
            self.workspace.write_file(
                "probe.py",
                """\
from pathlib import Path
import os
import socket
import sys

assert Path.cwd() == Path('/workspace')
assert not Path(sys.argv[1]).exists()
assert 'LGAGENT_TEST_HOST_SECRET' not in os.environ
assert 'WSL_INTEROP' not in os.environ
assert os.environ['HOME'] == '/tmp'

try:
    with socket.create_connection(('127.0.0.1', int(sys.argv[2])), timeout=1):
        raise AssertionError('host listener was reachable')
except PermissionError:
    pass

try:
    with socket.socket(socket.AF_UNIX):
        raise AssertionError('Unix socket creation was permitted')
except PermissionError:
    pass

Path('result.txt').write_text('isolated')
""",
            )
            result = await run_bubblewrap(
                self.workspace, self.bash, self.cancelled,
                f"python3 probe.py {shlex.quote(str(private))} {port}",
            )
        if result is None:
            self.skipTest("Bubblewrap isolation profile is unavailable")
        self.assertEqual(result["backend"], "bubblewrap", result)
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual((self.workspace.root / "result.txt").read_text(), "isolated")
