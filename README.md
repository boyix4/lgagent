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
| Agent | `lgagent/agent/` | 保存 name、description、instruction、本地同步 Python 函数和 MCP Server 配置。本地工具根据函数签名、类型注解和文档字符串生成定义，接受关键字参数并返回可序列化为 JSON 的值。 |
| Loop | `lgagent/loop/` | LangGraph 根据会话事件调用模型和执行新生成的工具请求。模型节点聚合增量，工具节点逐条返回结果。 |

公共事件、配置与会话服务位于 `lgagent/utils/`。工具接入代码集中在 `lgagent/tool/`，其中 MCP 配置与运行时位于 `lgagent/tool/mcp.py`。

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

`AgentEvent` 包含必填的 `author`、`role` 和 `content`，其中 `role` 和 `content` 必须匹配。`author` 记录关联 Agent 的 `name`：用户事件记录接收它的 Agent，助手和工具事件记录执行者；工具函数名保留在 `content.name`。可以用 `model_dump_json()` 序列化事件，或用 `AgentEvent.model_validate_json()` 读回。

| `role` | `content` 类型 | 字段 |
| --- | --- | --- |
| `user` | `UserContent` | `text` |
| `tool` | `ToolContent` | `tool_call_id`、`name`、`arguments`、`result` |
| `assistant` | `AssistantContent` | `text` 保存模型返回的原始文本，`think` 保存推理内容，`tool_call` 保存工具调用。同一条事件可以同时包含三者。 |

同一条 `tool_call` 事件可以包含多个函数调用。每个工具结果使用对应的 `tool_call_id`，配对时同时检查事件的 `author`。函数出错、工具未注册或参数无效时，结果为 `{"error": "..."}`，LLM 可以据此继续。默认内存会话随进程退出而丢失。

助手增量带有 `partial=True`，按流中的顺序交付。增量中的工具调用有 `index`，用于拼接同一次模型响应中交错到达的调用片段。完整助手事件和工具结果在保存后以 `partial=False` 交付，工具请求保存成功后才执行。取消或断流时，会话用一条 `partial=True` 的助手事件保存当前响应全部交付的内容，并记录 `round_id` 和 `status`。同一次执行产生的用户输入、助手增量、完整助手消息和工具结果使用相同 `round_id`，显式重试会生成新的标识且不重复保存原用户输入。后续模型请求按助手角色回放中断事件中的文本。

## 自定义 Agent

`example/timestamp_agent.py` 展示如何注册获取当前 Unix 秒级时间戳的工具，并把会话持久化到 PostgreSQL。数据库连接读取根目录 `database.local.toml` 的 `url`，也可通过优先级更高的 `DATABASE_URL` 环境变量覆盖。准备好模型配置 `config.local.toml` 和数据库配置，并按下方“会话服务”说明初始化数据库表后，在项目根目录运行：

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

`name` 是必填的 Agent 标识，会去除首尾空白且不能为空；`description` 简述职责与适用任务，默认为空。它们为后续多 Agent 注册和任务选择提供身份信息，当前尚未实现多 Agent 调度。直接传入 `Runner.run()` 的用户事件，其 `author` 必须与 Runner 的 `agent.name` 一致；传入字符串时由 Runner 自动填写。

内置英文 Prompt 与组装函数位于 `lgagent/utils/prompt.py`。每次请求模型时，`assemble_prompt()` 按身份、工具使用、MCP 能力目录、异常恢复、JSON 输出的顺序组装内置块，最后添加用户的 `instruction` 块。每个启用块使用 `## {key}` 作为标题，例如 `## identity`、`## mcp_tools` 和 `## instruction`。身份块始终包含 Agent 名称，未配置 MCP、未启用 JSON 或 instruction 为空时跳过对应块，块间以空行分隔。系统消息不写入会话历史。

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
        AgentEvent(author="assistant", role="user", content=UserContent(text="你好"), round_id="a" * 32),
    ], user_id="alice")
    history = await service.get_events("demo", user_id="alice")
await service.aclose()
```

PostgreSQL 使用可选依赖：

```powershell
python -m pip install -e ".[postgres]"
```

首次使用时，在项目根目录复制数据库配置模板，再填写自己的连接地址：

```powershell
Copy-Item database.example.toml database.local.toml
```

```toml
url = "postgresql+asyncpg://postgres@127.0.0.1:5432/postgres"
# 指定测试库后启用真实数据库集成测试；数据库需提前创建。
# test_url = "postgresql+asyncpg://postgres@127.0.0.1:5432/lgagent_test"
```

`database.local.toml` 已加入 `.gitignore`，本地连接信息不纳入提交；仓库只提交 `database.example.toml`。`url` 用于运行示例，`test_url` 用于集成测试，未填写 `test_url` 时不会因配置了运行数据库而自动启用数据库测试。可通过 `DatabaseConfig.from_file()` 读取文件，也可以传入其他配置路径。连接地址使用 `SecretStr` 保存，配置对象的文本和 JSON 输出会隐藏明文地址。

部署时由**一个初始化进程**创建表，再启动 worker。完整建表 SQL 集中放在 [`sql/postgresql/001_init.sql`](sql/postgresql/001_init.sql)，执行方式与重新生成方法见 [`sql/postgresql/README.md`](sql/postgresql/README.md)。当前项目按初始化方式维护表结构；worker 不自动运行 DDL。

首版使用两张表。`session_events.author` 是非空的 `TEXT` 列，保存事件关联的 Agent 名称，JSON `payload` 中也包含 `author` 字段。同一会话内不同 Agent 的事件仍统一按 `seq` 排序。也可以通过下面的 `initialize()` 示例初始化，与执行 SQL 脚本任选一种；该方法只创建缺失的表，不更新已有表结构：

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

运行 `python -m unittest discover -s tests -v`，模型响应使用模拟，无需 API key。真实 PostgreSQL 测试从 `LGAGENT_TEST_POSTGRES_URL` 环境变量读取连接；未设置时，读取项目根目录 `database.local.toml` 的 `test_url`。两者均未配置时跳过真实数据库测试。安装 `.[postgres]` 并配置测试连接后，运行相同命令即可；数据库账号需要创建 schema 的权限，每项测试创建并清理自己的随机 schema。可设置 `LITELLM_LOCAL_MODEL_COST_MAP=True`，让测试导入 LiteLLM 时直接使用本地模型信息。
