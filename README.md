# LGAgent

LGAgent 使用 LangGraph 执行多轮对话、本地函数和 MCP 工具调用，并通过 LiteLLM 接入不同厂商的模型。Agent 按需浏览 MCP 工具概述，再加载选中工具的详细定义，详情随对话历史传递。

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
| Agent | `lgagent/agent/` | 保存 name、description、instruction、同步 Python 函数、Tool 对象和 MCP Server 配置。普通函数根据签名、类型注解和文档字符串生成定义，接受关键字参数；Tool 对象可以提供自定义异步入口。工具返回可序列化为 JSON 的值。 |
| Loop | `lgagent/loop/` | LangGraph 根据会话事件调用模型和执行新生成的工具请求。模型节点聚合增量，工具节点逐条返回结果。 |

公共事件、配置与会话服务位于 `lgagent/utils/`。工具接入代码集中在 `lgagent/tool/`，其中 MCP 配置与运行时位于 `lgagent/tool/mcp.py`。

`Tool` 将工具定义与异步执行入口放在一起，可通过 `from lgagent import Tool` 导入。Runner 初始化时合并 Agent 的本地工具、MCP 入口和工作目录工具，统一检查名称冲突；Loop 按名称查找并调用，不判断工具来源。同步函数通过线程执行，脚本和 MCP 使用各自的异步入口；需要在结果保存后更新状态的工具可注册 `after_publish` 回调。工具绑定属于各自的 Runner，共享 Agent 不会混用工作目录。

每轮运行的取消信号、会话标识和事件发布函数统一放在 `utils/context.py` 的 `RunContext` 中，由 Runner 创建，模型节点和工具入口共享。普通函数的适配器用 `_context` 表明它无需使用这些运行信息，用户函数只接收模型传入的业务参数。

## 工作目录与工具

通过 `Runner(agent, config=config, workspace="D:/agent-workspace")` 或 `python -m lgagent --workspace D:/agent-workspace` 指定一个已存在的任务目录。Runner 固定工作目录的实际路径。配置工作目录后提供文件工具和 Bash。需要让不同会话使用独立文件范围时，为它们分配独立 Runner 和目录。

`runner.tool_schemas` 返回发送给模型的完整工具定义快照，Agent 本身的工具配置不被修改。工作目录配置后固定启用五个工具，与是否配置 skills_dir、目录是否为空无关。

内置文件工具采用工作区相对路径，每次检查目标和父目录，拒绝越界、绝对路径和符号链接。Windows 还拒绝特殊设备路径和 reparse point，例如 junction。Linux 按原生文件名规则处理冒号和反斜杠等字符。技能文件也采用这些规则。

- `list_directory(path=".", offset=0, limit=100)`：按名称浏览直接条目，不跟随链接。
- `read_file(path, offset=0, limit=200, expected_version=None)`：UTF-8 文本读取，offset 为从 0 开始的行号，返回 `version`。按 `next_offset` 续读时携带 `expected_version=version`，可检测分页期间的文件变化。
- `write_file(path, content, overwrite=False, expected_version=None)`：创建父目录并写入文本；覆盖已有文件需设置 `overwrite=True` 并携带之前读取的 `version`。
- `edit_file(path, old_text, new_text, expected_version=version)`：要求版本一致，原片段非空且恰好出现一次才修改。
- `bash(command, inputs=[], outputs=[])` 从工作区运行 Bash 命令。远端执行使用输入和产物列表来传输文件。

目录或文件每页最多请求 1000 条/行，文本单次返回最多 64 KiB。跳过的行同样接受文本与单行大小检查。写入内容、全文编辑的原文件及结果默认最多 1 MiB，通过 `[files].max_file_bytes` 调整；分页读取不受这一全文大小限制。写入和修改返回路径、字节数及新版本，不重复回传全文。

`version` 根据文件身份、大小和纳秒级修改时间生成，POSIX 还包括状态变更时间；它是元数据标记，不是内容哈希。版本不符返回 `file_changed`，应重新读取并根据当前内容决定修改；覆盖已有文件未提供版本返回 `file_not_read`。同一进程内的 Workspace 实例按文件共享锁，覆盖使用同目录临时文件再替换，并在替换前复核版本。外部编辑器不受这把锁约束，最后一次校验与替换之间仍有竞争窗口，这不是操作系统级文件事务。

### Bash 执行后端

Bash 在首次实际调用时选择执行后端。聊天和文件操作可以独立使用。返回值包含 `backend`、退出码、stdout、stderr、状态和截断标记。每次调用启动新的 shell。默认命令超时 60 秒，两个输出流合计最多保留 64 KiB，可通过 `[bash]` 调整。终止调用时保留已捕获输出并回收受管理的进程或请求销毁远端沙箱。命令发送后无法确认结果时返回 `execution_outcome_unknown`，并将原调用保留在历史中。

| 条件 | 执行方式 |
| --- | --- |
| 配置 `[sandbox.remote]` | 调用 OpenSandbox，执行失败时保留这个后端的结果。 |
| 未配置远端，Linux 或 WSL2 内的 Bubblewrap 预检通过 | 启动断网的进程沙箱，开放已选工作区和只读的系统运行时。需要 `bwrap`、`libseccomp.so.2` 和允许创建用户命名空间的系统。在 WSL2 中从 Linux 环境启动 LGAgent。 |
| 没有可用沙箱，可信配置设置 `allow_host_execution = true` | 以当前账户权限运行宿主 Bash。原生 Windows 可安装 Git Bash，或通过 `[sandbox].bash_path` 指定可信的 Bash 绝对路径。 |
| 没有可用沙箱或宿主授权 | Bash 返回 `sandbox_unavailable`，文件和聊天工具继续可用。 |

本地命令使用工作区内的文件。将任务文件放在工作区，运行配置和密钥放在工作区外。宿主执行可以访问当前账户有权访问的文件和服务。宿主执行默认关闭。Python 和其他工具按执行环境中的 PATH 查找。

#### OpenSandbox 单机 Docker

通过 `python -m pip install -e ".[sandbox]"` 安装客户端。用 [OpenSandbox 快速入门](https://github.com/opensandbox-group/OpenSandbox/blob/main/docs/getting-started/index.md) 的 Docker 示例配置启动服务，启用管理 API 密钥与以下运行时选项。 [OpenSandbox 服务配置](https://github.com/opensandbox-group/OpenSandbox/blob/main/server/configuration.md)

- `[runtime]` 使用 `type = "docker"` 和 `execd_run_as_init = true`。
- `[docker]` 使用桥接网络，保持 `no_new_privileges = true`，并将 `EXECD_INIT_AUTH = "true"` 加入 `sandbox_env`。LGAgent 为每个沙箱创建单独的执行端点令牌，并在提交命令前检查初始化鉴权。
- `[egress]` 配置与服务版本匹配的镜像，使用 `mode = "dns+nft"` 执行出站规则。
- 从 LGAgent 所在机器应能访问管理 API 及服务返回的执行端点。单机直连端点应在受控网络内发布。使用 HTTPS 时，管理 API 和执行端点均须提供 HTTPS。

使用包含 Bash、Python 和常用 Linux 文件工具的可信镜像。服务需要支持原生 argv 执行、进程 UID 和命令超时。

```toml
[sandbox.remote]
url = "http://sandbox.internal:8080"
image = "python:3.12-slim"
# api_key = "你的 OpenSandbox 服务密钥"
```

每次远端调用创建一个临时沙箱。远端 Bash 使用非特权用户，默认阻止对外网络访问。调用结束后销毁沙箱，失联时由有效期回收。只有声明的普通文件参与传输，输入和输出分别合计受 `[files].max_file_bytes` 限制。命令成功后回传指定产物，遇到本地版本变化时报告冲突并保留现有文件。

```text
bash("python report.py", inputs=["report.py", "data.csv"], outputs=["report.md"])
```

命令退出后可通过 `read_file("report.md")` 读取回传的 Markdown。二进制产物也可通过工作区保存，后续命令可将它们声明为输入。

## Skill 目录与渐进式加载

通过 `Agent(name="assistant", skills_dir="skills")` 指定技能目录，并为 Runner 设置 workspace。skills_dir 支持相对路径和绝对路径；相对路径基于 workspace，绝对路径同样必须位于工作目录内。初始化会先校验目录，再扫描直接子目录中的 SKILL.md；仅配置 skills_dir 而没有 workspace 会报错。

```text
workspace/
  skills/report/SKILL.md
  skills/report/references/forms.md
  skills/report/scripts/build.py
```

SKILL.md 使用 YAML 头和 Markdown 正文：

```markdown
---
name: report
description: 生成报告时使用
---
按任务需要读取 references/forms.md，再生成报告。
```

名称需匹配目录名，使用小写字母、数字与连字符；描述不能为空。无效 YAML、重复键或无效元数据会报告具体文件错误；缺少 SKILL.md 的普通子目录忽略。

system 只加入固定排序的 name、description、工作目录相对的入口 path 和使用规则。模型通过 read_file 读取原始说明，分页时按 next_offset 续读；引用相对于 SKILL.md 所在目录定位。正文、引用和脚本输出都作为普通工具结果进入历史，加载不会改变 system 或工具清单。

技能目录没有额外的写权限开关，可直接用通用文件工具编写技能。已有 Runner 的概要保持不变，显式重读取得当前文件；新技能与概要变更在新 Runner 初始化后生效。普通文件和新写入的 Python 脚本可在当前 Runner 内立即使用。

配置好项目根目录的 config.local.toml 后，可运行完整示例：

```powershell
python example/skill_agent.py --workspace example/workspace
```

示例补充工作目录中缺少的演示技能文件。模型读取说明、编写 Python，然后通过可用的 Bash 后端生成 `report.md`。运行需要支持工具调用的模型。也可用绝对路径设置 `Agent.skills_dir`，Runner 会检查该目录位于工作区内。

## MCP 工具与渐进式发现

安装可选依赖后，将一个或多个 `MCPTools` 与本地函数一起传入 `Agent.tools`：

```powershell
python -m pip install -e ".[mcp]"
```

```python
from lgagent import Agent, MCPTools, Runner, RunnerConfig

agent = Agent(
    name="assistant",
    tools=[MCPTools(
        name="docs",
        description="搜索和读取团队文档。",
        transport="streamable_http",
        url="https://docs-mcp.example.com/mcp",
        discovery_limit=20,
    )],
)

async def main():
    async with Runner(agent, config=RunnerConfig.from_file()) as runner:
        async for event in runner.run("demo", "查询项目文档", user_id="alice"):
            print(event.model_dump_json())
```

`MCPTools` 构造时只校验配置。HTTP 使用 `url` 和可选 `headers`；本地 stdio 使用 `command`、`args` 和可选 `env`、`cwd`。这些连接配置仅供运行时使用。`name` 在 Agent 内唯一，`description` 用作初始能力简介。`timeout_seconds` 默认 30 秒，`catalog_ttl_seconds` 默认 300 秒，`discovery_limit` 默认 20，仅限制工具概述的每页数量。

模型 API 始终接收本地函数及三个固定 MCP 入口：

- `discover_mcp_tools(server, query="", limit=20, offset=0)`：按名称、描述匹配工具，只返回 `name`、`description` 概述，不含输入、输出 Schema；没有描述时返回空字符串。空查询按名称浏览，`offset` 为从 0 开始的结果位置，实际每页数量受该 Server 的 `discovery_limit` 限制。
- `load_mcp_tools(server, tools)`：按原始工具名列表精确读取完整定义，返回 `name`、可选 `description`、`inputSchema` 和可选 `outputSchema`。一次返回全部选中工具，不接受 `limit`、`offset`，不返回 `has_more`、`next_offset`，也不受 `discovery_limit` 截断。
- `call_mcp_tool(server, tool, arguments)`：使用 Server 原始工具名执行当前会话已加载详情的工具，并在运行时校验参数。

Agent 首次使用一个 Server 时，先获取工具概述并选择当前任务需要的工具，再调用 `load_mcp_tools` 加载详情，最后按 `inputSchema` 构造参数执行。例如选中搜索和读取工具后，可一次调用 `load_mcp_tools(server="docs", tools=["search_documents", "read_document"])`。概述读取不会使工具变为可调用；已知工具名时可以直接加载详情，同一会话后续调用可以复用已加载定义。

只有概述发现结果包含 `has_more` 和 `next_offset`。需要更多概述时，保持 `server`、`query` 不变，将返回的 `next_offset` 作为下一次请求的 `offset`；例如前两页分别传入 `offset=0` 和 `offset=20`。到达末页、没有匹配结果或 offset 超出结果范围时，返回 `has_more=false`、`next_offset=null`。工具描述会引导模型按需续取；更换查询或目录发生变化时应从 `offset=0` 重新开始。分页复用目录缓存，适用于翻页期间目录保持稳定的情况。

详情加载要求 `tools` 是非空字符串列表，重复名称按首次出现顺序去重，结果保持该顺序。任一名称不存在时，整体返回 `tool_not_found` 和 `missing_tools`，本次不提交加载状态。重复加载仍返回完整定义，方便模型重新获取上下文中的参数说明。

内置 system prompt 只包含配置中的 Server 名称、简介和使用规则。**工具概述和选中工具的详情分别保存为对应工具的结果，随对话历史发送给模型。** 每次请求重新组装 prompt，配置和模板不变时内容相同；发现、加载和执行不会改变 API `tools` 列表。

Runner 持有 `MCPManager`。完整工具目录按 Server 配置缓存，概述发现和详情加载共用这份缓存。首次使用时通过 `tools/list` 完整分页获取；过期或收到目录变化通知后刷新。这里的远端 cursor 分页属于运行时内部目录刷新，Agent 无需对详情分页读取。此优化减少进入模型上下文的 Schema，远端目录仍按现有方式获取。

连接和已加载定义按 `(user_id, session_id)` 隔离，跨该会话的多个 `run` 复用。详情结果保存成功后才提交加载状态；保存失败时，选中工具不会因此变为可调用。未加载时执行返回 `tool_not_loaded`；定义变化时清除对应状态并返回 `tool_definition_changed`，要求使用 `load_mcp_tools` 重新加载，防止使用过期参数执行。新建 Runner 后需要重新加载；历史压缩应保留有效工具定义，或通过详情接口重新获取。

使用 `async with Runner(...)` 或 `await runner.aclose()` 统一关闭资源：先停止并等待在途运行，再关闭 MCP 连接和 Runner 创建的内存会话服务。显式注入的会话服务由调用方关闭。

MCP 工具结果保留 `content`、`structuredContent`、`isError` 等 JSON 字段。首版支持文本及结构化结果；图片、音频和嵌入二进制资源保留元数据并标记 `unsupported`，不会把 base64 数据传给文本模型。远端调用发出后超时或断连使用现有 `execution_outcome_unknown` 恢复规则，不自动重放业务调用。用户取消只影响本次运行，已启动调用等待返回或超时，连接继续保留。

本地完整示例会自动启动时间戳 MCP Server，并连续执行两轮对话：

```powershell
python example/mcp_agent.py
```

`tests/test_mcp.py` 覆盖固定 prompt/tools、概述分页、详情批量加载与跨轮复用、缺失工具和保存失败、目录刷新、参数校验、多 Server 路由、会话隔离，以及真实 SDK 的 stdio 和本地 ASGI Streamable HTTP 调用，无需模型 API key。

## 事件规范

`AgentEvent` 包含必填的 `author`、`role` 和 `content`，其中 `role` 和 `content` 必须匹配。Runner 保存的用户事件使用 `author="user"`，助手事件使用回复的 Agent 名，工具事件使用工具名（也保存在 `content.name`）。模型未提供工具名时，工具事件的 `author` 使用 `<unknown tool>`。可以用 `model_dump_json()` 序列化事件，或用 `AgentEvent.model_validate_json()` 读回。

| `role` | `content` 类型 | 字段 |
| --- | --- | --- |
| `user` | `UserContent` | `text` |
| `tool` | `ToolContent` | `tool_call_id`、`name`、`arguments`、`result` |
| `assistant` | `AssistantContent` | `text` 保存模型返回的原始文本，`think` 保存推理内容，`tool_call` 保存工具调用。同一条事件可以同时包含三者。 |

同一条 `tool_call` 事件可以包含多个函数调用。工具结果按 `round_id`、`tool_call_id` 和 `content.name` 与调用配对。函数出错、工具未注册或参数无效时，结果为 `{"error": "..."}`，LLM 可以据此继续。默认内存会话随进程退出而丢失。

助手增量带有 `partial=True`，按流中的顺序交付。增量中的工具调用有 `index`，用于拼接同一次模型响应中交错到达的调用片段。完整助手事件和工具结果在保存后以 `partial=False` 交付，工具请求保存成功后才执行。取消或断流时，会话用一条 `partial=True` 的助手事件保存当前响应全部交付的内容，并记录 `round_id` 和 `status`。同一次执行产生的用户输入、助手增量、完整助手消息和工具结果使用相同 `round_id`，显式重试会生成新的标识且不重复保存原用户输入。后续模型请求按助手角色回放中断事件中的文本。

## 自定义 Agent

`example/timestamp_agent.py` 展示如何注册获取当前 Unix 秒级时间戳的工具，并把会话持久化到 PostgreSQL。数据库连接读取根目录 `config.local.toml` 中的 `[database].url`，也可通过优先级更高的 `DATABASE_URL` 环境变量覆盖。准备好配置文件，并按下方“会话服务”说明初始化数据库表后，在项目根目录运行：

```powershell
python -m pip install -e ".[postgres]"
python example/timestamp_agent.py
```

样例使用匿名会话 `timestamp-demo`，重复运行会读取并追加同一会话的历史，退出时关闭连接池。在默认数据库中执行以下 SQL 可查看它保存的事件：

```sql
SELECT e.seq, e.author, e.round_id, e.payload, e.created_at
FROM public.session_events AS e
JOIN public.sessions AS s ON s.id = e.session_pk
WHERE s.user_id IS NULL AND s.session_id = 'timestamp-demo'
ORDER BY e.seq;
```

下面的代码展示如何注册普通 Python 函数作为 Agent 工具：

```python
import asyncio

from lgagent import Agent, AssistantContent, Runner, RunnerConfig


def multiply(a: int, b: int) -> int:
    """Multiply two integers."""
    return a * b


async def main():
    agent = Agent(
        name="calculator",
        description="Perform arithmetic using the registered tools.",
        instruction="用中文回答，乘法请使用工具。",
        tools=[multiply],
    )
    runner = Runner(agent, config=RunnerConfig.from_file())

    async for event in runner.run("demo", "帮我计算 7 乘以 6", user_id="alice"):
        if event.partial and isinstance(event.content, AssistantContent) and event.content.text:
            print(event.content.text, end="", flush=True)
    print()


asyncio.run(main())
```

`Agent(tools=...)` 可以混合传入普通同步函数、`Tool` 和 `MCPTools`。需要保存后回调的同步函数可用 `Tool.from_function(function, after_publish=callback)` 包装；自定义异步工具使用 `Tool(schema=..., invoke=..., after_publish=...)`，其中 `invoke(context, arguments)` 接收运行上下文和模型参数字典。

`after_publish(context, event)` 支持同步或异步函数，在工具结果保存成功后、向调用方交付事件前执行。`event` 是已保存事件的独立副本，包含 author、round_id，以及 `event.content` 中的工具名、调用 ID、参数和结果。已注册工具的失败和取消结果同样触发回调；保存失败时不触发。额外的用户参数可以通过闭包或 `functools.partial` 绑定。回调异常会使本轮失败，已保存的工具结果保留，重试不会自动重放该工具或回调。

```python
from lgagent import Agent, AgentEvent, RunContext, Tool, ToolContent


async def on_saved(context: RunContext, event: AgentEvent) -> None:
    if isinstance(event.content, ToolContent):
        print(context["session_key"], event.content.tool_call_id, event.content.result)


agent = Agent(
    name="calculator",
    tools=[Tool.from_function(multiply, after_publish=on_saved)],
)
```

Loop 将返回值序列化并读回为 JSON 值后保存；字符串、数字、布尔值、null、数组和对象均可作为结果。返回不可序列化对象、循环引用或 NaN/Infinity 时，保存对应的错误结果。

`name` 是必填的 Agent 标识，会去除首尾空白且不能为空；`description` 简述职责与适用任务，默认为空。同一 Runner 中的 Agent 名称必须唯一，名称同时作为会话的 `author`。`Runner.run()` 接受字符串或完整的用户事件，并统一以 `author="user"` 保存。

内置英文 Prompt 与组装函数位于 `lgagent/utils/prompt.py`。每次请求模型时，`assemble_prompt()` 按身份、工具使用、工作目录规则、技能概要、MCP 能力目录、异常恢复、JSON 输出的顺序组装内置块，最后添加用户的 `instruction` 块。每个启用块使用 `## {key}` 作为标题，例如 `## identity`、`## workspace`、`## skills`、`## mcp_tools` 和 `## instruction`。身份块始终包含 Agent 名称，未启用的能力、空技能目录、JSON 未启用或 instruction 为空时跳过对应块，块间以空行分隔。系统消息不写入会话历史。

新增内置规则时，在该模块定义英文文案，再向 `blocks` 元组添加一项 `(唯一名称, 文案)`，位置决定组装顺序。条件块在未启用时提供空字符串，动态内容可先生成文本再放入列表。用户自定义的详细要求统一放在 `instruction` 中。

界面的停止按钮或其他 asyncio 任务可调用 `runner.cancel("demo", user_id="alice")` 请求停止该会话的当前运行。请求停止后继续消费事件，缓冲中的内容仍会返回。已启动的同步工具等待返回并保存真实结果，尚未启动的调用保存取消结果。事件流正常结束时，中断内容和轮次状态已保存；存储失败会抛出异常。可通过 `await runner.session_service.get_round_status("demo", user_id="alice")` 查询状态。模型失败时，事件流先交付剩余片段，再保存中断内容并抛出异常。

续聊、重试和查询历史时，使用相同的 `session_id` 和 `user_id`。省略 `message` 可重试失败的轮次，取消后的轮次从新消息开始。用 `await runner.session_service.get_events("demo", user_id="alice")` 查看已保存的历史。

## 会话服务

`BaseSessionService` 定义 `locked`、`get_events`、`get_round_status`、`append_events`、`set_round_status` 和 `aclose`。读写及关闭均使用 `await`，`locked` 使用 `async with`。默认使用 `InMemorySessionService`；也可以通过 `Runner(..., session_service=service)` 显式注入服务。历史读取返回深复制，匿名身份和每个字符串用户各自隔离；标识不可为空白，大小写和首尾空格保持原值。

```python
from lgagent import AgentEvent, InMemorySessionService, UserContent

service = InMemorySessionService()
async with service.locked("demo", user_id="alice"):
    await service.set_round_status("demo", "running", user_id="alice", round_id="a" * 32)
    await service.append_events("demo", [
        AgentEvent(author="user", role="user", content=UserContent(text="你好"), round_id="a" * 32),
    ], user_id="alice")
    history = await service.get_events("demo", user_id="alice")
await service.aclose()
```

PostgreSQL 使用可选依赖：

```powershell
python -m pip install -e ".[postgres]"
```

数据库连接与模型配置共用项目根目录的 `config.local.toml`。在已有文件中添加或修改以下配置：

```toml
[database]
url = "postgresql+asyncpg://postgres@127.0.0.1:5432/postgres"
```

运行示例和数据库集成测试共用这个 `url`。`config.local.toml` 已加入 `.gitignore`，本地模型和数据库连接信息不纳入提交；仓库只提交 `config.example.toml`。`[database]` 是可选配置，使用内存会话时可省略整个块；配置了它也不会自动改变 Runner 的默认会话服务，PostgreSQL 仍由调用方显式注入。`RunnerConfig.from_file()` 读取完整配置，`DatabaseConfig.from_file()` 只读取和校验 `[database]`，不依赖模型配置；两者都可以传入其他配置路径。连接地址使用 `SecretStr` 保存，配置对象的文本和 JSON 输出会隐藏明文地址。

部署时由**一个初始化进程**创建表，再启动 worker。完整建表 SQL 集中放在 [`sql/postgresql/001_init.sql`](sql/postgresql/001_init.sql)，执行方式与重新生成方法见 [`sql/postgresql/README.md`](sql/postgresql/README.md)。当前项目按初始化方式维护表结构；worker 不自动运行 DDL。

`sessions.author` 记录负责当前会话的 Agent，`session_inbox` 保存待投递的回报。`session_events.author` 是非空的 `TEXT` 列，保存事件的 `author`，JSON `payload` 中也包含该字段。同一会话内的事件统一按 `seq` 排序。也可以通过下面的 `initialize()` 示例初始化，与执行 SQL 脚本任选一种；该方法只创建缺失的表，不更新已有表结构：

```python
import asyncio
import os
from lgagent import DatabaseConfig
from lgagent.utils.session.postgres import PostgresSessionService

async def initialize():
    database_url = os.environ.get("DATABASE_URL") or DatabaseConfig.from_file().url.get_secret_value()
    service = PostgresSessionService(database_url)
    try:
        await service.initialize()
    finally:
        await service.aclose()

asyncio.run(initialize())
```

数据库地址使用 `postgresql+asyncpg://用户:密码@主机:5432/数据库`，免密连接可以省略 `:密码`。运行时沿用显式注入：

```python
service = PostgresSessionService(database_url, pool_size=5, max_overflow=0, pool_timeout=10)
try:
    runner = Runner(agent, config=config, session_service=service)
    async for event in runner.run("demo", "你好", user_id="alice"):
        print(event.model_dump_json())
finally:
    # 先结束所有在途执行，再关闭调用方创建的服务。
    await service.aclose()
```

同一会话通过连接级 advisory lock 互斥，被占用时立即报告忙碌；不同会话可以并行。需要 PostgreSQL 直连或会话池，不能使用事务池。连接在一轮执行期间持续占用，事件批次和状态分别使用短事务；连接池等待有超时。连接失效或提交结果不确定时结束本轮，不换连接续写。

会话与事件记录 UTC 创建时间。事件追加、状态更新和遗留状态校正成功后刷新会话 `updated_at`，普通读取及回滚不刷新。历史始终按 `seq` 排序。

事件与状态分开提交：最终答复可能已保存，而状态仍是 `running`。下次取得锁后，服务只检查当前 `round_id` 的最后一个事件：完整无工具调用的助手事件恢复为 `completed`，中断助手事件恢复其 `cancelled`/`failed`，其他情况（包括本轮尚无事件）记为 `failed`。读取历史或状态不会触发校正。已保存的终态保持不变。

恢复时，已保存的完整工具请求若缺少结果，会先补同 `tool_call_id` 的 `{"error": "execution_outcome_unknown", ...}` 通知，表示工具可能已执行而结果未保存，再进入正常模型流程。旧请求不会被程序直接重放，已保存结果会保留，半截 `partial` 调用不会执行。Prompt 要求模型说明未知结果并询问用户；用户可用普通消息要求重新执行，模型生成的新调用沿用常规工具流程。这是 Prompt 约定，不是执行器级的绝对重试保证。

运行 `python -m unittest discover -s tests -v`。模型响应使用模拟。可设置 `LITELLM_LOCAL_MODEL_COST_MAP=True`，让测试使用本地模型信息。

- 远端 Bash 的替身测试需要 `.[sandbox]`。设置 `LGAGENT_TEST_OPENSANDBOX_URL` 和服务需要的 `LGAGENT_TEST_OPENSANDBOX_API_KEY` 可运行 OpenSandbox 真实集成测试。
- Bubblewrap 集成测试需要支持该隔离配置的 Linux 或 WSL2。
- PostgreSQL 集成测试使用 `LGAGENT_TEST_POSTGRES_URL`，或项目配置的 `[database].url`。需要 `.[postgres]` 及创建 schema 的数据库权限。

## 多 agent 协作

```python
from lgagent import Agent, Runner

async def review():
    lead = Agent("lead", instruction="将检查任务委派给 reviewer，收到结果后汇总。")
    reviewer = Agent("reviewer", description="检查设计中的并发问题")
    async with Runner(lead, subagents=[reviewer]) as runner:
        async for event in runner.run("design", "检查两个写入者同时更新计数器的风险"):
            if event.role == "assistant" and not event.partial:
                print(event.author, event.content.text)
```

同一 Runner 中名称必须唯一。子 agent 有独立的会话、工具和历史，共享配置及已授权的工作区。父 agent 通过以下工具协作。

- `spawn_agent(author, task)` 返回子会话的 `session_id`。重复启动返回已有状态。
- `followup_task(session_id, task)` 按顺序追加任务，也可回复子 agent 的问题。
- `wait_agent(timeout_seconds=30)` 等待任一回报就绪。超时后可查询子会话，再决定是否继续等待。
- `list_agents()` 只读查询当前父会话的子 Agent，返回 `agents` 列表，每项包含 `author`、`session_id` 和 `status`。

子 agent 需要提问时调用 `send_message(message)`，本轮随即结束。正常完成时直接生成最终答复。两种情况都由 Worker 在本轮完成后向父会话投递一次。父轮在整批工具结果保存后、下一次模型调用前，按顺序发布回报。事件保留子 agent 的 `author` 和 `round_id`，模型收到带作者的 `assistant` 消息。要求用户消息结尾的后端可在 `[llm]` 设置 `requires_user_last = true`，运行时提示仅用于请求。

使用 `rid = runner.current_round("design")` 获取活动父轮。确认 `rid` 非空后，调用 `runner.cancel("design", round_id=rid)` 只停止该轮，子任务继续。传入 `include_children=True` 同时停止子任务并清空排队任务。父轮已经结束时，使用 `runner.cancel("design", include_children=True)` 停止该会话下的子任务。实名会话需同时传入 `user_id`。

会话服务按父会话和 `author` 登记子会话。主会话的 `author` 随接手的 Agent 更新，子会话的 `author` 固定。提问和正常答复均记为 `completed`，父 Agent 可用 `followup_task` 开启新一轮。新 Runner 使用同一会话服务并注册相同名称的子 Agent，即可复用原有子会话和待收消息。

子 Agent 把回报写入父收件箱。父轮中断时，已接手的写入会收尾，其余回报留到下一次用户输入。PostgreSQL 在同一事务中将队首回报写入父历史并设置 `consumed_at`。已消费的记录保留供追踪，重启后只读取未消费的回报。连接池需覆盖同时执行的父子轮数，等待中的父轮仍占用一条连接。内存后端的数据随会话服务实例释放。

Runner 只在执行期间保存任务、待执行的 followup 和唤醒信号。进程重启不会自动恢复执行中的任务或排队指令。
