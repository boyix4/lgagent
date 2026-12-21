# Proposal

## Why

LGAgent 需要让主 agent 在推进自身任务的同时委派独立子任务，并在同一对话中收取结果或补充指令。

## What Changes

- 在 `Runner` 注册子 agent，支持独立会话、异步委派和后续任务。
- 通过会话收件箱投递子 agent 的消息和结果，沿用现有 `AgentEvent`。
- 明确等待、手动中断及 PostgreSQL 保存回报的时机。

## Capabilities

### New Capabilities

- `multi-agent-execution` 定义父子会话、委派工具、回报投递和中断行为。

### Modified Capabilities

## Impact

影响 `Runner`、模型调用前的消息投递，以及内存和 PostgreSQL 会话服务。PostgreSQL 初始表结构包含父子会话关系。
