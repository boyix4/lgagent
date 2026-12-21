import asyncio
from datetime import timedelta
import importlib.util
import os
from pathlib import Path
import tomllib
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from test_multi_agent import CollaborationContract
from test_session import SessionServiceContract
from test_runner import chunk, completed, model_reply

from lgagent import Agent, DatabaseConfig, Runner, RunnerConfig
from lgagent.utils.events import AgentEvent, AssistantContent, ToolCall, ToolContent, UserContent


HAS_POSTGRES = (
    importlib.util.find_spec("sqlalchemy") is not None
    and importlib.util.find_spec("asyncpg") is not None
)
DATABASE_URL = os.environ.get("LGAGENT_TEST_POSTGRES_URL")
database_config_path = Path(__file__).resolve().parents[1] / "config.local.toml"
if not DATABASE_URL and database_config_path.is_file():
    with database_config_path.open("rb") as file:
        database_config = tomllib.load(file).get("database")
    if database_config is not None:
        DATABASE_URL = DatabaseConfig.model_validate(database_config).url.get_secret_value()

if HAS_POSTGRES:
    from sqlalchemy import func, select
    from sqlalchemy.dialects.postgresql import dialect
    from sqlalchemy.ext.asyncio import AsyncConnection, AsyncTransaction, create_async_engine
    from sqlalchemy.schema import CreateIndex, CreateSchema, CreateTable, DropSchema

    from lgagent.utils.session.postgres import (
        Base, InboxRow, PostgresSessionService, SessionBusyError, SessionEventRow, SessionRow,
    )


@skipUnless(HAS_POSTGRES, "Install lgagent[postgres] for PostgreSQL schema checks")
class PostgresSchemaTests(TestCase):
    def test_tables_have_partial_identity_indexes_and_composite_event_key(self):
        session = str(CreateTable(SessionRow.__table__).compile(dialect=dialect()))
        events = str(CreateTable(SessionEventRow.__table__).compile(dialect=dialect()))
        indexes = "\n".join(str(CreateIndex(index).compile(dialect=dialect()))
                            for index in SessionRow.__table__.indexes)
        self.assertEqual(set(Base.metadata.tables), {"sessions", "session_events", "session_inbox"})
        self.assertIn("TIMESTAMP WITH TIME ZONE", session)
        self.assertIn("PRIMARY KEY (session_pk, seq)", events)
        self.assertIn("FOREIGN KEY(session_pk) REFERENCES sessions (id)", events)
        self.assertIn("author TEXT NOT NULL", events)
        self.assertIn("JSONB", events)
        self.assertIn("WHERE user_id IS NOT NULL", indexes)
        self.assertIn("WHERE user_id IS NULL", indexes)


@skipUnless(HAS_POSTGRES and DATABASE_URL,
            "Set LGAGENT_TEST_POSTGRES_URL or [database].url in config.local.toml for real PostgreSQL tests")
class PostgresSessionTests(CollaborationContract, SessionServiceContract, IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Every test owns only its randomly named schema in the supplied test DB.
        self.schema = "lgagent_test_" + uuid4().hex
        self.admin = create_async_engine(DATABASE_URL)
        self.services = []
        async with self.admin.begin() as connection:
            await connection.execute(CreateSchema(self.schema))
        self.service = self.new_service()
        await self.service.initialize()

    def new_service(self, **options):
        service = PostgresSessionService(DATABASE_URL, pool_timeout=1, **options)
        service._engine = service._engine.execution_options(
            schema_translate_map={None: self.schema},
        )
        self.services.append(service)
        return service

    async def asyncTearDown(self):
        for service in self.services:
            await service.aclose()
        async with self.admin.begin() as connection:
            await connection.execute(DropSchema(self.schema, cascade=True))
        await self.admin.dispose()

    async def session_row(self, session_id="main"):
        async with self.service._engine.connect() as connection:
            return (await connection.execute(select(SessionRow).where(
                SessionRow.session_id == session_id,
            ))).mappings().one()

    async def test_competing_instances_are_busy_and_creation_is_unique(self):
        peer = self.new_service()
        entered = asyncio.Event()
        release = asyncio.Event()

        async def owner():
            async with self.service.locked("shared", user_id="alice"):
                entered.set()
                await release.wait()

        task = asyncio.create_task(owner())
        await entered.wait()
        try:
            with self.assertRaises(SessionBusyError):
                async with peer.locked("shared", user_id="alice"):
                    self.fail("Competing instance acquired the same session")
            # Anonymous and other users have independent identity and locks.
            await peer.set_round_status("shared", "completed")
            await peer.set_round_status("shared", "completed", user_id="bob")
        finally:
            release.set()
            await task
        async with peer.locked("shared", user_id="alice"):
            await peer.set_round_status("shared", "completed", user_id="alice")
        async with self.service._engine.connect() as connection:
            count = await connection.scalar(select(func.count()).select_from(SessionRow))
        self.assertEqual(count, 3)

    async def test_simultaneous_first_creation_has_one_row_per_identity(self):
        peer = self.new_service()

        async def create(service, user_id):
            try:
                async with service.locked("new", user_id=user_id):
                    await asyncio.sleep(0)
            except SessionBusyError:
                pass

        await asyncio.gather(*(create(service, user_id)
                               for user_id in (None, "alice")
                               for service in (self.service, peer, self.service, peer)))
        async with self.service._engine.connect() as connection:
            rows = (await connection.execute(select(SessionRow.user_id, func.count()).group_by(
                SessionRow.user_id,
            ))).all()
        self.assertEqual(dict(rows), {None: 1, "alice": 1})

    async def test_distinct_sessions_hold_connections_without_long_transactions(self):
        peer = self.new_service()
        release = asyncio.Event()
        entered = asyncio.Queue()

        async def wait_for_model(service, session_id):
            async with service.locked(session_id):
                await service.get_events(session_id)
                await service.set_round_status(session_id, "running", round_id=uuid4().hex)
                self.assertFalse(service._binding.get().connection.in_transaction())
                entered.put_nowait(session_id)
                await release.wait()

        tasks = [asyncio.create_task(wait_for_model(service, name))
                 for service, name in [(self.service, "a"), (peer, "b")]]
        try:
            names = {await asyncio.wait_for(entered.get(), 3) for _ in range(2)}
            self.assertEqual(names, {"a", "b"})
        finally:
            release.set()
            await asyncio.gather(*tasks)

    async def test_pool_wait_is_bounded(self):
        service = self.new_service(pool_size=1, max_overflow=0)
        async with service.locked("held"):
            with self.assertRaisesRegex(Exception, "QueuePool limit"):
                await service.get_events("other")

    async def test_round_trip_reopen_and_timestamps(self):
        call = ToolCall(tool_call_id="call", name="lookup", arguments={"name": "中文"})
        events = [
            AgentEvent(author="assistant", role="user", content=UserContent(text="查找"), round_id="round-1"),
            AgentEvent(author="assistant", role="assistant", content=AssistantContent(
                text="查询中", think="思考", tool_call=(call,),
            ), round_id="round-1"),
            AgentEvent(author="assistant", role="tool", content=ToolContent(
                **call.model_dump(), result={"items": [1, None, True]},
            ), round_id="round-1"),
        ]
        async with self.service.locked("main"):
            created = await self.session_row()
            self.assertEqual(created["created_at"], created["updated_at"])
            self.assertEqual(created["created_at"].utcoffset(), timedelta(0))
            await self.service.append_events("main", events)
            appended = await self.session_row()
            await self.service.set_round_status("main", "failed", round_id="round-1")
            updated = await self.session_row()
            self.assertGreaterEqual(appended["updated_at"], created["updated_at"])
            self.assertGreaterEqual(updated["updated_at"], appended["updated_at"])
            self.assertEqual(updated["created_at"], created["created_at"])
        await self.service.get_events("main")
        await self.service.get_round_status("main")
        self.assertEqual((await self.session_row())["updated_at"], updated["updated_at"])
        async with self.service._engine.connect() as connection:
            rows = (await connection.execute(select(SessionEventRow).order_by(
                SessionEventRow.seq,
            ))).mappings().all()
        self.assertEqual([row["seq"] for row in rows], [1, 2, 3])
        self.assertEqual([row["author"] for row in rows], [event.author for event in events])
        self.assertTrue(all(row["author"] == row["payload"]["author"] for row in rows))
        self.assertTrue(all(row["created_at"].utcoffset() == timedelta(0) for row in rows))
        self.assertTrue(all(row["round_id"] == row["payload"]["round_id"] for row in rows))
        await self.service.aclose()
        self.service = self.new_service()
        self.assertEqual(await self.service.get_events("main"), events)
        self.assertEqual(await self.service.get_round_status("main"), "failed")

    async def test_batch_database_failure_rolls_back_events_and_timestamp(self):
        original = AgentEvent(author="assistant", role="user", content=UserContent(text="original"))
        await self.service.append_events("main", [original])
        before = await self.session_row()
        invalid = AgentEvent(author="assistant", role="user", content=UserContent(text="bad"), round_id="x" * 33)
        with self.assertRaises(Exception):
            await self.service.append_events("main", [original, invalid])
        self.assertEqual(await self.service.get_events("main"), [original])
        self.assertEqual((await self.session_row())["updated_at"], before["updated_at"])
        # A new lock can progress after the failed physical connection is discarded.
        await self.new_service().append_events("main", [original])
        self.assertEqual(await self.service.get_events("main"), [original, original])

    async def test_inbox_rollback_and_reopen(self):
        key = ("alice", "p")
        async with self.service.locked("p", user_id="alice"):
            child = await self.service.create_child(key, "worker")
        report = AgentEvent(author="worker", role="assistant", round_id="original",
                            content=AssistantContent(text="result"))
        await self.service.enqueue(child, report)
        with patch.object(self.service, "_append", side_effect=OSError("insert failed")):
            with self.assertRaises(OSError):
                await self.service.receive(key)
        await self.service.aclose()
        peer = self.new_service()
        self.assertEqual(await peer.get_child(key, "worker"), child)
        self.assertTrue(await peer.has_reports(key))
        self.assertEqual(await peer.get_events("p", user_id="alice"), [])
        self.assertEqual(await peer.receive(key), report)
        await peer.aclose()
        reopened = self.new_service()
        self.assertFalse(await reopened.has_reports(key))
        self.assertIsNone(await reopened.receive(key))
        self.assertEqual(await reopened.get_events("p", user_id="alice"), [report])
        async with reopened._engine.connect() as connection:
            row = (await connection.execute(select(
                InboxRow.payload, InboxRow.created_at, InboxRow.consumed_at,
            ))).one()
            self.assertEqual(row.payload, report.model_dump(mode="json"))
            self.assertIsNotNone(row.consumed_at)
            self.assertGreaterEqual(row.consumed_at, row.created_at)

    async def test_reopen_child_and_parent_with_unfinished_delivery(self):
        async with self.service.locked("parent"):
            child = await self.service.create_child((None, "parent"), "worker")
            report = AgentEvent(author="worker", role="assistant", round_id="child",
                                content=AssistantContent(text="done"))
            await self.service.set_round_status("parent", "running", round_id="parent")
            await self.service.append_events("parent", [report])
        await self.service.aclose()
        peer = self.new_service()
        self.assertEqual(await peer.get_parent(child), (None, "parent"))
        async with peer.locked("parent"):
            self.assertEqual(await peer.get_events("parent"), [report])
            self.assertEqual(await peer.get_round_status("parent"), "failed")

    async def test_running_recovery_only_uses_current_round(self):
        cases = [
            ("final", [AgentEvent(author="assistant", role="assistant", content=AssistantContent(text="done"),
                                  round_id="current")], "completed"),
            ("cancelled", [AgentEvent(author="assistant", role="assistant", content=AssistantContent(text="part"),
                                      round_id="current", partial=True, status="cancelled")], "cancelled"),
            ("failed", [AgentEvent(author="assistant", role="assistant", content=AssistantContent(text="part"),
                                   round_id="current", partial=True, status="failed")], "failed"),
            ("empty", [], "failed"),
            ("previous_final", [AgentEvent(author="assistant", role="assistant", content=AssistantContent(text="old"),
                                           round_id="previous")], "failed"),
            ("user", [AgentEvent(author="assistant", role="user", content=UserContent(text="question"),
                                 round_id="current")], "failed"),
            ("request", [AgentEvent(author="assistant", role="assistant", content=AssistantContent(tool_call=(
                ToolCall(tool_call_id="call", name="lookup", arguments={}),
            )), round_id="current")], "failed"),
            ("result", [AgentEvent(author="assistant", role="tool", content=ToolContent(
                tool_call_id="call", name="lookup", arguments={}, result=1,
            ), round_id="current")], "failed"),
        ]
        peer = self.new_service()
        for session_id, events, expected in cases:
            with self.subTest(session_id=session_id):
                async with self.service.locked(session_id):
                    await self.service.set_round_status(session_id, "running", round_id="current")
                    await self.service.append_events(session_id, events)
                self.assertEqual(await peer.get_round_status(session_id), "running")
                async with peer._engine.connect() as connection:
                    before = await connection.scalar(select(SessionRow.updated_at).where(
                        SessionRow.session_id == session_id,
                    ))
                async with peer.locked(session_id):
                    self.assertEqual(await peer.get_round_status(session_id), expected)
                async with peer._engine.connect() as connection:
                    after = await connection.scalar(select(SessionRow.updated_at).where(
                        SessionRow.session_id == session_id,
                    ))
                self.assertGreater(after, before)
        # A stored terminal status is authoritative even with no matching event.
        await self.service.set_round_status("terminal", "cancelled", round_id="current")
        async with peer.locked("terminal"):
            self.assertEqual(await peer.get_round_status("terminal"), "cancelled")

    async def test_disconnect_invalidates_binding_and_forbids_finally_writes(self):
        peer = self.new_service()
        async with self.service.locked("main"):
            await self.service.set_round_status("main", "running", round_id="current")
            binding = self.service._binding.get()
            async with binding.connection.begin():
                pid = await binding.connection.scalar(select(func.pg_backend_pid()))
            async with peer._engine.begin() as connection:
                self.assertTrue(await connection.scalar(select(func.pg_terminate_backend(pid))))
            with self.assertRaises(Exception):
                await self.service.append_events("main", [
                    AgentEvent(author="assistant", role="assistant", content=AssistantContent(text="unsaved")),
                ])
            self.assertFalse(binding.valid)
            with self.assertRaisesRegex(RuntimeError, "no longer valid"):
                await self.service.set_round_status("main", "completed")
            async with peer.locked("main"):
                await peer.set_round_status("main", "completed")
            with self.assertRaisesRegex(RuntimeError, "no longer valid"):
                await asyncio.create_task(self.service.set_round_status("main", "failed"))
        self.assertEqual(await peer.get_round_status("main"), "completed")

    async def test_uncertain_unlock_discards_connection(self):
        execute = AsyncConnection.execute

        async def fail_unlock(connection, statement, *args, **kwargs):
            if "pg_advisory_unlock" in str(statement):
                raise OSError("unlock result unknown")
            return await execute(connection, statement, *args, **kwargs)

        with patch.object(AsyncConnection, "execute", fail_unlock):
            with self.assertRaisesRegex(OSError, "unlock result unknown"):
                async with self.service.locked("main"):
                    pass
        async with self.new_service().locked("main"):
            pass

    async def test_runner_stream_cancel_failure_and_late_cancel(self):
        runner = Runner(Agent(name="assistant"), RunnerConfig(llm={"model": "test/model"}), self.service)

        async def interrupted():
            yield chunk(text="partial", think="plan")
            await asyncio.Future()

        with patch("litellm.acompletion", return_value=interrupted()):
            stream = runner.run("cancel", "question")
            await anext(stream)
            runner.cancel("cancel")
            await completed(stream)
        self.assertEqual(await self.service.get_round_status("cancel"), "cancelled")
        partial = (await self.service.get_events("cancel"))[-1]
        self.assertEqual((partial.partial, partial.status, partial.content.text),
                         (True, "cancelled", "partial"))

        async def broken():
            yield chunk(text="failed partial")
            raise RuntimeError("broken stream")

        with patch("litellm.acompletion", return_value=broken()):
            with self.assertRaisesRegex(RuntimeError, "broken stream"):
                await completed(runner.run("failed", "question"))
        self.assertEqual(await self.service.get_round_status("failed"), "failed")
        self.assertEqual((await self.service.get_events("failed"))[-1].status, "failed")

        append = self.service.append_events

        async def cancel_after_save(session_id, events, **kwargs):
            await append(session_id, events, **kwargs)
            if events[0].role == "assistant" and not events[0].partial:
                runner.cancel(session_id)

        with patch.object(self.service, "append_events", side_effect=cancel_after_save), patch(
            "litellm.acompletion", return_value=model_reply(text="complete"),
        ):
            await completed(runner.run("late", "question"))
        self.assertEqual(await self.service.get_round_status("late"), "completed")

    async def test_runner_cancel_preserves_started_tool_result(self):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = asyncio.Event()
        executed = []

        def remember(number: int) -> int:
            """Record a number and return it."""
            executed.append(number)
            loop.call_soon_threadsafe(started.set)
            asyncio.run_coroutine_threadsafe(release.wait(), loop).result(timeout=5)
            return number

        runner = Runner(Agent(name="assistant", tools=[remember]), RunnerConfig(llm={"model": "test/model"}), self.service)
        with patch("litellm.acompletion", return_value=model_reply(calls=[
            ("a", "remember", '{"number":1}'), ("b", "remember", '{"number":2}'),
        ])) as model:
            task = asyncio.create_task(completed(runner.run("tools", "go")))
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                runner.cancel("tools")
            finally:
                release.set()
            await task
            model.assert_awaited_once()
        self.assertEqual(executed, [1])
        history = await self.service.get_events("tools")
        self.assertEqual((history[0].role, history[0].author), ("user", "user"))
        async with self.service._engine.connect() as connection:
            user_row = (await connection.execute(select(
                SessionEventRow.author, SessionEventRow.payload,
            ).where(SessionEventRow.seq == 1))).one()
        self.assertEqual((user_row.author, user_row.payload["author"]), ("user", "user"))
        self.assertEqual([event.content.result for event in history if event.role == "tool"],
                         [1, {"error": "cancelled"}])
        self.assertEqual(await self.service.get_round_status("tools"), "cancelled")

    async def test_runner_terminal_write_windows_recover_after_reopen(self):
        for terminal in ("completed", "cancelled", "failed"):
            with self.subTest(terminal=terminal):
                runner = Runner(Agent(name="assistant"), RunnerConfig(llm={"model": "test/model"}), self.service)
                set_status = self.service.set_round_status

                async def lose_terminal_status(session_id, status, **kwargs):
                    if status != "running":
                        raise OSError("terminal state not saved")
                    await set_status(session_id, status, **kwargs)

                async def response():
                    yield chunk(text="answer")
                    if terminal == "completed":
                        yield chunk(finish="stop")
                    elif terminal == "cancelled":
                        await asyncio.Future()
                    else:
                        raise RuntimeError("model failed")

                with patch.object(self.service, "set_round_status", side_effect=lose_terminal_status), patch(
                    "litellm.acompletion", return_value=response(),
                ):
                    stream = runner.run(terminal, "question")
                    await anext(stream)
                    if terminal == "cancelled":
                        runner.cancel(terminal)
                    if terminal == "failed":
                        with self.assertRaisesRegex(RuntimeError, "model failed") as failure:
                            await completed(stream)
                        self.assertTrue(any("terminal state not saved" in note
                                            for note in failure.exception.__notes__))
                    else:
                        with self.assertRaisesRegex(OSError, "terminal state not saved"):
                            await completed(stream)
                self.assertEqual(await self.service.get_round_status(terminal), "running")
                peer = self.new_service()
                async with peer.locked(terminal):
                    self.assertEqual(await peer.get_round_status(terminal), terminal)
                if terminal == "completed":
                    reopened = Runner(Agent(name="assistant"), runner.config, peer)
                    with patch("litellm.acompletion") as model:
                        self.assertEqual(await completed(reopened.run(terminal)), [])
                        model.assert_not_awaited()

    async def test_committed_final_event_with_lost_ack_cannot_continue_writing(self):
        execute = AsyncConnection.execute
        exit_transaction = AsyncTransaction.__aexit__
        lose_ack = set()

        async def mark_final_insert(connection, statement, *args, **kwargs):
            result = await execute(connection, statement, *args, **kwargs)
            if getattr(getattr(statement, "table", None), "name", None) == "session_events":
                parameters = args[0] if args else kwargs.get("parameters", [])
                for row in parameters:
                    payload = row["payload"]
                    if payload["role"] == "assistant" and not payload["partial"]:
                        lose_ack.add(connection)
            return result

        async def committed_but_ack_lost(transaction, error_type, error, traceback):
            result = await exit_transaction(transaction, error_type, error, traceback)
            if error_type is None and transaction.connection in lose_ack:
                lose_ack.remove(transaction.connection)
                raise OSError("commit acknowledgement lost")
            return result

        runner = Runner(Agent(name="assistant"), RunnerConfig(llm={"model": "test/model"}), self.service)
        delivered = []
        with patch.object(AsyncConnection, "execute", mark_final_insert), patch.object(
            AsyncTransaction, "__aexit__", committed_but_ack_lost,
        ), patch("litellm.acompletion", return_value=model_reply(text="committed answer")):
            with self.assertRaisesRegex(OSError, "commit acknowledgement lost") as failure:
                async for event in runner.run("main", "question"):
                    delivered.append(event)
            self.assertTrue(any("no longer valid" in note for note in failure.exception.__notes__))
        self.assertTrue(all(event.partial for event in delivered))
        self.assertEqual(await self.service.get_round_status("main"), "running")
        peer = self.new_service()
        reopened = Runner(Agent(name="assistant"), runner.config, peer)
        with patch("litellm.acompletion") as model:
            self.assertEqual(await completed(reopened.run("main")), [])
            model.assert_not_awaited()
        self.assertEqual(await peer.get_round_status("main"), "completed")
        self.assertEqual((await peer.get_events("main"))[-1].content.text, "committed answer")
