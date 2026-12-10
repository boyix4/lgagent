import asyncio
import base64
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, patch

from lgagent import Agent, BashConfig, RemoteSandboxConfig, Runner, RunnerConfig, ToolContent
from lgagent.tool._remote import run_remote
from lgagent.utils.workspace import Workspace, WorkspaceError
from test_runner import completed, model_reply

try:
    from opensandbox.exceptions import SandboxConnectionException
    from opensandbox.sandbox import Sandbox
except ImportError:
    Sandbox = None


def execution(exit_code=0, error=None):
    return SimpleNamespace(exit_code=exit_code, error=error)


@skipUnless(Sandbox is not None, "Install lgagent[sandbox] for remote execution tests")
class RemoteBashTests(IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Workspace(directory.name)
        self.remote = RemoteSandboxConfig(url="https://sandbox.example.com", api_key="secret-key")
        self.cancelled = asyncio.Event()
        self.bash = BashConfig(max_output_bytes=16)
        self.commands = AsyncMock()
        self.upload = AsyncMock()
        self.sandbox = SimpleNamespace(
            commands=SimpleNamespace(run=self.commands), files=SimpleNamespace(write_files=self.upload),
            kill=AsyncMock(), close=AsyncMock(),
        )
        create = patch.object(Sandbox, "create", new=AsyncMock(return_value=self.sandbox))
        self.create = create.start()
        self.addCleanup(create.stop)

    async def test_stages_only_declared_files_and_imports_binary_artifact(self):
        self.workspace.write_file("report.py", "print('hello')")
        self.workspace.write_file("private.txt", "private")
        data = b"\x00\x80report\xff"

        async def run(argv, *, opts, handlers=None):
            if argv[0] == "env":
                self.assertEqual(argv[-1], "python report.py")
                self.assertEqual(opts.working_directory, "/workspace")
                self.assertEqual(opts.envs["EXECD_ACCESS_TOKEN"], "")
                self.assertTrue(handlers.skip_accumulation)
                await handlers.on_stdout(SimpleNamespace(text="hello"))
            elif argv[0] == "python3":
                self.assertEqual(argv[-2], "out/report.bin")
                self.assertEqual(opts.envs["EXECD_ACCESS_TOKEN"], "")
                await handlers.on_stdout(SimpleNamespace(text=base64.b64encode(data).decode()))
            return execution()

        self.commands.side_effect = run
        result = await run_remote(
            self.workspace, self.bash, self.remote, self.cancelled,
            "python report.py", ["report.py"], ["out/report.bin"],
        )
        self.assertEqual(result["stdout"], "hello")
        self.assertEqual(result["cleanup"], "completed")
        self.assertEqual(result["artifacts"]["out/report.bin"]["bytes_written"], len(data))
        self.assertEqual((self.workspace.root / "out/report.bin").read_bytes(), data)
        self.assertEqual([entry.path for entry in self.upload.call_args.args[0]], ["/workspace/report.py"])
        self.assertEqual(self.create.call_args.kwargs["network_policy"].default_action, "deny")
        create = self.create.call_args.kwargs
        self.assertFalse(create.get("secure_access", False))
        token = create["env"]["EXECD_ACCESS_TOKEN"]
        self.assertEqual(create["connection_config"].headers["X-EXECD-ACCESS-TOKEN"], token)
        self.assertNotIn(token, str(result))
        self.sandbox.kill.assert_awaited_once()
        self.sandbox.close.assert_awaited_once()

    async def test_conflicting_and_invalid_artifacts_leave_worktree_intact(self):
        self.workspace.write_file("report.md", "before")

        async def run(argv, *, opts, handlers=None):
            if argv[0] == "env":
                (self.workspace.root / "report.md").write_text("external edit")
            elif argv[0] == "python3":
                if argv[-2] == "linked.md":
                    return execution(3)
                await handlers.on_stdout(SimpleNamespace(text="bmV3"))
            return execution()

        self.commands.side_effect = run
        result = await run_remote(
            self.workspace, self.bash, self.remote, self.cancelled,
            "true", [], ["report.md", "linked.md"],
        )
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["artifacts"]["report.md"]["error"], "file_changed")
        self.assertEqual(result["artifacts"]["linked.md"]["error"], "invalid_artifact")
        self.assertEqual((self.workspace.root / "report.md").read_text(), "external edit")
        self.assertFalse((self.workspace.root / "linked.md").exists())

    async def test_rejects_invalid_or_oversized_input_before_creating_sandbox(self):
        invalid = Workspace(self.workspace.root, max_file_bytes=4)
        (invalid.root / "oversized.txt").write_bytes(b"12345")
        for path, code in (("../outside", "outside_workspace"), ("oversized.txt", "content_too_large")):
            with self.subTest(path=path), self.assertRaises(WorkspaceError) as failure:
                await run_remote(invalid, self.bash, self.remote, self.cancelled, "true", [path], [])
            self.assertEqual(failure.exception.code, code)
        self.create.assert_not_awaited()

    async def test_failed_command_preserves_exit_code_and_bounds_both_streams(self):
        async def run(argv, *, opts, handlers=None):
            if not handlers:
                return execution()
            await handlers.on_stdout(SimpleNamespace(text="hello"))
            await handlers.on_stderr(SimpleNamespace(text="e" * 30))
            return execution(7, SimpleNamespace(name="CommandExecError"))

        self.commands.side_effect = run
        result = await run_remote(
            self.workspace, self.bash, self.remote, self.cancelled, "exit 7", [], ["skipped.md"],
        )
        self.assertEqual((result["status"], result["exit_code"]), ("failed", 7))
        self.assertEqual(result["stdout"] + result["stderr"], "hello" + "e" * 11)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["artifacts"], {})

    async def test_disconnection_is_unknown_and_never_retries_user_command(self):
        self.commands.side_effect = [execution(), SandboxConnectionException("secret-key")]
        result = await run_remote(self.workspace, self.bash, self.remote, self.cancelled, "true", [], [])
        self.assertEqual(result["error"], "execution_outcome_unknown")
        self.assertEqual(self.commands.await_count, 2)  # Prepare, then dispatch once.
        self.assertNotIn("secret-key", str(result))
        self.sandbox.kill.assert_awaited_once()

    async def test_requires_init_auth_before_dispatching_user_command(self):
        self.commands.return_value = execution(78)
        result = await run_remote(self.workspace, self.bash, self.remote, self.cancelled, "true", [], [])
        self.assertEqual(result["error"], "remote_setup_failed")
        self.commands.assert_awaited_once()
        self.sandbox.kill.assert_awaited_once()

    async def test_cancellation_kills_known_sandbox_and_keeps_output(self):
        async def run(argv, *, opts, handlers=None):
            if not handlers:
                return execution()
            await handlers.on_stdout(SimpleNamespace(text="ready"))
            self.cancelled.set()
            await asyncio.Event().wait()

        self.commands.side_effect = run
        result = await run_remote(self.workspace, self.bash, self.remote, self.cancelled, "true", [], [])
        self.assertEqual((result["error"], result["stdout"]), ("cancelled", "ready"))
        self.sandbox.kill.assert_awaited_once()


@skipUnless(Sandbox is not None and os.environ.get("LGAGENT_TEST_OPENSANDBOX_URL"),
            "Requires lgagent[sandbox] and a deployed OpenSandbox Docker service")
class RemoteDockerIntegrationTests(IsolatedAsyncioTestCase):
    async def test_runner_creates_remote_sandbox_and_reads_back_python_artifact(self):
        config = RunnerConfig(
            llm={"model": "test/model"},
            sandbox={"remote": {
                "url": os.environ["LGAGENT_TEST_OPENSANDBOX_URL"],
                "api_key": os.getenv("LGAGENT_TEST_OPENSANDBOX_API_KEY"),
            }},
        )
        calls = [
            ("write", "write_file", {"path": "report.py",
             "content": "from pathlib import Path\nPath('report.md').write_text('remote')\n"}),
            ("run", "bash", {"command": "python report.py", "inputs": ["report.py"], "outputs": ["report.md"]}),
            ("read", "read_file", {"path": "report.md"}),
        ]
        response = model_reply(calls=[(key, name, json.dumps(args)) for key, name, args in calls])
        with TemporaryDirectory() as directory:
            async with Runner(Agent(name="tester"), config, workspace=Path(directory)) as runner:
                with patch("litellm.acompletion", side_effect=[response, model_reply(text="done")]):
                    events = await completed(runner.run("remote", "Run and read the report"))
        results = [event.content.result for event in events if isinstance(event.content, ToolContent)]
        self.assertEqual(results[1]["backend"], "remote", results)
        self.assertEqual(results[1]["cleanup"], "completed", results)
        self.assertEqual(results[2]["content"], "remote", results)
