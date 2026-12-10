import asyncio
import json
from pathlib import Path
import shlex
import sys
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from lgagent import Agent, InMemorySessionService, Runner, RunnerConfig, ToolContent
from lgagent.utils.workspace import Workspace
from test_runner import completed, model_reply


TOOL_NAMES = ["list_directory", "read_file", "write_file", "edit_file", "bash"]
PYTHON = shlex.quote(Path(sys.executable).as_posix())


class WorkspaceRunnerTests(IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = Workspace(self.root)
        self.config = RunnerConfig(llm={"model": "test/model"}, sandbox={"allow_host_execution": True})
        probe = patch("lgagent.tool.bash.run_bubblewrap", return_value=None)
        probe.start()
        self.addCleanup(probe.stop)

    async def test_tool_registration_depends_only_on_workspace(self):
        agent = Agent(name="assistant")
        runner = Runner(agent, self.config)
        self.addAsyncCleanup(runner.aclose)
        self.assertEqual(runner.tool_schemas, [])
        (self.root / "skills").mkdir()
        for skills_dir in (None, "skills", self.root / "skills"):
            agent = Agent(name="assistant", skills_dir=skills_dir)
            runner = Runner(agent, self.config, workspace=self.root)
            self.addAsyncCleanup(runner.aclose)
            self.assertEqual([s["function"]["name"] for s in runner.tool_schemas], TOOL_NAMES)
            runner.tool_schemas[0]["function"]["name"] = "changed"
            self.assertEqual(runner.tool_schemas[0]["function"]["name"], "list_directory")
            self.assertEqual(agent.tool_schemas, [])
        self.workspace.write_file("skills/report/SKILL.md", "---\nname: report\ndescription: Report\n---\n")
        runner = Runner(agent, self.config, workspace=self.root)
        self.addAsyncCleanup(runner.aclose)
        self.assertEqual([s["function"]["name"] for s in runner.tool_schemas], TOOL_NAMES)

        def read_file(path: str) -> str:
            """A user-provided function."""
            return path

        self.addAsyncCleanup(Runner(Agent(name="assistant", tools=[read_file]), self.config).aclose)
        with self.assertRaisesRegex(ValueError, "conflict"):
            Runner(Agent(name="assistant", tools=[read_file]), self.config, workspace=self.root)

    async def test_bash_description_identifies_mode_before_first_tool_call(self):
        agent = Agent(name="assistant")
        remote_config = RunnerConfig(
            llm=self.config.llm,
            sandbox={"remote": {"url": "https://sandbox.example.com"}},
        )
        local_runner = Runner(agent, self.config, workspace=self.root)
        remote_runner = Runner(agent, remote_config, workspace=self.root)
        self.addAsyncCleanup(local_runner.aclose)
        self.addAsyncCleanup(remote_runner.aclose)

        for runner, mode in ((local_runner, "local"), (remote_runner, "remote")):
            with self.subTest(mode=mode):
                with patch("litellm.acompletion", return_value=model_reply(text="Ready")) as model:
                    await completed(runner.run("mode", "Hello"))
                model.assert_awaited_once()
                functions = (schema["function"] for schema in model.call_args.kwargs["tools"])
                bash = next(function for function in functions if function["name"] == "bash")
                self.assertIn(f"configured for {mode} execution", bash["description"])

    async def test_shared_agent_keeps_file_and_script_tools_bound_to_each_runner(self):
        agent = Agent(name="assistant")
        runners = []
        for name in ("first", "second"):
            root = self.root / name
            root.mkdir()
            runner = Runner(agent, self.config, workspace=root)
            self.addAsyncCleanup(runner.aclose)
            runners.append(runner)

        for runner, text in zip(runners, ("FIRST", "SECOND")):
            calls = [
                ("write", "write_file", json.dumps({
                    "path": "run.py", "content": f"from pathlib import Path\nPath('result.txt').write_text({text!r})\n",
                })),
                ("run", "bash", json.dumps({"command": f"{PYTHON} run.py"})),
                ("read", "read_file", '{"path":"result.txt"}'),
            ]
            with patch("litellm.acompletion", side_effect=[
                model_reply(calls=calls), model_reply(text="done"),
            ]):
                events = await completed(runner.run("shared", "Run"))
            results = [event.content.result for event in events if isinstance(event.content, ToolContent)]
            self.assertEqual(results[1]["exit_code"], 0)
            self.assertEqual(results[2]["content"], text)

        self.assertEqual((self.root / "first/result.txt").read_text(), "FIRST")
        self.assertEqual((self.root / "second/result.txt").read_text(), "SECOND")
        self.assertEqual(dict(agent.tools), {})
        self.assertEqual(agent.tool_schemas, [])

    async def test_skill_file_reads_writes_and_execution_keep_prompt_and_tools_fixed(self):
        skill_path = "skills/report/SKILL.md"
        self.workspace.write_file(skill_path, "---\nname: report\ndescription: Build reports\n---\n# BODY_SENTINEL\nRead references/forms.md\n")
        self.workspace.write_file("skills/report/references/forms.md", "REFERENCE_SENTINEL\n")
        self.workspace.write_file("skills/other/SKILL.md", "---\nname: other\ndescription: Other work\n---\nUNSELECTED_BODY\n")
        runner = Runner(Agent(name="assistant", skills_dir="skills"), self.config, workspace=self.root)
        self.addAsyncCleanup(runner.aclose)
        calls = [
            ("read-1", "read_file", {"path": skill_path, "limit": 2}),
            ("read-2", "read_file", {"path": skill_path, "offset": 2}),
            ("reference", "read_file", {"path": "skills/report/references/forms.md"}),
            ("write", "write_file", {"path": "generated/report.py", "content": "print('SCRIPT_OUTPUT')\n"}),
            ("execute", "bash", {"command": f"{PYTHON} generated/report.py"}),
            ("edit", "edit_file", {"path": skill_path, "old_text": "# BODY_SENTINEL", "new_text": "# UPDATED_BODY",
                                   "expected_version": self.workspace.read_file(skill_path)["version"]}),
        ]
        responses = [model_reply(calls=[(call_id, name, json.dumps(arguments))]) for call_id, name, arguments in calls]
        with patch("litellm.acompletion", side_effect=[*responses, model_reply(text="done")]) as model:
            events = await completed(runner.run("demo", "Build a report"))
        requests = [call.kwargs for call in model.call_args_list]
        system = requests[0]["messages"][0]
        self.assertIn('"path": "skills/report/SKILL.md"', system["content"])
        self.assertNotIn("BODY_SENTINEL", system["content"])
        for request in requests:
            self.assertEqual(request["messages"][0], system)
            self.assertEqual(request["tools"], requests[0]["tools"])
            self.assertNotIn("UNSELECTED_BODY", json.dumps(request["messages"]))
        self.assertNotIn("BODY_SENTINEL", requests[1]["messages"][-1]["content"])
        self.assertIn("BODY_SENTINEL", requests[2]["messages"][-1]["content"])
        self.assertIn("REFERENCE_SENTINEL", requests[3]["messages"][-1]["content"])
        results = [event.content for event in events if isinstance(event.content, ToolContent)]
        self.assertEqual([item.tool_call_id for item in results], [item[0] for item in calls])
        self.assertEqual(results[4].result["stdout"].strip(), "SCRIPT_OUTPUT")
        self.assertIn("UPDATED_BODY", self.workspace.read_file(skill_path)["content"])
        history = await runner.session_service.get_events("demo")
        self.assertEqual([event.author for event in history if event.role == "tool"],
                         [name for _, name, _ in calls])
        self.assertEqual([event.author for event in history if event.role == "user"], ["user"])
        self.assertTrue(all(event.author == "assistant" for event in history if event.role == "assistant"))

    async def test_new_skills_and_scripts_use_generic_tools_without_reinitializing(self):
        runner = Runner(Agent(name="assistant"), self.config, workspace=self.root)
        self.addAsyncCleanup(runner.aclose)
        calls = [
            ("skill", "write_file", {"path": "skills/new-skill/SKILL.md", "content": "---\nname: new-skill\ndescription: New skill\n---\nBody\n"}),
            ("python", "write_file", {"path": "generated.py", "content": "from pathlib import Path\nPath('artifact.txt').write_text('created')\n"}),
            ("execute", "bash", {"command": f"{PYTHON} generated.py"}),
        ]
        responses = [model_reply(calls=[(call_id, name, json.dumps(arguments))]) for call_id, name, arguments in calls]
        with patch("litellm.acompletion", side_effect=[*responses, model_reply(text="done")]) as model:
            await completed(runner.run("author", "Create a skill and execute a new script"))
        self.assertEqual((self.root / "artifact.txt").read_text(), "created")
        self.assertEqual(runner.skills, ())
        self.assertTrue(all("## skills\n" not in call.kwargs["messages"][0]["content"] for call in model.call_args_list))
        refreshed = Runner(Agent(name="assistant", skills_dir="skills"), self.config, workspace=self.root)
        self.addAsyncCleanup(refreshed.aclose)
        self.assertEqual([skill.name for skill in refreshed.skills], ["new-skill"])

    async def test_unsaved_request_does_not_start_a_script(self):
        self.workspace.write_file("run.py", "from pathlib import Path\nPath('executed').write_text('yes')\n")
        runner = Runner(Agent(name="assistant"), self.config, workspace=self.root)
        self.addAsyncCleanup(runner.aclose)
        append = runner.session_service.append_events

        async def save(session_id, events, **kwargs):
            if any(event.role == "assistant" and event.content.tool_call for event in events):
                raise OSError("request save failed")
            return await append(session_id, events, **kwargs)

        with patch.object(runner.session_service, "append_events", side_effect=save), patch(
            "litellm.acompletion", return_value=model_reply(calls=[
                ("script", "bash", json.dumps({"command": f"{PYTHON} run.py"})),
            ]),
        ):
            with self.assertRaisesRegex(OSError, "request save failed"):
                await completed(runner.run("request", "Run"))
        self.assertFalse((self.root / "executed").exists())

    async def test_documented_example_reads_skill_and_runs_generated_script(self):
        from example.skill_agent import main

        calls = [
            ("skill", "read_file", {"path": "skills/report/SKILL.md"}),
            ("reference", "read_file", {"path": "skills/report/references/format.md"}),
            ("write", "write_file", {"path": "report.py", "content": "from pathlib import Path\nPath('report.md').write_text('# Report', encoding='utf-8')\n"}),
            ("run", "bash", {"command": f"{PYTHON} report.py", "inputs": ["report.py"], "outputs": ["report.md"]}),
        ]
        responses = [model_reply(calls=[(call_id, name, json.dumps(arguments))]) for call_id, name, arguments in calls]
        with patch("litellm.acompletion", side_effect=[*responses, model_reply(text="已生成报告")]), patch("example.skill_agent.print") as output:
            await main(self.root, self.config)
        self.assertEqual((self.root / "report.md").read_text(), "# Report")
        output.assert_any_call("已生成报告", end="", flush=True)

    async def test_unsaved_result_recovers_as_unknown_without_replaying_script(self):
        self.workspace.write_file("run.py", "from pathlib import Path\np=Path('count')\np.write_text(str(int(p.read_text())+1) if p.exists() else '1')\n")
        runner = Runner(Agent(name="assistant"), self.config, workspace=self.root)
        self.addAsyncCleanup(runner.aclose)
        append = runner.session_service.append_events

        async def save(session_id, events, **kwargs):
            if any(event.role == "tool" for event in events):
                raise OSError("result save failed")
            return await append(session_id, events, **kwargs)

        with patch.object(runner.session_service, "append_events", side_effect=save), patch(
            "litellm.acompletion", return_value=model_reply(calls=[
                ("script", "bash", json.dumps({"command": f"{PYTHON} run.py"})),
            ]),
        ):
            with self.assertRaisesRegex(OSError, "result save failed"):
                await completed(runner.run("result", "Run"))
        with patch("litellm.acompletion", return_value=model_reply(text="The previous result is unknown.")) as model:
            await completed(runner.run("result"))
        self.assertEqual((self.root / "count").read_text(), "1")
        result = json.loads(model.call_args.kwargs["messages"][-1]["content"])
        self.assertEqual(result["error"], "execution_outcome_unknown")

    async def test_close_stops_script_and_saves_cancellation_before_returning(self):
        self.workspace.write_file("wait.py", "import time\nfrom pathlib import Path\nPath('ready').write_text('ready')\nprint('READY', flush=True)\ntime.sleep(30)\n")
        service = InMemorySessionService()
        self.addAsyncCleanup(service.aclose)
        runner = Runner(Agent(name="assistant"), self.config, service, workspace=self.root)
        self.addAsyncCleanup(runner.aclose)
        with patch("litellm.acompletion", return_value=model_reply(calls=[
            ("wait", "bash", json.dumps({"command": f"{PYTHON} wait.py"})),
        ])) as model:
            running = asyncio.create_task(completed(runner.run("close", "Run")))
            try:
                async with asyncio.timeout(5):
                    while not (self.root / "ready").exists():
                        await asyncio.sleep(0.02)
                await asyncio.wait_for(runner.aclose(), timeout=8)
                events = await running
            finally:
                runner.cancel("close")
                await runner.aclose()
                await running
        self.assertEqual(events[-1].content.result["error"], "cancelled")
        self.assertIn("READY", events[-1].content.result["stdout"])
        self.assertEqual(await service.get_round_status("close"), "cancelled")
        model.assert_awaited_once()
        with self.assertRaises(RuntimeError):
            await completed(runner.run("closed", "No more work"))
