# Proposal

## Why

LGAgent 已支持 MCP 工具的渐进式发现，但尚无技能目录、按需读取技能说明或统一的文件访问入口。需要让 Agent 通过稳定概要选择技能，将正文与引用文件追加到历史，同时支持在用户指定的工作目录中读写文件、编写技能和运行技能脚本。

## What Changes

- 为 `Agent` 增加 `skills_dir`，支持相对路径和绝对路径；为 `Runner` 增加 `workspace`。在扫描技能和读取任何 `SKILL.md` 前，确认实际技能目录位于工作目录内。
- 从 `SKILL.md` 的 YAML 头提取 `name`、`description`，附上工作目录相对的 `SKILL.md` 路径，按名称生成固定的 system 概要；模型通过通用 `read_file` 按需读取完整说明与引用，工具结果进入对话历史。
- 增加固定的 `list_directory`、`read_file`、`write_file`、`edit_file` 工具，统一检查工作目录路径；技能文件与其他工作区文件遵守同一读写规则，可直接创建和修改技能。读取返回文件版本，覆盖和修改要求携带已读取版本；通过 `[files].max_file_bytes` 限制写入和全文编辑大小。
- 增加固定的 `run_python_script(path, args=[])`，通过本地 Python 子进程运行工作目录内任意现有 `.py` 文件，包括新生成的脚本；cwd 固定为 `workspace`，保留执行超时和输出上限。不引入 Docker、虚拟环境创建或运行环境隔离。
- Runner 配置 workspace 时启用上述五个通用工具，未配置时不加入任何新增文件或脚本工具；仅配置 skills_dir 而未配置 workspace 时初始化报错。初始化后固定技能概要和 API 工具清单，读取、写入和执行不改变 system 或工具 schema，新技能在新 Runner 初始化后进入概要目录。
- 公开 `Tool`，允许 Agent 混合注册普通同步函数、Tool 对象和 MCP 配置。Runner 统一合并工具定义与执行入口并检查名称冲突，Loop 按名称调用；普通函数在线程执行，自定义 Tool、脚本和 MCP 使用异步入口。
- 用运行级 `RunContext` 共享取消信号、会话标识和事件发布函数。工具可注册同步或异步 `after_publish(context, event)` 回调，接收已保存事件的独立副本；失败和取消结果保存成功后同样触发，保存失败不触发。工具返回值统一校验并规范化为 JSON 值。
- 保留现有完整工具请求先保存、执行结果保存后交付、缺失结果按 `execution_outcome_unknown` 恢复的行为。

## Capabilities

### New Capabilities

- `workspace-file-access`：工作目录绑定、逐次路径检查、统一的工作区读写规则，以及带版本校验和大小限制的目录浏览、文本文件读写修改工具。
- `progressive-skills`：技能目录与 YAML 格式解析、携带文件路径的概要目录、通过通用文件工具按需读取说明和引用，以及稳定的 prompt 和工具清单。
- `local-skill-scripts`：工作目录内通用 Python 脚本的入口校验、本地执行、固定 cwd、有限执行与结果持久化，同时覆盖技能脚本和普通业务脚本。

### Modified Capabilities

无。当前主规格目录尚无已归档能力；本变更沿用现有事件、会话和 MCP 契约。

## Impact

- 修改 `lgagent/agent/core.py`、`lgagent/runner/core.py`、`lgagent/loop/core.py`、`lgagent/tool/mcp.py`、`lgagent/utils/prompt.py` 和 `lgagent/utils/config.py`，接入统一工具表、运行上下文及文件和脚本配置，并公开导出 Tool 与 RunContext。
- 新增 `lgagent/skill/core.py`、`lgagent/utils/workspace.py`、`lgagent/utils/context.py`、`lgagent/tool/core.py`、`lgagent/tool/files.py` 和 `lgagent/tool/script.py`；直接声明 YAML 解析依赖 `PyYAML`。
- 增加针对路径、技能加载、本地脚本、自定义工具与回调及 Runner 集成的测试，更新 README、配置示例和技能使用示例。不修改数据库表或事件字段，不增加旧消息兼容层。
- 未配置 workspace 时不启用新增文件和脚本工具。Agent 的工具记录统一为 Tool；调用方仍可直接传入普通同步函数。本地脚本使用宿主权限，工作目录限制覆盖框架文件工具和脚本入口，不限制脚本内部、自定义 Python 工具或远端 MCP 的全部文件访问。
