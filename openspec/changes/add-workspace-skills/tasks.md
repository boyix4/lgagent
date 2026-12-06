# Tasks

## 1. Configuration and workspace

- [x] 1.1 增加 Agent.skills_dir、Runner 的 workspace 关键词参数及带默认值的 ScriptConfig/FileConfig；用配置测试验证基础构造、参数类型和范围、无工作目录却配置技能时报错，并在配置示例中说明脚本输出、超时和文件大小上限。
- [x] 1.2 实现 Workspace 的根目录固定、相对路径解析、真实范围检查和符号链接/junction 拒绝；用临时目录测试相同名称前缀、上级路径、绝对/特殊路径、链接、新建父目录和逐次重检，更新 README 的统一工作目录读写规则。

## 2. Fixed file tools

- [x] 2.1 在 Workspace 实现 list_directory/read_file 的有界分页，通过 tool/files.py 绑定方法并严格校验参数，再由 Tool 生成 schema；用 test_workspace.py 验证排序、续读、末尾、UTF-8、二进制错误、跳过行检查和超长单行错误，并记录 offset/limit 的含义。
- [x] 2.2 实现 write_file/edit_file、逐层校验并创建父目录、显式覆盖和唯一片段替换；增加文件 version、expected_version 校验、进程内跨实例文件锁及写入/全文编辑大小限制。测试默认不覆盖、版本过期、并发写入、超限、零/多匹配不修改、临时文件替换及直接创建修改技能文件，并补充 README 的读写改示例。

## 3. Skill discovery and reading

- [x] 3.1 增加 PyYAML 直接依赖及 skill/core.py，安全解析有界 YAML 头并校验技能名称、描述与重复键；用 test_skills.py 验证多行描述、目录名不匹配、重复/非法名称和无效 YAML，确认依赖安装及导入可用。
- [x] 3.2 实现 discover_skills 的扫描前目录校验、直接子目录发现及概要快照；测试相对/绝对目录等价、目录外配置在枚举和文件读取前失败、候选错误不发布部分目录，以及每个概要的入口 path 均为正确的工作目录相对路径，并验证 Agent 实例不被写入扫描状态。
- [x] 3.3 将技能正文和引用访问复用 read_file/list_directory，固定规则指导按入口路径读取、分页续读和相对引用定位；用技能样例验证原文保留 YAML、未请求文件内容不进入结果、可读取工作目录内其他文件，更新 README 的目录格式与三层读取约定。

## 4. Local script execution

- [x] 4.1 在 tool/script.py 实现固定 run_python_script(path, args=[])，单次异步调用负责进程生命周期，校验工作目录内任意现有普通 .py 文件并用当前解释器和参数数组启动；用真实短脚本测试无技能配置时执行、新生成脚本直接执行、cwd、宿主 cwd 不变、依赖环境、特殊字符参数、非 Python 与越界入口拒绝，确认无需 Docker。
- [x] 4.2 实现 stdout/stderr 持续排空、合计大小限制和真实退出结果；测试成功、非零退出、超量输出及启动失败，验证结果大小有界且不会因输出管道阻塞。
- [x] 4.3 实现超时、取消、关闭时的受管理进程树清理和回收，覆盖 POSIX/Windows 分支；用父子进程测试确认受管理进程终止、输出与终止状态保存、已写文件保留，清理失败明确报告，并记录脚本入口检查及 cwd 固定不构成运行环境隔离。

## 5. Runner and prompt integration

- [x] 5.1 将 Workspace、技能概要、通用脚本调用和完整工具表接入 Runner/Loop；由 Runner 创建公共 RunContext，供模型节点与工具共享取消信号、会话标识和事件发布函数。初始化检查工具名称冲突，测试 workspace 启用条件及共享 Agent 的不同 Runner 目录绑定互不污染。
- [x] 5.2 在 assemble_prompt 增加包含 name/description/path 的有序技能概要与固定使用规则，限定 MCP 数据规则的范围，所有工具结果复用 ToolContent 历史；用模拟模型验证通过 read_file 续读技能说明、正文/引用/输出不在 system 中、读取写入执行前后 system/tools 完全一致、事件按 ID 配对。
- [x] 5.3 增加请求保存失败不执行、结果保存失败恢复未知、取消与关闭的集成用例；验证新脚本可被终止且不自动重放，原同步函数和 MCP 的在途等待语义保持不变。
- [x] 5.4 增加 example/skill_agent.py 并完善 README 的两种技能目录、统一读写、工具启用条件和本地脚本示例；用临时目录及模拟模型验证直接编写技能、读取原文与引用、同一 Runner 创建并执行普通 Python 脚本、保持当前概要和新 Runner 发现技能的完整链路。
- [x] 5.5 公开 Tool 和 RunContext，Agent 支持普通同步函数、Tool 对象和 MCP 配置；Tool.from_function 统一包装同步函数，Runner 合并定义与入口，Loop 只按名称调用。覆盖混合注册、定义校验、名称冲突及完整工具清单生成。
- [x] 5.6 将 after_publish 泛化为接收 RunContext 与已保存 AgentEvent 副本的同步/异步回调，MCP 加载状态通过该回调提交；测试执行错误、取消、保存失败、回调异常、额外参数绑定和事件副本隔离，并验证 JSON 值规范化及非法返回值转为错误结果。

## 6. Integration checks

- [x] 6.1 运行新增工作目录、技能、脚本和自定义 Tool 测试及现有配置、Runner、MCP、会话测试，使用项目现有 unittest 命令验证；无模型 API key 和 Docker 时本地能力测试仍可运行，数据库测试继续遵守现有可选环境配置。当前实现最近一次全量验证运行 127 项，126 项通过，1 项 POSIX 文件名测试在 Windows 上跳过。
