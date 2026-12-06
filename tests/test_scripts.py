import asyncio
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from pydantic import ValidationError

from lgagent.tool.script import _stop_process, run_python_script
from lgagent.utils.config import ScriptConfig
from lgagent.utils.workspace import Workspace, WorkspaceError


class ScriptTests(IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = Workspace(self.root)
        self.config = ScriptConfig(timeout_seconds=10)

    async def test_new_python_file_uses_current_interpreter_workspace_and_literal_arguments(self):
        self.workspace.write_file("generated/check.py", "import json, os, sys\nfrom pathlib import Path\n"
                                  "Path('result.txt').write_text('created', encoding='utf-8')\n"
                                  "print(json.dumps([os.getcwd(), sys.executable, sys.argv[1:]]))\n")
        before = Path.cwd()
        args = ["two words", ";echo SHOULD_NOT_RUN", '"quoted"', "中文"]
        result = await run_python_script(self.workspace, self.config, asyncio.Event(), "generated/check.py", args)
        self.assertEqual(result["exit_code"], 0, result)
        cwd, executable, received = json.loads(result["stdout"])
        self.assertEqual(Path(cwd), self.root)
        self.assertEqual(Path(executable), Path(sys.executable))
        self.assertEqual(received, args)
        self.assertEqual(Path.cwd(), before)
        self.assertEqual((self.root / "result.txt").read_text(), "created")

    async def test_nonzero_exit_and_output_cap_preserve_real_results(self):
        self.workspace.write_file("failure.py", "import sys\nprint('OUT')\nprint('ERROR', file=sys.stderr)\nsys.exit(7)\n")
        result = await run_python_script(self.workspace, self.config, asyncio.Event(), "failure.py")
        self.assertEqual((result["status"], result["exit_code"]), ("failed", 7))
        self.assertIn("OUT", result["stdout"])
        self.assertIn("ERROR", result["stderr"])
        self.workspace.write_file("large.py", "import sys\nfor _ in range(100):\n sys.stdout.write('x'*8192)\n sys.stderr.write('y'*8192)\n")
        result = await run_python_script(self.workspace, ScriptConfig(max_output_bytes=1234), asyncio.Event(), "large.py")
        self.assertEqual(result["exit_code"], 0)
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["stdout"]) + len(result["stderr"]), 1234)

    async def test_invalid_entry_arguments_and_start_failure_never_run(self):
        self.workspace.write_file("script.py", "print('OK')")
        self.workspace.write_file("script.txt", "not Python")
        with patch("lgagent.tool.script.asyncio.create_subprocess_exec", new_callable=AsyncMock) as spawn:
            for path in ("missing.py", "script.txt", "../outside.py", str(self.root / "script.py")):
                with self.subTest(path=path), self.assertRaises(WorkspaceError):
                    await run_python_script(self.workspace, self.config, asyncio.Event(), path)
            with self.assertRaises(ValidationError):
                await run_python_script(self.workspace, self.config, asyncio.Event(), "script.py", [1])
            cancelled = asyncio.Event()
            cancelled.set()
            self.assertEqual(await run_python_script(self.workspace, self.config, cancelled, "script.py"), {"error": "cancelled"})
            spawn.assert_not_awaited()
            spawn.side_effect = OSError("spawn failed")
            with self.assertRaises(WorkspaceError) as error:
                await run_python_script(self.workspace, self.config, asyncio.Event(), "script.py")
            self.assertEqual(error.exception.code, "script_start_failed")

    async def test_utf8_output_survives_chunk_boundaries_and_invalid_bytes_stay_within_limit(self):
        self.workspace.write_file("unicode.py", "print('中' * 6000, end='')\n")
        result = await run_python_script(self.workspace, self.config, asyncio.Event(), "unicode.py")
        self.assertEqual(result["stdout"], "中" * 6000)
        self.assertFalse(result["truncated"])
        self.workspace.write_file("invalid.py", "import sys\nsys.stdout.buffer.write(bytes([255]) * 100)\n")
        result = await run_python_script(self.workspace, ScriptConfig(max_output_bytes=7), asyncio.Event(), "invalid.py")
        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(result["stdout"].encode("utf-8")) + len(result["stderr"].encode("utf-8")), 7)
        self.assertEqual(result["stdout"], "\ufffd\ufffd")

    async def test_timeout_stops_the_process_tree_and_keeps_side_effects(self):
        self.workspace.write_file("child.py", "import time\nfrom pathlib import Path\ntime.sleep(3)\nPath('leaked.txt').write_text('leaked')\n")
        self.workspace.write_file("parent.py", "import subprocess, sys, time\nfrom pathlib import Path\n"
                                  "subprocess.Popen([sys.executable, 'child.py'])\n"
                                  "Path('started.txt').write_text('started')\nprint('STARTED', flush=True)\ntime.sleep(30)\n")
        result = await run_python_script(self.workspace, ScriptConfig(timeout_seconds=1.5), asyncio.Event(), "parent.py")
        self.assertEqual(result["error"], "script_timeout", result)
        self.assertTrue(result["side_effects_possible"])
        self.assertIn("STARTED", result["stdout"])
        self.assertTrue((self.root / "started.txt").exists())
        await asyncio.sleep(2)
        self.assertFalse((self.root / "leaked.txt").exists())

    async def test_cancellation_reaps_started_script_and_keeps_output(self):
        self.workspace.write_file("wait.py", "import time\nfrom pathlib import Path\nPath('ready').write_text('ready')\nprint('READY', flush=True)\ntime.sleep(30)\n")
        cancelled = asyncio.Event()
        task = asyncio.create_task(run_python_script(self.workspace, self.config, cancelled, "wait.py"))
        try:
            async with asyncio.timeout(5):
                while not (self.root / "ready").exists():
                    await asyncio.sleep(0.02)
            cancelled.set()
            result = await asyncio.wait_for(task, timeout=8)
            self.assertEqual(result["error"], "cancelled", result)
            self.assertIn("READY", result["stdout"])
            self.assertIsNotNone(result["exit_code"])
        finally:
            cancelled.set()
            await task

    async def test_posix_cleanup_kills_the_group_and_waits_for_the_process(self):
        process = SimpleNamespace(pid=12345, wait=AsyncMock(return_value=0))
        with patch("lgagent.tool.script.os.name", "posix"), patch(
            "lgagent.tool.script.os.killpg", create=True,
        ) as kill_group, patch("lgagent.tool.script.signal.SIGKILL", 9, create=True):
            await _stop_process(process)
            kill_group.assert_called_once_with(12345, 9)
            process.wait.assert_awaited_once()
            kill_group.side_effect = ProcessLookupError
            await _stop_process(process)
            self.assertEqual(process.wait.await_count, 2)
