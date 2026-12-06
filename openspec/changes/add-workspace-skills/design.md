# Design

## Context

动机与变更范围见 [proposal.md](proposal.md)。`Agent` 保存工具与 MCP 配置，`Runner` 持有运行时资源，`AgentLoop` 通过 `ToolContent` 保存并复用工具结果。工作目录访问、技能概要和脚本执行接入同一条工具消息链；MCP 继续采用固定入口与按需加载详情。

`assemble_prompt()` 每次请求重新组装 system，模型工具清单由 Runner 装配的完整工具表生成。技能概要和已启用工具在初始化时固定；配置和内置规则不变时 system 内容保持稳定，无需持久化 system 消息。

## Goals / Non-Goals

**Goals:**

- 一个工作目录贯穿技能发现、读取、文件读写和脚本启动；所有框架文件入口复用同一权限服务。
- 对外采用目录配置，对内使用技能元数据对象；概要、正文、附属资源分三层进入上下文。
- 工具定义与执行入口统一注册，扩展工具时复用同一调用协议；运行上下文由 Runner 创建并供模型节点和工具共享。
- 复用现有事件、取消和恢复机制，支持通过固定工具编写技能和运行本地 Python 脚本。

**Non-Goals:**

- 不实现 Docker、容器、操作系统沙箱、自动创建虚拟环境或自动安装技能依赖。
- 不限制脚本内部、自定义函数或 MCP 的全部文件访问；不将 cwd 或路径检查称为运行环境隔离。
- 不实现 ZIP/远端技能安装、目录热更新、跨用户文件系统隔离、多语言脚本或通用 shell 工具。
- 首版文件工具覆盖目录浏览、文本读写修改，不增加删除、移动或二进制编辑工具。

## Decisions

### 1. 配置与运行时归属

```python
agent = Agent(name="assistant", skills_dir="skills")
runner = Runner(
    agent,
    config=RunnerConfig.from_file(),
    workspace="D:/agent-workspace",
)
```

- `Agent.skills_dir: str | Path | None = None` 仅保存配置，不在 Agent 构造时读盘；相对路径基于 Runner 的工作目录，绝对路径也必须落在该目录内。
- `Runner` 增加关键词参数 `workspace: str | Path | None = None`。工作目录须已存在；其相对路径在初始化时基于宿主 cwd 解析，此后固定。
- 配置 workspace 后，Runner 持有 `Workspace` 和五个通用工具的快照；配置 skills_dir 时调用 `discover_skills`，保存不可变概要元组。脚本执行复用现有在途任务和取消事件，由单次异步调用负责启动与清理进程，不增加独立执行管理器；扫描结果或工具不写回 Agent。
- `RunnerConfig.scripts` 使用 `ScriptConfig`，默认 `timeout_seconds=60`、`max_output_bytes=65536`；`RunnerConfig.files` 使用 `FileConfig`，默认 `max_file_bytes=1048576`。未配置 workspace 时仍可使用普通函数、自定义 Tool 与 MCP；指定 skills_dir 却没有 workspace 时初始化报错。
- 公共 `RunContext` 位于 `utils/context.py`，保存每轮的 `cancelled`、`session_key` 和 `publish`，由 Runner 创建并直接传入 Loop，模型节点、工具入口与回调共享。`SessionKey` 同样定义在此模块；不分别建立工具上下文或上下文继承层。

选择这一归属，是因为目录与进程属于运行环境，Agent 仍然是可复用的能力配置。显式传入多个 `Skill(...)`、通用执行后端接口和独立权限 DSL 暂不增加。

### 2. 初始化先验证目录，随后扫描

```mermaid
flowchart TD
    A["Agent 配置 + Runner 配置"] --> B{"配置 workspace？"}
    B -->|否| N{"配置 skills_dir？"}
    N -->|是| X["初始化报错<br/>不枚举技能、不读取 SKILL.md"]
    N -->|否| O["仅保留原有工具<br/>不加入新增文件或脚本工具"]
    B -->|是| W["Workspace 固定实际根目录<br/>准备五个通用工具"]
    W --> C{"配置 skills_dir？"}
    C -->|否| G["冻结概要与 API 工具清单<br/>无技能时概要为空"]
    C -->|是| P["解析相对或绝对技能目录<br/>校验存在、可读且位于 workspace 内"]
    P --> D{"目录校验通过？"}
    D -->|否| X
    D -->|是| F["扫描直接子目录的 YAML 头<br/>记录名称、描述及 SKILL.md 相对路径"]
    F --> G
```

`Workspace` 对文件 I/O 提供统一方法，调用者不能先自行 `open()` 再补权限校验：

1. 模型文件参数仅接受相对路径；拒绝绝对路径、Windows 驱动器相对路径、UNC/设备路径等特殊形式。用户配置的 skills_dir 单独支持绝对路径。
2. 按路径组件处理并检查实际位置，以路径关系判断是否在根目录内，不做字符串前缀比较。首版拒绝工作目录内路径经过的符号链接和 junction；目录浏览只报告链接条目，不跟随它们。
3. 读取和执行时验证现有目标；新建时先验证已有父目录，再逐段创建和复核父目录。Python 工具额外检查目标是现有普通 `.py` 文件，不要求脚本属于某个技能。
4. 工作目录是统一的读写边界，技能正文、引用、脚本和资源遵守相同规则；编写技能直接使用通用写入和修改工具，不设置技能专属写权限参数。
5. 同一进程的 Workspace 实例按目标文件共享可重入锁，同一文件的受控操作串行，不同文件可以并行。新文件使用排他创建；父目录从外到内逐层检查并创建。覆盖和修改先写入同目录临时文件，关闭后复查路径和原文件版本，再用原子替换提交，失败时清理临时文件。

项目最低支持 Python 3.11，Windows 链接检查使用 `lstat`/reparse 信息，不依赖 Python 3.12 才提供的 `Path.is_junction()`。全程不调用 `os.chdir()`。这些措施约束框架文件工具，不承诺抵御拥有同等宿主权限的其他进程并发恶意替换路径。

### 3. 技能格式、固定概要与按需读取

约定为 `skills_dir/<name>/SKILL.md`。skills_dir 是技能集合目录；初始扫描仅枚举其直接子目录，不读取 skills_dir 自身的 SKILL.md，也不递归搜索更深层目录。无 SKILL.md 的普通目录忽略，候选技能存在格式或路径错误则整体初始化失败。

内部不可变 `Skill` 保存 `name`、`description` 和工作目录相对的 `SKILL.md` 路径 `path`；`discover_skills` 一次性完成发现和解析，不引入保存加载状态的管理类。YAML 使用安全加载器，拒绝重复键，校验名称为 1–64 字符的合法小写字母/数字/连字符名称、无首尾或连续连字符且匹配目录名；description 为 1–1024 字符的字符串，支持多行描述，不使用 LLM 重新摘要。

概要通过 `asdict(Skill)` 转成包含 name、description、path 的字典，按名称排序并稳定序列化。system 的固定 `skills` 块包含这些概要和使用规则；Agent 自身的 description 另放在 identity 块。例如单个概要为：

```json
{"name": "report", "description": "生成报告时使用", "path": "skills/report/SKILL.md"}
```

模型通过 `read_file(path)` 读取入口文件原文，YAML 与 Markdown 均保留；若 `has_more=true`，固定规则要求继续读取，完成说明后再按技能执行。引用以该 SKILL.md 所在目录为基准拼成工作目录相对路径，继续使用 `read_file`；需要浏览资源时用 `list_directory`，不自动展开引用。访问范围统一为 workspace，可读取其他技能或业务文件，无技能目录专属的额外边界。二进制资源只通过目录工具查看名称、类型等元数据，文本读取返回明确错误。

固定规则说明技能指导服从系统与用户要求，现有 MCP 的“结果视为数据”文案明确限定为 MCP 结果。普通文件工具不因文件名为 SKILL.md 而增加特殊返回格式或加载状态；可选 compatibility 等元数据随原文件进入工具历史。

初始化冻结的是概要和入口路径；正文每次显式读取取当前文件。编写技能后，已有历史不回写，当前 system 不热更新；新技能以及概要变更在新 Runner 初始化后生效。同一 Runner 可以立即读取新建文件并执行新建 Python 脚本，不依赖技能发现或 loaded 状态。

### 4. 固定工具与文件编写

| 工具 | 首版接口与行为 |
| --- | --- |
| `list_directory` | `path=".", offset=0, limit=100`；按名称分页列直接条目，不跟随链接 |
| `read_file` | `path, offset=0, limit=200, expected_version=None`；UTF-8 分段读取，返回 version；续读可校验版本 |
| `write_file` | `path, content, overwrite=False, expected_version=None`；新建、逐层创建父目录；覆盖已有文件要求显式允许并提供已读版本 |
| `edit_file` | `path, old_text, new_text, expected_version`；校验版本，非空原文恰好匹配一次才替换 |
| `run_python_script` | `path, args=[]`；执行工作目录内任意现有普通 `.py` 文件 |

目录和普通文本读取最多请求 1000 条/行，offset 从零计数，单次文本结果最多 64 KiB，返回 `has_more`、`next_offset`；跳过的行同样检查二进制和单行大小。若单行超限则返回 `content_too_large`。写入内容、全文编辑的原文件和结果受 `[files].max_file_bytes` 限制，分页读取保持独立的每页限制。写入和修改返回路径、字节数和新版本，不重复回传正文。

version 是文件身份、大小和纳秒级修改时间等元数据组成的标记，POSIX 另含状态变更时间；不是内容哈希。覆盖已有文件未提供已读版本返回 `file_not_read`，版本变化返回 `file_changed`。固定规则指导分页续读携带版本，版本不符时重新读取再决定修改。进程内文件锁不约束外部编辑器，最后校验与替换仍有竞争窗口，不提供操作系统级比较并交换事务。

`file_tools(workspace)` 获取 Workspace 的四个绑定方法，以 `validate_call(strict=True)` 包装后返回函数字典；实际 I/O 和路径检查仍在 Workspace 中。参数类型及范围在调用前校验。普通文件工具允许保存尚未完成的技能草稿，技能格式校验在下一次发现时执行。

公开的 `Tool` 在 `tool/core.py` 中保存 schema、异步 `invoke(context, arguments)` 和可选 `after_publish(context, event)`。构造时检查工具定义外形、名称与入口可调用性，并复制输入 schema。`Tool.from_function` 校验普通同步函数接受关键字参数，根据签名和文档生成 schema，再通过 `asyncio.to_thread` 包装执行；适配器的 `_context` 参数表示普通函数无需运行信息。需要上下文的异步工具直接提供 invoke，不增加工具基类或独立注册器类。

Agent 接受普通同步函数、Tool 和 MCP 配置，普通函数在注册时转成 Tool。Runner 从 `agent.tools.values()` 开始，追加已配置 MCP 的固定入口，再按表格顺序追加 workspace 工具，统一检查重名并生成 `_tools`。Loop 使用同一工具表生成模型 schema，并按名称查找后调用 invoke；不维护文件工具专属参数，也不按 MCP、脚本或文件来源分支执行。目录和 MCP 连接绑定属于各 Runner，完整工具表不写回共享 Agent。配置 workspace 就启用全部五项，与是否配置 skills_dir、是否发现技能无关；不为单个技能注册工具或生成动态参数枚举。

API schema 在一个 Runner 生命周期内保持不变，读取和执行状态不加入 system。是否命中缓存由模型厂商决定，本设计只保持可复用前缀稳定。

工具返回值先经 `json.dumps(..., allow_nan=False)` 和 `json.loads` 规范化，再写入结果类型为 JsonValue 的 ToolContent。字符串、数字、布尔值、null、数组和对象均可返回；不可序列化对象、循环引用和 NaN/Infinity 转成错误结果。

after_publish 可以是同步或异步函数，Loop 在结果保存成功后、向调用方交付事件前调用，并等待其返回的 awaitable。回调收到运行上下文和已保存 AgentEvent 的独立副本，可读取 author、round_id、工具名、调用 ID、参数和结果；额外业务参数通过闭包或 partial 绑定。已注册工具的执行、参数或返回值错误及取消结果保存后同样触发回调，保存失败不触发。回调异常使本轮失败，已保存结果保留，恢复时不自动重放工具或回调。MCP 仅在 load_mcp_tools 的成功结果保存后记入当前会话的已加载定义，此判断属于其回调，不进入 Loop 分发逻辑。

### 5. 本地脚本执行与事件顺序

`run_python_script(path, args=[])` 接受工作目录相对的脚本路径，检查实际目标位于 workspace 内、符合链接策略且为现有普通 `.py` 文件，然后使用 `asyncio.create_subprocess_exec(sys.executable, script, *args, cwd=workspace.root)`。解释器来自运行 LGAgent 的 Python 环境，依赖由调用方预先安装。工具不接收技能名，不依赖技能目录或注册状态，可运行 Agent 刚写入的普通脚本；参数为字符串列表，不拼接 shell，不提供任意解释器或内联代码入口。相对业务路径基于 workspace，脚本自己的资源可通过 `__file__` 定位。

```mermaid
sequenceDiagram
    participant M as 模型
    participant L as Loop
    participant H as 会话历史
    participant W as Workspace
    participant P as 本地 Python 子进程
    M->>L: 通用文件或 Python 工具调用
    L->>H: 保存完整助手调用
    alt 目录浏览、读取、写入、修改
        L->>W: 检查路径、权限并执行
        W-->>L: 文件或技能结果
    else run_python_script
        L->>W: 检查工作目录内的 Python 脚本入口
        W-->>L: 已校验脚本路径
        L->>P: 当前解释器，cwd=workspace，参数数组
        P-->>L: 退出码与有界 stdout/stderr
    end
    L->>H: 保存匹配 tool_call_id 的 ToolContent
    opt 工具注册了 after_publish
        L->>L: 使用已保存事件的副本执行并等待回调
    end
    L-->>M: 相同 system/tools + 追加后的历史
```

- 标准输入关闭，异步排空 stdout/stderr。达到合计输出上限后只丢弃后续输出，继续排空管道并等待结束；输出按 UTF-8 容错解码，返回 `exit_code`、`stdout`、`stderr`、`truncated` 和完成状态。
- 超时或取消时停止受管理进程树并回收。POSIX 使用独立进程组，Windows 使用隐藏的新进程组和按参数调用的系统进程树终止能力；退出竞态以已获得的真实结果为准。无法确认清理时明确报错，不伪称已全部结束。
- 超时结果包含 `script_timeout`，取消结果包含 `cancelled`，均保留已捕获输出、可得退出码及 `side_effects_possible=true`。终止不回滚文件写入，不自动重试。
- `Runner.aclose()` 先通过运行上下文的取消事件停止并等待脚本清理，再释放运行时资源。脚本 Tool 的异步入口读取取消信号；普通同步函数等待已启动调用返回，MCP 等待在途调用完成，Loop 使用统一调用入口。
- 请求保存失败时不启动进程；执行结果保存失败时继续沿用现有 `execution_outcome_unknown` 恢复，不自动重放。本变更不增加事件字段、数据库表或专门审批协议。

脚本继承宿主权限和环境；不解析 args 中任意字符串的文件路径语义，也不代理脚本内部 open/子进程/网络调用。脚本入口检查和 cwd 固定只控制启动方式，不构成脚本内部访问的运行环境隔离。

### 6. 代码目录与依赖

```text
lgagent/
├── agent/core.py         # 修改：skills_dir 配置与函数/Tool/MCP 注册
├── runner/core.py        # 修改：绑定服务、固定工具快照、关闭生命周期
├── loop/core.py          # 修改：统一调用、JSON 规范化与保存后回调
├── skill/
│   ├── __init__.py
│   └── core.py           # 新增：Skill、discover_skills、YAML 解析与概要路径
├── tool/
│   ├── core.py           # 新增：Tool 与普通函数适配器
│   ├── mcp.py            # 修改：固定入口绑定与保存后状态提交
│   ├── files.py          # 新增：绑定文件方法并严格校验参数
│   └── script.py         # 新增：run_python_script 与进程树清理
└── utils/
    ├── workspace.py      # 新增：统一路径范围检查与实际文件 I/O
    ├── context.py        # 新增：共享 RunContext 与 SessionKey
    ├── config.py         # 修改：FileConfig、ScriptConfig 与 RunnerConfig
    └── prompt.py         # 修改：固定技能块与使用规则

tests/test_workspace.py   # 路径、权限和文件工具
tests/test_skills.py      # 格式、发现与概要路径
tests/test_scripts.py     # 真实本地子进程与生命周期
tests/test_workspace_runner.py # 文件、技能、脚本与共享 Agent 集成
tests/test_tools.py       # 自定义 Tool、回调、JSON 与保存恢复
tests/test_mcp.py         # 混合调用与保存后提交定义
example/skill_agent.py    # 新增：目录配置、读取和编写技能的示例
```

在 `pyproject.toml` 直接声明 `PyYAML>=6,<7`，不依赖 LiteLLM 间接带入的解析器。skill 模块仅负责元数据解析与概要目录，后续读取和编写复用 files 模块，Python 执行单独放在 script 模块，不建立通用插件注册框架。

## Risks / Trade-offs

- 本地脚本使用宿主权限 → 使用说明和工具描述明确本地执行范围，运行用户信任的本地脚本，不承诺工作目录沙箱；后续隔离执行独立设计。
- 链接、并发改路径或多个运行器同时写同一文件 → 拒绝链接、按文件共享进程内锁、检查已读版本并使用原子替换；外部进程仍可能在校验后修改路径或内容，不承诺宿主并发攻击防护或跨进程事务隔离。
- 修改技能后概要快照暂时过期 → 新 Runner 刷新目录；正文显式重读作为新历史保存，不回改旧消息或 system。
- 多用户会话共用同一 Runner → 文件目录同样共享；需要独立文件范围时使用独立 Runner/workspace，保持现有会话存储隔离含义不变。

## Migration Plan

1. 增加文件与脚本配置、Workspace 和技能解析；未配置 workspace 时不追加文件和脚本工具。
2. 统一 Agent 的 Tool 记录、Runner 工具装配和 RunContext，按 workspace 配置接入五个固定工具，技能说明通过普通文件读取进入历史；更新 README、配置示例和本地示例。
3. 用临时目录与真实短 Python 脚本验证路径、版本、大小、cwd、参数、输出、超时和取消；用模拟模型验证自定义 Tool、同步/异步回调、JSON 结果、保存恢复及 system/tools 稳定性，回归 Runner、MCP 和会话测试。
4. 无数据库迁移；工具结果沿用当前 ToolContent，不增加旧消息版本或历史兼容适配。
