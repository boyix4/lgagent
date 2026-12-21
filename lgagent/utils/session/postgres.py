from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from typing import Any, cast
from uuid import uuid4

from sqlalchemy import (
    BigInteger, DateTime, ForeignKey, Index, String, Text, cast as sql_cast,
    UniqueConstraint, func, insert, select, text, update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from ..context import SessionKey
from ..events import AgentEvent, AssistantContent, RoundStatus
from .base import BaseSessionService


class Base(DeclarativeBase):
    pass


class SessionRow(Base):
    __tablename__ = "sessions"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    parent_session_pk: Mapped[int | None] = mapped_column(ForeignKey("sessions.id"))
    author: Mapped[str | None] = mapped_column(Text)
    user_id: Mapped[str | None] = mapped_column(Text)
    session_id: Mapped[str] = mapped_column(Text)
    round_id: Mapped[str | None] = mapped_column(String(32))
    round_status: Mapped[str | None] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        UniqueConstraint("parent_session_pk", "author"),
        Index("uq_sessions_user", "user_id", "session_id", unique=True,
              postgresql_where=text("user_id IS NOT NULL")),
        Index("uq_sessions_anonymous", "session_id", unique=True,
              postgresql_where=text("user_id IS NULL")),
    )


class SessionEventRow(Base):
    __tablename__ = "session_events"

    session_pk: Mapped[int] = mapped_column(ForeignKey("sessions.id"), primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    author: Mapped[str] = mapped_column(Text)
    round_id: Mapped[str | None] = mapped_column(String(32))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class InboxRow(Base):
    __tablename__ = "session_inbox"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    session_pk: Mapped[int] = mapped_column(ForeignKey("sessions.id"))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        Index("ix_session_inbox_pending", "session_pk", "id",
              postgresql_where=text("consumed_at IS NULL")),
    )


@dataclass
class _Binding:
    key: tuple[str | None, str]
    session_pk: int
    connection: AsyncConnection
    valid: bool = True


class SessionBusyError(RuntimeError):
    """Another execution currently owns this user session."""


class PostgresSessionService(BaseSessionService):
    def __init__(
        self,
        database_url: str,
        *,
        pool_size: int = 5,
        max_overflow: int = 5,
        pool_timeout: float = 30,
    ) -> None:
        if pool_size <= 0 or max_overflow < 0:
            raise ValueError("pool_size must be positive and max_overflow must be non-negative")
        if not isfinite(pool_timeout) or pool_timeout <= 0:
            raise ValueError("pool_timeout must be finite and positive")
        self._engine = create_async_engine(
            database_url,
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_timeout=pool_timeout,
            connect_args={"timeout": pool_timeout, "server_settings": {"timezone": "UTC"}},
        )
        if self._engine.dialect.name != "postgresql" or self._engine.dialect.driver != "asyncpg":
            raise ValueError("Use a postgresql+asyncpg database URL")
        self._binding: ContextVar[_Binding | None] = ContextVar("postgres_session", default=None)
        self._closed = False

    async def initialize(self) -> None:
        """Create tables once during deployment, before starting workers."""
        self._check_open()
        async with self._engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    def _check_open(self) -> None:
        if self._closed:
            raise RuntimeError("The session service is closed")

    async def create_child(self, parent: SessionKey, author: str) -> SessionKey:
        user_id, session_id = parent
        child_id = uuid4().hex
        async with self._transaction(session_id, user_id) as (connection, parent_pk):
            if parent_pk is None:
                raise ValueError("Unknown parent session")
            await connection.execute(pg_insert(SessionRow).values(
                user_id=user_id, session_id=child_id, parent_session_pk=parent_pk, author=author,
            ).on_conflict_do_nothing(index_elements=["parent_session_pk", "author"]))
            child_id = (await connection.execute(select(SessionRow.session_id).where(
                SessionRow.parent_session_pk == parent_pk, SessionRow.author == author,
                SessionRow.user_id == user_id,
            ))).scalar_one()
        return user_id, child_id

    async def get_children(self, parent: SessionKey) -> dict[str, tuple[str, RoundStatus | None]]:
        async with self._transaction(parent[1], parent[0]) as (connection, pk):
            if pk is None:
                return {}
            rows = await connection.execute(select(
                SessionRow.author, SessionRow.session_id, SessionRow.round_status,
            ).where(SessionRow.parent_session_pk == pk, SessionRow.user_id == parent[0]))
            return {row.author: (row.session_id, row.round_status) for row in rows}

    async def enqueue(self, child: SessionKey, event: AgentEvent) -> None:
        # Use the child's connection even when the parent is waiting under its lock.
        async with self._transaction(child[1], child[0]) as (connection, pk):
            parent_pk = await connection.scalar(select(SessionRow.parent_session_pk).where(
                SessionRow.id == pk, SessionRow.author == event.author,
            ))
            if parent_pk is None or event.role != "assistant":
                raise ValueError("Invalid child report")
            await connection.execute(insert(InboxRow).values(
                session_pk=parent_pk, payload=event.model_dump(mode="json"),
            ))

    async def has_reports(self, key: SessionKey) -> bool:
        async with self._transaction(key[1], key[0]) as (connection, pk):
            return await connection.scalar(select(InboxRow.id).where(
                InboxRow.session_pk == pk, InboxRow.consumed_at.is_(None),
            ).limit(1)) is not None

    async def receive(self, key: SessionKey) -> AgentEvent | None:
        async with self._transaction(key[1], key[0], write=True) as (connection, pk):
            head = select(InboxRow.id).where(
                InboxRow.session_pk == pk, InboxRow.consumed_at.is_(None),
            ).order_by(InboxRow.id).limit(1)
            payload = await connection.scalar(update(InboxRow).where(
                InboxRow.id == head.scalar_subquery(), InboxRow.consumed_at.is_(None),
            ).values(consumed_at=func.clock_timestamp()).returning(InboxRow.payload))
            if payload is None:
                return None
            report = AgentEvent.model_validate(payload)
            await self._append(connection, pk, [payload])
            return report

    async def get_parent(self, key: SessionKey) -> SessionKey | None:
        user_id, session_id = key
        async with self._transaction(session_id, user_id) as (connection, pk):
            parent_pk = select(SessionRow.parent_session_pk).where(SessionRow.id == pk)
            parent_id = await connection.scalar(select(SessionRow.session_id).where(
                SessionRow.id == parent_pk.scalar_subquery(), SessionRow.user_id == user_id,
            ))
            return (user_id, parent_id) if parent_id is not None else None

    @asynccontextmanager
    async def locked(
        self, session_id: str, *, user_id: str | None = None,
    ) -> AsyncIterator[None]:
        self._check_open()
        key = self._validate_identity(session_id, user_id)
        current = self._binding.get()
        if current is not None and current.key == key:
            if not current.valid or current.connection.invalidated or current.connection.closed:
                raise RuntimeError("The session's locked connection is no longer valid")
            yield
            return

        async with self._engine.connect() as connection:
            # Commit creation before taking the execution lock. Otherwise a competing
            # creator could hold a row lock needed by the current execution.
            try:
                async with connection.begin():
                    await connection.execute(pg_insert(SessionRow).values(
                        user_id=user_id, session_id=session_id,
                    ).on_conflict_do_nothing())
                    session_pk = (await connection.execute(select(SessionRow.id).where(
                        SessionRow.user_id == user_id, SessionRow.session_id == session_id,
                    ))).scalar_one()
                async with connection.begin():
                    acquired = (await connection.execute(select(
                        func.pg_try_advisory_lock(sql_cast(session_pk, BigInteger)),
                    ))).scalar_one()
            except BaseException:
                # A failed commit may still have acquired the connection-level lock.
                await connection.invalidate()
                raise
            if not acquired:
                raise SessionBusyError(f"Session {session_id!r} is busy")

            binding = _Binding(key, session_pk, connection)
            token = self._binding.set(binding)
            try:
                await self._recover_running(session_id, user_id)
                yield
            finally:
                binding.valid = False
                self._binding.reset(token)
                if not connection.invalidated:
                    try:
                        if connection.in_transaction():
                            await connection.rollback()
                        async with connection.begin():
                            released = (await connection.execute(select(
                                func.pg_advisory_unlock(sql_cast(session_pk, BigInteger)),
                            ))).scalar_one()
                            if not released:
                                raise RuntimeError("The session execution lock was lost")
                    except BaseException:
                        # Never return a possibly locked physical connection to the pool.
                        await connection.invalidate()
                        raise

    @asynccontextmanager
    async def _transaction(
        self, session_id: str, user_id: str | None, *, write: bool = False,
    ) -> AsyncIterator[tuple[AsyncConnection, int | None]]:
        self._check_open()
        key = self._validate_identity(session_id, user_id)
        binding = self._binding.get()
        if binding is not None and binding.key == key:
            connection = binding.connection
            if not binding.valid or connection.closed or connection.invalidated:
                raise RuntimeError("The session's locked connection is no longer valid")
            try:
                async with connection.begin():
                    yield connection, binding.session_pk
            except BaseException:
                # Even a later finally block must not reconnect and continue this round.
                binding.valid = False
                await connection.invalidate()
                raise
        elif write:
            async with self.locked(session_id, user_id=user_id):
                async with self._transaction(session_id, user_id, write=True) as transaction:
                    yield transaction
        else:
            # Lookup and inbox operations do not need the target execution lock.
            async with self._engine.connect() as connection:
                async with connection.begin():
                    session_pk = (await connection.execute(select(SessionRow.id).where(
                        SessionRow.user_id == user_id, SessionRow.session_id == session_id,
                    ))).scalar_one_or_none()
                    yield connection, session_pk

    async def get_events(
        self, session_id: str, *, user_id: str | None = None,
    ) -> list[AgentEvent]:
        async with self._transaction(session_id, user_id) as (connection, session_pk):
            payloads = (await connection.execute(select(SessionEventRow.payload).where(
                SessionEventRow.session_pk == session_pk,
            ).order_by(SessionEventRow.seq))).scalars().all()
            return [AgentEvent.model_validate(payload) for payload in payloads]

    async def get_round_status(
        self, session_id: str, *, user_id: str | None = None,
    ) -> RoundStatus | None:
        async with self._transaction(session_id, user_id) as (connection, session_pk):
            status = (await connection.execute(select(SessionRow.round_status).where(
                SessionRow.id == session_pk,
            ))).scalar_one_or_none()
            return cast(RoundStatus | None, status)

    async def append_events(
        self, session_id: str, events: Iterable[AgentEvent], *, user_id: str | None = None,
    ) -> None:
        payloads = [event.model_dump(mode="json") for event in events]
        async with self._transaction(session_id, user_id, write=True) as (connection, session_pk):
            await self._append(connection, session_pk, payloads)

    @staticmethod
    async def _append(
        connection: AsyncConnection, session_pk: int, payloads: list[dict[str, Any]],
    ) -> None:
        if not payloads:
            return
        last_seq = (await connection.execute(select(func.coalesce(func.max(
            SessionEventRow.seq,
        ), 0)).where(SessionEventRow.session_pk == session_pk))).scalar_one()
        await connection.execute(insert(SessionEventRow), [
            {"session_pk": session_pk, "seq": last_seq + index,
             "author": payload["author"], "round_id": payload["round_id"], "payload": payload}
            for index, payload in enumerate(payloads, start=1)
        ])
        await connection.execute(update(SessionRow).where(SessionRow.id == session_pk).values(
            updated_at=func.clock_timestamp(),
        ))

    async def set_round_status(
        self, session_id: str, round_status: RoundStatus, *,
        user_id: str | None = None, round_id: str | None = None, author: str | None = None,
    ) -> None:
        values: dict[str, Any] = {"round_status": round_status, "updated_at": func.clock_timestamp()}
        if round_id is not None:
            values["round_id"] = round_id
        async with self._transaction(session_id, user_id, write=True) as (connection, session_pk):
            statement = update(SessionRow).where(SessionRow.id == session_pk)
            if author is not None:
                statement = statement.where(
                    SessionRow.parent_session_pk.is_(None) | (SessionRow.author == author),
                )
                values["author"] = author
            result = await connection.execute(statement.values(**values))
            if not result.rowcount:
                raise ValueError("Child session belongs to another author")

    async def _recover_running(self, session_id: str, user_id: str | None) -> None:
        async with self._transaction(session_id, user_id) as (connection, session_pk):
            row = (await connection.execute(select(SessionRow.round_status, SessionRow.round_id).where(
                SessionRow.id == session_pk,
            ))).one()
            if row.round_status != "running":
                return
            status: RoundStatus = "failed"
            payload = None
            if row.round_id is not None:
                payload = (await connection.execute(select(SessionEventRow.payload).where(
                    SessionEventRow.session_pk == session_pk,
                    SessionEventRow.round_id == row.round_id,
                ).order_by(SessionEventRow.seq.desc()).limit(1))).scalar_one_or_none()
            if payload is not None:
                event = AgentEvent.model_validate(payload)
                if isinstance(event.content, AssistantContent):
                    if event.partial and event.status is not None:
                        status = event.status
                    elif not event.partial and not event.content.tool_call:
                        status = "completed"
            await connection.execute(update(SessionRow).where(SessionRow.id == session_pk).values(
                round_status=status, updated_at=func.clock_timestamp(),
            ))

    async def aclose(self) -> None:
        self._closed = True
        await self._engine.dispose()
