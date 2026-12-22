# Observe 事件触发、报告提交与任务记忆协作设计

> 状态 — 设计草案，待评审。本文为原整体方案拆分后的独立设计，涉及 ctx-weft 及 NetLiveCoworkPy 地端、云端；生产实现尚未改变。
>
> 配套 — [整体设计与依赖关系](./context-source-prompt-contract-design.md)。

## 1. 改造范围与依赖

本项将 report_observation 的报告接纳与合法性校验直接交给 TaskManager，明确前后台 Observe、领域处置、记忆应用、提交与恢复的边界。保留 ObserveStep、StepDriver、现有事件、Finalize、RunOutcome/Disposition 和记忆操作。段 recap 与 terminal assessment 沿现有观察请求事件触发。ObserveRequested、ObserveStarted、ObserveCompleted、ObserveApplied 的发送者、payload、提交时机及恢复语义均沿用当前 Observe 相关 Step 与原关联执行路径。

- 本项依赖现有 ObserveRequested/Completed/Applied、TaskManager、MemoryProvider、CommitGate 及恢复机制；可使用当前 Task 字段和当前 Jinja/Assembler 独立实现。
- 启用[Task 胶囊设计](./task-capsule-design.md)后，已确认报告按该设计维护 TaskRecap、history 及 task_summary。本文后续涉及这些输出字段的内容描述两个改造均启用时的接续规则；单独实施报告提交改造时接续现有记忆与终结记录，采用同一观察标识和实际应用边界。
- [ContextSource 与上下文编译设计](./context-source-assembly-design.md) 规定 observation Source 的编译输入契约；真实观察请求由 SDK 冻结，TaskManager 依实际请求接纳报告。[PromptTemplate 外置设计](./prompt-template-provider-design.md) 可改变观察提示指引，SDK 的报告与处置约束继续生效。

**事件协议变更边界**

本项调整控制工具与 TaskManager 的报告接纳职责分工。Observe 相关事件、Task 状态事件、工具事件及 HITL 事件原有的 payload、schema_version、origin、发送路径、相对顺序和提交确认条件继续保持。与[Task 胶囊设计](./task-capsule-design.md)联动时，唯一新增事件为 TaskRecapPublished，属于 Task 域，单独实施本项时继续沿用已有全部事件类型。

| 事件 | 发送者及触发位置 |
|---|---|
| ObserveRequested | 原前台请求、后台 StepDriver.start_durable 及相应观察请求路径，保持当前请求持久化边界 |
| ObserveStarted | 现有 ObserveStep.begin 等启动路径，保持观察开始及计数确认 |
| ObserveCompleted | 现有 ObserveStep.complete 及有关原观察完成路径，在原有观察生命周期位置发送 |
| ObserveApplied | 现有观察结果应用与关联终结/收尾路径，在原有完成条件满足时发送 |
| 现有 Task/工具/HITL 事件 | 沿用原所有者及提交顺序 |
| TaskRecapPublished（启用胶囊时新增） | TaskManager 在既有合法报告应用边界发布经过确认的阶段摘要，事件内容及幂等约定由 Task 胶囊设计定义 |

TaskRecapPublished 可以加入相关 Task 的原提交序列；原有事件彼此的相对顺序及发生条件保持一致。TaskManager 直接处理报告这一接口变化不前移 ObserveCompleted 的持久提交。原观察事件发送方法及原完成位置继续承担该项职责。

## 2. ObserveStep — 前台与后台观察

ObserveStep 继续作为 SDK 内部观察工作入口，支持普通任务判定、阶段 recap、terminal assessment。Observe Jinja 组织具体提示和事实，SDK 的 ReviewIntent 及观察请求提供 judge_task、terminal_only、boundary、observe_id、冻结记录范围等。以下仅展示 observation Source 单条数据中的三个观察字段，完整输出契约见[ContextSource 与上下文编译设计](./context-source-assembly-design.md)的 PromptContext 与 observation Schema 小节：

~~~json
{
  "boundary": "task_switch",
  "judge_task": true,
  "terminal_only": true
}
~~~

TaskManager 接纳 report_observation 直接提交的报告，保留已有 ObservationResult、Verdict 领域数据及处置规则（见本文报告提交接口及任务处置章节）。ObserveStep 继续负责观察请求生命周期、轮次执行、安全边界和已接纳报告的完成/应用检查；领域报告的接纳、校验与任务状态处置集中到 TaskManager 对应入口。

| 当前 Observe 逻辑 | 改造后责任 |
|---|---|
| 观察提示、摘要指导 | observe PromptTemplate、观察 Source |
| 前后台执行与上下文冻结 | ObserveStep、StepDriver、ExecutionRegistry |
| _run_react、工具结果及错误反馈 | ObserveStep 利用现有 Gateway，复用相同的模型收集等辅助逻辑 |
| max_turns_per_observe、LLM idle timeout | 现有 LoopConfig、RuntimeConfig |
| 报告校验、等待人工、实际任务输出和终结约束 | TaskManager 的报告提交协议 |
| 缺少报告、纯文本 recap、机械兜底 | ObserveStep 的观察请求生命周期判断、TaskManager 领域校验与仲裁 |
| 短段免折、recap/summary/fold、终结整理 | SDK 现有段折叠、Finalize 等记忆应用路径及 MemoryProvider；Task.history 读取确认事实 |
| 观察重放、防陈旧判决 | 已有 ObserveRequested/Completed/Applied、TaskManager、恢复机制 |

有效 report_observation 提交使本次观察工作达成固定领域义务。ObserveStep 在安全边界接续同一份已接纳报告，沿用合法性、报告失败及现有结束逻辑；非法报告仍通过工具错误反馈给模型，在剩余轮次内继续。报告提交或记忆应用失败按已有恢复机制处理。

后台工作继续使用 StepDriver.start_durable("observe", ...) 及执行注册。先确认真实事件、观察请求和固定记录，再独立调度；本文事件与后台调度章节详细描述其与 Act 的并发条件及 Task/Memory 应用。

## 3. 事件触发、观察报告提交与 Task/Memory 协作

### 3.1 SDK 事件与后台 Observe 调度

ObserveStep 保留 StepDriver 的前台和后台执行模式。观察请求由 SDK 在现有任务/执行段生命周期的真实边界产生；用户模板只提供 observe 用途的编译入口与输入声明。SDK 复用现有 ObserveRequested、ObserveCompleted、ObserveApplied 以及相关 Task、HITL 和运行事件。

| 现有观察场景 | 请求与执行方式 |
|---|---|
| Act 正常无人值守收尾、轮数上限、不能继续恢复的机械退出 | 现有 StepOutcome 进入前台 Observe；StepDriver._execute_foreground 在执行前准备观察请求，随后 Finalize 与 TaskManager 接纳判决 |
| Act 纯文本停驻（plain_text / finish_park） | 先保存已提交的实际回复和人工等待范围，通过已有 start_durable 启动后台 Observe，允许判决结束、继续或维持等待 |
| interrupt | 已提交段的后台观察/recap，沿现有中断与记录范围规则 |
| SuspendStep 等待子任务（dispatch） | 启动不需判决的后台 recap；子任务完成后 SDK 可按已有调度条件恢复 |
| task_switch | 对符合条件的旧 Task 发起 terminal assessment，固定旧 Task 的上下文，TaskManager 管理 REVIEWING 及终结判决 |
| finish/normal 的后台整理 | 依现有观察请求及已确认的终结事实更新对应收尾报告 |
| 根任务元信息补全 | Prepare 发现需要补全，commit/defer_until_commit 在实际轮次提交后启动 RecognizeIntentStep；通常与 Act 并发 |

StepDriver.start_durable 继续先确认轮次、构造/复用 observe_id，固定 actor_run_id、session/agent/task 归属、context_record_ids、segment_end_at、boundary、judge_task、reply_anchor 及必要 HITL/切换关联，持久化 ObserveRequested，再调用已有 start 创建独立 run 快照并注册。带有已有 observe_id 的停驻请求继续复用；前台 Observe 通过已有路径持久化请求。

~~~mermaid
sequenceDiagram
    participant A as Act / Suspend / Runtime
    participant E as 现有提交与 EventStore
    participant D as StepDriver
    participant O as ObserveStep
    participant T as TaskManager
    A->>E: 提交当前执行边界
    A->>D: start_durable("observe", state, ctx, options)
    D->>E: 持久化 ObserveRequested（固定旧段）
    D->>O: 注册并启动独立后台 run
    par 合法的后续业务执行
        A->>A: 等待、继续运行或启动新 Task
    and 后台观察
        O->>O: observe 模板、固定输入、现有工具循环
        O->>T: report_observation
    end
    T->>T: 对原 Task/原段报告仲裁和应用
~~~

后台观察复用当前 state 的领域对象时将运行级信息、请求事实和绑定的有效范围隔离。StepDriver.start 现有独立 run_id、sequence、transcript 快照、StepExecution.mode/options/started_at 及事件 origin 继续分辨观察与 Actor。观察请求使用读取已冻结的不可变 MemoryRecord 范围与合法能力；TaskManager 应用报告时再确认任务所有权和状态。RecognizeIntent 保留独立取消令牌与后台执行隔离，元信息后台失败沿现有 best-effort 语义。

**并发和等待边界**

recap 对此前冻结的实际执行段进行整理，后续合法 Act 可以并发读取仍有效的活动记忆。当前 Runtime._run_loop 已允许后续 Actor 启动时暂时使用尚未被折叠的旧 raw；冻结段界防止迟到的 fold 卷入新输入、将旧 recap 排到新段之后。改造保留此行为。任务切换后的新 Act 可以与旧 Task 的终结观察并行，观察影响旧 Task 的合法归属。后台工作不得输出前台 next_step、覆盖当前 Actor 的执行状态或无条件安排其继续。

需要任务实际判决才能再派发的前台观察仍为顺序因果依赖。用户停驻的同一 Task 只有在用户/HITL 或合法观察继续判决解除停驻后才能进入下一轮 Actor；若用户先开始新一轮，旧后台判决须经 TaskManager 仲裁拒绝陈旧改变。Compact 的现有预算/等待关联 Observe 机制继续保留；整理结果会改变压缩材料和预算估算时，SDK 在使用相关事实前执行必要等待。

本设计沿用 start_durable 即持久化请求、再启动后台工作的直接路径，以及 EventStore 恢复后重启未应用观察的机制。无需新增通用持久消费者或另一个业务事件调度系统。生命周期事件继续提供 SDK 内的因果事实和宿主可订阅事件流。

### 3.2 当前 report_observation 的实际边界与改造目标

当前源码（NetLive 本地安装的 SDK 同样如此）已经在 ControlCapabilityProvider._handle 中根据 ProviderContext 的 session_id/task_id 查找 TaskManager 和 Task，并注入 ControlContext.task_manager。control_tools.py 中 report_observation 本体只将参数转为 ControlResult.metadata。以下是现有实际调用链：

~~~text
前台:
  report_observation → ControlResult.metadata
    → ObserveStep._run_react / _submission_error / _interpret_submission
    → 完成观察请求、应用判决字段及必要的段折叠
    → FinalizeStep 形成 RunOutcome
    → TaskManager.apply_run_outcome

后台:
  report_observation → ControlResult.metadata
    → ObserveStep._run_react / _interpret_submission / submit_verdict
    → TaskManager.apply_out_of_band_verdict
    → 段折叠或带外 Finalize、任务状态发布和重新派发
~~~

当前代码已有 disposition_for、apply_run_outcome、apply_out_of_band_verdict 及 resume_observe_decision 来计算、接纳和恢复 Task 处置；TaskManager._apply_disposition 是实际 task.status 的写入者之一（与已有调度、等待、切换等合法状态操作共同维护状态）。ObserveStep 在前台还通过 apply_foreground_assessment 更新判决相关字段，并通过 planned_disposition/complete 固定该请求的处置事实。

改造后，report_observation 使用已注入的 TaskManager 直接提交报告。TaskManager 接管当前由 ObserveStep 承担的报告接纳、领域校验与处置计划确定，沿用已有 ObservationResult、Verdict、RunOutcome、Disposition 和事件结构。必要时将目前定义于 observe.py 的报告数据类型迁入已有任务领域模块，避免 TaskManager 反向依赖 Step 实现。ObserveStep 继续维护观察模型循环和观察请求生命周期，并在原有位置调用 complete 等现有事件发送路径；报告的合法性、接纳与处置由 TaskManager 的领域入口决定。ObserveStep 通过原工具结果与已确认的报告接续正常结束、再次请求报告、失败兜底或既有任务收尾。

### 3.3 报告提交接口

report_observation 的现有 LLM 入参保留，包括 act_recap、task_status、task_summary、task_failure_reason、next_step_hint。此处的 task_status 是现有模型判决词表 success/waiting/continue/fail。真正的 Task 状态由 TaskManager 根据处置规则确认。

建议将现有 ControlContext 增加 SDK 注入的当前观察请求标识 observe_id（可复用 StepExecution.options 和 ProviderContext 中的运行作用域传递），继续使用其 task_id、agent_id、task_manager、session_id、tool_call_id。observe_id、归属、记录范围均来自已经确认的观察请求，不能由 LLM arguments 自行传入或伪造。TaskManager 通过请求标识查找其固定运行上下文，而不是让工具携带任意记录选择或前后台操作指令。

~~~python
# TaskManager 的内部领域入口，沿用现有 ObservationResult。
async def submit_observation(
    self,
    task_id: str,
    *,
    observe_id: str,
    report: ObservationResult,
    tool_call_id: str,
) -> bool:
    ...
~~~

该方法负责接纳报告及领域校验，调用现有判决与处置规则，在当前执行请求中确认供 ObserveStep 使用的报告与决定。True 表示报告已被领域入口接纳；False 表示请求已过时或被合法竞争处置拒绝。非法报告通过已有错误路径返回具体校验反馈。该入口返回时的确认属于当前请求的领域接纳，现有工具输出和 ObserveCompleted 的持久提交随后仍由各自原执行路径完成。TaskManager 在此阶段不会为了接纳报告而发送新增事件或提前改变已提交 Task 状态。ObserveStep 继续在原有控制流位置发布 ObserveCompleted，既有 Finalize、memory 和状态应用随后按原路径进行。恢复依赖已提交的现有观察事件以及既有工具/提交事实。

~~~python
@control_tool(purposes=["observe"])
async def report_observation(
    act_recap: str,
    task_status: str | None = None,
    task_summary: str = "",
    task_failure_reason: str = "",
    next_step_hint: str = "",
    *,
    ctx: ControlContext,
) -> ControlResult:
    report = ObservationResult(
        act_recap=act_recap,
        task_summary=task_summary,
        verdict=Verdict(
            task_outcome=task_status,
            act_recap=act_recap,
            task_summary=task_summary,
            reported=True,
            next_step_hint=next_step_hint,
            failure_reason=task_failure_reason,
        ) if task_status is not None else None,
    )
    accepted = await ctx.task_manager.submit_observation(
        ctx.task_id,
        observe_id=ctx.observe_id,
        report=report,
        tool_call_id=ctx.tool_call_id,
    )
    if not accepted:
        return ControlResult(content="Observation is no longer current.")
    return ControlResult(
        content="Observation submitted.",
        metadata=report.metadata(),  # 沿用原 OBSERVER_* 工具结果字段
    )
~~~

上述签名示意领域边界。实现时保留 Annotated 工具参数描述、ControlCapabilityProvider 的参数过滤及 schema 行为，以及 ControlResult 的原 OBSERVER_* metadata 契约，让 ObserveStep 继续使用现有报告收集与解释路径（该 metadata 属于工具结果）。已知无效或缺失的上下文、报告校验失败按现有 tool error 机制反馈。ControlCapabilityProvider._handle 本身已经是异步方法，目前直接调用同步 fn(**filtered)，改造时支持等待异步控制工具，其余同步工具照常执行。现有事件的实际持久提交及失败恢复继续由其原有执行路径负责。

进入 submit_observation 后，TaskManager 依据已捕获请求与当前任务执行事实进行以下处理。

1. 校验请求属于当前 session/Task/Agent、相关运行和授权工具调用，接受同一 observe_id 与其已确认报告的幂等重放。
2. 校验报告字段及任务判决。保留现有 task_switch 终结要求、waiting 必须有人及 HITL、fail 原因、可用的实际交付物等规则；时间预算退出、机械兜底、无判决 recap 根据已有观察边界解释。
3. 在现有 TaskManager 仲裁及 ObserveRequested/ObserveCompleted 机制下，确定报告是否仍有效。例如用户已开始新一轮、旧任务已取消或另一判决已经生效时，陈旧报告不能改写当前任务。
4. 使用 disposition_for 等已有语义由合法判决确定供现有执行路径使用的处置决定，确认报告和相关记录范围。ObserveStep 通过现有工具结果和执行请求中已确认的报告/决定继续处理当前观察，在原有 complete 调用位置发布 ObserveCompleted（accepted、result、disposition、action 等字段），其他 Observe 事件也仍由各自原发送路径提交。当前请求在旧完成边界前中断时遵从原中断与恢复语义。

TaskManager 在这里掌握观察判决的接纳和处置决定。控制工具只处理报告接纳及其现有工具响应，Task 状态、记忆应用、观察完成事件、TaskRecapPublished 仍由后续既有领域应用和 Step 路径承担，从而避免工具调用与 Step 互相等待。

**TaskManager 对观察事件的消费**

TaskManager 在现有前台或后台报告应用入口获得已确认的观察事实后，按当前 Task 的所属 session、task_id、observe_id 关联 ObserveRequested 与 ObserveCompleted。优先复用调用方已经提交确认的事件或执行结果；冷恢复时使用现有 EventStore 的已提交位置、read_range 及原观察恢复逻辑读取该请求的已确认事实。执行请求的归属与作用域由原 SDK 运行所有权固定，合法性与处置沿现有规则判断。

| 运行阶段 | TaskManager 使用的事实和动作 |
|---|---|
| report_observation 工具调用 | 校验实际请求和报告，返回接纳结果；原工具结果仍提供 ObserveStep 已有的报告读取字段 |
| ObserveCompleted 已提交 | 消费原报告与处置事实，确认本次观察可应用的 Task 状态、记忆工作和阶段摘要；沿原有 Finalize / apply_run_outcome / apply_out_of_band_verdict 等边界处理 |
| 合法阶段摘要生成 | 启用 Task 胶囊时按 task_id、observe_id 查询原发布事实，在现有报告应用阶段发布 TaskRecapPublished，确认提交后更新 history |
| ObserveApplied 已提交 | 使用原观察完成及实际效果确认结束对应恢复工作；保持原任务调度及状态发布规则 |

TaskManager 的事件消费发生在原 SDK 调用链与现有恢复入口内。TaskRecapPublished 是阶段内容事实，既不会再次运行观察或重新计算任务判决，也无需由 TaskManager 在 EventBus 的同步订阅回调中触发状态流转或 drain。具体发布幂等、任务 history 的实时投影与冷读取由[Task 胶囊设计](./task-capsule-design.md)统一规定。

### 3.4 已接纳报告如何推进状态和 memory

**状态发布边界**

前台执行器在本轮工具结果安全确认、完成对应 assistant/tool 配对之后，按 SDK 已有观察请求生命周期完成报告解释和 ObserveCompleted 的发送。已接纳的报告使本次观察义务完成，SDK 收尾当前逻辑执行，并经现有 Finalize 与 TaskManager.apply_run_outcome 处置 Task。后台执行则在同样的原有边界接续 apply_out_of_band_verdict/resume_observe_decision，沿用已确认的决定和既有 ObserveCompleted 发送时机。具体接续职责由现有观察领域应用入口和固定 Finalize 承接，共享前后台已有 memory 效果。

报告的持久化、memory 应用、Task 状态发布以及后继派发维持现有因果顺序。启用[Task 胶囊设计](./task-capsule-design.md)时，TaskManager 在既有合法报告应用边界发布 TaskRecapPublished，由 Task 事件恢复 history；MemoryProvider 自行消费有关已提交事件。在原 Observe 相关 Step 的发送/应用位置和完成条件下执行现有流程。对于现有带外路径，TaskManager 沿用锁内处置、memory/HITL 应用和状态发布及 settle 机制。

~~~mermaid
sequenceDiagram
    participant D as ObserveStep / 原执行路径
    participant G as CapabilityGateway
    participant C as report_observation
    participant T as TaskManager
    participant E as EventStore / EventBus
    participant M as MemoryProvider
    D->>E: ObserveRequested（固定 scope、记录 IDs）
    D->>E: ObserveStarted（原有位置）
    D->>G: 调用 report_observation
    G->>C: 参数和 SDK 注入的 ControlContext
    C->>T: submit_observation(task_id, observe_id, report, tool_call_id)
    T->>T: 校验、仲裁、确定 Disposition
    T-->>C: 报告接纳确认
    C-->>G: Tool result
    G-->>D: 工具效果及本轮消息配对确认
    D->>E: ObserveCompleted（原有位置及 payload）
    D->>T: 接续已提交的领域处置 / Finalize
    opt Task 胶囊已启用且存在有效 recap
        T->>E: TaskRecapPublished（新 Task 领域事件）
        M->>E: 读取已提交的相关 Task 事件
        M->>M: 按 Provider 策略 ingest
    end
    T->>M: 按固定记录范围应用现有整理操作
    M-->>T: 提交记忆结果
    T->>E: 提交对应 Task 状态事件（如有）
    T-->>D: 当前 Task 的已确认字段及处置
    D->>E: ObserveApplied（原关联发送路径及位置）
    D->>D: 完成对应 Observe / Finalize 运行
~~~

图中 D 代表现有 ObserveStep 及原关联执行/收尾路径，前台和带外发送者及各事件确切相对顺序均保持现有实现。T→M 表示当前 SDK 已有的领域应用路径（段折叠、apply_task_close 和 HITL 收尾），M 读取 TaskRecapPublished 则属于 MemoryProvider 自己的事件摄取行为，图中位置仅表达事件先提交、再可读。原 ObserveApplied 的发送仍取决于现有观察应用效果；Provider 对新增 Task 事件的可选长期索引摄取有自己的进度，当前模型读取所需的记忆视图依旧满足其既有提交与可读条件。无判决的 recap 继续沿现有观察完成流程，启用 Task 胶囊时另发布合法的 TaskRecapPublished，Task 状态保持原值。

**memory 更新依据和归属**

TaskManager 接纳报告时确定该观察属于继续执行、终结、等待、纯 recap 或保留原始记录等既有领域动作。MemoryProvider 根据已确认的报告内容及 ObserveRequested 冻结的记录范围执行当前组织操作。启用[Task 胶囊设计](./task-capsule-design.md)后，TaskManager 为每份合法阶段摘要发布 TaskRecapPublished，MemoryProvider 读取该事件并自行 ingest。原有 memory 组织操作采用现有协议：

~~~python
await memory.organize(
    provider_ctx,
    operation="fold_segment",
    summary=accepted_report.act_recap,
    record_ids=record_ids,
)
~~~

其中 provider_ctx 和 record_ids 从观察请求及合法 memory 作用域取得，summary 来自已确认的领域报告；MemoryProvider 的 organize/fold 负责在指定范围内执行原子记忆转换，不自行重新请求模型、重新判决任务或扩大记录范围。终结任务继续复用 apply_task_close、已有 finish 对、父 Task 汇报和 Blackboard 发布等逻辑。TaskRecapPublished 直接承载 Task 的阶段摘要，包括免折和终结时的合法 recap；MemoryProvider 根据相关已提交事件自行选择摄取及索引策略，Task.history 的内容直接来自 Task 事件。最终 task_summary 单独确认。

**MemoryProvider 对事件的消费**

MemoryProvider 依赖装配时注入的 EventStore 读取能力。Provider 在合法 ProviderContext 范围内确定 committed_head，通过 read_range 取得相关 TaskRecapPublished、TaskCreated、TaskMessageAppended、合法 UserTurn 输入及原观察/终结事实。EventBus 提示可以使 Provider 唤醒后读取已提交事件，其实际摄取及重试由 Provider 自己管理。

对于 TaskRecapPublished，Provider 从其 content、segment_end_at、Task 归属及事件 ID 构造符合现有协议的 MemoryEvent（当其策略需要保存对应记忆时），调用自己的 ingest(event, ctx)，以稳定 MemoryEvent.id 复用现有幂等写入。TaskMessageAppended 与 UserTurn 使用原有稳定用户输入记录身份，避免重新读事件产生重复输入。原 ObserveCompleted 与 ObserveRequested 的报告和冻结范围可继续用于原记忆整理及旧数据兼容，TaskRecapPublished 直接提供新 Task 阶段摘要。

该事件摄取与原有 fold/organize 属于各自的操作，MemoryProvider 可利用已经存在的段 summary 或索引策略满足 recall 需要。TaskRecapPublished 的提交已完成 Task 阶段摘要的持久化，后续 ingest 的完成情况不改变 Task.history 内容，也无需新增记忆类型或 MemoryRecord 识别 metadata。事件读取接口、消费范围、幂等及旧数据兼容的完整约定见[Task 胶囊设计](./task-capsule-design.md)。

| 报告内容 / 接纳结果 | TaskManager 处置及状态流转 | Memory 更新 |
|---|---|---|
| 只提交 act_recap，无任务判决 | 纯 recap，Task 状态保持原值；有有效摘要时发布 TaskRecapPublished；观察应用后结束后台 Step | 按固定记录范围处理需要折叠的段，短段保留原记录；Provider 读取 recap 发布事件，按自身策略 ingest |
| continue | 形成 PENDING，提交 TaskRequeued，已有调度槽重新派发；由现有 TaskManager 的继续执行规则在合法重新派发时启动 Prepare/Act | 复用前台 _fold_retry_segment 或后台 _out_of_band_continue，保存 next_step_hint，先完成必要记忆整理和 HITL 收尾再放行派发 |
| success | 确认真实交付和任务判决，固定终结处置，提交 TaskFinished/FINISHED；有效末段摘要发布 TaskRecapPublished | 共用 apply_task_close；使用 Task.outputs、task_summary、终结记录和父任务/Blackboard 所需事实；末段由终结整理拥有 |
| fail | 接纳失败判决及原因，提交 TaskFailed/FAILED | 共用终结整理，保留失败原因、已有产出和摘要，按既有策略闭合记录 |
| waiting | 如当前在执行中，进入实际 AWAITING_HUMAN；已停驻时保持原状态 | 按现有可用 recap、短段及 HITL 规则处理当前段；不重新派发 actor |
| task.switching 的 terminal assessment | 只接受符合旧任务终结约束的判决；REVIEWING → FINISHED/FAILED | 整理旧任务固定的记录，避免覆盖新任务上下文；终结整理拥有末段 |
| 陈旧、拒绝、无效或失败报告 | 无效报告向模型反馈；竞争拒绝不改变任务状态；超限或失败沿现有机械兜底及停驻逻辑 | 按当前合法性规则可整理仍属于该请求的已封闭旧段，否则保留原记录；取消及新终结记录由其已有拥有者处置 |

短段免折并不免除任务判决义务。report_observation 没有报告判决时，不允许将纯 recap 自动解释为 continue。终结、继续和仅摘要三种整理动作必须依据同一份已接纳决定选择：同一份观察报告在 Task.history 只能产生一条 TaskRecap；已通过任务终结记录表达的摘要不得又作为重复的活动段摘要注入。继续执行时要在再次召回前完成必要折叠。已无有效输入、没有可用摘要或 SDK 规定保留 raw 时，维持原记录。后台观察可能只整理过去的 record_ids，不能卷入本次观察启动后新增的用户回合。

### 3.5 任务处置、提交确认与恢复

TaskManager 负责把报告的合法判决映射为当前 disposition_for 所表达的实际任务状态和事件。ObserveStep 完成本次观察，前台交给现有 FinalizeStep/RunOutcome，后台使用现有领域处置和观察恢复逻辑。StepDriver 维持原有内部运行链与后台完成语义。以合法 continue 报告为例：

1. report_observation 向 TaskManager 提交 continue 判决和阶段 recap。TaskManager 校验、仲裁、确认领域报告与计划处置。ObserveStep 继续在原有位置提交 ObserveCompleted。
2. SDK 完成本次 Observe 的安全收尾，必要时经过 Finalize，沿原有应用路径处理活动记忆和 HITL。启用 Task 胶囊后，TaskManager 发布 TaskRecapPublished，MemoryProvider 从已提交事件读取 recap 并执行自身的 ingest。
3. TaskManager.apply_run_outcome 或带外等价处置将 Task 实际置为 PENDING，提交 TaskRequeued 并按已有队列规则放行重新派发。
4. 下次合法派发按现有 StepDriver 入口进入 PrepareStep，装配更新后的 memory、Task.history、next_step_hint 及最新适用的 PromptTemplate，再进入 ActStep。

任务终结、等待、Task 切换或异常恢复遵循现有对应分支。成功、失败或等待不要求宿主模板声明后继。已确认的状态处置与运行后续应用继续通过现有 RunOutcome、Disposition、StepOutcome、观察和调度事实恢复；重复通知不得改变已经固定的判决、重复整理或产生另一轮非法派发。EventBus 继续为宿主提供已确认的执行和领域事件。

对报告、状态和记忆的持久化与恢复要求：

- ObserveRequested 固定输入，ObserveCompleted 仍由原 ObserveStep 发送路径在原有位置持久化被接纳的报告及处置。工具返回或后续消息提交失败时按相同 observe_id 和已确认工具操作对账，沿现有未完成观察恢复路径续接。
- Memory 操作按现有固定 record_ids、稳定替换记录 ID、效果标识及原子 fold/organize 语义幂等执行。TaskRecapPublished 则按相同观察请求身份和原事件提交结果对账；已经发布的 recap 由 Task 事件恢复 history，MemoryProvider 从事件读取并可幂等摄取。崩溃或存储失败时保留待应用的 ObserveCompleted/已有 pending effects，复用 resume_observe_decision、Reconcile 及既有收尾机制补齐。
- 只有观察关联的已确认记忆、任务与 HITL 操作满足既有完成条件，才能发布对应观察应用确认 ObserveApplied 并释放相关输入记录保留。状态事件提交失败不得使后续新执行提前消费尚未应用的历史；对于已确认状态事件但通知失败，恢复原通知和派发，不能重新计算失败/重试预算。
- 同一请求的报告接纳与后续 TaskManager 处置通过原有锁、运行所有权和提交序列关联。工具提交入口和状态应用阶段分开，可以避免重入提交锁、阻塞等待当前 Step 自身的状态变化或双重终结。

**兼容已提交的旧观察与运行中任务**

旧 ObserveRequested、ObserveStarted、ObserveCompleted、ObserveApplied 及其历史事件别名仍由当前 SDK reducer、观察恢复查询和已有 pending effects 解释，payload 与 schema_version 保留。恢复时若原 ObserveCompleted 已持久确认，则复用原报告和处置，依据已有 ObserveApplied 判断原应用是否完成。旧只有部分观察事件的场景沿 SDK 原恢复和合法机械兜底规则推进，继续保持原事件发送路径。

启用 Task 胶囊后，已完成的旧观察无需回填领域事件：历史读取优先实际 TaskRecapPublished，再依据已确认应用的旧 ObserveCompleted 中实际有效的 act_recap 兼容构造 TaskRecap。单有观察请求、未应用完成报告、没有真实 recap 正文或无法确定归属时保持历史缺失。旧未应用的合法观察由原恢复入口接管，实际继续应用时可正常发布 TaskRecapPublished，同一 observe_id 只发布一次。已发布而尚未摄取的事件由 MemoryProvider 按原事件范围重新读取并幂等应用；这一恢复过程无需重写 Observe 事件或批量迁移历史数据。若单独启用报告提交改造，继续保持现有 Task 和 Memory 数据的读写契约。

NetLive 继续由既有 Session 有序投影消费已经提交的 SDK 任务、记忆及工具执行事实。无需另设固定 Step 结果处理层、通用持久消费者注册、消费者 Offset/Ack；现有 EventBus、EventStore、TaskManager 和 MemoryProvider 协议已经覆盖所需的提交、应用和恢复边界。

## 4. 独立验收条件

- 前台观察、后台 recap、terminal assessment 使用同一领域接纳入口；非法、陈旧、重复、取消报告以及纯文本兜底遵从现有义务和仲裁。
- 核对原 ObserveRequested/Started/Completed/Applied 的发送路径、origin、payload 和相对顺序保持原契约，原工具结果、Task 状态及 HITL 事件也保持原协议。启用 Task 胶囊仅新增 TaskRecapPublished，原观察完成和处置事件不会因新事件提前发布或改写。
- 真实交付、continue、waiting、终结失败、短段免折、无需判决、旧 Task 范围与新用户回合相互隔离，状态与记忆应用满足既有发布和派发条件。
- 报告提交、工具结果、记忆折叠、状态发布失败及重启均复用原请求、原效果和既有恢复机制；不会重复判决、整理或者派发。
- 两端 Session 消费公开 SDK 已提交事实。启用 Task 胶囊设计时，额外验收 TaskRecap 只发布/投影一次、实际逻辑顺序及 task_summary 与 outputs 的契约、MemoryProvider 重读事件摄取、旧已完成观察兼容读取及运行中旧观察恢复。旧事件记录和 SQL 表结构直接复用。
