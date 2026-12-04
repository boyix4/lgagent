"""Browse local MCP summaries, load selected definitions, then reuse them next turn."""

import asyncio
from pathlib import Path
import sys

from lgagent import Agent, AssistantContent, MCPTools, Runner, RunnerConfig


async def main() -> None:
    agent = Agent(
        name="mcp_demo",
        instruction="用中文回答，需要当前时间时使用 MCP 工具。",
        tools=[MCPTools(
            name="timestamp",
            description="查询当前 Unix 时间戳。",
            transport="stdio",
            command=sys.executable,
            args=(str(Path(__file__).with_name("mcp_server.py")),),
        )],
    )
    async with Runner(agent, config=RunnerConfig.from_file()) as runner:
        for question in ("现在的 Unix 时间戳是多少？", "再查询一次当前时间戳。"):
            print(f"用户 > {question}")
            async for event in runner.run("mcp-demo", question):
                if event.partial and isinstance(event.content, AssistantContent) and event.content.text:
                    print(event.content.text, end="", flush=True)
            print()


if __name__ == "__main__":
    asyncio.run(main())
