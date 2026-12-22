# ContextSource 协议化、并发召回与上下文编译设计

> 状态 — 设计草案，待评审。本文为原整体方案拆分后的独立设计，涉及 ctx-weft 及 NetLiveCoworkPy 地端、云端；生产实现尚未改变。
>
> 配套 — [两仓实施方案与待评审契约](./context-source-prompt-implementation-plan.md)。

## 1. 改造范围与依赖

本项负责 ContextSource 公共协议及注册、依赖注入、数据输出与 Schema、CapabilitySource 的能力召回与解析、ContextAssembler 装配、PromptContext 的字段与事件格式、MemoryRecord/Capability 引用解析及兼容读取。目标是使 CapabilitySource 与相似任务等其他 Source 在同一批次并发召回，并允许 NetLive 扩展 Source。SDK 继续负责召回后的能力绑定、Pin 校验、工具授权、实际预算、请求提交与恢复。

- 可先以 SDK 当前内置模板及其默认依赖集合实现 Source 并发和公共输出契约；[PromptTemplate 外置设计](./prompt-template-provider-design.md) 提供后续外置模板选择、SourceRequirement 声明和 Jinja 校验机制。
- 新版 PromptContext 写入依赖可稳定定位当次模板版本（SDK 内置 Provider 或宿主 Provider 均可）以及 V1/V2 读取、引用保护和两端消费者就绪；原有事件无需批量迁移。
- 本项使用现有 Task 和 Observe 请求数据即可；[Task 胶囊设计](./task-capsule-design.md) 提供未来可新增的任务历史内容，[Observe 报告提交设计](./observe-report-submission-design.md) 调整报告提交路径，均无需阻塞 Source 召回。

## 2. Source 协议化与能力并发召回

### 2.1 ContextSource 的公开接口

由 ContextSource 自身声明注册标识和每条输出数据的契约。Source 直接返回业务数据或明确的领域引用，以现有流式迭代方式交给 Assembler。

~~~python
class ContextSource(Protocol):
    name: str
    version: str
    schema: Mapping[str, Any]

    def fetch(
        self,
        request: ContextRequest,
        ctx: ProviderContext,
    ) -> AsyncIterator[Any]:
        ...
~~~

| 属性 / 方法 | 契约 |
|---|---|
| name | 唯一的注册名，供 SourceRequirement 引用 |
| version | Source 的数据契约版本 |
| schema | 一次 yield 返回的数据值在 SDK 规范化为 JSON 后必须满足的 JSON Schema |
| fetch(request, ctx) | 执行本次真实范围中的召回，流式返回零条、一条或多条数据值 |

公开数据值可以是符合 Schema 的对象、数组或标量。Python 中可使用合适的基础类型及 SDK 当前支持的 JSON 规范化方式；返回给编译器和事件的值必须具有明确的 JSON 结构。集合型 value 同样是一次 yield；Assembler 不根据它的形状决定额外数据类型。运行时服务对象、未授权的 Task/Agent/Capability 内部对象、缓存句柄、任意可执行方法均不属于公开 Source 输出。

SourceRequirement 继续仅包含 name、version、required。Source 自行构造检索 query、缓存键、超时、业务形状及允许的降级规则。Source 的职责限于获取或读取上下文数据；能力绑定、Pin 校验及执行缓存的管理属于 SDK 执行路径。PromptBuilder 的落位/裁剪由模板决定，Source 直接输出符合 Schema 的业务数据或领域引用。

### 2.2 请求参数、依赖注入和注册

ContextRequest 继续使用现有 purpose、scope、Task/Agent、Session、AgentTemplate、resolved_model、extra（包括当前 staged memory、合法观察记录范围等）及 SDK 已有请求校验机制。运行期可复用现有 intent 参数，由 SDK 将其有效数据归入 PromptContext 的 scope、sources 和 prompt_template。本次各 Source 从同一稳定执行输入读取必要事实；后台观察继续使用已经冻结的 Task/记录范围，避免读取后来变化的前台运行事实。

ProviderContext 显式作为 fetch 的第二个调用参数传入，表达当前 tenant/session/task/agent、事件和资源操作范围。Source 需要的稳定数据服务（例如 GBrain client、MemoryProvider、Capability 解析服务）在构造时注入。本次所有 Source 共用稳定的请求事实，CapabilitySource 使用 SDK 根据执行用途确定的能力刷新或复用策略。SDK 为当次装配保留私有的能力召回结果，供汇总后的绑定使用；bound_capabilities 表示 SDK 最终确认的有效能力快照（含合法 Pin），已有复用输入沿用现有生命周期。Assembler 及现有 SDK 编译路径所需的稳定依赖可由其构造函数明确接收；去除 AssemblerDeps 嵌套保存本轮 ProviderContext 的方式。

宿主通过 Runtime 的实例级 register_context_source(source) 注册外部 Source。注册按 source.name 唯一索引，并校验 version 和 schema 的合法性。普通业务 Source 同名替换须明确进行并使对应模板验证缓存失效；SDK 保有 observation 和 capability 等直接表达已确认执行事实的 Source 的所有权。支持独立的 SDK 内置 Source 与 NetLive 注册的业务 Source 在同一次装配中并发。模板只能引用当前已合法注册的 Source 名和契约版本。

### 2.3 Source 输出的数据与 Schema 直接对应

例如 NetLive 在 providers/prompt_sources/similar_tasks.py 中实现的 SimilarTasksSource，可以为每条实际相似任务召回结果提供以下数据契约：

~~~json
{
  "type": "object",
  "required": ["slug", "title", "prompt_excerpt", "selected"],
  "properties": {
    "slug": {"type": "string"},
    "title": {"type": "string"},
    "prompt_excerpt": {"type": "string"},
    "selected": {"type": "boolean"}
  }
}
~~~

它的公开输出就是该 Schema 对应的对象。

~~~python
class SimilarTasksSource:
    name = "similar_tasks"
    version = "1"
    schema = SIMILAR_TASK_SCHEMA

    def __init__(self, knowledge_source):
        self.knowledge_source = knowledge_source

    async def fetch(self, request, ctx):
        query = build_knowledge_query(request)
        snapshot = await self.knowledge_source.get_similar_tasks(ctx, query)
        if snapshot is None:
            return
        for item in snapshot.results:
            yield {
                "slug": item.slug,
                "title": item.title,
                "prompt_excerpt": item.prompt_excerpt,
                "selected": item.selected,
            }
~~~

build_knowledge_query 示意复用当前 KnowledgeRetrievalSource 的 Query 构造。保留实际无输入、授权、超时与部分结果处理；真实失败仍由现有 Source/Provider 的异常或明确降级机制处理。

Assembler 对每次 yield 的实际规范化数据分别执行 Schema 校验，然后按注册名和产出顺序放入 PromptContext.sources。它无需推导一个额外的对象/数组数据形状。Source 成功产生零条数据时，列表为 []。合法不可用的可选 Source 以 None 表达；已实际返回但不符合 schema 的数据始终属于契约错误。

### 2.4 ContextBlock 的内部边界

当前 SDK 的 ContextBlock 既承载原始领域对象和 memory_id，又用 kind/source 参与 PromptContext.add 的分类。例如 TaskSpecSource 返回 Task，IdentitySource 返回 AgentTemplate，CapabilitySource 返回 Capability，Memory Source 返回 MemoryRecord。当前 _prompt_facts 继续将这些记录与能力等领域输入转换为模板需要的事实。

目标结构的公开 Source 返回值为符合 Schema 的数据，宿主扩展无需构造 ContextBlock，不必填充 SDK 的 BlockKind、source、metadata 或 memory_id 信封。ContextBlock 可以作为现有内部记录处理的兼容结构暂时保留；如果 PromptBuilder 需要单条内容的分组标识，SDK 可从当前 Source 名和确定的条目位置派生稳定标识，复用既有分组和裁剪机制。

业务字段（例如相似任务 slug、Blackboard topic/intent、长期记忆 score）直接放在对应 Source 的值中并接受 Schema 校验。运行级诊断、Provider 事件来源、召回耗时和真实 Scope 由 SDK 及既有事件机制记录。运行时原始 MemoryRecord/Capability/权限等对象仍由 SDK 的内部领域路径处理，不能直接暴露给外部模板。

已有 IdentitySource、TaskSpecSource 当前只是包装 ContextRequest 中已具备的 AgentTemplate 与 Task。新版沿用这两个 Source 的入口，直接输出已确认的安全身份数据和任务内容快照；SDK 在 scope 保存 AgentTemplate 引用及真实任务归属。模板通过 SourceRequirement 声明所需输入，即使该 Source 只读取当前请求而无需远程召回，也采用同样的输出契约。已有 ctx 中的任务标题、身份 facet 等编译事实由对应 Source 数据构造。旧平铺字段和内部 ContextBlock 分类保留在 V1 读取路径。

| 现有 Source | 目标输出或责任 |
|---|---|
| IdentitySource / TaskSpecSource | 输出实际身份 facet 和任务内容快照；AgentTemplate 引用和任务归属由 scope 保存 |
| observation（SDK 内置 Source） | 直接输出已冻结的观察请求事实；供模板和 SDK 观察编译读取，由 SDK 校验 |
| CapabilitySource（SDK 内置 Source） | 经现有 Resolver 召回与解析能力，输出 provider/id 引用；并为本次 SDK 绑定保留实际解析出的能力对象 |
| AgentRecallSource | MemoryRecord 引用，以及已有历史记录所需的顺序等事实 |
| BlackboardSource | 记忆引用及 topic、intent 等领域字段 |
| SemanticRecallSource | 长期记忆引用及其实际召回相关字段 |
| GuidanceSource | 现有可序列化的运行指导数据 |
| KnowledgeRetrievalSource | 兼容当前知识检索；业务召回可由 NetLive 新注册的 Source 承担 |

### 2.5 并发召回和总体汇总

统一召回以 ContextAssembler.assemble(request, ctx, prompt_template) 为本次装配的入口。正常前台 Prepare 路径中的触发顺序如下。

| 时机 | 触发方 | 操作 |
|---|---|---|
| 宿主启动 | 地端／云端 bootstrap | 创建数据源服务，注册 Provider、ContextSource 及模板 Provider，装配稳定依赖 |
| 本次执行准备 | SDK Runtime、PrepareStep | 构造 ProviderContext，确认本次 Provider 集合、AgentTemplate、任务事实、能力刷新或复用策略及实际 PromptTemplate |
| 本次统一召回 | ContextAssembler.assemble | 选择并校验所需 Source，通过同一个 TaskGroup 并发调用各 Source.fetch(request, ctx)。CapabilitySource、SimilarTasksSource 等在这里分别启动自己的数据源准备及实际查询 |
| 召回结果确认 | ContextAssembler | 等待当次全部 Source 完成（含符合契约的合法降级），校验逐条返回数据，汇总本次召回结果 |
| 能力绑定 | SDK 共享能力绑定机制 | 以 CapabilitySource 已解析的能力对象完成 Pin 校验、Cache 绑定并固定有效能力集合 |
| 上下文编译 | ContextAssembler、PromptBuilder | 汇总最终 PromptContext，执行所选 PromptTemplate 并按 SDK 确认的工具集合计算预算 |

SDK 装配本次 Provider 集合的步骤负责确认合法的 Provider 成员和作用域。正常 Prepare 的任务级能力召回始于 CapabilitySource.fetch；实际能力绑定始于本次统一召回批次成功汇合之后。

ContextAssembler 根据当前 PromptTemplate.source_requirements 及 SDK 执行准备需要查找本次 ContextSource，检查重复项、名称、契约版本与 Schema。SDK 自行加入的 capability 使用当前内置契约版本；模板同时声明时校验其版本匹配并合并调度。CapabilitySource 与其他 Source 在现有 asyncio.TaskGroup 中统一并发启动，各 Source 独立承担召回超时、query、数据缓存与业务降级。同一个 Source 在本次装配中只调度一次。已声明但合法不可用的可选 Source 无需创建虚假的数据值。SDK 执行所必需的能力召回按相应的执行准入规则判断可用性。

按 Source 的声明顺序和自身产出顺序收集返回值，规范化成 JSON 数据并逐项校验。SDK 在召回批次完成后应用能力绑定及 Pin 校验；Assembler 汇总声明的 Source 数据，其中 capability 采用绑定确认后的实际有效能力引用，再生成 PromptContext.sources。结果的排列与网络请求先后完成的顺序无关。不按 kind 分发普通 Source，不根据返回的值数量切换为对象或数组。所需的真实领域操作和引用解析由 SDK 现有 Memory/Capability 等编译路径执行。

### 2.6 能力准备与 CapabilitySource 的职责边界

能力属于 SDK 的执行资源。SDK 根据实际执行目的、AgentTemplate 能力引用、任务设置、Agent/Task Scope 和 Provider 授权，决定本次需要刷新、复用或校验的有效能力集合。ContextAssembler 根据 SDK 这一执行需要将 CapabilitySource 加入统一召回批次；即使模板未声明 capability，SDK 仍可要求它运行。PromptTemplate.source_requirements 中的 capability 声明控制最终能力信息是否进入模板的上下文数据，执行需要与模板声明同时存在时合并为同一次召回。

| 组件 | 职责 |
|---|---|
| CapabilitySource | 调用 CapabilityResolver 及现有 Provider 召回、解析与授权校验，形成当次候选能力集合及 provider/id 引用 |
| SDK 的共享能力准备路径（_capabilities）及 CapabilityCache | 对已解析的候选能力应用 Pin 校验、禁用能力策略、共享控制工具及 Agent/Task 绑定，生成当次已确认能力快照 |
| ContextAssembler | 统一并发收集 CapabilitySource 与其他 Source，校验数据、汇总结果，并在 SDK 绑定完成后确认最终编译输入 |

复用当前 _capabilities.resolve_capabilities 与 resolve_and_bind 的执行逻辑，将能力解析和绑定应用拆为可独立调用的两个内部阶段。CapabilitySource.fetch 触发解析阶段，包括内置能力加载、模板 required 引用精确获取、Provider.retrieve(ctx) 召回及合并、去重和 forbidden 过滤。SDK 等待本次 TaskGroup 中全部需要的 Source 收集和初步数据校验成功后，调用绑定阶段，复用 revalidate_pins、register_global、put 等机制，按本次 scope 固定包含合法 Pin 的有效能力快照。这一绑定阶段与 CapabilitySource.fetch 分属不同的调用时机。保留 resolve_and_bind 作为共享连续准备入口，供 ReconcileStep 在 Prepare 之前恢复工具调用等场景使用。各 Recall Provider 共享同一轮能力解析派生的 ProviderContext 及 scratch space。

前台 Prepare 发起一次 ContextAssembler 装配请求，由 Assembler 在同一个 TaskGroup 中收集 CapabilitySource、SimilarTasksSource 与其他需要的 Source。CapabilitySource 负责实际召回和解析；SDK 按已有执行语义决定是否刷新能力。既有后台 Observe、RecognizeIntent 等通过同一 Source 读取本次合法可复用能力，SDK 根据对应执行范围实施必要的 Pin 校验及绑定，保留前台 Actor 的绑定所有权。

公开 Source 输出仍为符合 Schema 的 JSON 数据。对于 SDK 内置 CapabilitySource，当次解析还需保留实际 Capability 对象，供后续绑定直接使用。Assembler 为本次装配保留一个 SDK 私有的能力结果槽，CapabilitySource 填入这次解析的对象；结果槽属于单次请求，初始值为 None，合法空结果为 ()，其他 Source 使用同一次准备的稳定请求事实。Source 实例无需保存跨次调用状态，能力对象只在该次 SDK 执行准备内部传递。下面的 _capability_candidates 示意该内部字段。

~~~python
class CapabilitySource:
    name = "capability"
    version = "1"
    schema = {
        "type": "object",
        "required": ["provider", "id"],
        "properties": {
            "provider": {"type": "string"},
            "id": {"type": "string"},
        },
    }

    def __init__(self, resolve_capabilities):
        self.resolve_capabilities = resolve_capabilities

    async def fetch(self, request, ctx):
        candidates = tuple(await self.resolve_capabilities(request, ctx))
        request._capability_candidates = candidates  # SDK 内部的本次召回结果
        for cap in candidates:
            yield {"provider": cap.provider, "id": cap.id}
~~~

召回批次成功完成后，SDK 用本次原始候选能力对象完成绑定与 Pin 校验，形成有效能力集合；Assembler 从该集合生成最终 capability 的 provider/id 数据，以包含仍合法的 Pin 并排除失效能力。模板声明 capability 时才将该数据放入 PromptContext.sources，按同一 Schema 校验。整个过程只执行一次任务级能力召回，Pin 校验沿用对原能力归属及版本的精确读取。最终 PromptContext 保存实际用于编译的能力信息；运行中的能力对象与绑定继续由 SDK 管理。Prompt 编译与 CapabilityGateway 根据已确认绑定、Purpose 和 Pin 规则确定实际工具集合。

若能力解析或 Source 出现不可降级的错误（含任一 Source 的契约错误），或当次装配被取消，SDK 结束并发工作并确认各分支的结果，尚未应用的 SDK 能力绑定保持原状。可选 Source 的合法降级仍允许继续准备。绑定阶段由 SDK 处理失败和清理，确保后续执行只使用完整、合法的绑定。装配及编译成功后才推进正常的 Prepare 完成路径；异常沿现有 Prepare、提交与恢复语义处置。

~~~mermaid
sequenceDiagram
    participant P as PrepareStep
    participant A as ContextAssembler
    participant C as CapabilitySource
    participant CD as CapabilityDataSource
    participant S as SimilarTasksSource
    participant KD as KnowledgeDataSource
    participant M as Other Sources
    participant G as GBrain
    participant R as SDK 能力绑定
    P->>A: assemble(request, ctx, prompt_template)
    A->>A: 按模板依赖及 SDK 执行需要选择 Source
    par CapabilitySource
        A->>C: fetch(request, ctx)
        C->>C: resolve_capabilities（内置、required、retrieve）
        C->>CD: 经本次 Provider.retrieve 触发目录召回
        CD->>CD: 校验目录访问范围、准备 Client 和 query
        opt 需要远程检索
            CD->>G: 能力目录 query、读取匹配页
            G-->>CD: 检索结果
        end
        CD-->>C: 经 Provider 返回解析能力
        C-->>A: 能力引用及 SDK 私有候选能力结果
    and SimilarTasksSource
        A->>S: fetch(request, ctx)
        S->>KD: get_similar_tasks(ctx, query)
        KD->>KD: 校验 workspace 访问范围、准备 Client 和缓存
        opt 需要远程检索
            KD->>G: task-publication query、读取 Prompt 摘录
            G-->>KD: 检索结果
        end
        KD-->>S: SimilarTaskSnapshot
        S-->>A: 相似任务数据
    and Other Sources
        A->>M: fetch(request, ctx)
        M-->>A: 结构化数据或合法引用
    end
    A->>A: 全部 Source 汇合，校验并汇总结果
    A->>R: 依本次执行范围绑定候选能力并校验 Pin
    R-->>A: 有效能力快照
    A->>A: 按模板依赖生成最终 Source 数据
    A-->>P: PromptContext
    P->>A: compile(inputs, ctx, prompt_template)
    A-->>P: AssembledPrompt
~~~

上图的 GBrain 分支为 NetLive 接入实例。CapabilitySource 通过 SDK 已有的 CapabilityResolver 和此次合法 Provider 成员触发 Provider.retrieve，由宿主 CapabilityDataSource.get_capabilities(ctx, provider) 汇合实际的能力目录召回；SDK 本身使用通用能力 Provider 接口。宿主集中在 providers/prompt_sources/ 实现 ContextSource 适配，SimilarTasksSource 直接注入现有 KnowledgeDataSource，通过 get_similar_tasks(ctx, query) 获取结构化数据。两类 Source 在 fetch 中分别触发各自的数据源准备、缓存查找及按需远程查询。绑定使用召回结果，在并发汇合后由 SDK 触发。

NetLive 的 KnowledgeRuntime 在启动时创建 CapabilityDataSource、KnowledgeDataSource 及 Bindings，并保持后台工作区发布和目录同步机制。执行召回时，能力数据源经 _open_catalog 确认实际会话及目录授权，知识数据源经 access 定位实际 workspace 及授权；两者经 Bindings 按身份取得或按需准备 GBrain Client，根据各自缓存和查询条件请求远程接口。这样准备数据源、远程检索和查询结果解析均处于对应 Source 的召回阶段。有效的缓存结果可以直接参与本次汇总。两端分别使用各自通过 Provider 解释的身份、资源范围及客户端。

保留已有 GBrain 的 query、独立超时、缓存、Provider 授权和事件诊断契约。当前具体边界如下。

| 召回路径 | 现有数据召回 | 超时与缓存 |
|---|---|---|
| CapabilitySource 所依赖的 CapabilityDataSource | task_query_fields 读取原 user_prompt 文本、title、description，按句/子句及 MAX_QUERY_CHARS=160 组织 query、去重并共享 query 数量预算；考虑当前 skill_name。经 _open_selection、CatalogSelection 完成排名和实际选择 | _open_selection 的 15 秒预算保护打开目录及选择阶段；前置 Task/默认 Skill 查询、后续 SDK 绑定可能另有耗时。CapabilityDataSource 按本次解析的 ProviderContext 对象合并各 Provider 的调用，保留 scoped Skill binding 与 SDK capability cache 的原有语义 |
| SimilarTasksSource 所依赖的 KnowledgeDataSource | SimilarTasksSource 复用 KnowledgeRetrievalSource 的 query 构造，以 task.user_prompt 为先、description 为回退；KnowledgeDataSource 在短于 32 字符时补入 title/description，去重并截断至 2000 字符，query_task_publications(expand=false, task-publication，最多 8 条)，对已选 slug 并行取得 prompt excerpt | 2 秒 deadline 覆盖访问授权、查询及预览，选取前 3 个结果；保留部分或健康空结果的 60 秒缓存及 source/cache_generation 范围，任务或 Session 结束时清理 |

CapabilitySource 与 SimilarTasksSource 等其他 Source 的 I/O 等待在同一装配阶段重叠，实际 Prepare 耗时还依赖其他 Source、预处理、召回后的 SDK 绑定和编译，保留原有降级与真实诊断。Capability 和 Memory 引用的持久化与实际编译解析详见本文 PromptContext 章节。开放 ContextSource 后，可逐步将 NetLive 当前独立 KnowledgeProvider 的业务检索迁入宿主注册的 Source。

## 3. PrepareStep — 装配资源和预算

PrepareStep 保留前台准备职责及位置，仍读取 LoopState/LoopContext、选择当前 purpose、估算上下文预算、加载当次 PromptTemplate 并发起一次统一装配，接收已完成 SDK 能力绑定的 PromptContext，编译后发出准备完成事件并在正常情况下进入 Act。本次任务级能力召回与其他 Source 的召回都由 assemble 触发；绑定在该次 Source 汇合及数据校验成功后应用。

| 当前 Prepare 逻辑 | 改造后责任 |
|---|---|
| 在 Assembler 前等待 resolve_and_bind | Assembler 统一并发收集 CapabilitySource 和其他 Source；收集完成后由 SDK 应用能力绑定与 Pin 校验，形成最终编译输入 |
| 任务、Blackboard、身份、Skill、相似任务等装配 | 各 Source 获取数据，当次 PromptTemplate.source_requirements 选择独立召回输入，固定身份及任务事实由 SDK 提供 |
| 本轮 staged memory | SDK 将当前轮有效未提交记录加入 ContextRequest；仍按现有提交边界持久化 |
| 完整 Token 估算、压缩触发 | PrepareStep 和现有预算计算、LoopConfig；Compact 后返回 Prepare |
| after_compact、真实窗口恢复、避免重复压缩 | SDK 现有恢复与 LoopConfig |
| 消费 next_step_hint | 保留在实际采用该指引成功装配后的现有语义 |
| 根任务元信息需求 | SDK 当前 Prepare 判据及 commit 延后启动机制 |
| 准备完成及进入 Act | 保留 StepOutcome.next_step=act 与相关事件 |

普通新的 Actor 段保持现有能力召回刷新规则；压缩续跑、后台轻量请求使用合法绑定快照或 cache 校验。异常沿现有 Prepare 的失败处理、提交和恢复位置处置。当次绑定集合继续供 Actor、Compact 及后续合法后台请求使用。

## 4. PromptContext、引用处理、持久化及编译接口

### 4.1 PromptContext 的定位和最终字段结构

ContextRequest 描述本轮装配请求，PromptTemplate 描述一个具体 Purpose/locale 的模板编译资源。PromptContext 保存一次模型调用实际采用的编译输入快照，由 SDK 用于编译、提交 LLMPromptSent、历史诊断及恢复。公开 Source 已直接返回归属于其契约的业务数据或明确引用，PromptContext 可以按 Source 名组织这些实际结果，并将固定 SDK 信息按其真实责任分组。

~~~python
@dataclass
class PromptContext:
    scope: dict
    prompt_template: dict
    sources: dict[str, list[Any] | None]
    budget: dict
    appended_messages: list[dict] = field(default_factory=list)
    tool_refs: list[dict] | None = None
~~~

这六个字段是新版目标结构。scope、prompt_template、budget 为 SDK 约定的固定 JSON 对象；sources 为按注册名称组织的 JSON 数据列表。实际实现可采用现有数据结构和访问接口提供只读或校验后的属性，无需为每个分组增加独立的公开类或 Provider。事件中的 version 表达 payload 格式版本，由 to_payload 生成；已存在于 Event 或模型请求事件信封中的 run_id、event_id、request_id、turn、llm_config 等无需重复塞入 PromptContext。

| 分组 | 责任 |
|---|---|
| scope | 执行身份、实际资源范围和 SDK 选定的记忆操作范围 |
| prompt_template | 本次实际编译的模板资源标识、版本、Purpose、locale |
| sources | 各 Source 实际提供的业务数据、约定引用和 SDK 观察请求的固定事实 |
| budget | 实际模型窗口参数及用于重现预算计算的 Token 计数 |
| appended_messages | 当前基础 Prompt 装配后，本次模型请求追加的消息及其记录引用 |
| tool_refs | 本次实际向模型提供的工具引用快照 |

#### scope

~~~json
{
  "tenant_id": "default",
  "session_id": "s1",
  "task_id": "t1",
  "agent_id": "a1",
  "agent_template_id": "agent-provider:default",
  "skill_name": ""
}
~~~

scope 由 SDK 在调用级边界从真实 Task、Agent、ProviderContext 等执行事实构造并校验，与事件信封所属 tenant/session/task/agent 保持一致。原本顶层 template_id（AgentTemplate 引用）移至 scope.agent_template_id，skill_name 移至 scope.skill_name，分别继续供身份/技能资源授权、模板查找、PromptDiagnostic 重建 ProviderContext 及 MemorySeed 等使用。它们由 SDK 当前归属确定，无需依赖身份 Source 是否被模板选择；IdentitySource 和其他 Source 不能更改 scope。

对于 Compact，还可由 SDK 固定的压缩请求在 scope 中写入 memory_scope，取值 task 或 agent。该字段表示 SDK 实际整理的记忆层级，不会自动改变 ProviderContext 的授权范围。常规模型请求省略该字段；跨任务的合法记忆访问继续按原 Scope 及 Provider 协议解释。

#### prompt_template

~~~json
{
  "id": "netlive.default",
  "version": "3",
  "purpose": "act",
  "locale": "zh"
}
~~~

已确认模板的四项定位信息足以通过 PromptTemplateProvider 按固定版本重新获取 Jinja 文件及 SourceRequirement。purpose 由当前 SDK 执行入口确定，与 PromptTemplate 返回的 purpose 核对一致。现有顶层 purpose 移至该对象，新增的外置模板 ID、版本和 locale 也在此保存。SDK 的既有用途访问可通过属性读取嵌套值，避免同时保存两份 Purpose。历史重编译依赖 Provider 能读取原版本的完整不可变模板；对旧事件未保存的版本不猜造新版本。

#### sources

真实业务内容通过 Source 提供，按已声明 Source 名形成列表。

~~~json
{
  "task_spec": [
    {
      "title": "分析销售数据",
      "description": "生成报告",
      "user_prompt_memory_id": "m1",
      "user_prompt_in_memory": true
    }
  ],
  "identity": [
    {"text": "提供准确的分析与验证"}
  ],
  "agent_recall": [
    {"memory_id": "m1"},
    {"memory_id": "m2"}
  ],
  "similar_tasks": [],
  "capability": [
    {"provider": "control", "id": "control:ask_user"}
  ]
}
~~~

现有 PromptContext.task 演进为 task_spec Source 的安全数据快照。Task 的 title、description、user_prompt 或既有 user_prompt_memory_id、outputs 或 outputs_memory_id、user_prompt_in_memory、switch_reason 等根据实际编译需要保留；业务数据的直接引用继续由既有 Memory 机制解释。Task ID、技能名、AgentTemplate ID 已在 scope，Source 无需重复保存所有权字段。IdentitySource 提供本次实际用于编译的合法身份 facet 文本等数据，原 AgentTemplate 归属则始终以 scope 为准。

通过现有 task_spec/identity Source 将所需安全事实传递给模板，避免已有顶层 task/identity 数据与 Source 再次存一份相同业务内容。默认模板的必需用途声明相应 SDK 内置 Source；历史格式化等不需要它们的入口可以省略。当前 _prompt_facts 所组织的 ctx.task/身份信息继续来自这份已确认的 Source 快照，而非重新读取随时间改变的任务内容。

#### SDK 观察与压缩事实

无需独立持久化 intent。现有 ActIntent 和 MetadataIntent 没有附加字段，SDK 用途由 prompt_template.purpose 表达。现有 ReviewIntent 的 judge_task、terminal_only，以及观察边界、Act 轮数、观察序号等实际请求事实合并为 observation Source 的数据：

~~~json
{
  "observation": [
    {
      "judge_task": true,
      "terminal_only": true,
      "boundary": "task_switch",
      "act_turns": 5,
      "index": 2,
      "subtasks": []
    }
  ]
}
~~~

这个 Source 由 SDK 根据实际已经固定的 ObserveRequested/StepExecution 及相关子任务事实生成。普通 Observe 的 PromptTemplate 必须声明 observation 为 required，SDK 校验其合法性，包括 terminal_only 要求 judge_task 等既有约束。前后台、实际观察截止范围、当前 Task 处置权继续由 SDK 的观察请求协议确定。外部模板或替换一般业务 Source 不改变这个 SDK 领域输入。编译器和工具过滤可以读取同一份已确认的 observation 数据，不再单独保存 judge_task、terminal_only、observe_boundary、observe_act_turns、observe_index 或 subtasks 到 PromptContext 顶层。Observation Source 的数据既是模型使用的事实，也承载 SDK 已确认的实际观察要求；报告提交及状态处置仍由 TaskManager 依据真正的观察请求进行校验。

**observation Source 的完整 Schema**

observation 是 SDK 新提供的 Source，name 为 observation，初始契约版本为 "1"。它采用与其他 ContextSource 相同的 schema 属性，直接声明单次 yield 的 JSON 对象。ReviewIntent 的两个有效字段直接成为该对象的属性，其余属性接收现有观察请求和子任务快照数据。

~~~json
{
  "type": "object",
  "required": ["judge_task", "terminal_only", "boundary", "act_turns", "index", "subtasks"],
  "properties": {
    "judge_task": {"type": "boolean"},
    "terminal_only": {"type": "boolean"},
    "boundary": {"type": "string"},
    "act_turns": {"type": ["integer", "null"], "minimum": 0},
    "index": {"type": ["integer", "null"], "minimum": 0},
    "subtasks": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["task_id", "title", "outcome"],
        "properties": {
          "task_id": {"type": "string"},
          "title": {"type": "string"},
          "outcome": {"type": "string"},
          "note": {"type": "string"}
        },
        "additionalProperties": false
      }
    }
  },
  "additionalProperties": false,
  "if": {"properties": {"terminal_only": {"const": true}}},
  "then": {"properties": {"judge_task": {"const": true}}}
}
~~~

judge_task、terminal_only 沿用 ReviewIntent 的含义和约束。boundary 保留 SDK 实际收到的观察边界及现有边界解释规则；act_turns、index 允许 null，保留当前未提供轮次或序号的场景；subtasks 复用 ObserveStep._subtask_handles 的 task_id、title、outcome、可选 note 数据。仅摘要的观察使用空 subtasks 列表。六个属性全部随该次观察快照保存。

每一次 observe 装配都必须产生恰好一条 observation 数据，SDK 在应用逐条 Schema 校验之后检查该 Source 的产出数量及其与实际冻结观察请求的一致性。这是 Observe 的固定执行契约；一般 Source 成功产出零条数据依然合法。Jinja 可直接访问 sources.observation[0].judge_task 等属性，SDK 既有 ctx.judge_task 和 ctx.terminal_only 也由同一条数据构造。模板只声明 observation 的 SourceRequirement（name、version、required），Schema 由 SDK 提供的 Source 自身维护。

CompactIntent.scope 的信息归入 scope.memory_scope；SDK CompactStep 根据当前压缩请求固定此范围，并传给既有材料选择和编译路径。该字段属于 scope 的固定结构校验，取值为 task 或 agent，仅 compact 用途必需。Act 或其他非 Compact 的请求不写入无关的默认 compact_scope。ActIntent、MetadataIntent 由 prompt_template.purpose 表达，因此这些意图不引起其他 Source Schema 的字段变化。

ContextRequest 中当前的 PromptIntent/ReviewIntent/CompactIntent 等 SDK 内部调用表示在实施期间可继续复用，并将其值投影到上述位置。目标是取消 PromptContext 中独立的 intent 和相关散落持久字段；运行时如果需要兼容原有内部入口或在 Observe/Compact 前验证意图，可保留其现有类型，空的 ActIntent/MetadataIntent 可由 Purpose 的既有校验承担。无需给宿主新增 Intent 资源或配置。

#### budget

~~~json
{
  "context_limit": 100000,
  "reserved_output_tokens": 4096,
  "token_counts": {}
}
~~~

前两项为当前实际模型输入窗口及预留输出，当前编译复用时原有 token_counts 保存实际文本的计数，历史重编译可复用这些估算以维持已有裁剪行为。合并到 budget 中，既有估算和 trim/reuse 规则继续解释这些值。模型调用的完整 llm_config 已由现有事件记录，无需在此重复保存。

#### appended_messages / tool_refs

~~~json
{
  "appended_messages": [
    {"role": "assistant", "memory_id": "m3"},
    {"role": "tool", "memory_id": "m4"}
  ],
  "tool_refs": [
    {"provider": "control", "id": "control:ask_user"}
  ]
}
~~~

appended_messages 保存基础编译内容之后、当前实际模型请求追加的消息或记忆引用（实际保留 tool_calls/tool_call_id、必要 inline content 等原有字段）。它在本次请求由现有 for_request 固定。tool_refs 改用与 LLMRequest.tool_refs 一致的命名，表示该次发送给模型的实际工具引用；原持久化字段 tools 在 V1 解码中兼容读取。CapabilitySource 召回后由 SDK 绑定确认的基础能力快照可以因后续合法 Pin 及用途过滤与实际 tool_refs 有所差异，因此保留这份请求级快照。运行中的基础装配阶段允许 tool_refs 为 None，实际 V2 LLMPromptSent 保存明确的 tool_refs，包含无工具时的空列表，即使该模板省略 capability Source。

临时的 _records、_compiled_base、实际 Capability 对象、原始 Provider 及 counter 等继续作为 SDK 的非持久化运行缓存。六个分组之外的旧平铺 PromptContext 字段无需在新版事件重复保存；现有调用点可通过内部兼容访问器过渡。Jinja 静态模板不拥有 scope 或领域权限，SDK 通过 ContextRequest、ProviderContext 及实际请求事实确定相关值。

### 4.2 MemoryRecord 引用的输出与解析

现有 AgentRecallSource 多数情况下已经通过 MemoryProvider.load_view_ids 得到记录 ID，并返回 value=None、memory_id=record_id 的内部 Block。新公开 Source 可以直接产出如下 JSON 引用值。

~~~json
{
  "memory_id": "mem-123"
}
~~~

对于 Blackboard 或其他 Memory Source，引用可带同一 Source 契约明确的业务字段：

~~~json
{
  "memory_id": "mem-456",
  "topic": "project_log",
  "intent": "long_term_project_log"
}
~~~

这些数据直接进入对应的 sources 列表；Memory Source 的 schema 描述该引用结构及自身附加业务字段，普通外部 Source 也可以只返回结构化内容。顶层 memory_id 是明确保留给 SDK MemoryRecord 引用的字段，合法值为非空记录 ID；不需要扫描任意嵌套业务对象猜测引用。允许 Source 使用合法引用必须遵守相同的 SDK 作用域、可读性及持久化保留约束。其他 Source 若需要贡献记忆引用，采用这一显式引用契约并在其 schema 中声明；其余业务对象保持普通数据语义。需要嵌套多个相关内容时可用多条引用值或使用已实现的 SDK 领域输入路径。

编译时复用现有 ContextAssembler.compile 和 MemoryProvider.read_records 的授权读取逻辑。

1. 从已确定的 sources 中收集合法 memory_id，并合并 appended_messages 及 sources.task_spec 中用户输入/输出的引用。
2. 通过现有 _records cache 按相同 tenant/session 作用域复用或者由 read_records 读取不可变记录。验证记录确实属于合法 Scope，不能用 ID 越过权限或错误替换已冻结的记录。
3. 仍由现有 history_facts、PromptBuilder 的消息/工具配对、Blackboard/长期记忆渲染等明确的 SDK 编译逻辑使用该记录内容。Jinja 可读取对应 Source 的引用数据；需要内容的标准 history、Blackboard 等编译输入由 SDK 基于实际已读取记录构造。
4. 对应记录缺失或非法时沿已有编译/诊断失败路径处理，不再重新做一次语义召回以寻找可能相似的内容。

通常事件只需保留 memory_id，并保留已有不可变记录的可读性（包括已被 fold/supersede 但仍被 Prompt 事件引用的记录）。若某条记录正在 staged memory 中且尚未落盘，又确实用于当次 Prompt，沿用现有 inline record 机制；可在这条引用数据中附带经过合法序列化的 "record" 内容，SDK 检查其 ID 和 Scope，并在该 Source 的 Schema 中声明这个必要的可选字段。该内联快照只适用于实际使用而无法仅通过 ID 读取的暂存记录；已持久的记录不重复写入正文。所有多模态内容仍通过 SDK 现有 blob 外置及引用保留机制处理。

### 4.3 Capability 引用及模型工具输入

CapabilitySource 的数据契约使用当前 capability_ref 已有的 provider/id 表示。该 Source 在统一召回阶段输出候选能力引用，召回结束后 SDK 完成绑定及 Pin 校验。Assembler 从已确认的有效能力集合构造同一 Schema 下的最终数据，例如：

~~~json
{
  "provider": "control",
  "id": "control:ask_user"
}
~~~

模板声明该 Source 时，绑定确认后的引用保存于 PromptContext.sources["capability"]，供模板读取并构造能力说明。CapabilityProvider、Resolver、Cache 及 Gateway 继续维护真实能力定义、可访问 Pin、资源授权、工具用途和执行回合工具集合。

- 普通编译和 LLM 请求仍通过 SDK 已有的 build_llm_tools 从执行准备确认的能力集合构造实际工具 schema，传给 PromptBuilder 进行预算计算和请求构造。Jinja 的可用 Builder 操作限定在消息及呈现、裁剪等编译职责内。capability_blocks、_capability_facts 等根据 sources["capability"] 及合法引用获取能力描述和分组，供声明该 Source 的 Jinja 模板读取 capability_sections 等实际编译事实。
- PromptContext.tool_refs 保存该次真实模型请求的可用工具引用快照（provider/id），旧 tools 字段由 V1 读取路径兼容。运行期加入或失效的 Pin 按现有 Gateway/cache 语义适当反映到这份请求级工具引用。sources["capability"] 仅保存模板所声明的基础能力数据。省略 capability 依赖的模板仍由 SDK 按原执行用途确定工具集合、预算和控制义务，事件照常保存实际 tool_refs。
- 重编译已记录的能力引用走现有 resolve_capabilities / CapabilityProvider.get 等精确引用读取与授权核验，而非重新调用 GBrain 搜索或任意能力召回。历史编译从实际 tool_refs 恢复该次工具输入；存在 sources["capability"] 时另按该 Source 快照构造能力说明。事件仅存能力稳定引用与原有请求参数，不把当前运行时原始能力对象、临时工具句柄或完整动态描述当作执行授权持久化。

有效可调用能力由 SDK 的绑定路径、Purpose 及 Gateway 确定。SDK 绑定使用 CapabilitySource 通过合法 Resolver 获得的当次原始能力对象；通用 Source 的 provider/id 数据及 Jinja 中的能力说明仅表达模型可见的上下文信息。工具授权、执行绑定、实际工具列表及其预算遵循 SDK 的固定契约。

### 4.4 PromptContext 持久化契约（version 2）

新事件使用分组后的 version 2 编译输入快照。以下展示 LLMPromptSent 中的普通 act 编译输入（省略外层事件信封和既有 llm_config 详情）。数据按 scope、prompt_template、sources、budget、appended_messages、tool_refs 六个分组保存。

~~~json
{
  "version": 2,
  "request_id": "req-1",
  "turn": 1,
  "scope": {
    "tenant_id": "default",
    "session_id": "s1",
    "task_id": "t1",
    "agent_id": "a1",
    "agent_template_id": "agent-provider:default",
    "skill_name": ""
  },
  "prompt_template": {
    "id": "netlive.default",
    "version": "3",
    "purpose": "act",
    "locale": "zh"
  },
  "sources": {
    "task_spec": [
      {
        "title": "销售分析",
        "description": "生成报告",
        "user_prompt_memory_id": "m1",
        "user_prompt_in_memory": true
      }
    ],
    "identity": [
      {"text": "提供准确的分析与验证"}
    ],
    "similar_tasks": [
      {
        "title": "历史任务A",
        "slug": "tasks/session-a/task-b",
        "prompt_excerpt": "分析销售数据",
        "selected": true
      }
    ],
    "agent_recall": [
      {"memory_id": "m1"},
      {"memory_id": "m2"}
    ],
    "capability": [
      {"provider": "control", "id": "control:ask_user"}
    ],
    "blackboard": [
      {"memory_id": "m3", "topic": "project_log", "intent": "long_term_project_log"}
    ],
    "guidance": []
  },
  "budget": {
    "context_limit": 100000,
    "reserved_output_tokens": 4096,
    "token_counts": {}
  },
  "appended_messages": [],
  "tool_refs": [
    {"provider": "control", "id": "control:ask_user"}
  ],
  "tool_names": ["control__ask_user"]
}
~~~

当 SDK 发起 observe 请求时，prompt_template.purpose 为 observe，并由 observation Source 添加一条合法的观察事实。无需在 PromptContext 顶层补出 intent 或额外的观察标志。

~~~json
{
  "prompt_template": {
    "id": "netlive.default",
    "version": "2",
    "purpose": "observe",
    "locale": "zh"
  },
  "sources": {
    "observation": [
      {
        "judge_task": true,
        "terminal_only": true,
        "boundary": "task_switch",
        "act_turns": 5,
        "index": 2,
        "subtasks": []
      }
    ]
  }
}
~~~

上例仅展示相较普通 Prompt 的用途和特殊观察 Source；完整实际 payload 仍包含 scope、其他当轮 Source、budget、appended_messages 和 tool_refs。judge_task、terminal_only 是 SDK 已确认的请求义务/限制，由观察请求提供，经 observation Source 保存并供 SDK 编译/工具过滤读取。

在 compact 请求中，SDK 在 scope 中明确 memory_scope，其余分组结构一致。scope 的真实 Task/Agent 归属仍然保留。

~~~json
{
  "scope": {
    "tenant_id": "default",
    "session_id": "s1",
    "task_id": "t1",
    "agent_id": "a1",
    "agent_template_id": "agent-provider:default",
    "skill_name": "",
    "memory_scope": "agent"
  },
  "prompt_template": {
    "id": "netlive.default",
    "version": "1",
    "purpose": "compact",
    "locale": "zh"
  }
}
~~~

version 2 直接保存 sources、合并后的 scope、prompt_template、budget、追加消息和实际工具引用。旧的按 kind 划分的 memory_blocks/capabilities/guidance/knowledge/references、顶层 task/template_id/skill_name/purpose/观察字段/预算字段等由新结构承载，不重复保存。LLMPromptSent 仍承载真实请求的 request_id、turn、已有 model call config、工具名等事件级信息；PromptContext 对象本身不再自行复制这些字段。

for_request 复用基础装配输入，仅确定本次实际追加回合与 tool_refs；to_payload 生成版本化 JSON。SDK 按现有 event blob 机制处理 inline 图像和实际引用。已提交的事件稳定保存，历史诊断只读取与重新编译，不能改写已提交输入。

### 4.5 旧事件兼容读取与引用保留

当前 PromptContext.from_payload 只接受 version 1。旧 LLMPromptSent 按 memory_blocks（其中包含 kind/source/id/metadata/memory_id）、capabilities（provider/id）、guidance、knowledge、references、顶层执行意图及任务数据保存编译输入。SDK 的 _prompt_facts、history/capability 编译逻辑解释这些结构。

新设计扩展已有入口，按 payload.version 选择相应读取路径。

~~~python
@classmethod
def from_payload(cls, payload: dict) -> "PromptContext":
    ...
~~~

version 1 的字段与新逻辑分组关系如下（兼容读取可以在内部映射或通过已有 V1 编译路径消费，原事件无须改写）。

| version 1 既有字段 | version 2 等价语义 |
|---|---|
| scope.session_id/task_id/agent_id 及真实事件 tenant | scope 对应字段，所属范围核对保持 |
| 顶层 template_id（AgentTemplate）、skill_name | scope.agent_template_id、scope.skill_name |
| purpose，旧版实际使用/默认 locale | prompt_template.purpose、locale；旧事件没有记录新的 PromptTemplate ID/version 时保留既有模板编译语义 |
| 顶层 task | sources.task_spec 的实际任务快照；Task ID 由 scope 确认，用户输入/输出及其引用保持 |
| 原模板查找及身份 facet | 在旧编译路径中继续按原 AgentTemplate 引用解析；新版由 identity Source 提供实际身份快照 |
| judge_task、terminal_only、observe_boundary、observe_act_turns、observe_index、subtasks | observe 用途映射到 sources.observation 的 judge_task、terminal_only、boundary、act_turns、index、subtasks；沿用 V1 合法默认值 |
| compact_scope | 仅在 compact 用途映射为 SDK 的 scope.memory_scope，其他用途不引入旧默认值 |
| memory_blocks、capabilities、guidance、knowledge、references | 新版按 Source 名的 sources；旧格式通过现有 kind/source 与引用逻辑解释，无损映射不确定时继续使用 V1 编译分支 |
| context_limit、reserved_output_tokens、token_counts | budget 对应字段 |
| appended_messages | appended_messages |
| tools | tool_refs（保持实际 provider/id 引用及旧版 None 语义） |

旧版 ActIntent、MetadataIntent 没有需要单独保存的额外字段；ReviewIntent 和 CompactIntent 的信息在 V1 事件中已经平铺保存于上述字段。兼容解码时读取其真实值，不虚构新模板资源版本或新的领域状态。对于旧 scope 没有 tenant_id 的事件，使用合法 Event/session 上下文核对真实租户，不能信任来自任意 Source 的身份字段。

需要继续保留原始历史编译语义。旧的 LLMPromptSent 未保存外置 PromptTemplate 的实际 ID/version，因此兼容路径沿用现有的 SDK 旧模板、身份查找和历史编译事实，无法承诺重建旧事件从未保存的模板版本。旧事件不可无损转换的来源分类继续走已有内部 ContextBlock 处理及 _prompt_facts 等逻辑。没有 version 化输入快照的更早 legacy Prompt 事件（例如自定义 Gateway 已存的 system/messages）保留已有兼容查询路径。

version 2 直接按新的分组读取实际 sources、scope、prompt_template、budget 和本次追加消息/工具引用；SDK 根据 prompt_template 中的实际标识和固定版本重新加载模板，并核对 scope 的任务、Agent、身份资源及授权。历史编译读取当时已确认的数据和对应域引用，无需要求当初所有业务 Source 仍已注册、仍返回同样结果或重新执行 fetch；不以当前 Source.schema 覆盖已经确认的旧数据。校验持久 payload 结构、SDK 固定观察事实、实际可访问引用和合法编译请求即可。

**引用收集与数据保留**

SDK 继续以统一 memory_ids() 等既有接口收集实际 MemoryRecord 引用。

- V1 从 memory_blocks、appended_messages 和原 task.user_prompt_memory_id/outputs_memory_id 提取。
- V2 从 sources 中明确的 top-level memory_id 引用值、sources.task_spec 中既有 user_prompt_memory_id/outputs_memory_id 字段，以及 appended_messages 提取。同一引用去重并保留真实合法的记录保留范围。对于合法暂存记录的内联副本，继续采用既有 scope 与 record ID 校验方法。
- 实际工具引用按版本分别从 V1 tools 与 V2 tool_refs 读取；对应能力上下文快照从旧 capabilities 或已声明时的新 sources.capability 获取。SDK 只解析已保存的合法引用，不重新触发相关性召回。
- 生成及重建历史 Prompt 时按既有 blob 外置和不可变引用读取机制处理图片，不能因移动字段而提前回收仍被事件引用的内容。

NetLive persistence/blob_refs.py 当前从 memory_blocks、appended_messages、task 引用收集所需 MemoryRecord，并有 SQL payload_json 的前置过滤。V2 需要识别 sources 及 task_spec 引用并保留 V1 扫描路径，SDK 的 PromptContext.from_payload、PromptDiagnostic、memory_seed、externalize_prompt_images 及实际恢复调用点也需核对两个格式。V1/V2 使用既有事件 JSON payload、MemoryProvider 数据存储和现有读取接口；无需增加关系表、批量重写历史事件或修改旧 Scope 字段。新版本启用前先完成兼容读、编译路径及引用保护验证。

### 4.6 编译接口

保留 ContextAssembler.compile 与 PromptBuilder 的既有主要职责。ContextRequest.template 仍为 AgentTemplate，实际编译资源通过独立 PromptTemplate 显式传入。assemble 统一组织能力及其他 Source 的并发召回；该批召回收集成功后，在 SDK 装配流程中调用共享能力绑定机制，并依据当次确认的结果汇总编译输入。如果请求沿用已确认的绑定，则按该执行范围完成复用及必要的校验。内部收集结果只属于本次装配，每个 Source 收集一次。公共 Source 接口仍为 fetch(request, ctx)。

~~~python
async def assemble(
    self,
    request: ContextRequest,
    ctx: ProviderContext,
    prompt_template: PromptTemplate,
) -> PromptContext:
    ...

async def compile(
    self,
    inputs: PromptContext | dict,
    ctx: ProviderContext,
    *,
    prompt_template: PromptTemplate,
    token_counter=estimate_tokens,
    reuse: bool = False,
    trim: bool = True,
    tool_refs=None,
) -> AssembledPrompt:
    ...
~~~

装配和编译关联同一个实际模板版本，编译输出及事件使用已经确认的数据源集合和保留下来的合法引用。实时基础编译用 SDK 的已确认能力快照或现有内部绑定缓存确定实际工具输入；请求级编译与历史编译使用明确的 tool_refs。下一轮合法装配可以采用更新版本；当 Template 或 Source 依赖变化时重新构建 PromptContext，而对历史请求的诊断/恢复沿此前已固定的事实及 V1/V2 兼容路径。无独立的通用数据投影器、Block 输出协议或 Schema 聚合对象。

Jinja 的加载、Source 匹配、StrictUndefined、动态访问和渲染校验见[PromptTemplate 外置设计](./prompt-template-provider-design.md)的 Jinja 实际访问和编译校验章节。

## 5. NetLive 接入与持久化兼容

### 5.1 宿主 Prompt Source 集中组织

在 NetLiveCoworkPy 的 src/netlivecowork/providers/prompt_sources/ 下集中实现宿主扩展的 ContextSource。该包属于 SDK 适配层，统一承载 Source 注册名、契约版本、Schema、请求数据提取及输出转换。初次迁移以 SimilarTasksSource 为首个宿主 Source，后续来自其他业务服务的 Prompt Source 按同样方式归入此包。

~~~text
src/netlivecowork/
  providers/
    prompt_sources/
      __init__.py
      similar_tasks.py     # SimilarTasksSource
  services/
    gbrain_service/
      sources/
        capability.py      # CapabilityDataSource
        knowledge.py       # KnowledgeDataSource
      runtime.py           # 数据服务、客户端与生命周期
  bootstrap/
    assembly.py            # 地端显式装配
    cloud.py               # 云端显式装配
~~~

GBrain service 继续维护能力目录和知识检索、数据源访问授权、客户端、缓存、超时及后台同步。Prompt Source 通过构造注入复用相应的数据服务，负责向 SDK 输出符合契约的数据值；可见内容的组织由 PromptTemplate 管理。SDK 内置 CapabilitySource 继续通过 CapabilityResolver 和宿主能力 Provider 触发 CapabilityDataSource 召回，保留 SDK 的固定注册名和能力执行所有权。

地端 bootstrap/assembly.py 和云端 bootstrap/cloud.py 分别在 build_knowledge 创建好各自的 KnowledgeRuntime 后，从 providers/prompt_sources/similar_tasks.py 创建 SimilarTasksSource，注入 knowledge.knowledge_source，再经 runtime.register_context_source(source) 注册到本实例。其他宿主 Prompt Source 在相应依赖装配后由同一 bootstrap 显式注册。数据服务的生命周期继续由原所属服务管理，Prompt Source 使用本次执行的 ProviderContext 发起数据请求。相似任务的旧 KnowledgeProvider 接入在迁移完成时由新 Source 的注册路径接管，避免同时对同一业务数据执行两次召回。

### 5.2 两端与持久化兼容

- 启动时由 bootstrap 建立数据服务与 Provider／Source 的授权接线，实际会话的数据源授权、Client 准备与检索由对应 Source.fetch 按需触发。SDK 在统一召回完成后负责能力绑定、Pin 校验及 Gateway。
- 地端及云端分别使用各自已授权的资源和缓存，云端不会读取或回退至本机安装 Skill。宿主现有 KnowledgeProvider 适配可在业务 Source 等价后逐步收敛。
- V2 写入前更新 SDK 的历史诊断、恢复引用收集及 NetLive persistence/blob_refs.py 等 V1/V2 消费者，验证旧事件、已折叠记录和 blob 保留。宿主既有事件投影和数据表继续复用。
- 跨仓改造范围、实施次序及待评审契约见[两仓实施方案](./context-source-prompt-implementation-plan.md)。

## 6. 独立验收条件

- CapabilitySource 与 SimilarTasksSource 等其他 Source 由同一次 assemble 在同一 TaskGroup 中真正同时开始，保留 query、超时、缓存、授权、失败降级及取消语义。验证两类 GBrain 数据源准备及远程检索均由各自 fetch 触发，Provider 集合准备和模板加载阶段遵循稳定依赖与作用域装配职责。
- 验证需要刷新能力的正常 Prepare 在 Source 批次尚未结束时，尚未应用当次新的 SDK 能力绑定；仅在本次召回及数据校验成功汇合后调用 revalidate_pins、register_global 和 put，并直接使用本次实际能力对象完成绑定。正常刷新路径每次只召回一次；失败或取消时验证绑定一致性，Reconcile 独立准备路径继续可用。
- 外部 Source 可注册和明确替换，契约版本、Schema、缺失、空数据与错误诊断符合约定。SDK 内置 observation 和 capability 维持其固定职责与所有权。验证增删 capability 依赖只改变能力上下文数据的可见性，工具绑定、Pin、禁用能力策略、用途过滤及真实 tool_refs 保持由 SDK 执行路径决定。
- NetLive 的宿主扩展 ContextSource 集中在 providers/prompt_sources/，由地端和云端 bootstrap 显式注册；底层数据服务复用原职责及生命周期。验证新旧相似任务接入切换时同一次装配只触发一次业务召回。
- V1 事件、legacy 事件、V2 输入快照均可按各自语义读取；staged inline records、旧 task 引用、追加消息、工具 Pin、图片/blob、记忆保留及重编译均得到验证。
- 验证地端及云端已有持久数据读写、冷恢复及提交失败，SDK 公开接口和宿主实例级装配保持授权隔离。
