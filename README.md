# LGAgent

LGAgent 使用 LangGraph 执行多轮对话和本地函数调用，并通过 LiteLLM 接入不同厂商的模型。

## 本地运行

需要 Python 3.11 或更新版本。在项目根目录运行以下 PowerShell 命令。

```powershell
python -m pip install -e .
Copy-Item config.example.toml config.local.toml
```

在项目根目录的 `config.local.toml` 中，把 API key 填进 `[llm]` 下的 `api_key`。`model` 使用 LiteLLM 的 `厂商/模型` 格式，例如 `openai/gpt-6-luna`、`deepseek/deepseek-flash` 或 `gemini/gemini-flash-latest`。各厂商的模型 ID 和认证方式见 [LiteLLM 厂商列表](https://docs.litellm.ai/docs/providers)。

```toml
[llm]
model = "gemini/gemini-flash-latest"
api_key = "你的 Gemini API key"
timeout_seconds = 60
json_mode = false
```

省略 `api_key` 时，LiteLLM 按厂商查找凭据，例如 Gemini 的 `GEMINI_API_KEY` 环境变量。使用自定义服务时，可用 `api_base` 指定接口地址。`json_mode` 默认为 `false`。设为 `true` 时，程序通过接口请求 JSON 输出，并将返回的 JSON 原文存入 `text`。注册工具时，请选择支持函数调用的模型。

厂商特有的参数可以放在 `[llm.completion_options]`，例如下面的 DeepSeek 非思考模式配置。

```toml
[llm]
model = "deepseek/deepseek-flash"
api_key = "你的 DeepSeek API key"
api_base = "https://api.deepseek.com"

[llm.completion_options]
extra_body = { thinking = { type = "disabled" } }
```

随后在项目根目录运行 `python -m lgagent`。程序默认从当前工作目录的 `config.local.toml` 读取配置。若配置文件放在其他位置，可运行 `python -m lgagent --config 路径\到\配置文件.toml` 指定文件。可用 `python -m lgagent --user-id alice` 为本次对话指定用户标识。终端随生成进度显示文本，按 Ctrl+C 停止本轮，失败后可输入 `/retry`。

## 三层结构

| 层 | 入口 | 职责 |
| --- | --- | --- |
| Runner | `lgagent/runner/` | 接收 Agent、配置和用户消息。异步交付事件，按 `user_id` 和 `session_id` 保存完整事件及中断前交付的内容。 |
| Agent | `lgagent/agent/` | 保存 instruction 和注册的同步 Python 函数。根据函数签名、类型注解和文档字符串生成工具定义。工具接受关键字参数并返回可序列化为 JSON 的值。 |
| Loop | `lgagent/loop/` | LangGraph 根据会话事件决定是否调用模型或继续未执行的工具。模型节点聚合增量，工具节点逐条返回结果。 |

公共事件、配置与内存 session service 位于 `lgagent/utils/`。

## 事件规范

`AgentEvent` 包含 `role` 和 `content`，两者必须匹配。可以用 `model_dump_json()` 序列化事件，或用 `AgentEvent.model_validate_json()` 读回。

| `role` | `content` 类型 | 字段 |
| --- | --- | --- |
| `user` | `UserContent` | `text` |
| `tool` | `ToolContent` | `tool_call_id`、`name`、`arguments`、`result` |
| `assistant` | `AssistantContent` | `text` 保存模型返回的原始文本，`think` 保存推理内容，`tool_call` 保存工具调用。同一条事件可以同时包含三者。 |

同一条 `tool_call` 事件可以包含多个函数调用。每个工具结果使用对应的 `tool_call_id`。函数出错、工具未注册或参数无效时，结果为 `{"error": "..."}`，LLM 可以据此继续。本地内存会话随进程退出而丢失。

助手增量带有 `partial=True`，按流中的顺序交付。增量中的工具调用有 `index`，用于拼接同一次模型响应中交错到达的调用片段。完整助手事件和工具结果在保存后以 `partial=False` 交付。取消或断流时，会话用一条 `partial=True` 的助手事件保存当前响应全部交付的内容，并记录 `round_id` 和 `status`。同一次执行产生的助手增量、完整助手消息和工具结果使用相同 `round_id`，显式重试会生成新的标识。后续模型请求按助手角色回放其中的文本。

## 自定义 Agent

`example/timestamp_agent.py` 展示如何注册获取当前 Unix 秒级时间戳的工具。准备好根目录的 `config.local.toml` 后，在项目根目录运行：

```powershell
python example/timestamp_agent.py
```

下面的代码展示如何注册普通 Python 函数作为 Agent 工具：

```python
import asyncio

from lgagent import Agent, AssistantContent, Runner, RunnerConfig


def multiply(a: int, b: int) -> int:
    """Multiply two integers."""
    return a * b


async def main():
    agent = Agent(instruction="用中文回答，乘法请使用工具。", tools=[multiply])
    runner = Runner(agent, config=RunnerConfig.from_file())

    async for event in runner.run("demo", "帮我计算 7 乘以 6", user_id="alice"):
        if event.partial and isinstance(event.content, AssistantContent) and event.content.text:
            print(event.content.text, end="", flush=True)
    print()


asyncio.run(main())
```

界面的停止按钮或其他 asyncio 任务可调用 `runner.cancel("demo", user_id="alice")` 请求停止该会话的当前运行。请求停止后继续消费事件，缓冲中的内容仍会返回。事件流结束时，loop 已停止，中断内容和轮次状态已保存。可通过 `runner.session_service.get_round_status("demo", user_id="alice")` 查询状态。执行失败时，事件流先交付剩余片段，完成保存后抛出异常。

续聊、重试和查询历史时，使用相同的 `session_id` 和 `user_id`。省略 `message` 可重试失败的轮次，取消后的轮次从新消息开始。用 `runner.session_service.get_events("demo", user_id="alice")` 查看已保存的历史。

运行 `python -m unittest discover -s tests -v`，测试使用 LangGraph 和模拟的模型响应，无需 API key。
