# Design

## Context

`Runner` 管理整轮执行、取消和事件持久化，`AgentLoop` 推进模型与工具调用。会话服务按 `(user_id, session_id)` 加锁，PostgreSQL 在整轮执行中占用一条持锁连接。变更动机见[提案](proposal.md)，对外行为见[规格](specs/multi-agent-execution/spec.md)。

## Goals / Non-Goals

**Goals**

- 复用现有轮次执行、会话锁和事件发布流程，支持独立子会话并行执行。
- 让回报的会话归属、来源轮次和保存时机在等待、中断及恢复时可判定。

**Non-Goals**

会话服务保存子会话登记和待投递回报。运行中的任务和排队指令仅保留在当前 Runner，进程重启后不会自动重放。

## Decisions

### 1. Runner 装配 Agent 并调度任务

通过 `Runner(..., subagents=...)` 显式装配子 agent，启动时校验父子 agent 的 `author` 唯一。固定团队可以随 `Agent` 一起定义，当前设计允许同一个父 `Agent` 在不同入口装配不同的协作者。每个 agent 使用自己的工具清单和 `AgentLoop`，共用现有轮次执行入口。`Runner.run()` 以 `author="user"` 保存用户输入，子轮入口用父 agent 的 `author` 标记委派内容。

会话服务按父 `SessionKey` 和子 `author` 登记子会话，重复 `spawn_agent` 返回同一子会话。`spawn_agent` 和 `followup_task` 先校验并预登记，工具结果提交后由 `Tool.after_publish` 调度。回调只处理成功受理的结果。保存失败时保留未启动的会话供再次委派，恢复时沿用 `execution_outcome_unknown` 处理旧工具请求。子任务启动时自行获取会话锁，隔离父任务的 `ContextVar` 连接绑定。每个子会话按序执行已受理的任务。

子 agent 调用 `send_message(message)` 时，问题作为本轮回报，剩余工具调用记录跳过结果。提问和正常答复都以 `completed` 结束，释放锁后由 Worker 统一投递。父 agent 可通过 `followup_task` 开启新一轮。等待超时后，`list_agents()` 可查询当前父会话下的子会话状态，由父 agent 决定是否继续等待。

### 2. 父子关系由会话服务记录

主会话的 `author` 由当前执行的 Agent 决定，子会话的 `author` 在创建后固定。内存实现由 `_Session` 保存可空父 `SessionKey`、子会话索引和消息队列。PostgreSQL 对 `(parent_session_pk, author)` 施加唯一约束。PostgreSQL 的 `sessions.parent_session_pk` 是指向 `sessions.id` 的可空外键。对外 `session_id` 的唯一性依赖用户范围，内部主键可直接作为外键目标。建立关系时校验同用户且父会话有效，关系在创建子会话时写入。通过 `BaseSessionService` 的子会话接口创建和读取关系。

发送方向由当前 `SessionKey` 和已记录的直接父子关系决定。子会话只加载自己的历史和明确收到的任务输入。子轮仅把回报放进父收件箱，父轮在自己的执行锁内追加父会话事件。这样即使父轮持锁等待，子轮也能投递回报。

### 3. 收件箱跨轮保留，Loop 在模型请求前投递

会话服务维护各父会话的 FIFO 收件箱。子轮入队后通知正在运行的父轮。`wait_agent` 在等待前检查存储，定期复查其他 Runner 提交的回报，同时响应取消和超时。父轮结束时释放唤醒信号，子任务队列排空时释放 worker。

`AgentLoop` 在一批工具结果全部保存后、下一次模型调用前走统一收件入口。父轮逐条 `publish()`，在同一事务内设置队首记录的 `session_inbox.consumed_at` 并写入 `session_events`，提交后将事件加入图状态并发布到父事件流。已提交的回报在父 session 里的 `seq` 决定其顺序，回报的 `author` 和 `round_id` 保留来源。等待、超时和父轮结束后到达的回报都可以由后续模型调用接收。

回报使用现有 `AgentEvent` 和完整的 `AssistantContent`。序列化模型输入时，以带作者标记的 `assistant` 消息呈现正文。要求以 `user` 消息结尾的后端，由运行时在该次请求附加标明来源的继续提示。流式聚合以本轮生成的助手增量为输入，父轮的完成标记由自身的最终答复设置。工具恢复跳过已识别的子回报，从原请求提取 `round_id`、`tool_call_id` 和工具名，也能处理旧作者留下的工具请求。历史末尾的子回报可作为继续请求模型的输入。

### 4. 按轮次中断，父轮负责已接手的写入

手动停止绑定目标 `SessionKey` 与 `round_id`。迟到的停止只匹配原来的运行。单独中断父轮时，`wait_agent` 响应取消，父轮完成已接手的回报写入和自己的收尾，随后释放锁。剩余回报和迟到回报留在父收件箱，等待用户继续会话。PostgreSQL 按父轮 `round_id` 检查父轮的最终答复，已写入父历史的子回报仍使用各自的来源轮次。

显式停止父轮及子任务时，`Runner` 先标记受影响的子任务正在停止并撤下排队任务，再向正在执行的父子轮发送协作取消。父轮结束后，用户仍可按父会话停止其在途子任务，后续用户轮次可以重新委派。实际已启动的工具按现有收尾规则保存结果。关闭 `Runner` 时停止全局受理，等待已登记的父子执行收尾后释放 MCP 和会话资源。

## Risks / Trade-offs

- **连接池耗尽** → PostgreSQL 父轮等待时仍占用连接，部署时按父子轮总并发预留容量。子轮沿用连接池的有限等待，取连接超时回报启动失败。
- **提交结果未知** → 结束本轮并报告投递结果未知。下轮重新读取历史和收件箱。已提交的回报在收件箱中标记为已消费，回滚的回报仍在队首。
- **只停父轮后子任务仍在执行** → 用户操作明确标识停止范围。已受理的子任务可以继续使用授权的工作区，用户可显式停止这些任务。

## Deployment

新库使用 ORM 或 `sql/postgresql/001_init.sql` 初始化，按父子轮总并发配置连接池。
