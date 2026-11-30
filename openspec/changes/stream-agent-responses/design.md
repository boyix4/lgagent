# Design

## Context

LangGraph 负责模型与工具的路由，Runner 负责交付和会话保存。会话需要在执行期间允许读出已保存事件，也需要阻止同一会话并发推进两轮。

## Goals / Non-Goals

**Goals**

- 在现有 Agent、Loop、Runner 和 session service 的边界内实现流式消费和协作式取消。
- 保证完整事件的保存顺序，保留 loop 实际停止前交付的中断上下文。

## Decisions

- Runner 的 `run()` 是异步生成器。独立的 asyncio 任务消费 LangGraph 的 `astream()`，调用方通过 `Runner.cancel(session_id, user_id=...)` 请求停止，并继续消费到流结束。Runner 内部按会话管理 asyncio 取消信号和事件队列。
- LangGraph 的 State 接收会话事件。中断的助手事件参与历史回放，其中的工具参数仍处于未完成状态。模型节点通过 LiteLLM 异步流生成增量，模型和工具节点通过 `custom` 流交付 Event。完整事件在节点发送前保存。
- 每个会话使用 asyncio 执行锁。取消后 Runner 继续交付缓冲中的事件，直到 loop 停止。中断收尾时，Runner 将当前响应交付的文本、推理和工具调用片段聚合成一条助手事件交给 session service，保存轮次状态后结束事件流。构造后续请求时，按助手角色回放这条事件里的文本，再发送原样的用户新消息。
- 取消检查覆盖模型读取和工具启动。在途同步工具完成后保留真实结果，余下工具保存带原调用 ID 的取消结果。

## Risks / Trade-offs

取消通过 asyncio 信号结束正在读取的模型任务。同步工具在 `asyncio.to_thread()` 中运行，已开始的工具返回后才完成取消收尾。
