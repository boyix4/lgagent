# workspace-command-execution Specification

## Purpose

定义 Agent 在授权工作区执行 Bash 命令的公开接口和执行环境选择规则。命令可以操作任务文件并交付产物，用户能够辨认实际运行位置、失败原因和可能已产生的副作用。

## Requirements

### Requirement: 工作区 Bash 工具

配置工作区时，Runner SHALL 提供内置 `bash(command, inputs=[], outputs=[])` 工具，替换内置 `run_python_script`。`command` MUST 是非空 Bash 命令字符串，`inputs` 和 `outputs` 是工作区相对文件路径列表。Bash 起始目录 SHALL 对应工作区。未配置工作区时 SHALL 不注册该内置工具。

#### Scenario: 执行工作区中生成的脚本

- **WHEN** Agent 在工作区写入 `report.py` 并通过 Bash 执行 `python report.py`，在远端执行时将该脚本声明为输入
- **THEN** 所选环境中可用的 Python 执行该脚本，本地工作区仍可通过文件工具访问

#### Scenario: 未配置工作区

- **WHEN** Runner 启动时没有配置工作区
- **THEN** 工具清单不包含内置 `bash`，也不包含旧的内置 Python 执行工具

### Requirement: 执行前选择单个后端

系统 SHALL 在实际 Bash 调用时选择后端。配置远端时 SHALL 使用远端并按调用创建临时沙箱。没有远端配置时 SHALL 检查本地隔离能力。只有本地隔离不可用且可信用户配置显式允许时 SHALL 选择宿主 Bash。宿主执行默认关闭。配置和工具参数 SHALL 分离。

#### Scenario: 只使用文件工具

- **WHEN** 用户仅聊天或读写工作区文件
- **THEN** 系统不创建远端沙箱，也不启动 Bash 进程

#### Scenario: 远端配置存在但沙箱不可用

- **WHEN** 配置的远端无法通过认证、建立连接或创建沙箱
- **THEN** 工具返回远端错误，不在本机执行命令

#### Scenario: 本地隔离不可用且用户允许宿主执行

- **WHEN** 没有配置远端，执行前确认本地隔离不可用，可信配置允许宿主执行
- **THEN** 工具通过可用的宿主 Bash 执行，并报告宿主机无沙箱

#### Scenario: 没有可用的隔离环境或宿主授权

- **WHEN** 没有配置远端，本地隔离不可用，且宿主执行未开启
- **THEN** 工具返回 `sandbox_unavailable`，聊天和文件工具可继续使用

### Requirement: 运行环境访问边界

本地隔离环境 SHALL 限制可见文件、进程与网络，默认断网，并在用户命令前验证隔离规则可以建立。远端配置 SHALL 由部署方设置资源和网络策略。客户端 SHALL 为每次远端调用请求默认拒绝的网络策略，使用独立的 execd 访问令牌，并在运行用户命令前检查 execd 初始化鉴权。远端用户命令 SHALL 以非特权用户执行。执行环境 SHALL 仅收到必要的环境变量。宿主执行 SHALL 明确使用宿主账户权限。

#### Scenario: 已安装隔离程序但实际策略无法建立

- **WHEN** 本机可发现隔离程序，实际策略预检失败
- **THEN** 系统将该后端视为不可用，并按宿主授权规则处理

#### Scenario: 隔离执行访问工作区外测试文件

- **WHEN** 在本地隔离环境中运行的命令尝试访问未授权的宿主测试文件或连接宿主测试服务
- **THEN** 访问被隔离环境阻止

#### Scenario: 远端沙箱未启用 execd 初始化鉴权

- **WHEN** 远端工作区初始化检查发现 execd 初始化鉴权未启用
- **THEN** 工具报告 `remote_setup_failed`，并尝试销毁已创建的沙箱，用户命令不执行

### Requirement: 远端文件交换

远端执行 SHALL 仅上传 `inputs` 声明的工作区普通文件，命令成功后仅回传 `outputs` 声明的普通文件。传输 SHALL 校验相对路径、链接及大小。声明产物的目标版本 SHALL 在执行前记录。写回 SHALL 复核目标版本，冲突时保留本地文件并报告对应产物状态。本地执行直接在其授权范围内读写工作区。

#### Scenario: 跨 Bash 调用保留产物

- **WHEN** 命令在远端沙箱内使用声明的输入生成 `report.md`，且该文件列入输出
- **THEN** 文件写入本地工作区，即使远端沙箱已销毁，后续文件工具仍可读到该文件

#### Scenario: 远端产物回传遇到本地编辑

- **WHEN** 在远端执行期间，用户修改了一个声明的本地产物目标
- **THEN** 保留用户的版本，在结果中报告该产物冲突和命令的实际退出状态

#### Scenario: 传输路径越界或指向链接

- **WHEN** 模型声明的传输路径在工作区外，或输入、远端产物指向链接
- **THEN** 工具拒绝对应传输，且不会读取或覆盖链接指向的文件

### Requirement: 有界输出与真实结果

工具 SHALL 返回实际选用的后端、可得的退出码、stdout、stderr、截断标记和执行状态。默认命令超时 SHALL 为 60 秒，stdout 和 stderr 合计保存上限 SHALL 为 64 KiB。达到上限后 SHALL 停止累积并继续消费输出，直到退出、超时或取消。

#### Scenario: 命令非零退出并产生大量输出

- **WHEN** Bash 命令的输出超过配置上限并以非零状态退出
- **THEN** 工具返回真实退出码、受限输出和截断标记

### Requirement: 命令生命周期与结果恢复

工具 SHALL 在完整调用保存后才启动命令。一旦为调用提交命令，系统 SHALL 不自动重试或切换后端。超时、取消或 Runner 关闭时 SHALL 清理受管理进程或请求销毁远端临时沙箱。命令可能已执行且结果不可知时 SHALL 返回 `execution_outcome_unknown`。客户端 SHALL 在创建远端临时沙箱时设置有效期，远端服务 SHALL 根据有效期回收失联沙箱。

#### Scenario: 命令执行后远端断连

- **WHEN** 已发出的命令请求断连，执行状态无法确认
- **THEN** 返回结果未知，尽力清理已知的远端沙箱，不在任何后端重跑

#### Scenario: 运行器关闭时仍有命令

- **WHEN** Runner 关闭或用户取消时有在途 Bash 调用
- **THEN** 系统停止受管理进程或请求销毁远端沙箱，并保存可得的输出和实际清理状态
