import argparse
import asyncio
from pathlib import Path
import signal
import sys

from lgagent.agent import Agent
from lgagent.runner import Runner
from lgagent.utils import AssistantContent, RunnerConfig, ToolContent


def add_numbers(a: int, b: int) -> int:
    """Add two integers and return the sum."""
    return a + b


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a local LangGraph agent chat")
    parser.add_argument("--config", default="config.local.toml")
    parser.add_argument("--workspace", type=Path, help="Existing directory for the file and Bash tools")
    parser.add_argument("--user-id", help="User identifier for the local chat session")
    args = parser.parse_args()
    if args.user_id is not None and not args.user_id.strip():
        parser.error("--user-id must be non-empty")
    if args.workspace is not None and not args.workspace.is_dir():
        parser.error("--workspace must be an existing directory")

    try:
        config = RunnerConfig.from_file(args.config)
    except FileNotFoundError:
        parser.error(f"找不到配置文件 {args.config}，请参考 config.example.toml")
    except (OSError, ValueError) as error:
        parser.error(str(error))

    runner = Runner(
        Agent(
            name="assistant",
            description="Answer questions and add two integers using the arithmetic tool.",
            instruction="用用户使用的语言回复，需要计算两个整数之和时请调用工具。",
            tools=[add_numbers],
        ),
        config, workspace=args.workspace,
    )
    with asyncio.Runner() as runtime:
        try:
            runtime.run(_chat(runner, args.user_id))
        finally:
            runtime.run(runner.aclose())


async def _chat(runner: Runner, user_id: str | None) -> None:
    loop = asyncio.get_running_loop()
    print("生成时按 Ctrl+C 停止本轮。输入 /exit 退出，失败后可输入 /retry。")
    while True:
        try:
            message = input("你 > ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if message == "/exit":
            return
        if not message:
            continue

        def interrupt(*_):
            target = runner.current_round("cli", user_id=user_id)
            if target is not None:
                loop.call_soon_threadsafe(lambda: runner.cancel(
                    "cli", user_id=user_id, round_id=target,
                ))

        previous_handler = signal.signal(signal.SIGINT, interrupt)
        line_open = False
        failure = None
        try:
            async for event in runner.run(
                "cli", None if message == "/retry" else message, user_id=user_id,
            ):
                if isinstance(event.content, ToolContent) and event.content.name == "bash":
                    result = event.content.result
                    if isinstance(result, dict) and result.get("backend") == "host":
                        if line_open:
                            print()
                            line_open = False
                        print("Bash 已在宿主机执行（无沙箱）。")
                if not isinstance(event.content, AssistantContent):
                    continue
                if event.partial and event.content.text:
                    prefix = "" if line_open else "Agent > "
                    print(prefix + event.content.text, end="", flush=True)
                    line_open = True
                elif not event.partial and line_open:
                    print()
                    line_open = False
        except Exception as error:
            failure = error
        finally:
            signal.signal(signal.SIGINT, previous_handler)
            if line_open:
                print()
        if failure is not None:
            print(f"执行失败 ({type(failure).__name__})。可输入 /retry 重试。", file=sys.stderr)
        elif await runner.session_service.get_round_status("cli", user_id=user_id) == "cancelled":
            print("已停止本轮。")


if __name__ == "__main__":
    main()
