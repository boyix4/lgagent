"""Run from the project root with python -m example.remote_sandbox_agent."""

import asyncio
from pathlib import Path
from tempfile import mkdtemp

from lgagent import Agent, AssistantContent, Runner, RunnerConfig, ToolContent
from lgagent.utils.session.postgres import PostgresSessionService


async def main() -> None:
    config = RunnerConfig.from_file()
    database_url = config.database.url.get_secret_value()
    session = PostgresSessionService(database_url)
    if config.sandbox.remote is None:
        raise SystemExit("请在 config.local.toml 中添加 [sandbox.remote]。")

    workspace_root = Path("example/workspace")
    workspace_root.mkdir(parents=True, exist_ok=True)
    workspace = Path(mkdtemp(prefix="remote-sandbox-", dir=workspace_root))
    (workspace / "report.py").write_text(
        'from pathlib import Path\nPath("report.md").write_text("# OpenSandbox demo\\n")\n',
        encoding="utf-8",
    )

    agent = Agent(name="remote_sandbox_agent")
    prompt = (
        '先调用 bash，参数为 {"command":"python report.py","inputs":["report.py"],'
        '"outputs":["report.md"]}。成功后调用 read_file 读取 report.md，并报告结果。'
    )
    try:
        async with Runner(agent, config=config, session_service=session, workspace=workspace) as runner:
            async for event in runner.run("remote-sandbox-demo", prompt):
                if event.partial:
                    continue
                content = event.content
                if isinstance(content, ToolContent) and content.name == "bash":
                    print(content.result)
                elif isinstance(content, AssistantContent) and content.text and not content.tool_call:
                    print(content.text)
    finally:
        await session.aclose()

    report = workspace / "report.md"
    if not report.is_file():
        raise SystemExit("没有收到 report.md，请查看上面的 Bash 工具输出。")
    print(f"本地产物 {report.resolve()}")


if __name__ == "__main__":
    asyncio.run(main())
