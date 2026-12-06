# Spec Delta

## Purpose

为 Agent 提供由用户选定工作目录的目录浏览和文本文件操作，统一规定路径边界、读写规则、精确修改和错误反馈，使普通业务文件、技能说明与脚本能够复用同一套文件工具，并明确这些检查所覆盖的范围。

## ADDED Requirements

### Requirement: 可选工作目录与工具启用条件

系统 SHALL 允许调用方配置一个现有工作目录，并在初始化时固定其实际路径。配置工作目录时 SHALL 启用五个通用文件与 Python 工具，不要求配置或发现技能。未配置工作目录时 SHALL 不启用这些新增工具，并保持现有函数及 MCP 行为；仅配置技能目录而未配置工作目录时 SHALL 在初始化时报错。

#### Scenario: 未启用工作目录能力

- **WHEN** 调用方使用不含工作目录和技能目录的配置
- **THEN** 模型工具清单不增加文件或 Python 脚本工具，原有对话及工具流程继续可用

#### Scenario: 只配置工作目录

- **WHEN** 调用方配置 workspace，但未配置 skills_dir 或技能目录为空
- **THEN** 模型工具清单仍包含 `list_directory`、`read_file`、`write_file`、`edit_file`、`run_python_script`

#### Scenario: 缺少工作目录

- **WHEN** 调用方指定技能目录但未指定工作目录
- **THEN** 初始化失败，系统不扫描或读取技能文件

### Requirement: 每次文件操作检查路径

模型调用的文件工具 SHALL 只接受工作目录相对路径。系统 SHALL 在每次目录浏览、读取、写入和修改前检查目标实际路径；新建文件及父目录时 SHALL 检查已有父目录及后续创建位置。越界、Windows 驱动器相对路径、设备路径等特殊路径 SHALL 被拒绝，失败结果 SHALL 不包含目录外文件内容。

#### Scenario: 上级路径越界

- **WHEN** 模型请求读取 `../outside.txt` 或传入一个绝对路径
- **THEN** 工具返回路径错误，不读取目标内容

#### Scenario: 新建目标的父目录越界

- **WHEN** 待写入文件尚不存在，但其已有父目录实际位于工作目录外
- **THEN** 工具拒绝创建父目录或文件

### Requirement: 拒绝经链接访问文件

首版文件工具 SHALL 拒绝访问工作目录内路径经过的符号链接和 Windows junction，不跟随链接读取或写入。列目录 SHALL 能报告链接条目的名称和类型，但 SHALL 不遍历或读取其目标。合法目录中存在普通名称前缀相同的外部目录时，系统 SHALL 不将它视为授权范围。

#### Scenario: 链接指向目录外

- **WHEN** 模型请求读取经符号链接或 junction 指向工作目录外的文件
- **THEN** 工具返回链接路径错误，不读取外部文件

#### Scenario: 相同字符串前缀不代表位于目录内

- **WHEN** 工作目录为 `work`，操作目标实际位于并列目录 `work-backup`
- **THEN** 工具拒绝该操作

### Requirement: 统一的工作目录读写规则

工作目录内的技能文件和普通业务文件 SHALL 遵守相同的路径、写入和修改规则。系统 SHALL 允许通过通用文件工具直接创建或修改技能说明、引用、资源和脚本，不要求额外的技能写权限开关。技能正文、工具参数或 `allowed-tools` 元数据 SHALL 不能扩展工作目录范围。

#### Scenario: 直接修改技能文件

- **WHEN** 模型通过合法的 write_file 或 edit_file 参数修改工作目录内的技能文件
- **THEN** 工具按与普通文件相同的规则执行，不要求额外授权参数

#### Scenario: 元数据不能扩大访问范围

- **WHEN** 技能正文或元数据要求写入工作目录外的文件
- **THEN** 文件工具仍拒绝越界路径，不改变配置根目录

### Requirement: 有限目录浏览与文本读取

系统 SHALL 提供固定的 `list_directory` 和 `read_file`。目录浏览 SHALL 按名称稳定排序并仅返回直接条目；两者 SHALL 支持从零开始的 offset 和 1–1000 的 limit，并返回 `has_more`、`next_offset`。文本读取 SHALL 使用 UTF-8，单次内容最多 64 KiB，并返回文件 version。二进制文件及单行超过返回上限的文本 SHALL 返回明确错误，跳过的行 SHALL 接受相同检查，不返回无法继续推进的片段。

#### Scenario: 分段读取文本

- **WHEN** 模型读取一个超过本次行数或返回大小限制、且单行均可返回的文本文件
- **THEN** 结果只包含当前片段，并通过续读位置和 `has_more` 明确说明尚有内容

#### Scenario: 到达文件末尾

- **WHEN** 读取 offset 到达或超过文本末尾
- **THEN** 结果返回空内容、`has_more=false` 和 `next_offset=null`

### Requirement: 显式覆盖的文件写入

系统 SHALL 提供固定的 `write_file(path, content, overwrite=False, expected_version=None)`，使用 UTF-8 写入文本，并允许在工作目录内逐层检查和创建缺少的父目录。默认 SHALL 不覆盖已有文件；覆盖已有文件 SHALL 要求显式允许并提供匹配的已读版本。写入失败 SHALL 不将半截内容报告为成功，成功结果 SHALL 返回路径、写入大小及新版本，不重复回传完整正文。

#### Scenario: 默认保护已有内容

- **WHEN** 文件已存在，模型未显式传入 `overwrite=True`
- **THEN** 工具返回 `file_exists`，原文件内容保持不变

#### Scenario: 创建新技能文件

- **WHEN** 已配置工作目录，模型写入尚不存在的 `skills/report/SKILL.md`
- **THEN** 工具在工作目录内创建所需父目录并保存完整内容

### Requirement: 精确修改文本文件

系统 SHALL 提供固定的 `edit_file(path, old_text, new_text, expected_version=...)`，并要求与已读版本一致。`old_text` SHALL 非空且必须在当前文件中恰好出现一次，成功时 SHALL 只替换这一处并返回新版本。零匹配或多处匹配 SHALL 返回明确错误并保持文件内容不变。

#### Scenario: 唯一片段修改

- **WHEN** 原片段在文件中恰好出现一次
- **THEN** 工具只修改该片段，其他文本保持不变

#### Scenario: 修改位置不明确

- **WHEN** 原片段不存在或出现多次
- **THEN** 工具返回匹配错误，不对文件作部分修改

### Requirement: 基于已读版本检测文件变化

系统 SHALL 允许 read_file 通过可选 expected_version 校验续读版本；覆盖已有文件和编辑文本 SHALL 要求提供已读版本，并在提交前再次校验。未提供已读版本的覆盖 SHALL 返回 `file_not_read`，版本不一致 SHALL 返回 `file_changed`。固定工具规则 SHALL 指导调用方在版本变化后重新读取并决定修改，不自动套用旧内容。版本检测 SHALL 不被表述为跨进程原子事务。

#### Scenario: 覆盖已有文件却未读取版本

- **WHEN** 调用方对已有文件设置 overwrite=true，但未提供 expected_version
- **THEN** 工具返回 file_not_read，原文件保持不变

#### Scenario: 读取后文件被修改

- **WHEN** 调用方携带已过期的版本进行分页读取、覆盖或编辑
- **THEN** 工具返回 file_changed，不返回混合版本的续读结果或提交该修改

#### Scenario: 同进程运行器共享同一文件

- **WHEN** 同一进程内的不同工作目录实例使用同一已读版本修改同一目标文件
- **THEN** 对该文件的受控修改串行完成，先前修改使版本变化后，后续修改不能再次使用旧版本提交

### Requirement: 文件写入和全文编辑大小限制

系统 SHALL 通过 `[files].max_file_bytes` 配置文件写入和全文编辑的正整数大小上限，默认 1048576 字节。写入内容、全文编辑前的原文件以及编辑结果 SHALL 分别接受 UTF-8 字节数或实际文件大小检查，超限 SHALL 返回 `content_too_large` 并保留原有文件。分页读取 SHALL 使用独立的每页限制，不因全文超过该上限而直接拒绝分页。

#### Scenario: 写入或编辑内容超限

- **WHEN** 写入内容、待全文编辑的原文件或编辑结果超过配置上限
- **THEN** 工具返回 content_too_large，不提交该写入或修改

#### Scenario: 分页读取较大的文本

- **WHEN** 文本全文超过文件写入上限，但请求片段满足文本读取限制
- **THEN** read_file 仍按分页约定返回内容及续读位置

### Requirement: 工作目录权限的适用范围

系统 SHALL 将内置文件工具的路径检查与本地脚本、注册 Python 函数和 MCP 服务的执行权限区分，并在使用说明中明确前者不构成后者的运行环境隔离。同一个运行器的文件工具 SHALL 共享调用方配置的工作目录，不将对话历史的用户隔离表述为文件系统隔离。

#### Scenario: 多会话共享工作目录

- **WHEN** 同一个运行器服务多个用户或会话
- **THEN** 文件工具访问同一配置根目录，使用说明指引需要独立文件范围的调用方使用独立运行器和工作目录
