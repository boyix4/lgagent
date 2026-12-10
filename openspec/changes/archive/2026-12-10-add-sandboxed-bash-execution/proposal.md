# Proposal

## Why

LGAgent 的工作区工具只能启动 Python 脚本，并使用宿主 Python 的权限和环境变量。Agent 需要统一的命令入口来执行 Python、构建和测试，同时让部署方控制命令能访问的文件和运行环境。

## What Changes

- **BREAKING** 在工作区工具清单中以 `bash(command, inputs=[], outputs=[])` 替换 `run_python_script`，同时更新内置提示和技能示例。
- 首次命令调用时按配置选择执行后端。远端采用 OpenSandbox API，服务器使用 Docker。未配置远端时检查 Linux 或 WSL2 内的 Bubblewrap。宿主 Bash 只在前两项均不适用且用户显式允许时启用。
- 远端命令仅接收声明的输入和指定目录中的产物写回，继续由本地工作区给文件工具提供统一视图。
- 保留执行超时、输出上限和取消语义。命令提交后出现失败或结果未知时，通过原后端的状态和错误报告结果。
- 第一版以单机 Docker 部署 OpenSandbox，按 Bash 调用临时创建并销毁远端沙箱。原生 Windows 可显式选择宿主 Git Bash。

## Capabilities

### New Capabilities

- `workspace-command-execution` — 工作区 Bash 接口、后端选择、文件交换和执行生命周期。

### Modified Capabilities

## Impact

- 涉及 Runner 的工具注册、命令执行模块、配置与提示，以及工作区文件传输的读写边界。
- 远端配置涉及 OpenSandbox SDK、服务访问凭据与受控运行镜像。本地依赖取决于所选后端。
- 使用 `[bash]` 设置超时和输出上限。`[scripts]` 随旧执行工具移除。
- 主规格目录目前为空。已完成的 `add-workspace-skills` 变更仍记录原 Python 工具及注册条件。本变更定义替代行为，后续归档时需协调这些重合要求。
