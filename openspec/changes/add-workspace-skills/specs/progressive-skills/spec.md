# Spec Delta

## Purpose

让 Agent 根据技能概要选择能力，再逐步读取完整操作说明和具体引用文件，避免提前将全部技能内容放入模型上下文。通过固定概要、工具入口和追加历史的方式，为多轮对话保留稳定的可复用前缀。

## ADDED Requirements

### Requirement: 扫描前校验技能目录

`skills_dir` SHALL 同时支持相对路径和绝对路径；相对路径 SHALL 以已配置工作目录为基准。系统 SHALL 在目录枚举、元数据提取或正文读取前确认技能目录存在、可读、符合工作目录路径策略且实际位于工作目录内。无效配置 SHALL 在初始化时失败，不扫描目录外的技能。

#### Scenario: 两种路径指向同一目录

- **WHEN** 调用方分别使用相对路径 `skills` 和工作目录内对应的绝对路径
- **THEN** 两种配置发现相同的技能概要

#### Scenario: 用户传入目录外的绝对路径

- **WHEN** `skills_dir` 实际位于工作目录外
- **THEN** 初始化报错，目录枚举和 `SKILL.md` 内容读取均未发生

### Requirement: 基于技能文件格式发现概要

系统 SHALL 只扫描技能根目录直接子目录中的 `SKILL.md`，解析起始 `---` 包围的 YAML，提取必填的 `name` 和 `description`。名称 SHALL 符合技能命名规范并与所在子目录名一致，描述 SHALL 为非空字符串。名称重复、YAML 或必填字段无效时 SHALL 报告具体文件错误，缺少 `SKILL.md` 的普通子目录 SHALL 被忽略。

#### Scenario: 多行描述与附属资源

- **WHEN** 技能包含多行 YAML 描述、Markdown 正文和 `references`、`scripts`、`assets` 文件
- **THEN** 系统正确提取概要，发现阶段不将正文或任何附属文件内容返回给模型

#### Scenario: 技能格式无效

- **WHEN** 候选技能的 YAML 无法解析、名称不合法或描述缺失
- **THEN** 初始化返回包含该技能相对路径的格式错误，不发布部分可用目录

#### Scenario: 集合目录本身或更深层目录含技能说明

- **WHEN** skills_dir 自身存在 SKILL.md，或技能说明仅存在于两级及更深的子目录
- **THEN** 发现过程不将这些文件登记为技能，只检查直接子目录中的 SKILL.md

### Requirement: 固定且精简的 system 概要

系统 SHALL 在初始化后按名称固定排序保存技能概要。每个概要 SHALL 包含 `name`、`description` 及工作目录相对的 `SKILL.md` 入口 `path`。system SHALL 仅增加这些概要元数据和固定使用规则，不包含正文、附属内容、脚本输出或动态加载状态。文件读取、修改和执行 SHALL 不改变该概要快照；无技能时 SHALL 省略该块。

#### Scenario: 加载前后前缀稳定

- **WHEN** 同一运行器先读取概要匹配的技能，再读取正文和引用文件并运行脚本
- **THEN** 每次模型请求的 system 内容保持一致，新增详情只出现在后续历史中

### Requirement: 通用文件工具按需读取技能说明

技能说明 SHALL 复用 `read_file`，通过概要中的入口路径读取原始文件，包含 YAML 头及 Markdown 正文。固定规则 SHALL 引导模型先读取所选技能，并在 `has_more=true` 时继续读取完整说明再使用。文件工具 SHALL 不因目标为 `SKILL.md` 而增加特殊返回格式、自动资源清单或加载状态。

#### Scenario: 首次使用技能

- **WHEN** 模型根据概要中的 `path` 调用 read_file，文件超过本次分页限制
- **THEN** 工具返回原始文本片段、版本与续读位置，固定规则指导模型携带 expected_version 按 next_offset 续读至 has_more=false；版本变化时重新读取，未请求文件的内容不进入历史

#### Scenario: 重复读取仍返回说明

- **WHEN** 模型再次读取已在历史中出现过的技能
- **THEN** read_file 仍返回请求片段的当前原始文本，不返回已加载标记

### Requirement: 引用文件复用工作目录工具

固定规则 SHALL 说明技能中的相对引用以该 SKILL.md 所在目录为基准，拼成工作目录相对路径后通过 `read_file` 读取。读取和目录浏览 SHALL 统一遵守工作目录路径策略，不额外限制在某个技能目录内。工具 SHALL 只处理明确请求的文件或目录，不自动展开引用；二进制文件 SHALL 保持通用文本读取错误行为。

#### Scenario: 读取当前任务需要的引用

- **WHEN** `skills/report/SKILL.md` 引用 `references/forms.md`
- **THEN** 模型可调用 read_file 读取 `skills/report/references/forms.md`，结果不递归加载其中链接的其他资料

#### Scenario: 访问工作目录内的其他技能文件

- **WHEN** 模型通过合法工作目录相对路径读取另一个技能的文件
- **THEN** read_file 按通用路径策略执行，不要求匹配当前技能或已注册技能名；工作目录外路径仍被拒绝

### Requirement: 固定工具清单与名称冲突检查

系统 SHALL 在运行器初始化时按工作目录配置组合用户工具、MCP 固定入口和五个通用文件与 Python 入口，并在后续请求中保持工具定义与顺序不变。用户工具 SHALL 支持普通同步函数和显式 Tool 对象。技能概要只提供文件路径，系统 SHALL 不生成技能专属工具或动态参数枚举。启用的工具名称冲突时 SHALL 在初始化时报错。

#### Scenario: 无需动态注册技能工具

- **WHEN** 模型加载不同技能及其引用文件
- **THEN** 模型 API 的 tools 与加载前完全一致

#### Scenario: 本地函数占用内置名称

- **WHEN** 工作目录工具已启用，本地函数也命名为 `read_file`
- **THEN** 初始化报告名称冲突，不覆盖任一工具

#### Scenario: 自定义工具对象占用内置名称

- **WHEN** 工作目录工具已启用，用户注册的 Tool 对象也命名为 read_file
- **THEN** 初始化报告名称冲突，不覆盖任一工具

### Requirement: 技能详情沿用工具历史

通过 read_file 取得的技能说明和引用 SHALL 作为匹配助手调用的普通工具事件保存，并在保存成功后交付。后续请求 SHALL 从历史复用已读取内容，缺失时允许按相同路径重新读取。固定规则 SHALL 说明技能指导服从系统与用户要求，MCP 的结果视为数据规则 SHALL 明确限定在 MCP 范围。

#### Scenario: 保存读取结果失败

- **WHEN** 技能读取已经返回，但对应工具结果未能保存
- **THEN** 执行报告存储失败，不交付表示已保存的工具结果；后续恢复沿用缺失结果处理

### Requirement: 编写技能与概要刷新

配置工作目录后，通用文件工具 SHALL 能直接创建或修改技能正文、引用和脚本，不要求技能专属写权限配置。当前运行器 SHALL 不因这些写入热更新概要或工具清单；已有历史 SHALL 不被回写，后续显式读取 SHALL 反映当前文件内容。新建技能 SHALL 在新运行器初始化扫描并通过格式校验后进入概要目录。

#### Scenario: 同一轮编写新技能

- **WHEN** 模型创建一个新的合法技能目录和 `SKILL.md`
- **THEN** 文件保存成功，当前 system 不改变，新运行器能发现该技能

#### Scenario: 修改已经发现的技能正文

- **WHEN** 模型修改一个已发现技能的正文，再按其入口路径调用 read_file
- **THEN** 新结果包含当前正文，之前保存的结果保持原样，概要仍使用初始化快照
