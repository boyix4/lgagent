# Spec Delta

## Purpose

为对话提供行为一致的内存和 PostgreSQL 会话服务，保留现有历史读取、追加事件及轮次状态方法。明确事件顺序、用户隔离、执行互斥和异常后继续对话的最小规则，使持久化不要求调用方学习新的写入或审批协议。

## ADDED Requirements

### Requirement: 统一异步会话接口

系统 SHALL 提供统一的会话服务抽象及内存、PostgreSQL 两个实现，保留 locked、get_events、get_round_status、append_events、set_round_status 方法名。读写 SHALL 支持异步调用，未注入服务时 SHALL 继续使用内存。数据库服务 SHALL 提供关闭资源的方法。

#### Scenario: 通过现有注入参数切换后端

- **WHEN** 调用方给 Runner 注入 PostgreSQL 会话服务
- **THEN** Runner 使用同一套会话操作，普通对话调用不需要增加存储上下文或审批参数

### Requirement: 用户及会话隔离

系统 SHALL 按 user_id 和 session_id 隔离历史、状态和执行锁。空白标识 SHALL 被拒绝，未提供用户标识 SHALL 与所有字符串用户保持独立。并发创建同一用户的同一会话 SHALL 只产生一个记录。

#### Scenario: 实名和匿名同名会话

- **WHEN** 不同用户及匿名调用方分别写入相同 session_id
- **THEN** 历史、状态及执行互斥范围彼此独立，每个身份下该会话只存在一份

### Requirement: 有序持久化与独立读回

系统 SHALL 按追加顺序保存事件，通过 round_id 关联本次整轮执行，查询 SHALL 返回独立副本并完整保留载荷。PostgreSQL SHALL 在服务或进程重开后恢复已提交记录。内存后端 SHALL 不承诺跨进程保存。

#### Scenario: 重开服务后读取带工具的历史

- **WHEN** PostgreSQL 服务保存用户、助手和工具事件后关闭并重开
- **THEN** 相同用户会话读回原有顺序、字段和 round_id，修改读取副本不会改变存储

### Requirement: 同一会话串行推进

系统 SHALL 保证同一用户会话在同一时间只有一个有效持锁执行。所有历史和状态写入 SHALL 遵守同一执行锁。Runner SHALL 在取得锁后分别读取事件和状态，不要求额外的一致视图接口。不同会话 SHALL 能并行等待模型。

#### Scenario: 两个实例推进同一会话

- **WHEN** 两个 PostgreSQL 服务实例同时执行同一会话
- **THEN** 后一个请求等待或报告忙碌，不能交错写入历史和状态

### Requirement: 问题排查时间记录

PostgreSQL SHALL 保存会话的 created_at、updated_at 和事件的 created_at，统一按 UTC 记录。会话创建时间及已有事件时间 SHALL 保持不变；事件追加及状态更新成功时 SHALL 在相应事务内刷新会话更新时间，读取或回滚 SHALL 不刷新它。事件排序 SHALL 继续使用 seq。

#### Scenario: 会话写入与只读查询

- **WHEN** 调用方先追加事件，再更新轮次状态，随后只读取历史
- **THEN** 两次成功写入记录相应更新时间，只读查询保持该时间，会话及已有事件的创建时间不变

#### Scenario: 事件追加回滚

- **WHEN** 追加事件的事务失败并回滚
- **THEN** 本次事件和相应更新时间均不生效

### Requirement: 追加事件批次原子保存

append_events SHALL 保留追加职责，单次调用中的事件 SHALL 全部保存或全部回滚，并保持会话内唯一递增顺序。轮次状态 SHALL 继续由 set_round_status 单独保存。读取状态 SHALL 不重复加载完整历史。

#### Scenario: 批次插入中途失败

- **WHEN** 一个追加批次在中途保存失败
- **THEN** 该批次没有部分记录被确认保存，之前的历史保留不变

### Requirement: 轮次状态及异常窗口校正

系统 SHALL 使用 round_status 表示 running、completed、cancelled、failed，显式重试 SHALL 生成新 round_id。取得锁后若发现遗留 running，系统 SHALL 仅根据对应 round_id 的已存事件校正：完整最终答复恢复为 completed，中断助手事件恢复其终态，其他情况记为 failed。已存终态 SHALL 不被启动时批量覆盖。

#### Scenario: 最终答复已存但状态更新前退出

- **WHEN** 最终完整助手事件已保存、轮次状态仍为 running，进程退出后新执行取得锁
- **THEN** 系统识别该 round_id 的最终答复，将状态校正为 completed，不自动重复生成

#### Scenario: 新执行尚未保存任何事件

- **WHEN** 新 round_id 仅保存了 running，随后进程退出，上一轮有完整答复
- **THEN** 系统将新执行记为 failed，不使用上一轮答复将它误判为 completed

### Requirement: 持锁连接失效后停止写入

PostgreSQL 本轮事件和状态写入 SHALL 使用持有执行锁的物理连接。连接失效或提交结果不确定后，本次绑定 SHALL 失效并报告错误，SHALL 不换连接继续保存或在 finally 补写。下次执行 SHALL 先重新取得锁并读取实际提交结果。

#### Scenario: 旧执行断连后其他实例取得锁

- **WHEN** 旧执行连接失效，新实例取得会话锁，旧任务随后产生结果
- **THEN** 旧任务不能通过另一连接保存事件或覆盖新状态

### Requirement: 完整事件保存后交付

系统 SHALL 在完整助手事件及工具结果保存成功后交付，SHALL 在完整工具请求保存成功后才执行该请求。流式增量 SHALL 继续按顺序交付并在内存聚合，存储失败 SHALL 报错，不伪称已完成保存。

#### Scenario: 工具请求保存失败

- **WHEN** 完整工具请求无法保存
- **THEN** 对应工具不会启动，调用方不会收到表示该请求已保存的完整事件

### Requirement: 取消保留已产生内容和真实工具结果

系统 SHALL 在协作取消时停止后续模型请求，等待已启动同步工具并保存真实结果，对未启动调用保存取消结果。已有片段 SHALL 聚合为带 partial 和 status 的中断助手事件，再记录 cancelled；无片段时 SHALL 只记录状态。迟到取消 SHALL 不覆盖已完成结果。

#### Scenario: 工具执行中用户取消

- **WHEN** 工具 A 已启动而工具 B 未启动时用户取消
- **THEN** A 返回的真实结果被保存，B 被跳过并保存取消结果，成功收尾后轮次状态为 cancelled

### Requirement: 异常缺失结果转为正常对话

异常恢复时，对已保存完整请求但缺少结果的工具，系统 SHALL 先补同 tool_call_id 的结果未知通知，再按正常流程调用模型。系统 SHALL 不直接重放这些旧请求，不伪造实际执行结果；不完整的 partial 工具参数 SHALL 不作为可执行请求。

#### Scenario: 工具可能执行过但结果未保存

- **WHEN** 异常重启后发现完整工具调用没有对应结果
- **THEN** 系统补记 execution_outcome_unknown，模型能读取完整消息链并继续回复，而不会直接进入旧工具的执行节点

### Requirement: 用户通过普通消息决定重试

恢复 Prompt SHALL 告知模型工具结果未知、避免自行重复执行，并要求结合用户消息询问是否重新调用。用户 SHALL 能通过普通对话要求重新执行或继续其他话题，模型生成的新调用 SHALL 使用既有工具流程。系统 SHALL 不要求额外的结构化批准接口，且不将 Prompt 约定宣称为程序级绝对重试保证。

#### Scenario: 用户要求重新执行工具

- **WHEN** 用户在得知结果未知后，通过普通消息要求重新执行
- **THEN** 模型可结合历史生成新的工具调用，新请求和结果按常规保存，不需调用专门审批接口

### Requirement: 资源等待及关闭

获取会话锁和数据库连接 SHALL 有限等待，失败 SHALL 向调用方报告。执行结束 SHALL 释放锁并归还连接，释放结果不确定的连接 SHALL 被关闭。调用方 SHALL 在结束在途执行后关闭自己创建的数据库服务，普通读取 SHALL 不取得整轮执行锁。

#### Scenario: 服务正常关闭

- **WHEN** 调用方结束全部执行并关闭服务
- **THEN** 数据库资源释放，关闭后不再接受新操作，持久化历史保留
