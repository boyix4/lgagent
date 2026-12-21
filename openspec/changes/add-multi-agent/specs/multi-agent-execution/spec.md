# Spec Delta

## Purpose

让主 agent 在推进当前对话时并行委派子任务，并收取确认请求和结果。父子 agent 使用独立会话，各自推进任务，通过显式消息协作。

## ADDED Requirements

### Requirement: 父子会话隔离

`Runner` SHALL 只允许委派给显式注册的子 agent。同一 `Runner` 内不同 agent 的 `author` MUST 唯一。子会话 SHALL 使用独立的 `session_id`、事件历史和执行锁。会话服务 SHALL 记录直接父子关系，委派与回报 SHALL 按用户身份和直接父子关系校验。

#### Scenario: 父子会话分别读取历史

- **WHEN** 父 agent 启动子 agent 并收到一条回报
- **THEN** 子 agent 以委派内容和自身会话历史执行，父会话只接收子 agent 显式投递的回报

#### Scenario: 父 agent 指定其他会话的子 agent

- **WHEN** 父 agent 提供其他父会话或用户的子 `session_id`
- **THEN** 工具拒绝该目标

### Requirement: 异步委派与续跑

`spawn_agent` SHALL 在创建子会话并受理任务后返回子 `session_id`。同一父会话重复启动同一子 agent 时 SHALL 返回已有会话和状态。`followup_task` SHALL 在已有子会话中串行执行后续任务。子任务 SHALL 在对应的受理工具结果保存后启动。

#### Scenario: 父 agent 在委派后继续执行

- **WHEN** 子会话创建成功且 `spawn_agent` 的受理结果已保存
- **THEN** 父 agent 可以推进自己的任务，子 agent 在独立会话中异步执行

#### Scenario: 子会话尚在执行时收到后续任务

- **WHEN** 父 agent 对仍有活动轮次的子会话调用 `followup_task`
- **THEN** 后续任务排队，在当前子轮释放执行锁后使用原来的子会话开启新轮

### Requirement: 子 agent 回报

子 agent 的回报 SHALL 使用现有 `AgentEvent` 和 `assistant` 角色，保留子 agent 的 `author` 和来源 `round_id`。`send_message` SHALL 将问题作为当前轮的唯一回报并结束本轮。提问和正常答复均记为 `completed`。子轮成功收尾后 SHALL 转发已保存的完整且无工具调用的最终答复，失败和取消 SHALL 回报实际终态。

#### Scenario: 子 agent 需要确认才能继续

- **WHEN** 子 agent 调用 `send_message(message)`
- **THEN** 子轮保存同批尚未启动调用的跳过结果并释放执行锁，Worker 将问题投递至父收件箱。父 agent 可通过 `followup_task` 开启下一轮

#### Scenario: 子轮异常结束

- **WHEN** 子轮在模型输出中途失败或被取消
- **THEN** 父 agent 收到对应终态，已产生的中断内容按会话规则保存在子会话

### Requirement: 父会话等待与收件

父 agent SHALL 可用 `list_agents()` 只读查询本会话下各子 agent 的作者、会话 ID 和状态，超时后自行决定是否再次等待。

会话服务 SHALL 按父会话维护收件箱，并按父会话和 `author` 唯一登记子会话。`wait_agent` SHALL 在队列就绪、超时或取消时结束等待。显式等待和自动收件 SHALL 使用同一个投递入口，在整批工具结果保存后、下一次模型调用前，按入队顺序发布回报。回报 SHALL 在确认保存到父历史后才出队，并以带来源的 `assistant` 消息进入模型上下文。模型接口要求以 `user` 消息结尾时，运行时 SHALL 在请求中附加标明来源的继续提示。

#### Scenario: 显式等待时已有回报

- **WHEN** 父 agent 调用 `wait_agent` 时收件箱已有消息
- **THEN** 工具立即返回就绪，在本批工具结果保存后统一发布回报，每条回报在父历史、事件流和进入下一次模型请求时各出现一次

#### Scenario: 等待超时后收到回报

- **WHEN** `wait_agent` 在等待期限内没有收到消息，随后子 agent 发出回报
- **THEN** 工具报告本次等待超时，随后到达的回报在父 agent 下一次调用模型前投递

### Requirement: 手动中断范围

手动中断 SHALL 按会话和轮次定位。仅中断父轮时，父轮 SHALL 结束等待并停止发起模型调用，子任务继续按各自状态执行。用户明确停止父轮及子任务时，系统 SHALL 同时请求停止该父会话下在途的子轮，并跳过尚未启动的子任务。`Runner` 关闭时 SHALL 取消并等待父子执行收尾，再释放资源。

#### Scenario: 用户在父 agent 等待时中断父轮

- **WHEN** 父 agent 正在 `wait_agent` 中等待，用户只中断该父轮
- **THEN** 父轮结束等待并保存取消状态，子轮继续执行，后续回报在父会话中等待下一轮

#### Scenario: 用户同时停止父轮和子任务

- **WHEN** 用户请求停止父轮及其子任务，此时有活动子轮和排队任务
- **THEN** 活动子轮协作取消并保存已启动工具的实际结果，排队任务被跳过

### Requirement: PostgreSQL 回报保存与恢复

父轮 SHALL 在自己的会话锁内把回报写入父会话历史。中断时 SHALL 收尾已接手的发布，尚未接手的回报留给后续轮次。PostgreSQL SHALL 在同一事务中设置 `consumed_at` 并追加历史，保留原始消息且只读取未消费的记录，重启后保留子会话登记和已提交的待投递回报。运行中任务和排队指令限于当前 `Runner`。

#### Scenario: 发布回报时中断父轮

- **WHEN** 父轮已开始写入一条回报，队列中还有未接手的回报，此时用户中断父轮
- **THEN** 已确认提交的回报保留在父历史中并出队，未接手的回报留在队列

#### Scenario: 从 PostgreSQL 恢复父轮

- **WHEN** 父轮保存子回报后退出，尚未保存自己的最终答复
- **THEN** 已提交的子回报可随父历史读回，父轮的完成状态依据父 agent 自己的轮次事件判定

#### Scenario: 重建 Runner 后续跑

- **WHEN** 新 Runner 连接同一 PostgreSQL 库，并按原名称注册子 agent
- **THEN** 父轮可接收待投递回报，后续委派可复用原子会话，已入历史的回报不会重复投递
