"""A small agent that uses a tool to get the current Unix timestamp."""

import asyncio
from time import time

from lgagent import Agent, Runner, RunnerConfig


def get_current_timestamp() -> float:
    """Return the current Unix timestamp in seconds."""
    return time()


async def main() -> None:
    agent = Agent(
        instruction=(
            "用用户使用的语言回答。需要当前时间或时间戳时，"
            "调用 get_current_timestamp 工具，并说明这是 Unix 秒级时间戳。"
        ),
        tools=[get_current_timestamp],
    )
    runner = Runner(agent, config=RunnerConfig.from_file())

    async for event in runner.run("timestamp-demo", "现在的 Unix 时间戳是多少？"):
        print(event.model_dump_json(exclude_defaults=True), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
