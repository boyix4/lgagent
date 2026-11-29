import argparse
import sys

from .agent import Agent
from .runner import Runner
from .utils import AssistantContent, RunnerConfig


def add_numbers(a: int, b: int) -> int:
    """Add two integers and return the sum."""
    return a + b


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a local LangGraph agent chat")
    parser.add_argument("--config", default="config.local.toml")
    parser.add_argument("--user-id", help="User identifier for the local chat session")
    args = parser.parse_args()
    if args.user_id is not None and not args.user_id.strip():
        parser.error("--user-id must be non-empty")

    try:
        config = RunnerConfig.from_file(args.config)
    except FileNotFoundError:
        parser.error(f"找不到配置文件 {args.config}，请参考 config.example.toml")
    except (OSError, ValueError) as error:
        parser.error(str(error))

    runner = Runner(
        Agent(instruction="用用户使用的语言回复，需要计算两个整数之和时请调用工具。", tools=[add_numbers]),
        config,
    )
    print("输入 /exit 退出。请求失败后可输入 /retry 继续本轮。")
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
        try:
            events = runner.run(
                "cli", None if message == "/retry" else message, user_id=args.user_id,
            )
        except Exception as error:
            print(f"执行失败 ({type(error).__name__})。可输入 /retry 重试。", file=sys.stderr)
            continue
        if events:
            content = events[-1].content
            if isinstance(content, AssistantContent) and content.text:
                print(f"Agent > {content.text}")


if __name__ == "__main__":
    main()
