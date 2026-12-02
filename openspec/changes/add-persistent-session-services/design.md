# Design

## Context

本轮实现内存与 PostgreSQL 两种会话服务，原则是保留现有用法、减少新概念。round_id 与 round_status 命名已在此前提交中完成；持久化和异步接口现已实现，并通过真实 PostgreSQL 集成测试。动机见 [proposal.md](proposal.md)。

## Goals / Non-Goals

**Goals:**

- 一个抽象类、两个实现、两张业务表，沿用现有五个方法名。
- 事件按顺序保存，完整事件保存后交付，同一会话只由一个执行推进。
- 异常后读取已保存上下文继续对话，用户通过普通消息决定是否重新调用工具。

**Non-Goals:**

- 本轮不做其他存储后端、执行审计、工具恰好一次、自动故障接管或审批系统。
- 不为未来需求提前引入通用仓储、额外状态对象、专用排队框架和复杂配置工厂。

## Decisions

### 1. Minimal API

BaseSessionService 保留 locked、get_events、get_round_status、append_events、set_round_status，并增加释放数据库资源的 aclose。读写改为异步；locked 仍返回异步上下文管理器。InMemorySessionService 和 PostgresSessionService 直接继承该抽象，不增加中间服务层或公共上下文对象。

- get_events 只读取事件并返回独立副本。
- get_round_status 只读取轮次状态，不重复加载历史。
- append_events 只负责追加一批事件，每批在一个短事务内全部成功或回滚。
- set_round_status 保留状态更新职责。只增加可选 round_id 参数，用于开始执行时记录当前标识；未传时保留已有标识。
- aclose 由创建服务的调用方在所有执行结束后调用，内存实现无需释放数据库资源。

下面仅示意 Runner 的主流程，省略现有工具、流式和异常分支：

```python
async with service.locked(session_id, user_id=user_id):
    history = await service.get_events(session_id, user_id=user_id)
    previous = await service.get_round_status(session_id, user_id=user_id)
    # 校验续聊或重试条件，再开始本次执行。
    await service.set_round_status(
        session_id, "running", user_id=user_id, round_id=round_id,
    )
    if message is not None:
        await service.append_events(session_id, [message], user_id=user_id)
    # 完整模型事件及工具结果仍逐条追加，保存后才交付。
    await service.append_events(session_id, [answer], user_id=user_id)
    await service.set_round_status(session_id, "completed", user_id=user_id)
```

同一会话的所有写入都遵守相同执行锁。Runner 持锁后分别读历史和状态即可，使用数据库默认隔离级别。整个执行不保留长事务。

PostgreSQL 在服务内部用任务局部变量绑定当前持锁连接；同一服务可并行处理多个会话，不能共享一个 self.connection。LangGraph 子任务继承该绑定，退出或断连时共享的有效标记失效。读写操作按现有事件顺序串行调用，不增加后台写队列。写方法在没有当前绑定时取得短时会话锁，有绑定时直接复用。

实现仅拆分 base.py、memory.py、postgres.py 及 __init__.py。两个 ORM 行模型直接放在 postgres.py；继续复用现有 AgentEvent 和 RoundStatus，不建立额外领域对象层。

### 2. Minimal Tables

SQLAlchemy 异步接口及 ORM 表模型配合 asyncpg。保留当前读写、恢复及问题排查需要的字段：

| sessions 字段 | 类型 | 用途 |
| --- | --- | --- |
| id | BIGINT 主键 | 内部会话主键 |
| user_id | TEXT，可空 | 真实用户标识，NULL 表示匿名 |
| session_id | TEXT | 对外会话标识 |
| round_id | VARCHAR(32)，可空 | 当前或最近一次整轮执行标识 |
| round_status | VARCHAR(16)，可空 | running/completed/cancelled/failed |
| created_at | TIMESTAMPTZ | 会话创建时间 |
| updated_at | TIMESTAMPTZ | 会话最近一次成功写入时间 |

实名用户使用条件唯一索引 (user_id, session_id) WHERE user_id IS NOT NULL；匿名用户使用 (session_id) WHERE user_id IS NULL。标识校验非空但保留原值，区分大小写。

| session_events 字段 | 类型 | 用途 |
| --- | --- | --- |
| session_pk | BIGINT 外键 | 引用 sessions.id |
| seq | BIGINT | 会话内顺序 |
| round_id | VARCHAR(32)，可空 | 事件所属整轮执行 |
| payload | JSONB | 完整 AgentEvent |
| created_at | TIMESTAMPTZ | 事件保存时间 |

时间统一按 UTC 记录，由数据库生成。创建会话时 created_at 与 updated_at 使用同一时间；追加事件、更新轮次状态或校正遗留状态时，在相应写事务内刷新 sessions.updated_at，事务回滚不改变它，普通读取不刷新它。session_events 仅追加，created_at 在插入时生成，之后保持不变。时间字段用于排查，事件顺序仍由 seq 决定。

事件主键为 (session_pk, seq)。持锁后在追加事务中读取当前最后序号并分配后续序号；查询使用 ORDER BY seq。主键索引已经支持历史读取，首版不加暂无查询用途的其他索引或辅助字段。

payload 使用 model_dump(mode="json") 写入、AgentEvent.model_validate 读回，保持追加不修改。列 round_id 与载荷一致；Runner 开始新输入时给用户事件关联当前标识。显式重试生成新标识，不重复插入原用户输入。round_status 表示最近轮次结果，不是完整执行审计。

### 3. PostgreSQL Lock and Resource Lifetime

会话行通过唯一约束创建或取得，先提交该事务、释放行锁，再用内部主键取得连接级 advisory lock。不能持有创建会话的行锁等待执行锁，以免与当前执行更新状态形成死锁。一次执行的读写始终绑定该物理连接，状态和事件各用自己的短事务。开始等待模型前结束获取锁语句及读取语句的事务。

执行锁使用 pg_try_advisory_lock，被占用时立即报告忙碌，由调用方决定何时重新发起。连接池配置有限的取连接等待；它不代替数据库锁等待机制。首版不增加排队、自动重试或运行准入系统，池大小按部署并发需求设置。

正常退出先结束未完成事务，再显式解锁、归还连接。断连或提交结果未知时结束本轮，绑定不能重新验证或换连接续写；finally 也不能通过新连接补写状态。释放结果不确定时关闭物理连接，避免遗留锁进入连接池。

数据库检测到旧连接结束后释放锁；锁尚未释放时其他实例等待或报告忙碌，不根据超时强行接管。数据库连接级锁要求直连或会话池部署。

服务通过现有 Runner(session_service=...) 注入，Runner 默认仍使用内存。PostgreSQL 实现从自己的模块显式导入，数据库依赖可选；不增加 RunnerConfig 后端工厂。调用方在结束所有运行后 await service.aclose，不增加 Runner 的资源所有权协调框架。

### 4. Separate Event and Status Writes

保留 append_events 与 set_round_status，不强制把两种职责合成新接口。执行开始时先保存 running 和本次 round_id，再追加用户输入；结束时先保存最终事件，再更新终态。正常运行期间可以短暂看到事件已保存、状态仍为 running。

PostgreSQL 服务取得会话锁后，对遗留 running 做一次内部校正；此时没有其他持锁执行。只检查 sessions.round_id 对应的事件，不能用上一个轮次的最后答复判断当前轮次：

| 当前标识对应的已保存事件 | 校正结果 |
| --- | --- |
| 最后是完整且无工具调用的助手事件 | completed |
| 最后是带 status 的中断助手事件 | 使用该事件的 cancelled/failed |
| 无本轮事件，或停在用户、工具请求、工具结果 | failed |

没有持久化的取消意图无法凭空恢复；若没有足够事件依据，就把遗留 running 记为 failed。已保存的终态不被启动时批量覆盖。初始化历史允许标识为空，但 Runner 开始执行时必须记录新的标识。

这段校正只处理崩溃窗口，不新增公开恢复 API。只读 get_events/get_round_status 不加执行锁、不修改状态；Runner 正常仍在 locked 内读取它们。

### 5. Continue Conversation After Missing Tool Results

目前 Loop 的入口遇到未配对的完整工具请求会直接执行工具。因此，异常恢复时先根据历史给缺失结果补一条同 tool_call_id 的普通 ToolContent，result 明确为 execution_outcome_unknown，说明工具可能已执行但结果未保存。这也补齐模型消息链；它不声称工具尚未执行、成功或被用户取消。

这一步复用 pending_tool_calls 和 append_events，仅处理异常遗留的完整请求，不把半截 partial 参数当作可执行工具。补记后的旧调用已有结果消息，程序不直接重放它；之后按正常 Loop 进入模型节点。

Prompt 要求模型结合真实结果、未知通知和用户消息，说明缺失项并询问是否重新执行。用户普通回复后，模型按既有工具机制生成新的调用；程序不单独解析批准文本，不添加审批参数、元数据或许可记录。已保存结果不主动重放，新的调用与新结果按常规保存。

这里采用用户指定的 Prompt 行为约定，不把它宣称为执行器级绝对保证。询问正常结束后释放锁，用户可以继续对话；不长期占着任务或连接等待输入。不会仅因某工具结果未知就把会话永久阻塞。

### 6. Streaming and Cancellation

publish 回调改为异步，所有调用点 await 保存后再交付完整事件或执行对应工具。增量继续在内存聚合，取消或模型异常时保存一条中断助手事件，再设置轮次终态。

已启动的同步工具等待返回并保存真实结果；尚未启动的调用保存 {"error":"cancelled"}。模型中断事件在 payload 中记录 partial=true、status=cancelled；会话表单独记录 round_status=cancelled。没有片段时只设置状态。持久化失败必须报告错误，不声称收尾已保存；已完成的状态不被迟到取消覆盖。

## Risks / Trade-offs

- [事件和状态分开写] --> 接受短暂窗口，取得锁后依据当前标识的已保存事件校正；不增加新的写入抽象。
- [未知工具实际可能已完成] --> 如实通知模型和用户，由普通对话决定是否再调用；工具可按业务自行支持幂等。
- [连接长占用或进程卡住] --> 使用连接池和有限等待，不为首版引入抢占协议。

## Migration Plan

已完成 round 命名整理、会话服务抽象、异步调用适配及 PostgreSQL 实现，安装、初始化、注入和关闭示例见项目 README。

首版没有旧数据库需要升级，提供一次性的表初始化步骤，部署时由单一初始化进程依据表模型创建两张表；不让每个运行 worker 并发执行 DDL，也不提前引入完整迁移框架。以后实际修改表结构时再补数据迁移。

已使用真实 PostgreSQL 验证跨实例互斥、断连、批次回滚、服务关闭重开和各个状态写入窗口；内存测试验证原有对话行为。完整 51 项 unittest 均通过，其中 20 项为真实数据库集成测试。回退时结束运行并保留数据库，可换回内存服务，不自动删除数据。
