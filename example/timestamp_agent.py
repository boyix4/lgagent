"""A timestamp agent that persists its conversation in PostgreSQL."""

import asyncio
import os
from time import time

from lgagent import Agent, Runner, RunnerConfig
from lgagent.utils.session.postgres import PostgresSessionService


def get_current_timestamp() -> float:
    """Return the current Unix timestamp in seconds."""
    return time()


async def main() -> None:
    config = RunnerConfig.from_file()
    agent = Agent(
        name="timestamp_agent",
        description="Provide the current Unix timestamp in seconds.",
        instruction=(
            "用用户使用的语言回答。需要当前时间或时间戳时，"
            "调用 get_current_timestamp 工具，并说明这是 Unix 秒级时间戳。"
        ),
        tools=[get_current_timestamp],
    )
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        if config.database is None:
            raise ValueError("Configure [database].url in config.local.toml or set DATABASE_URL")
        database_url = config.database.url.get_secret_value()
    service = PostgresSessionService(database_url)
    try:
        async with Runner(agent, config=config, session_service=service) as runner:
            async for event in runner.run("timestamp-demo", "现在的 Unix 时间戳是多少？"):
                print(event.model_dump_json(exclude_defaults=True), flush=True)
    finally:
        await service.aclose()


if __name__ == "__main__":
    asyncio.run(main())
