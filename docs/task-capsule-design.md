# Task 领域模型与任务胶囊设计

> 状态 — 设计草案，待评审。本文为原整体方案拆分后的独立设计，涉及 ctx-weft 及 NetLiveCoworkPy 地端、云端；生产实现尚未改变。
>
> 配套 — [整体设计与依赖关系](./context-source-prompt-contract-design.md)。

## 1. 改造范围与依赖

本项定义 Task 的统一领域内容契约。保留 Task.user_prompt 及其 opening 语义，增加逻辑有序的 Task.history（UserPrompt 与 TaskRecap），实际 outputs 和整体 task_summary 分别保存。TaskManager 拥有 Task 领域事实，新增 TaskRecapPublished 领域事件直接保存阶段摘要。MemoryProvider 读取已提交的相关事件并进行自身的 ingest 与记忆整理；Task.history 通过 Task 领域事实恢复。

- 本项依赖现有 TaskManager、MemoryProvider、TaskCreated/UserTurn 和 ObserveRequested/Completed/Applied 等持久事实，可在现有 ObserveStep 接纳与应用报告的路径实施。
- [Observe 报告提交设计](./observe-report-submission-design.md) 改变 report_observation 的接纳入口；启用后重用本文的 recap 写入、逻辑顺序、去重和持久化约定。
- [ContextSource 与上下文编译设计](./context-source-assembly-design.md) 和 [PromptTemplate 外置设计](./prompt-template-provider-design.md) 可通过 Task 查询或 Source 消费已确认的胶囊，但胶囊的保存与恢复不依赖模板、Source 或 PromptContext 的格式升级。

**本项事件协议变更边界**

TaskRecapPublished 是本项与 Observe 报告提交改造唯一新增的事件类型。两项工作共用现有 Event、EventStore、EventBus、CommitGate 及提交位置契约。已有事件字段、schema_version、origin、发送者、发送条件与彼此相对顺序均保持当前协议，新增事件使用现有 JSON payload，不增加事件存储表。

| 事件 | 设计中的责任 |
|---|---|
| TaskCreated | 复用原 opening message 和 Task 创建事实 |
| TaskMessageAppended | 复用 send_message 后续真实输入的内容、原 memory_id 和 timestamp |
| HitlOpened / HitlResolved / HitlClosed | 复用已有 UserTurn 请求、真实回答及效果确认；其他 HITL 继续原用途 |
| ObserveRequested / ObserveStarted / ObserveCompleted / ObserveApplied | 保留现有观察生命周期、报告、应用与恢复事实 |
| Task 状态事件 / TaskFinalized | 保留 TaskManager 的状态处置、交付和终结事实 |
| TaskRecapPublished | 新增 TaskManager 发布的任务阶段摘要事实 |

现有事件日志中曾使用的 TaskRecapRequested、TaskRecapStarted、TaskRecapDone 继续按现有兼容路径读取，分别表达旧观察请求、启动、应用事实。TaskRecapPublished 表达的是阶段摘要内容，采用独立的新事件名称。

## 2. Task 领域模型与任务胶囊

### 2.1 Task 与 Step 的边界

Task 表达一个有独立业务目标、输入、执行历史、状态、产出的工作单元，TaskManager 管理其身份、关系、调度及生命周期。StepDriver 按现有内部执行阶段推进一个或多个 Task 运行，同一个 Task 可以多次进入 Prepare、Act、Observe 等阶段。Task 的领域字段具有独立于 Step 名字的业务含义。

当前 Task.actor_done、suspend_requested、switch_requested、switch_review_started、switch_review_ready 等字段承担部分内部执行控制；改造时允许 SDK 复用或将其职责收敛到现有 LoopState、StepExecution、TaskManager 的待处理操作。这些标志属于 SDK 执行实现。TaskManager 根据实际任务操作维护领域事实，不需要为 Prompt 中的规划、验证等行为添加完成字段。现有工具的派发、切换与等待意图仍由真正的 Task 生命周期操作处理。

### 2.2 Task 的领域字段

沿用当前 Task 数据模型中的身份、任务内容、关系、执行配置、真实生命周期和已有持久化契约。

| 字段 | 含义及维护机制 |
|---|---|
| id、session_id、tenant_id | Task 的身份与归属，由 SDK 创建并持久化 |
| parent_task_id、assigned_agent_id、creator_agent_id | 父任务与执行关系，由 TaskManager 管理 |
| dag_deps、replaces_task_id、switched_to_task_id、switch_reason | 现有任务依赖与替换关系 |
| title、description | 任务标题和业务目标，通过现有元信息能力及领域事件管理 |
| user_prompt | 保留已有字段、值类型及持久化方式；作为 opening message |
| history | 新的逻辑有序内容列表，由后续 UserPrompt 和 TaskRecap 对象组成；来源为已提交的用户输入与 TaskRecapPublished 事件，旧报告走兼容读取 |
| outputs | 任务的实际产出，沿用当前任务交付及状态提交契约 |
| task_summary | 整个任务的总结，由已接纳的任务总结报告确认，作为胶囊的整体描述 |
| status | Task 的真实生命周期状态，沿用 TaskManager 已有状态机 |
| error、error_code、blocked_by_task_id | 任务的失败、受阻事实 |
| settings、unattended、port_key、priority | 现有执行、交互、调度配置 |
| created_at、finished_at | 任务创建及结束时间 |

执行管理字段，例如当前重试计数、观察序号、当前 attempt 的 started_at、原始派发配对 ID、已收尾标志、暂存 Memory 状态等继续由 SDK 现有结构维护和恢复，遵守已有兼容契约。观察判决存于报告事实；process_report、observer_outcome、next_step_hint 等现有属性可作为当前的兼容运行值/领域报告输入复用，后续逐步将 recap、summary 和阶段指引的权威归属收敛到对应报告、胶囊和现有 Guidance 路径。next_step_hint 按已有 GuidanceSource 的消费语义提供给模型作为业务建议，StepDriver 继续依据 SDK 内部执行事实选择后继。

继续采用当前九种 TaskStatus：PENDING、ACTIVE、REVIEWING、SUSPENDED、AWAITING_HUMAN、INTERRUPTED、FINISHED、FAILED、CANCELED。TaskManager 仅根据现有领域请求、调度和合法处置转换状态。普通业务 Step 结束通过 StepOutcome 记录；Task.status 可以维持 ACTIVE。

Task 的稳定领域事实可由 Task/记忆 Source 提供给 Jinja 及 LLM，TaskManager 的实际 PENDING、AWAITING_HUMAN、FINISHED 等状态继续承载 SDK 调度和任务处置。LLM 根据 Task history、任务目标及实际产出理解进度。SDK 执行标志及当前 Step 的实现边界继续由引擎管理。

### 2.3 统一的 Task.history 内容契约

保留现有 user_prompt 的 str | list[ContentPart] | None 类型，以原始 opening message 的地位存在。无需将它移动到 history 或修改原有数据库字段。Task.history 只容纳后续用户输入及经过接纳的阶段 recap，使用一个包含不同类型对象的有序列表。

~~~python
@dataclass(frozen=True)
class UserPrompt:
    content: str | list[ContentPart]
    kind: Literal["user_prompt"] = "user_prompt"

@dataclass(frozen=True)
class TaskRecap:
    content: str
    kind: Literal["task_recap"] = "task_recap"

@dataclass
class Task:
    # 现有身份、任务关系、状态、配置字段沿用。
    user_prompt: str | list[ContentPart] | None = None
    history: list[UserPrompt | TaskRecap] = field(default_factory=list)
    outputs: Any | None = None
    task_summary: str | None = None
~~~

上例仅展示内容字段，Task 的原有字段及构造兼容性保留。Python 运行期通过 UserPrompt、TaskRecap 对象类型区分，序列化时 kind 是稳定的类型识别字段；content 保持既有 ContentPart 及多模态往返协议。两个对象无需携带彼此 ID 或建立单独的对应关系。

| 内容对象 | 契约 |
|---|---|
| opening message（Task.user_prompt） | 一开始提出任务的真实输入；字段和序列化与现有 TaskCreated 及 TaskDetail 保持兼容；参与胶囊开头的呈现 |
| UserPrompt | 在同一 Task 中实际发生的后续用户输入，如 send_message 注入或属于用户交互的 HITL UserTurn 回复；保留原有文本及多模态数据 |
| TaskRecap | SDK 接纳的对应 Task 某段工作的有效过程摘要；可以是前台判决、纯阶段 recap 或终结观察提供的阶段摘要；同一个任务允许零条、多条及连续多条 recap |
| outputs | 用户应收到的实际最终交付物，保留现有结构化、多模态及产出引用的语义与类型 |
| task_summary | 对整个 Task 的综合描述；由终结观察提供或沿用合法已有摘要，不参与 history 的段顺序；不存在有效整体总结时可为空 |

Task.history 的列表顺序表达实际执行过程。一个 UserPrompt 后可以有多条 TaskRecap，也可以在没有中间 recap 的情况下发生连续输入；不要求用户输入和 recap 一一配对。opening message 参与逻辑胶囊的展示和模型编译一次。Task.history 内无需复制 opening message。

例如，当前 Task 的完整内容可按以下结构获得：

~~~json
{
  "user_prompt": "分析这些销售数据并提交报告",
  "history": [
    {"kind": "task_recap", "content": "完成数据清洗和分组统计。"},
    {"kind": "user_prompt", "content": "进一步分析异常值。"},
    {"kind": "task_recap", "content": "定位了三个异常区间。"},
    {"kind": "task_recap", "content": "完成异常区间的原因验证。"}
  ],
  "outputs": "最终销售分析报告……",
  "task_summary": "完成销售数据分析、异常检测、原因验证和报告交付。"
}
~~~

胶囊呈现为 opening message + history（UserPrompt / TaskRecap 交错）+ outputs，以 task_summary 表达整体信息。用户可以在标准 Task 查询中获得同一结构；SDK 可以扩展现有 TaskDetail 的可选 history 和 task_summary 字段，使旧调用方仍看到原有 user_prompt、outputs。history 的完整内容按任务查询或者实际 Source 需要从持久事实装载，避免每一轮 Step 为判断一个 Task.status 而读取整个长历史。

### 2.4 TaskManager 与 MemoryProvider 的所有权和接口

任务域对象由 TaskManager 维护；它接纳真实用户输入和观察报告、管理 Task 归属及顺序，确认 task_summary、outputs 和状态。TaskManager 通过现有用户输入事件及新增 TaskRecapPublished 保存 Task 的内容事实。MemoryProvider 从已提交的相关事件读取数据，按自己的 ingest、记忆组织和索引策略处理；Task.history 为已提交 Task 内容的统一逻辑视图。

~~~mermaid
flowchart TD
    U["Task 创建 / 用户后续输入"] --> T["TaskManager"]
    O["已接纳的观察报告"] --> T
    T --> E["现有 Task / UserTurn 事件<br/>TaskRecapPublished"]
    E -->|读取已提交事件| M["MemoryProvider<br/>ingest / 记忆组织 / 索引"]
    E --> H["Task.history<br/>UserPrompt / TaskRecap"]
    T --> F["Task.user_prompt / outputs / task_summary"]
    H --> C["Task 胶囊（统一内容契约）"]
    F --> C
    C --> S["ContextSource / 任务查询 / 跨任务召回"]
~~~

维持当前 memory.ingest、read_records、load_view_ids/load_records、organize、fold 等通用协议。TaskRecap 的类型和文本由 TaskRecapPublished 事件直接定义，Task.history 依据事件恢复。MemoryRecord 保有其原本的记忆内容、归属、保存及检索语义，任务摘要发布不要求新增 MemoryKind 或任何 MemoryRecord metadata 标识，也不要求为 TaskRecap 创建专门的记忆记录。

TaskManager 保留现有 get_task、apply_run_outcome、apply_out_of_band_verdict、resume_observe_decision 等领域入口；拟议的 submit_observation 接口详见[Observe 报告提交设计](./observe-report-submission-design.md)。公开 Runtime.get_task(session_id, task_id) 继续提供 TaskDetail，借助既有热查询及冷查询 read_task_view 路径读取已确认的 history。TaskRecap 由任务事件构建，用户输入使用已提交输入事件本身的内容或已有合法内容引用。TaskManager 的内存查询和还原过程遵守第 2.6 节的事件消费规则。

~~~python
# MemoryProvider 关键已有协议（省略非必要参数）
async def ingest(self, event: MemoryEvent, ctx: ProviderContext) -> str:
    ...

async def read_records(self, record_ids: list[str], ctx: ProviderContext) -> list[MemoryRecord]:
    ...

async def organize(self, ctx: ProviderContext, *, operation: OrganizeOperation,
                   record_ids=None, summary=None, keep_recent_images=2) -> MemoryOrganizeResult:
    ...

async def fold(self, supersede_ids: list[str], replacements: list[MemoryEvent],
               ctx: ProviderContext) -> list[str]:
    ...
~~~

TaskManager 可以持有有序的已提交投影视图，Task 内容的持久化由事件负责；MemoryProvider 按事件读取结果维护自己的记忆数据与索引，Task 查询直接从 Task 的持久事实恢复。

### 2.5 UserPrompt 追加与顺序

Task 创建时继续使用现有 TaskCreated.user_prompt 和 current task_prompt_record_id/persist_task_prompt 路径保存 original opening message。Task.user_prompt 是稳定的原始输入；其已写入 task memory 的首条用户记录仍用于 LLM 对话和恢复，在构造胶囊 history 时识别为 opening 并只呈现一次。现有字段及格式保持可直接读取。

对于之后的真实用户输入：

1. 由现有 send_message 或 HITL UserTurn 处理入口确定目标 Task、内容、时间、作用域及当前交互权限。跨任务新用户请求通过已有 Task 创建/切换机制形成新的 opening message。
2. 当前轮尚未提交时，保留 SDK 的待提交窗口和 staged memory 语义。只有已经提交的真实用户输入事件才参与 Task.history 和对应的事件摄取；当次模型需使用的未提交输入继续走原执行暂存路径。
3. TaskManager 根据已提交事件把 UserPrompt 作为单个对象追加到有序 history；MemoryProvider 读取这些相关事件并复用既有用户记录及多模态内容的 ingest 语义。相同输入事件沿用已有稳定记录 ID，避免与原执行写入路径重复入库。只有实际用户消息才成为该对象，工具结果中的 HITL 交付、系统 Guidance 或为了模型而构造的合成 user 消息仍按其已有协议处理。
4. 读取同一 Task 的 opening 和 history 时按逻辑执行顺序重建，首条 opening 的 memory 镜像不构成第二条 UserPrompt。

### 2.6 TaskRecap 的生成、追加及持久化

TaskRecap 的进入条件是有一份针对当前合法观察请求被接纳的、可用且非空的阶段报告。本设计复用已有 control:report_observation 入参 act_recap；它对应 TaskRecap.content。LLM 提供摘要，TaskManager 依据现有报告接纳、处置及范围仲裁确认 TaskRecap，随后发布 TaskRecapPublished。MemoryProvider 自行读取该领域事件。Observe 事件的发送者、payload 和提交时机继续沿用当前 ObserveStep 及原关联执行路径。

**生成和追加**

1. SDK 在前台观察、阶段结束事件或旧任务终结评估时，提交现有 ObserveRequested；冻结观察工作应覆盖的真实记录范围，同时保存逻辑阶段截止点。Source 提供材料，Observe Jinja 组织任务目标及摘要指引，模型调用 report_observation。
2. 沿现有 ObserveStep 报告接纳路径确认报告；实施[Observe 报告提交设计](./observe-report-submission-design.md)后，由 report_observation 直接向已注入的 TaskManager 提交报告。TaskManager 检查报告是否有效、是否仍拥有任务/段落范围、是否需要任务判决以及真实输出。一次合法观察请求接纳一份报告，重复提交沿原有 observe_id、工具调用和完成事实处理。
3. ObserveStep 在现有完成位置发出 ObserveCompleted。根据已确认的合法报告和现有领域应用边界，TaskManager 发布 TaskRecapPublished；单独实施胶囊也采用这一入口。事件持久提交之后更新 Task.history，异步 recap 按已冻结的原逻辑阶段位置呈现。
4. MemoryProvider 读取已提交的 TaskRecapPublished（需要时结合相关用户输入、观察请求和其他现有事件），按自己的 ingest 语义处理。观察原有 memory/HITL/状态应用及 ObserveApplied 发送路径保持原有顺序。

**TaskRecapPublished 领域事件**

新增 EventType.TASK_RECAP_PUBLISHED，事件名称为 TaskRecapPublished，属于 Task 域的持久事件。TaskManager 是该事件的发送者，origin 复用 EventOrigin.ORCHESTRATOR_TASK_MANAGER（orchestrator.task_manager）；使用现有 Event 信封的 tenant_id、session_id、task_id、agent_id、run_id、id、timestamp、causation_id 及 schema_version。causation_id 引用对应已确认的 ObserveCompleted 的事件 ID；run_id 沿用现有 TaskManager 事件的可空语义。单条事件直接承载 TaskRecap 文本与逻辑阶段边界。

~~~json
{
  "type": "TaskRecapPublished",
  "schema_version": 1,
  "origin": "orchestrator.task_manager",
  "task_id": "t1",
  "causation_id": "evt_observe_completed_1",
  "payload": {
    "observe_id": "obs1",
    "segment_end_at": "2026-12-21T10:00:00Z",
    "content": "完成销售数据清洗并确认异常记录。"
  }
}
~~~

payload.observe_id 来源于已经冻结的观察请求，用于同一 Task 同一阶段的发布幂等；segment_end_at 使用该请求已有的逻辑段截止点，用于异步历史排序；content 为真实有效的 act_recap。事件信封的发布 timestamp 表示实际提交事实的时间。Task.history 对外仍只有 UserPrompt 和 TaskRecap 的内容对象，直接把该事件的 content 还原为 TaskRecap，无需增加 TaskRecap 与 UserPrompt 的配对字段、MemoryRecord ID 或额外公开对象。

一次合法观察请求最多发布一条 TaskRecapPublished。使用现有提交批次、事件 ID 与已提交事件查询按 tenant/session/task/observe_id 对账，提交结果未知时确认原批次和事件，复用同一发布事实。新任务内容事件加入 SDK EventType/EVENT_TYPES、持久事件分类、过滤查询、冷读与快照恢复及 NetLive 已有 Session 投影的公开契约，可由外部订阅者直接读取。已有事件 schema_version 不变。

**TaskManager 的事件消费与发布**

TaskManager 的观察报告接纳仍然沿原有任务执行调用链进行。到达原观察和领域应用边界时，TaskManager 消费已确认的观察完成事实，落实阶段摘要的发布。这个入口是 TaskManager 的内部领域应用逻辑，可在已提交 ObserveCompleted 后通过现有应用路径调用；无需为 TaskManager 注册会在 EventBus 同步回调中重新调度任务的消费者。事件查询可以复用该次调用已得到的确认事实，也可在恢复时通过 EventStore 读取。

| 消费事件 | 读取字段及处理 |
|---|---|
| TaskCreated | 原 task.user_prompt 或其原内容引用；初始化 opening message，只出现一次 |
| TaskMessageAppended | 读取已提交输入的 content 或原内容引用、memory_id、timestamp；归一化为 UserPrompt |
| HitlOpened / HitlResolved | 按同 session 的 hitl_id 关联请求和真实回答；必须是当前 Task 的 UserTurn 与已提交有效用户答复。HitlClosed 继续用于既有效果确认，工具审核、交互取消及非 UserTurn 回答沿原协议处理 |
| ObserveRequested / ObserveCompleted | 读取同一 observe_id 的实际冻结段截止点、已确认报告及处置；判断有效且允许保留的 act_recap，准备 TaskRecapPublished |
| TaskRecapPublished | 直接读取 content 得到 TaskRecap；以 observe_id 防止重复投影，以 segment_end_at 组织历史位置 |
| ObserveApplied | 核对已有观察的应用完成事实，供恢复和旧报告兼容读取；沿用原发送者及原顺序 |
| Task 状态 / TaskFinalized | 沿用任务状态、outputs 等原有还原规则；task_summary 从已有已接纳的整体总结事实恢复 |

发布前根据实际 Task 归属、报告合法性和观察仲裁决定能否保留该段 recap。必要时读取 EventStore.committed_head(session_id)，使用 read_range 在当前 session、task、include_types、through_position 范围查询 ObserveRequested、ObserveCompleted、TaskRecapPublished，并按 observe_id 核对。现有已确认请求和报告可直接复用；任何新发布均需有已提交的真实 ObserveCompleted。无有效 act_recap 或段归属不合法时沿原领域应用路径结束。

发布动作的内部输入只有已确认 Task 及其 observe_id，content、segment_end_at、causation_id 均由该观察的已提交事实确定。可在 TaskManager 内部增加 publish_task_recap(task_id, *, observe_id) 作为应用入口，按现有 task 所有权及锁串行确认同一观察的发布。通过现有 EventBus.emit_batch / CommitGate 路径提交稳定的发布事件，只有确认提交成功才更新 Task 的内存 history 或使其对外可见。现有 TaskManager._emit 的待提交事件索引主要按事件类型及 task_id 区分；新增 recap 的待提交身份须进一步区分 observe_id，保证同一 Task 的不同观察同时存在时各自发布。提交结果未知时确认原批次/原事件而不是生成新 ID。

冷恢复和实时查询共用内容归一化规则。SDK 现有 read_task_view 先取得 committed_head，再按 task_id、事件类型和快照边界恢复；要将 TaskRecapPublished 与已有输入事实加入历史读取范围。若基础快照没有该 Task 的完整 history，则从相关 Task 历史事件补读，不能因只读取快照之后的增量而丢失较早输入或 recap。查询期间采用一致的已提交 position，恢复过程仅构建内容视图，不重新执行报告、发布新事件或触发记忆 ingest。

已装填 Task 的实时视图在已有提交确认路径中增量更新，也可在 Runtime.get_task 的详细查询入口补读完整 history；已有 list_loaded_tasks 的 memory-only 查询和执行期 TaskManager.get_task 仍按原方式获取任务状态，不因查找历史内容隐式启动任务或进行全量回放。TaskRecapPublished 本身只增加 Task.history 内容，不触发状态转换或再次派发。NetLive 读取公开 TaskDetail 或消费新事件即可更新历史展示。

**持久化与 Memory 整理**

TaskRecapPublished 的文本已是 Task 胶囊的持久事实。在普通未终结段，仍复用 fold_segment 组织对应活动记忆；是否保留原始记录、折叠为 summary 或索引任务摘要由 MemoryProvider 根据其既有记忆契约处理。同一段的模型记忆整理与 TaskRecapPublished 发布属于各自的领域操作。

对于短段免折、保留 raw 或终结报告的场景，只要 TaskManager 已确认一个有效 recap，仍发布 TaskRecapPublished。MemoryProvider 不必因 Task.history 需要摘要而强制写入新的 summary 记录。模型当前上下文已有原始段或终结表示时，保留既有呈现和裁剪规则，以免将 raw、TaskRecap 与 Agent 级 finish recap 重复注入。

**MemoryProvider 的事件读取与 ingest**

针对本项 Task 内容摄取，装配方向实际 MemoryProvider 注入已有 EventStore 的读取能力，并沿既有 ProviderContext 确定 tenant/session/task/agent 的访问范围。Provider 通过 EventStore.committed_head(session_id) 确定本次读取上限，再调用 read_range(session_id, after_position=..., through_position=..., include_types=..., task_id=...) 读取所需已提交事件。跨事件关联的 HITL 请求按已知 hitl_id 与所属 session 查询，核对实际 Task 和授权范围。EventStore 的位置才是持久顺序，事件自身的 timestamp 仍保留相应内容发生时间。需要时使用既有 EventBus 订阅作为读取提示，回调只唤醒或标记待处理范围；实际读取、摄取和重试在 Provider 自己的执行入口进行。无需 SDK 定义专用事件消费注册协议。

~~~python
# Provider 实现示意，复用注入的 EventStore 与现有 ingest。
head = await event_store.committed_head(ctx.session_id)
events = await event_store.read_range(
    ctx.session_id,
    after_position=last_position,
    through_position=head,
    include_types=("TaskCreated", "TaskMessageAppended", "TaskRecapPublished"),
    task_id=ctx.task_id,
)
# Provider 解析合法 Event、归属与内容；如需生成记忆，使用既有 ingest。
# 其他需要的 UserTurn 请求/回答等事件按同一作用域补充读取。
~~~

这里 last_position 只是 Provider 选择增量读取时自身使用的已处理位置；可以重读同一范围并利用幂等 ingest，不新增 SDK Offset/Ack、持久消费者表或协议。具体 Provider 可在查询、处理相关任务内容或者自身后台同步时消费事件；对于参与当前模型调用的记忆视图，须按现有提交和读取合同处理已确认的相关事实。

| 相关事件 | MemoryProvider 的 ingest 行为 |
|---|---|
| TaskCreated | 使用已有 opening 内容及 task_prompt_record_id 等稳定身份；已有原始输入存储保持 |
| TaskMessageAppended | 使用原 payload.content、timestamp 与 memory_id，沿用现有用户消息摄取、图片/内容引用解析 |
| HitlOpened / HitlResolved | 仅摄取合法 UserTurn 的真实已提交答复；复用已有 reply_memory_id 及原答复发生时间，保持与现有 HITL 应用、关闭和恢复行为一致 |
| TaskRecapPublished | 读取 content 及其 Task 归属和 segment_end_at；按 Provider 的记忆策略构造既有 MemoryEvent，若摄取保存则以该发布事件及所选记忆视图的稳定 record id/Causation 处理 |
| ObserveRequested / ObserveCompleted / ObserveApplied 及相关 Task 事件 | 在已有观察整理、旧事件兼容和上下文需要时读取其事实；继续复用原 fold/organize、终结及恢复规则 |

MemoryProvider 根据上述事件构造现有 MemoryEvent（content、address、kind、scope、timestamp、id、causation_id 等原有属性）并调用自身的 ingest(event, ctx)。Provider 解释合法记忆归属、是否形成活动记录或长期索引。TaskRecapPublished 的阶段文本发布已经完成 Task 的持久化，MemoryProvider 的摄取结果不决定 Task.history 的存在；同一 recap 如果已经在原 fold/organize 中形成对应记忆，Provider 选择既有记忆视图或完成所需索引，避免在模型记忆窗口出现重复文本。使用 Event 信封、原 payload 及 MemoryEvent 的已有字段完成此处理，MemoryRecord 保持原定义。

例如，当 Provider 的策略确实要把一条已授权的 TaskRecapPublished 保存为 task-scope 的普通 summary 记忆时，可以直接使用已有 MemoryEvent 契约。以下示例假设 event 是已读取并校验归属的 StoredEvent.event，且该摘要尚无可以复用的活动记忆。

~~~python
await self.ingest(
    MemoryEvent(
        id=event.id,
        causation_id=event.id,
        address=MemoryAddress(
            session_id=event.session_id,
            task_id=event.task_id,
            agent_id=event.agent_id,
        ),
        kind=MemoryKind.SUMMARY,
        scope=MemoryScope.TASK,
        content=event.payload["content"],
        timestamp=datetime.fromisoformat(event.payload["segment_end_at"]),
    ),
    ctx,
)
~~~

此例为单个记忆视图使用发布事件 ID 作为稳定 ingest ID。若 Provider 将同一事件用于多个已有视图，则采用该事件和作用域/视图的确定性标识；应用成功前不推进该 Provider 自身的可选增量读取位置。崩溃重读可安全重复 ingest，已确认的相同记录 ID 由现有 MemoryProvider 幂等合同处理，无需发出任何额外的 SDK 摄取完成事件。TaskRecapPublished 的事件保留与 Task 的内容查询继续由 EventStore 负责。

事件摄取使用现有 MemoryEvent.id 幂等契约及 causation_id 表达上游事件；如需生成记忆记录，复用该事件及所选记忆视图的稳定记录标识，避免重读或重启重复写入，也避免与原有 fold/用户输入摄取重复产生同一内容。既有强制记忆整理继续在原应用边界完成；适用于当前模型请求的事件数据须在读取相应记忆视图前完成该视图所需的摄取。Provider 自身可按需读取、重读并幂等应用，SDK 无需引入新的通用持久消费者、Offset/Ack 或专用 ingestion 入口。TaskManager 发布 Task 领域事件即可，Task.history 由事件恢复与 MemoryProvider 的摄取进度解耦。

终结摘要和阶段 recap 的业务意义不同。最后一份报告的 act_recap 仍可以形成 Task.history 的最后一项；整体 task_summary 保存于 Task 的独立字段。当前 apply_task_close 的任务终结记录、父任务 bubble、Blackboard 投影及 Agent 级 finish 片段继续复用，它们可以引用或渲染胶囊已有内容。删除末段原始对话前必须保证对应的历史/交付内容已安全确认，同一观察不得产生重复的逻辑 TaskRecap。

如果模型未返回可用 recap，或现有短段规则选择跳过观察以节省模型请求，保留原记录及已有胶囊条目，SDK 不生成占位摘要冒充真实报告。观察场景中被拒绝的旧任务判决仍可能有合法的过去段 recap；只在 SDK 已有记录范围、仲裁与所有权规则允许历史整理时保留该摘要。陈旧或取消后的报告不得覆盖后续输入、其他 Task 或已经确定的终结内容。

**异步顺序与恢复**

Task.history 依据真实用户输入发生顺序和 TaskRecapPublished.segment_end_at 对应的阶段边界组织。段边界相同或需要进一步确定顺序时，复用 ObserveRequested 和用户输入的已提交 position 及原有执行顺序；事件发布位置用于消费进度和幂等，不能把后台晚到的 recap 移到后续用户输入之后。多次连续观察按它们所覆盖的阶段或确定的执行顺序排列。

observe_id 和事件序列是 SDK 内部持久化与幂等信息；UserPrompt 和 TaskRecap 本身无需额外配对字段，Task 查询消费者只读取排序后的 history 列表。

Compact、折叠及归档继续管理活动记忆视图。Task.history 从已提交真实输入和 TaskRecapPublished 恢复，保留这些事件及用户输入所需的内容引用，即使 MemoryProvider 后续合并或删除活动记忆，TaskRecap 文本仍可由发布事件读取。现有观察事件用于保留观察生命周期和兼容旧数据的事实。

ObserveCompleted 已提交而 TaskRecapPublished 尚未提交时，恢复沿原领域应用入口读取同一份已确认报告，核对并补齐同一 TaskRecap 发布；已经提交但通知失败时按原事件恢复投影。TaskRecapPublished 已提交而 MemoryProvider 尚未摄取时，Provider 可重新读取同一事件并幂等 ingest，现有记忆整理失败仍按原 operation/record ID 恢复。Task 状态提交、ObserveApplied、下一轮派发沿现有发送路径和完成门控进行；原观察事件格式和提交时序保持。

### 2.7 Task 完成与胶囊编译、召回

任务终结时，由 TaskManager 保证合法判决、实际 outputs、task_summary 和必要的 history 已有对应持久事实。终结可能是成功、失败或取消；失败/取消的胶囊保留已有用户输入、已接纳 recap、真实产出和可用整体总结，以及任务状态与错误信息。完整胶囊的逻辑呈现如下。

~~~text
opening message = Task.user_prompt         # 原字段，原始输入
history = [
    TaskRecap(...),
    UserPrompt(...),
    TaskRecap(...),
    TaskRecap(...),
    ...
]
outputs = ...                             # 实际交付物
task_summary = ...                        # 整体任务描述
~~~

TaskQuery、跨任务 recall Source、用户历史展示可以直接使用该统一内容契约。默认编译选择用户输入和 TaskRecap 的有序内容或 task_summary 作为适当的模型材料；实际使用哪个层级由 Source、当前预算和模板决定。已完成任务的 Summary 可以作为相似任务查找的索引文本，必要时再读取整个相应胶囊。当前运行 Task 仍需要完整回合和工具配对的活动对话视图，SDK 保留现有 PromptBuilder 的实际模型消息约束，胶囊是任务领域历史而非无损替代运行转录。

任务最终输出与整体总结分属两个字段。现有 TaskFinalized.outputs.summary 的产品/交付描述不能直接假定为整个 Task 的 task_summary；以已接纳的终结观察报告及现有完成记录为依据。缺少有效整体总结时允许为空或按当前有明确语义的兼容报告回落，保留真实交付物与其余历史。

### 2.8 兼容旧数据及宿主两端

本方案保留 user_prompt，延续原始 opening message 在 TaskCreated、TaskDetail、任务装配和已有 memory 中的格式和持久化方式。无需把已有字段转成数组，无需批量改写任务表或历史事件。新增 history 及 task_summary 是 SDK 的内容读契约，可使用带默认值的字段、已有事件与记录的读侧归一化实现。

对于旧数据，查询按同一已确认事件头进行以下兼容读取：

1. 从原 TaskCreated 或既有合法 Task 投影读取 opening user_prompt，保留 str/多模态列表类型。当前 reducer 对极早期 legacy reopen 的 user_prompt 更新仍按已有规则解释；只有投影可用时继续使用实际保存值。
2. 后续用户输入沿现有 TaskMessageAppended 和 UserTurn 的 HitlOpened/HitlResolved 事实读取，使用原内容或原引用及既有 ID 去重。确实缺少事件正文但保留合法旧记录时可读取已有用户输入内容。排除 opening 镜像、合成 dispatch/finish 标记、工具审计、滚动压缩和指导。
3. 先读取 TaskRecapPublished 并按 observe_id 索引。旧观察没有该发布事件时，只有原 ObserveCompleted 已包含可恢复的有效非空 act_recap，且已有对应 ObserveApplied（或原兼容完成事实）能确认该段确实获准应用，才可在读侧归一化成 TaskRecap。TaskRecapRequested/Started/Done 的旧事件别名继续按现有 reducer 的兼容映射核对；单有请求或完成标记却没有可恢复正文时保持缺失。若同一观察随后已经具有 TaskRecapPublished，则优先该事件，仅产生一个历史项。
4. 旧尚未应用的 ObserveCompleted 继续原观察恢复路径；在新实现接管其真实待应用的合法报告时正常发布 TaskRecapPublished。新执行在原 ObserveApplied 发送前的应用阶段确认应有的 TaskRecapPublished，避免未发布的报告被查询错误当成已确认历史。历史查询本身只做归一化，不为已完成的旧观察补写新事件或推断新摘要。
5. task_summary 优先取已接纳的整体任务总结事实，复用已有终结数据，缺失保持为空；outputs 使用原有 Task 状态/终结记录。阶段 recap 与整体任务总结各自保留语义。

旧事件的读取和 MemoryProvider 的历史摄取共用同一任务归属与已有正文识别规则。MemoryProvider 对已有输入/记忆写入复用原 memory_id/确定性 record ID；对于已经完成的旧观察，继续使用已有观察与记忆事实，不因上线新增事件而主动重摄取全部历史。只有实际按需恢复或读取缺失的记忆视图时才按既有权限和幂等合同补齐必要内容。
- 老数据如果已压缩、没有可恢复的独立报告或明细，只呈现实际仍能恢复的历史与摘要，保留原有有效胶囊信息；不宣称可从滚动摘要恢复已经不存在的每条用户输入或 recap。
- 地端本地 MemoryProvider 与云端实际 MemoryProvider/事件存储均须支持同样的逻辑读写和顺序语义。新增事件复用既有 Event payload JSON 和事件存储；已有记录、各 Observe 事件及数据库表结构保持。实现时核对两端事件类型过滤、SQL 提交、快照、冷读、事件导入、投影、归档与多模态引用保留，验证无需数据库 schema 或批量历史数据迁移。NetLive 继续通过 SDK 的 TaskDetail 及已提交事件获取领域事实。

## 3. 独立验收条件

- 原有 opening 的值类型及存储方式可用，旧数据兼容读取；后续真实用户输入和异步 recap 形成逻辑有序的单一 typed history。仅新增 TaskRecapPublished，过滤掉新事件后原观察、Task 和 HITL 事件的类型、payload 契约、origin 和相对发送顺序与当前基线一致。
- 前台、后台、旧任务终结、短段免折及实际缺少 recap 的情况均保留应有历史；task_summary 与真实 outputs 独立，重复应用不会增加重复项。
- 折叠、Compact、重启、删除未提交轮次和提交失败后均能从既有事实恢复已确认内容；多模态引用继续保留。同一 Task 多个不同 observe_id 的并发发布、提交确认未知、通知失败、Provider 尚未摄取及重复读取均验证；热查询、冷查询和已有快照均能构造一致 history。
- 地端与云端的 TaskDetail、Memory、旧事件和数据库读取各自验证；无需为移动 opening 批量迁移数据。
