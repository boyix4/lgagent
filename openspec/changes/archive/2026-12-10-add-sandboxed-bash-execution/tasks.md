# Tasks

## 1. 工具接口、配置与路由

- [x] 1.1 定义 Bash 工具参数和通用结果，接入 `Runner`、工具提示词和技能示例。测试配置工作区时仅注册新执行工具、无工作区时不注册，并保留工具名冲突检查。
- [x] 1.2 增加 Bash 执行和沙箱配置，移除旧 `[scripts]` 配置。更新配置示例，并测试限制校验、宿主执行默认关闭，以及服务凭据不出现在结果或错误中。
- [x] 1.3 在命令调用时按可信配置选择后端。用独立路由测试覆盖无执行调用、远端配置错误、Bubblewrap 预检失败和宿主授权，验证选定后端的失败不会触发另一次命令执行。

## 2. 本地 Bash 执行

- [x] 2.1 实现带环境变量筛选的宿主 Bash 执行和 Bash 可执行文件发现，更新 Linux 与原生 Windows 使用说明。验证当前工作目录、实际退出码、UTF-8 输出、截断及宿主标记。
- [x] 2.2 增加 Bubblewrap 能力预检与启动参数。在支持的 Linux 或 WSL2 上用临时目录和测试服务验证工作区内写入、工作区外访问限制、网络边界及环境隔离。记录不支持平台的提示和使用先决条件。
- [x] 2.3 接入本地超时、取消和关闭后的进程树清理。通过限时命令与子进程测试验证可以回收并保留已捕获输出。

## 3. OpenSandbox 与文件回传

- [x] 3.1 封装可选 OpenSandbox SDK，使用按调用创建的沙箱运行 Bash，并设置命令超时与沙箱有效期。提供单机 Docker 服务配置说明。用替身测试验证创建、执行、清理及不可用错误。
- [x] 3.2 实现受限的输入上传和产物回传，更新工具说明与文件传输示例。测试二进制普通文件、越界及链接拒绝、传输上限和产物版本冲突。
- [x] 3.3 接入远端输出截断、取消和断连恢复。使用替身测试验证成功与失败退出结果、已知沙箱清理、命令提交后断连的 `execution_outcome_unknown` 以及无自动重跑。

## 4. 端到端验收

- [x] 4.1 通过 Runner 验证本地后端写入 Python、调用 Bash 和读取产物的完整链路。
- [x] 4.2 运行项目回归测试，验证工作区、技能、MCP 和事件保存顺序。记录真实环境验收里可用的后端以及通过情况。
- [x] 4.3 在已部署的 OpenSandbox Docker 服务上运行真实 Runner 集成测试，验证创建沙箱、上传 Python 脚本、执行 Bash、回传并读取产物，以及销毁沙箱。测试入口为 `tests/test_remote_bash.py` 中的 `RemoteDockerIntegrationTests`，通过 `LGAGENT_TEST_OPENSANDBOX_URL` 指定测试服务地址。

## Workflow follow-up
- 2026-12-09 真实 OpenSandbox Docker 端到端验收通过，结果由用户确认。
- 2026-12-10 Windows 回归共 137 项，134 项通过，包括 Git Bash 和 OpenSandbox SDK 替身测试。该次回归跳过真实 Bubblewrap、真实 OpenSandbox Docker 及 POSIX 文件名测试。
- Ubuntu 26.04（WSL2）上的 Bubblewrap 0.11.1 通过真实隔离测试。Runner 在 WSL 原生目录和 Windows 挂载目录均通过本地写入、执行、读回和超时验收。
- WSL2 默认回归共 137 项，115 项通过。21 项真实 PostgreSQL 测试和 1 项真实 OpenSandbox Docker 测试因缺少可用服务而跳过。
- 归档本变更时，`add-workspace-skills` 的增量规范仍在活动变更中。其 `local-skill-scripts` 已由 `workspace-command-execution` 取代。后续同步 `workspace-file-access` 时，工具注册场景应采用 `bash`，以当前主规范为准。
