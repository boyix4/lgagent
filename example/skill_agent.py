"""Run from the project root: python example/skill_agent.py --workspace example/workspace."""

import argparse
import asyncio
from pathlib import Path

from lgagent import Agent, AssistantContent, Runner, RunnerConfig
from lgagent.utils.workspace import Workspace


async def main(directory: Path, config: RunnerConfig) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    workspace = Workspace(directory)
    examples = {
        "skills/report/SKILL.md": (
            "---\nname: report\ndescription: 生成 Markdown 报告时使用\n---\n"
            "先读取 references/format.md。写入 report.py，使用 bash 调用 python report.py。"
            "声明 report.py 为输入、report.md 为输出，最后说明生成了哪些文件。\n"
        ),
        "skills/report/references/format.md": "报告包含一级标题、UTC 生成时间和一段内容说明。\n",
    }
    for path, content in examples.items():
        if not (workspace.root / path).exists():
            workspace.write_file(path, content)
    agent = Agent(name="assistant", skills_dir="skills", instruction="用中文回复，按任务选择技能并使用工具。")
    async with Runner(agent, config=config, workspace=directory) as runner:
        async for event in runner.run("skill-demo", "请使用 report 技能生成一份演示报告。"):
            if event.partial and isinstance(event.content, AssistantContent) and event.content.text:
                print(event.content.text, end="", flush=True)
    print()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run a local skill and workspace example")
    parser.add_argument("--workspace", type=Path, default=Path("example/workspace"))
    parser.add_argument("--config", default="config.local.toml")
    arguments = parser.parse_args()
    asyncio.run(main(arguments.workspace, RunnerConfig.from_file(arguments.config)))
