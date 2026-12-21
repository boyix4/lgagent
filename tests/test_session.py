import asyncio
from unittest import IsolatedAsyncioTestCase

from lgagent.utils.events import AgentEvent, AssistantContent, ToolCall, ToolContent, UserContent
from lgagent.utils.session import BaseSessionService, InMemorySessionService


class SessionServiceContract:
    """Run these same assertions with either backend's self.service fixture."""

    async def test_child_author_and_report_routing(self):
        parent = ("alice", "p")
        await self.service.set_round_status("p", "running", user_id="alice", author="lead")
        child = await self.service.create_child(parent, "worker")
        await self.service.set_round_status("p", "running", user_id="alice", author="next")
        with self.assertRaises(ValueError):
            await self.service.set_round_status(child[1], "running", user_id="alice", author="other")
        event = AgentEvent(author="worker", role="assistant", round_id="child",
                           content=AssistantContent(text="report"))
        with self.assertRaises(ValueError):
            await self.service.enqueue(("bob", child[1]), event)
        with self.assertRaises(ValueError):
            await self.service.enqueue(child, event.model_copy(update={"author": "other"}))
        await self.service.enqueue(child, event)
        self.assertFalse(await self.service.has_reports(("bob", "p")))
        self.assertEqual(await self.service.receive(parent), event)
        self.assertFalse(await self.service.has_reports(parent))

    async def test_children_have_independent_histories_and_locks(self):
        with self.assertRaises(ValueError):
            await self.service.create_child(("missing", "parent"), "worker")
        for user in (None, "alice"):
            parent = (user, "parent")
            async with self.service.locked("parent", user_id=user):
                child = await self.service.create_child(parent, "worker")
                self.assertEqual(await self.service.create_child(parent, "worker"), child)
                self.assertEqual(await self.service.get_child(parent, "worker"), child)
                self.assertIsNone(await self.service.get_child(("bob", "parent"), "worker"))
                self.assertEqual(child[0], user)
                self.assertNotEqual(child, parent)
                self.assertIsNone(await self.service.get_parent(parent))
                self.assertEqual(await self.service.get_parent(child), parent)
                self.assertIsNone(await self.service.get_parent(("bob", child[1])))
                event = AgentEvent(author="planner", role="user", content=UserContent(text="task"))
                await self.service.append_events(child[1], [event], user_id=user)
                self.assertEqual(await self.service.get_events(child[1], user_id=user), [event])
                self.assertEqual(await self.service.get_events("parent", user_id=user), [])

    async def test_event_authors_are_preserved_in_a_shared_session(self):
        events = [
            AgentEvent(author="planner", role="user", content=UserContent(text="Plan the task")),
            AgentEvent(author="planner", role="assistant", content=AssistantContent(text="Plan")),
            AgentEvent(author="worker", role="assistant", content=AssistantContent(text="Result")),
        ]
        await self.service.append_events("team", events[:2])
        await self.service.append_events("team", events[2:])
        saved = await self.service.get_events("team")
        self.assertEqual(saved, events)
        self.assertEqual([event.author for event in saved], ["planner", "planner", "worker"])

    async def test_order_round_ids_and_independent_copies(self):
        call = ToolCall(tool_call_id="call", name="lookup", arguments={"items": [1]})
        events = [
            AgentEvent(author="assistant", role="user", content=UserContent(text="查找"), round_id="round-1"),
            AgentEvent(author="assistant", role="assistant", content=AssistantContent(
                text="查询中", think="计划", tool_call=(call,),
            ), round_id="round-1"),
            AgentEvent(author="assistant", role="tool", content=ToolContent(
                **call.model_dump(), result={"items": [2]},
            ), round_id="round-1"),
        ]
        await self.service.append_events("ordered", events[:2])
        await self.service.append_events("ordered", events[2:])
        saved = await self.service.get_events("ordered")
        self.assertEqual(saved, events)
        events[1].content.tool_call[0].arguments["items"].append(99)
        saved[2].content.result["items"].append(100)
        reread = await self.service.get_events("ordered")
        self.assertEqual(reread[1].content.tool_call[0].arguments, {"items": [1]})
        self.assertEqual(reread[2].content.result, {"items": [2]})

    async def test_identities_preserve_values_and_isolate_history_and_status(self):
        identities = [(None, "shared"), ("alice", "shared"), ("Alice", "shared"),
                      (" alice ", "shared"), ("alice", " shared "), ("None", "shared")]
        for number, (user_id, session_id) in enumerate(identities):
            event = AgentEvent(author="assistant", role="user", content=UserContent(text=str(number)))
            await self.service.append_events(session_id, [event], user_id=user_id)
            await self.service.set_round_status(
                session_id, "failed" if number % 2 else "completed", user_id=user_id,
            )
        for number, (user_id, session_id) in enumerate(identities):
            history = await self.service.get_events(session_id, user_id=user_id)
            self.assertEqual([event.content.text for event in history], [str(number)])
            self.assertEqual(await self.service.get_round_status(session_id, user_id=user_id),
                             "failed" if number % 2 else "completed")

    async def test_empty_identity_is_rejected_by_each_operation(self):
        for session_id, user_id in [("", None), (" \t", None), ("valid", "\n ")]:
            with self.subTest(session_id=session_id, user_id=user_id):
                with self.assertRaises(ValueError):
                    async with self.service.locked(session_id, user_id=user_id):
                        self.fail("Invalid identity acquired a lock")
                for operation in (
                    self.service.get_events(session_id, user_id=user_id),
                    self.service.get_round_status(session_id, user_id=user_id),
                    self.service.append_events(session_id, [], user_id=user_id),
                    self.service.set_round_status(session_id, "failed", user_id=user_id),
                ):
                    with self.assertRaises(ValueError):
                        await operation

    async def test_states_and_child_task_writes_inside_lock(self):
        self.assertIsNone(await self.service.get_round_status("states"))
        async with self.service.locked("states"):
            await self.service.set_round_status("states", "running", round_id="round-1")
            self.assertEqual(await self.service.get_round_status("states"), "running")
            event = AgentEvent(author="assistant", role="user", content=UserContent(text="child"), round_id="round-1")
            await asyncio.wait_for(asyncio.create_task(
                self.service.append_events("states", [event]),
            ), timeout=3)
            await self.service.set_round_status("states", "completed")
        self.assertEqual(await self.service.get_round_status("states"), "completed")
        self.assertEqual(await self.service.get_events("states"), [event])
        for status in ("cancelled", "failed"):
            await self.service.set_round_status("states", status)
            self.assertEqual(await self.service.get_round_status("states"), status)

    async def test_failed_batch_does_not_append_a_prefix(self):
        original = AgentEvent(author="assistant", role="user", content=UserContent(text="original"))
        await self.service.append_events("atomic", [original])

        def broken_batch():
            yield AgentEvent(author="assistant", role="user", content=UserContent(text="unsaved"))
            raise ValueError("batch failed")

        with self.assertRaisesRegex(ValueError, "batch failed"):
            await self.service.append_events("atomic", broken_batch())
        self.assertEqual(await self.service.get_events("atomic"), [original])

    async def test_child_cannot_write_after_lock_scope_ends(self):
        released = asyncio.Event()

        async def late_writer():
            await released.wait()
            await self.service.set_round_status("expired", "completed")

        async with self.service.locked("expired"):
            child = asyncio.create_task(late_writer())
        released.set()
        with self.assertRaises(RuntimeError):
            await child
        self.assertIsNone(await self.service.get_round_status("expired"))

    async def test_close_rejects_new_operations(self):
        await self.service.aclose()
        await self.service.aclose()
        with self.assertRaises(RuntimeError):
            async with self.service.locked("closed"):
                self.fail("Closed service acquired a lock")
        for operation in (
            self.service.get_events("closed"),
            self.service.get_round_status("closed"),
            self.service.append_events("closed", []),
            self.service.set_round_status("closed", "failed"),
        ):
            with self.assertRaises(RuntimeError):
                await operation


class InMemorySessionTests(SessionServiceContract, IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.service: BaseSessionService = InMemorySessionService(lock_timeout=0.1)

    async def asyncTearDown(self):
        await self.service.aclose()

    async def test_external_writer_waits_while_other_identities_progress(self):
        attempt = asyncio.Event()
        finished = asyncio.Event()

        async def writer():
            await attempt.wait()
            await self.service.set_round_status("shared", "completed", user_id="alice")
            finished.set()

        # Create outside the lock so this is an independent execution context.
        task = asyncio.create_task(writer())
        async with self.service.locked("shared", user_id="alice"):
            attempt.set()
            await self.service.set_round_status("shared", "running", user_id="bob")
            await self.service.set_round_status("shared", "running")
            await asyncio.sleep(0)
            self.assertFalse(finished.is_set())
            self.assertEqual(await self.service.get_events("shared", user_id="alice"), [])
        await asyncio.wait_for(task, timeout=3)
        self.assertEqual(await self.service.get_round_status("shared", user_id="alice"), "completed")

    async def test_lock_wait_is_bounded_and_released_on_error(self):
        attempt = asyncio.Event()

        async def competing_lock():
            await attempt.wait()
            async with self.service.locked("busy"):
                self.fail("Competing task acquired a held lock")

        task = asyncio.create_task(competing_lock())
        async with self.service.locked("busy"):
            attempt.set()
            with self.assertRaises(TimeoutError):
                await task
        with self.assertRaisesRegex(ValueError, "execution failed"):
            async with self.service.locked("busy"):
                raise ValueError("execution failed")
        await self.service.set_round_status("busy", "failed")
