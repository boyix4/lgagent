# Proposal

## Why

现有会话只保存在内存中，退出后无法恢复。需要在保留当前会话服务用法的基础上抽出抽象类，并增加 PostgreSQL 持久化，首要原则是设计简单。

## What Changes

- 保留内存实现，增加 PostgreSQL 实现，二者继承 BaseSessionService。
- 保留 locked、get_events、get_round_status、append_events、set_round_status 的名称和职责，涉及数据库的读写统一异步。
- PostgreSQL 使用 SQLAlchemy 异步接口及 ORM 表模型、两张业务表和连接级 advisory lock；一次执行始终使用同一条持锁连接，每次事件追加使用短事务。
- 事件和轮次状态分别保存；异常重启后在持锁范围内，根据当前 round_id 的已保存事件校正遗留状态。
- 缺失工具结果补记结果未知通知，然后按正常对话流程调用模型；通过 Prompt 和用户普通消息决定是否重新调用工具。
- 服务选择沿用现有 session_service 显式注入，默认内存；增加关闭数据库连接所需的 aclose，不另建配置工厂和资源协调框架。
- **BREAKING**：会话读写改为 await。round_id、round_status 的命名重构已在此前提交中完成；本次实现持久化会话和统一异步读写接口。

## Capabilities

### New Capabilities

- `session-storage`：定义可替换会话服务、用户隔离、有序保存、执行互斥及异常后继续对话的行为。

### Modified Capabilities

无。现有流式和协作取消行为沿用，不改动其他 change 的文件。

## Impact

- 影响会话抽象、PostgreSQL 实现、Runner 和 Loop 的异步保存调用，以及相关测试和示例。
- PostgreSQL 可选依赖仅使用 SQLAlchemy 异步支持和 asyncpg。
- 本次包含持久化会话实现、异步调用适配、测试、PostgreSQL 样例及对应规划记录；已完成的 round 命名整理保持不变。
