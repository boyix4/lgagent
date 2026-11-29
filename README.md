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

随后在项目根目录运行 `python -m lgagent`。程序默认从当前工作目录的 `config.local.toml` 读取配置。若配置文件放在其他位置，可运行 `python -m lgagent --config 路径\到\配置文件.toml` 指定文件。可用 `python -m lgagent --user-id alice` 为本次对话指定用户标识。

## 三层结构

| 层 | 入口 | 职责 |
| --- | --- | --- |
| Runner | `lgagent/runner/` | 接收 Agent、配置和用户消息。用 `session_service` 按 `user_id` 和 `session_id` 保存事件，完成一个节点后即保存该节点产出的事件。 |
| Agent | `lgagent/agent/` | 保存 instruction 和注册的同步 Python 函数。根据函数签名、类型注解和文档字符串生成工具定义。工具接受关键字参数并返回可序列化为 JSON 的值。 |
| Loop | `lgagent/loop/` | LangGraph 入口按最新事件分流。`user` 或 `tool` 进入 LLM，带 `tool_call` 的 `assistant` 进入工具节点。工具节点始终回到 LLM。LLM 未发出工具调用时结束本轮。 |

公共事件、配置与内存 session service 位于 `lgagent/utils/`。

## 事件规范

`AgentEvent` 包含 `role` 和 `content`，两者必须匹配。可以用 `model_dump_json()` 序列化事件，或用 `AgentEvent.model_validate_json()` 读回。

| `role` | `content` 类型 | 字段 |
| --- | --- | --- |
| `user` | `UserContent` | `text` |
| `tool` | `ToolContent` | `tool_call_id`、`name`、`arguments`、`result` |
| `assistant` | `AssistantContent` | `text` 保存模型返回的原始文本，`think` 保存推理内容，`tool_call` 保存工具调用。同一条事件可以同时包含三者。 |

同一条 `tool_call` 事件可以包含多个函数调用。每个工具结果使用对应的 `tool_call_id`。函数出错、工具未注册或参数无效时，结果为 `{"error": "..."}`，LLM 可以据此继续。本地内存会话随进程退出而丢失。

## 自定义 Agent

`example/timestamp_agent.py` 展示如何注册获取当前 Unix 秒级时间戳的工具。准备好根目录的 `config.local.toml` 后，在项目根目录运行：

```powershell
python example/timestamp_agent.py
```

下面的代码展示如何注册普通 Python 函数作为 Agent 工具：

```python
from lgagent import Agent, Runner, RunnerConfig


def multiply(a: int, b: int) -> int:
    """Multiply two integers."""
    return a * b


agent = Agent(instruction="用中文回答，乘法请使用工具。", tools=[multiply])
runner = Runner(agent, config=RunnerConfig.from_file())

for event in runner.run("demo", "帮我计算 7 乘以 6", user_id="alice"):
    print(event.model_dump_json())
```

`run()` 返回本轮新生成的 assistant 和 tool 事件。续聊、重试和查询历史时，使用相同的 `session_id` 和 `user_id`。例如，调用 `runner.run("demo", user_id="alice")` 从最后一条已保存的事件继续，调用 `runner.session_service.get_events("demo", user_id="alice")` 查看完整历史。省略 `user_id` 时，仍可用原有调用方式访问未指定用户的会话。

运行 `python -m unittest discover -s tests -v`，测试使用 LangGraph 和模拟的模型响应，无需 API key。
