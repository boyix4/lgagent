"""Run from the project root with python -m example.remote_sandbox_agent."""

import asyncio
from pathlib import Path
from tempfile import mkdtemp

from lgagent import Agent, AssistantContent, Runner, RunnerConfig, ToolContent
from lgagent.utils.session.postgres import PostgresSessionService


async def main() -> None:
    """
    配置文件中配置：
    [sandbox]
    allow_host_execution = true
    不加入[sandbox.remote]配置
    allow_host_execution=true时会使用本地bash来跑，可通过bash_path配置指定bash路径
    如果想使用本地沙箱环境，设置allow_host_execution=false，如果在windows环境中，请在wsl中启动脚本
    """
    config = RunnerConfig.from_file()
    database_url = config.database.url.get_secret_value()
    session = PostgresSessionService(database_url)

    workspace_root = Path("example/workspace")
    workspace_root.mkdir(parents=True, exist_ok=True)
    workspace = Path(mkdtemp(prefix="sandbox-", dir=workspace_root))
    (workspace / "report.py").write_text(
        'from pathlib import Path\nPath("report.md").write_text("# OpenSandbox demo\\n")\n',
        encoding="utf-8",
    )

    agent = Agent(name="sandbox_agent")
    prompt = (
        '先调用 bash，参数为 {"command":"python report.py","inputs":["report.py"],'
        '"outputs":["report.md"]}。成功后调用 read_file 读取 report.md，并报告结果。'
    )
    try:
        async with Runner(agent, config=config, session_service=session, workspace=workspace) as runner:
            async for event in runner.run("sandbox-bubblewrap-demo", prompt):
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
