import asyncio
import json
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from test_runner import completed, model_reply

from lgagent import Agent, AgentEvent, AssistantContent, Runner, RunnerConfig
from lgagent.tool.core import Tool
from lgagent.utils.session import InMemorySessionService


def call(name, **args):
    return name, name, json.dumps(args)


SPAWN = call("spawn_agent", author="reviewer", task="check")
WAIT = call("wait_agent", timeout_seconds=3)


def team(service):
    config = RunnerConfig(llm={"model": "test", "requires_user_last": True})
    return Runner(Agent("lead"), config, service, subagents=[Agent("reviewer")])


class CollaborationContract:
    async def test_question_interrupt_and_followup(self):
        runner = team(self.service)
        self.addAsyncCleanup(runner.aclose)
        started = asyncio.Event()
        release = asyncio.Event()
        parent_requests = []
        child_requests = []

        async def model(messages, tools, **kwargs):
            names = {tool["function"]["name"] for tool in tools}
            if "send_message" in names:
                self.assertEqual(names, {"send_message"})
                child_requests.append(messages)
                if len(child_requests) == 1:
                    started.set()
                    await release.wait()
                    return model_reply(calls=[
                        call("send_message", message="confirm?"),
                        call("unused"),
                    ])
                return model_reply(text="checked")
            parent_requests.append(messages)
            if len(parent_requests) == 1:
                return model_reply(calls=[SPAWN, WAIT])
            if len(parent_requests) == 2:
                runner.cancel("p", round_id=old_round)
                return model_reply(calls=[call("followup_task", session_id=sid, task="yes"), WAIT])
            return model_reply(text="summary")

        with patch("litellm.acompletion", side_effect=model):
            async with asyncio.timeout(10):
                stream = runner.run("p", "private")
                await anext(stream)
                await started.wait()
                old_round = runner.current_round("p")
                runner.cancel("p", round_id=old_round)
                first = await completed(stream)
                sid = next(e.content.result["session_id"] for e in first if e.author == "spawn_agent")
                self.assertEqual(await self.service.get_round_status("p"), "cancelled")
                release.set()
                await asyncio.gather(*runner._tasks)
                self.assertTrue(await self.service.has_reports((None, "p")))
                self.assertEqual(await self.service.get_round_status(sid), "completed")
                self.assertFalse(runner._workers)
                self.assertFalse(runner._active)
                await runner.aclose()
                runner = team(self.service)
                self.addAsyncCleanup(runner.aclose)
                self.assertFalse(any(e.author == "reviewer" for e in await self.service.get_events("p")))
                second = await completed(runner.run("p", "resume"))
        reports = [e for e in second if e.author == "reviewer"]
        self.assertEqual([e.content.text for e in reports], ["confirm?", "checked"])
        self.assertNotEqual(reports[0].round_id, reports[1].round_id)
        self.assertEqual(second[-1].content.text, "summary")
        self.assertEqual(await self.service.get_round_status("p"), "completed")
        child = await self.service.get_events(sid)
        self.assertEqual(child[-1], reports[-1])
        self.assertEqual(child[0].author, "lead")
        self.assertEqual(child[3].content.result, {"error": "round_completed"})
        self.assertNotIn("private", str(child_requests))
        self.assertEqual(parent_requests[1][-2], {"role": "assistant", "content": "[reviewer] confirm?"})
        self.assertEqual(parent_requests[1][-1]["role"], "user")
        self.assertEqual(str(parent_requests[2]).count("[reviewer] checked"), 1)
        self.assertEqual([e for e in await self.service.get_events("p") if e.author == "reviewer"],
                         reports)
        for user, session in [(None, "other"), ("alice", "p")]:
            with patch("litellm.acompletion", side_effect=[
                model_reply(calls=[call("followup_task", session_id=sid, task="cross")]),
                model_reply(text="denied"),
            ]):
                events = await completed(runner.run(session, "ask", user_id=user))
                self.assertIn("error", events[1].content.result)
        with self.assertRaises(ValueError):
            await completed(runner.run(sid, "not a parent"))

    async def test_report_commit_during_interrupt(self):
        runner = team(self.service)
        self.addAsyncCleanup(runner.aclose)
        original = self.service.receive
        for outcome in ("committed", "rollback", "unknown"):
            key = (None, outcome)
            async with self.service.locked(outcome):
                child = await self.service.create_child(key, "reviewer")
            for text in ("first", "second"):
                await self.service.enqueue(child, AgentEvent(
                    author="reviewer", role="assistant", round_id="origin",
                    content=AssistantContent(text=text),
                ))

            async def receive(target):
                runner.cancel(target[1])
                if outcome == "rollback":
                    raise OSError("before commit")
                event = await original(target)
                if outcome == "unknown":
                    raise OSError("connection lost after commit")
                return event

            with patch.object(self.service, "receive", receive):
                run = completed(runner.run(outcome, "start"))
                if outcome == "committed":
                    self.assertEqual(len(await run), 1)
                else:
                    with self.assertRaises(OSError):
                        await run
            self.assertTrue(await self.service.has_reports(key))
            history = await self.service.get_events(outcome)
            self.assertEqual(len(history), 1 if outcome == "rollback" else 2)
            status = "cancelled" if outcome == "committed" else "failed"
            self.assertEqual(await self.service.get_round_status(outcome), status)
            with patch("litellm.acompletion", return_value=model_reply(text="end")):
                await completed(runner.run(outcome, "next"))
            history = await self.service.get_events(outcome)
            self.assertEqual([e.content.text for e in history if e.author == "reviewer"],
                             ["first", "second"])
            self.assertFalse(await self.service.has_reports(key))


class MultiAgentTests(CollaborationContract, IsolatedAsyncioTestCase):
    def setUp(self):
        self.service = InMemorySessionService()
        self.runner = team(self.service)
        self.addAsyncCleanup(self.runner.aclose)

    async def test_runner_releases_finished_sessions(self):
        async def model(messages, tools, **kwargs):
            if tools[0]["function"]["name"] == "send_message":
                return model_reply(text="done")
            if len(messages) == 2:
                return model_reply(calls=[SPAWN, WAIT])
            return model_reply(text="summary")

        with patch("litellm.acompletion", side_effect=model):
            for number in range(20):
                sid = f"session-{number}"
                events = await completed(self.runner.run(sid, "start"))
                self.assertEqual(sum(e.author == "reviewer" for e in events), 1)
                self.assertFalse(self.runner._active)
                self.assertFalse(self.runner._workers)
                self.assertFalse(self.runner._tasks)
                self.assertIsNotNone(await self.service.get_child((None, sid), "reviewer"))

    def test_unique_agents(self):
        for names in [("lead",), ("worker", "worker")]:
            with self.assertRaisesRegex(ValueError, "Duplicate agent"):
                Runner(Agent("lead"), self.runner.config, subagents=[Agent(n) for n in names])

    async def test_failed_acceptance_and_timeout(self):
        original = self.service.append_events

        async def fail(session, events, **kwargs):
            if events[0].author == "spawn_agent":
                raise OSError("failed")
            await original(session, events, **kwargs)

        with patch.object(self.service, "append_events", fail), patch(
            "litellm.acompletion", return_value=model_reply(calls=[SPAWN]),
        ) as model:
            with self.assertRaises(OSError):
                await completed(self.runner.run("p", "start"))
            self.assertEqual(model.call_count, 1)
            self.assertFalse(self.runner._workers)
        with patch("litellm.acompletion", side_effect=[
            model_reply(calls=[call("wait_agent", timeout_seconds=0.01)]), model_reply(text="end"),
        ]):
            events = await completed(self.runner.run("p", "continue"))
            self.assertEqual(events[1].content.result, {"status": "timeout"})

    async def test_timeout_status_and_wait_again(self):
        release = asyncio.Event()
        check = call("list_agents")
        steps = iter([
            [SPAWN, call("wait_agent", timeout_seconds=0.01)],
            [check], [WAIT], [check], [],
        ])

        async def model(tools, **kwargs):
            if tools[0]["function"]["name"] == "send_message":
                await release.wait()
                return model_reply(text="done")
            calls = next(steps)
            if calls == [WAIT]:
                release.set()
            return model_reply(calls=calls) if calls else model_reply(text="summary")

        with patch("litellm.acompletion", side_effect=model):
            events = await completed(self.runner.run("p", "start"))
        waits = [e.content.result["status"] for e in events if e.author == "wait_agent"]
        self.assertEqual(waits, ["timeout", "ready"])
        snapshots = [e.content.result["agents"] for e in events if e.author == "list_agents"]
        sid = next(e.content.result["session_id"] for e in events if e.author == "spawn_agent")
        self.assertEqual(snapshots, [
            [{"author": "reviewer", "session_id": sid, "status": status}]
            for status in ("running", "completed")
        ])
        self.assertEqual([e.content.text for e in events if e.author == "reviewer"], ["done"])

    async def test_busy_followup_question_and_failure(self):
        release = asyncio.Event()
        requests = []

        async def model(tools, **kwargs):
            if tools[0]["function"]["name"] != "send_message":
                last = kwargs["messages"][-1]["content"]
                if last == "start":
                    return model_reply(calls=[SPAWN])
                if last == "more":
                    return model_reply(calls=[SPAWN, call("followup_task", session_id=sid, task="more")])
                return model_reply(text="parent")
            requests.append(kwargs["messages"])
            if len(requests) == 1:
                await release.wait()
                return model_reply(calls=[call("send_message", message="confirm?")])
            raise RuntimeError("failed")

        with patch("litellm.acompletion", side_effect=model):
            events = await completed(self.runner.run("p", "start"))
            sid = events[1].content.result["session_id"]
            events = await completed(self.runner.run("p", "more"))
            self.assertTrue(events[1].content.result["existing"])
            self.assertEqual(events[1].content.result["session_id"], sid)
            self.assertEqual(len(requests), 1)
            release.set()
            await asyncio.wait_for(asyncio.gather(*self.runner._tasks), timeout=3)
            reports = await completed(self.runner.run("p", "collect"))
        self.assertEqual([e.content.text for e in reports[:1]], ["confirm?"])
        self.assertEqual(reports[1].status, "failed")
        self.assertEqual(requests[-1][-1]["content"], "more")
        self.assertEqual(await self.service.get_round_status(sid), "failed")

    async def test_stop_children_after_parent_finishes(self):
        started = asyncio.Event()

        async def model(messages, tools, **kwargs):
            if tools[0]["function"]["name"] == "send_message":
                started.set()
                await asyncio.Future()
            if len(messages) == 2:
                return model_reply(calls=[SPAWN])
            if len(messages) == 4:
                sid = json.loads(messages[-1]["content"])["session_id"]
                return model_reply(calls=[call("followup_task", session_id=sid, task="skip")])
            return model_reply(text="parent")

        with patch("litellm.acompletion", side_effect=model):
            events = await completed(self.runner.run("p", "start"))
            await asyncio.wait_for(started.wait(), 2)
            self.runner.cancel("p", include_children=True)
            await asyncio.wait_for(self.runner.aclose(), 2)
        sid = events[1].content.result["session_id"]
        self.assertEqual(await self.service.get_round_status(sid), "cancelled")
        self.assertEqual(len(await self.service.get_events(sid)), 1)
        self.assertEqual((await self.service.receive((None, "p"))).status, "cancelled")

    async def test_shutdown_drains_started_child_tool_before_closing(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def work(context, args):
            started.set()
            await release.wait()
            return "real result"

        tool = Tool({"type": "function", "function": {"name": "work"}}, work)
        runner = Runner(Agent("lead"), self.runner.config, self.service,
                        subagents=[Agent("reviewer", tools=[tool])])
        self.addAsyncCleanup(runner.aclose)

        async def model(messages, tools, **kwargs):
            if tools[0]["function"]["name"] == "work":
                return model_reply(calls=[call("work")])
            return model_reply(calls=[SPAWN, WAIT])

        with patch("litellm.acompletion", side_effect=model):
            parent = asyncio.create_task(completed(runner.run("p", "start")))
            await asyncio.wait_for(started.wait(), 3)
            closing = asyncio.create_task(runner.aclose())
            events = await asyncio.wait_for(parent, 2)
            self.assertFalse(closing.done())
            release.set()
            await asyncio.wait_for(closing, 2)
        sid = events[1].content.result["session_id"]
        self.assertEqual((await self.service.get_events(sid))[-1].content.result, "real result")
        self.assertEqual(await self.service.get_round_status(sid), "cancelled")
        self.assertFalse(runner._tasks)
