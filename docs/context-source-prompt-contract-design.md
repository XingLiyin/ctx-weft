# ctx-weft PromptTemplate、ContextSource 与 Task 胶囊设计总览（历史参考）

> 状态 — 历史参考。ContextSource 与 PromptTemplate 的实施范围、顺序和评审事项已迁入[两仓实施方案](./context-source-prompt-implementation-plan.md)，当前讨论及后续更新以新文档和各自独立设计为准。
>
> 范围 — ctx-weft 及 NetLiveCoworkPy 地端、云端。

## 1. 独立设计文档

| 工作 | 设计文档 | 改造范围 |
|---|---|---|
| PromptTemplate 外置 | [PromptTemplate 外置设计](./prompt-template-provider-design.md) | 模板资源、Provider、SourceRequirement、AgentTemplate 引用、Jinja 加载及匹配校验、SDK Step 与模板边界 |
| Source 与上下文编译 | [ContextSource 与上下文编译设计](./context-source-assembly-design.md) | 公共协议及注册、并发召回/能力绑定、PromptContext、领域引用、事件兼容和编译方法 |
| Task 胶囊 | [Task 胶囊设计](./task-capsule-design.md) | Task 字段、opening、typed history、TaskRecapPublished 事件、MemoryProvider 读取事件并 ingest、outputs、task_summary、旧数据读取 |
| Observe 报告提交 | [Observe 报告提交设计](./observe-report-submission-design.md) | 保留既有 Observe 事件发送者和时序，调整报告接纳与判决职责，复用 TaskManager 处置、Memory 应用、提交确认与恢复 |

## 2. 背景、目标和改造边界

当前 CtxWeftRuntime._build_step_driver() 注册 PrepareStep、ActStep、ObserveStep、RecognizeIntentStep、ReconcileStep、CompactStep、SuspendStep、FinalizeStep。StepDriver 维护前台执行链、后台执行快照和现有事件；各 Step 承担与任务生命周期或模型执行用途相关的具体语义。

当前 Prepare 在启动 ContextAssembler 的 Source 并发调度前先等待 resolve_and_bind 完成。NetLive 的 Capability 召回与相似任务召回因此存在串行等待。ContextSource.fetch(request, deps) 当前又把服务依赖和本轮 ProviderContext 混在 AssemblerDeps 中，StepDriver 切换 Step 事件作用域时需要调整嵌套 Deps。

SDK 内置的 Jinja 文件、固定 Prompt 编译接口和 Source 集合限制了宿主管理 Prompt、扩展业务上下文以及允许 LLM 更新行为指导的能力。当前 Task 还同时持有领域内容及部分执行过程字段，阶段 recap 主要存在 Memory 中，opening、后续用户输入、阶段摘要和任务总结缺乏一个统一且有序的领域内容视图。

本设计的目标：

- 保留当前八个 SDK 内部 Step、StepDriver、StepOutcome、ExecutionRegistry 和现有前后台、提交、任务状态及恢复语义。
- 公开 PromptTemplateProvider 和模板输入契约，允许 NetLive 管理及修改 Jinja 和 Source 依赖。LLM 可通过宿主授权的能力更新模板内容，后续正常编译采用有效版本。
- AgentTemplate 继续通过 AgentCapabilityProvider 加载，沿用现有身份、能力、LoopConfig 和 MemoryConfig。
- 公共 Source 协议显式传入本次 ProviderContext，服务依赖通过构造注入；宿主可注册 Source。CapabilitySource 与其他 Source 由同一次 ContextAssembler.assemble 统一触发召回，全部召回成功汇合并校验后，SDK 直接使用本次能力解析结果执行绑定与 Pin 校验。
- NetLive 扩展的 Prompt Source 集中在 providers/prompt_sources/。CapabilityDataSource、KnowledgeDataSource 及其 GBrain 身份、客户端、缓存、后台同步等数据服务沿用宿主现有实现。
- 将 report_observation 的报告接纳明确交给已有 TaskManager 的领域入口，继续复用观察请求、前后台运行、Finalize、Memory 整理和恢复行为。
- 保留 Task.user_prompt 作为 opening message，Task.history 由有序的 UserPrompt / TaskRecap 对象组成，与 outputs 和 task_summary 共同表达任务胶囊。由 TaskManager 发布 TaskRecapPublished 保存阶段摘要，MemoryProvider 读取相关已提交事件执行自身摄取。旧任务数据通过兼容读取解码，无需历史批量改写或数据库 schema 迁移来移动 opening 字段。

实施选择：保留现有 Step 组织方式，按实际重复代码提取共享的模型响应收集、Usage、工具调用和编译辅助逻辑。Act 的对话行为、Observe 的报告生命周期和 RecognizeIntent 的单次后台请求本来具有明确差异；现有 LLM Gateway 和 CapabilityGateway 已经共享大量执行机制，避免以覆盖所有差异的单一大循环为实施前提。业务规划、分析、验证、反思等行为通过可编辑的 Prompt 和实际工具、任务上下文由 LLM 自主完成。

实施需核对实际公开契约、两仓运行入口及对应测试，尤其是 SDK core/loop、core/assembler、core/capabilities、core/orchestrator/task 和 MemoryProvider，以及 NetLive 的 GBrain 服务、bootstrap/assembly.py 与 bootstrap/cloud.py。

## 3. 模块职责与依赖装配

~~~mermaid
flowchart TD
    subgraph Host["NetLiveCoworkPy"]
        PT["宿主 PromptTemplateProvider"]
        AT["AgentCapabilityProvider / AgentTemplate"]
        S["providers/prompt_sources/（如 SimilarTasksSource）"]
        CP["宿主 CapabilityProvider"]
        CD["CapabilityDataSource"]
        KD["KnowledgeDataSource 等业务数据服务"]
        S --> KD
        CP --> CD
    end
    subgraph SDK["ctx-weft"]
        D["StepDriver / 现有八个内部 Step"]
        A["ContextAssembler 统一召回"]
        C["CapabilitySource / CapabilityResolver"]
        O["其他 SDK 内置 Source"]
        J["全部 Source 汇合与数据校验"]
        B["SDK 能力绑定 / Pin 校验"]
        I["PromptContext"]
        P["Jinja / PromptBuilder"]
        G["LLM Gateway / CapabilityGateway"]
        T["TaskManager"]
        M["MemoryProvider"]
        E["EventBus / EventStore / 恢复"]
        D --> A
        A --> C
        A --> O
        C --> J
        O --> J
        J --> B
        B --> I
        I --> P
        P --> G
        D --> G
        G --> T
        T --> M
        T --> E
        E --> D
        O --> M
    end
    PT --> A
    AT --> D
    A --> S
    C --> CP
    S --> J
~~~

| 模块 | 责任 |
|---|---|
| PromptTemplateProvider | 根据资源引用、Purpose、locale、版本及授权范围读取单个用途的 Jinja 和 Source 依赖 |
| AgentTemplate / AgentCapabilityProvider | 提供 Agent 身份、能力引用及约束、MemoryConfig、LoopConfig、选用 PromptTemplate |
| ContextSource | 提供当前授权范围中的上下文事实，其稳定服务依赖由装配方明确注入 |
| ContextAssembler | 根据模板依赖及 SDK 执行需要选择 Source，通过同一个 TaskGroup 召回、验证和汇总数据，调用后置绑定并生成当前编译输入 |
| CapabilitySource | 调用现有能力解析机制和 Provider 召回，输出 provider/id 引用并保留当次实际能力对象 |
| SDK 能力绑定 / CapabilityCache | 全部需要的 Source 汇合且校验成功后，校验 Pin、应用绑定和禁用能力策略，固定有效能力集合 |
| Jinja / PromptBuilder | 使用已选定模板及已确认数据编译，生成合法且满足预算约束的 AssembledPrompt |
| StepDriver 与现有内部 Step | SDK 执行阶段调度、前后台运行、模型和工具调用、维护操作、结果提交与恢复 |
| TaskManager | Task 所属权、领域报告接纳、业务字段、任务状态转换、仲裁与调度 |
| MemoryProvider | 记忆写入、读取、历史排序、原子整理、归档与稳定记录 ID |
| EventBus / EventStore | 现有事件发布、事实提交及重放，支持外部订阅和 SDK 恢复 |

宿主通过显式构造注入 PromptTemplateProvider、各外部 ContextSource、CapabilityProvider 及依赖服务。NetLive 的地端和云端 bootstrap 分别管理资源范围、用户身份、GBrain 服务、模板存储及 Source 注册。SDK Runtime 管理本实例的 Source 注册与执行资源；调用时显式传入当前 ProviderContext。正常 Prepare 首先加载本次模板，随后由 ContextAssembler.assemble 启动所有需要的 Source。能力和相似任务的数据源准备、按需 GBrain 查询分别在各 Source.fetch 阶段发生。SDK 待召回汇合并完成数据校验后执行能力绑定，随后编译 Prompt。

AgentTemplate 的既有 AgentCapabilityProvider 加载路径保留。开放 ContextSource 后，KnowledgeProvider 的业务检索可由宿主 Source 实现，迁移时逐步收敛该独立注册路径。MemoryProvider、EventStore、LLMClient 继续承担引擎 I/O 协议。资源授权仍由对应 Provider 判定。

## 4. 依赖关系与可独立实施的边界

~~~mermaid
flowchart LR
    S["Source 与上下文编译"] -->|Source 契约和数据| P["PromptTemplate 外置"]
    P -.->|联合启用 V2 时提供模板定位与版本| S
    T["Task 胶囊"] -.->|历史及整体总结契约| S
    O["Observe 报告提交"] -.->|已确认观察报告及应用事实| T
    T -.->|recap 与 summary 写入约定| O
~~~

实线表示模板外置在使用宿主 Source 时依赖公开 Source 契约。虚线表示联合实施时的协作接口；各项可按自身范围验收。

| 工作 | 最小前置能力 | 与其他设计的联合边界 |
|---|---|---|
| Source 与上下文编译 | 现有 SDK Source、默认 Jinja、Capability/Memory 等 Provider | 对外置模板开放 Source 注册与 Schema；启用 V2 写入前，须由内置或宿主 Provider 固定本次模板资源版本并完成旧事件消费者的兼容读取 |
| PromptTemplate 外置 | 公开 Source 注册与 Schema、稳定 Purpose 和现有 PromptBuilder | Provider 返回版本化模板及依赖；和 Source 一起使用实际 sources 快照编译及持久化 |
| Task 胶囊 | 当前用户输入、观察接纳、Memory 和 Task 持久事实 | TaskManager 发布 TaskRecapPublished，Task.history 从已提交事件恢复；MemoryProvider 读取相关事件并自行 ingest；可作为 Source 的业务输入 |
| Observe 报告提交 | 现有观察事件、TaskManager、MemoryProvider 及提交恢复机制 | 保留现有 Observe 事件发送路径和时序；Task 胶囊启用时，合法报告应用接续新的 TaskRecapPublished 领域事件 |

**接口所有权**

- 模板文档定义 PromptTemplate、SourceRequirement、PromptTemplateProvider 和 Jinja 校验；Source 文档定义 ContextSource、ContextRequest 协作、PromptContext 与 assemble/compile 数据边界。
- Task 文档定义 Task.history 的对象、字段、TaskRecapPublished 事件及 MemoryProvider 读取事件的约定；Observe 文档定义报告接纳与处置职责，同时保留原观察事件的发送及恢复路径。
- AgentTemplate/LoopConfig 与八个 Step 的执行边界属于共同 SDK 约束；详细模板相关执行语义见[PromptTemplate 外置设计](./prompt-template-provider-design.md)。Prepare 详细装配见[ContextSource 与上下文编译设计](./context-source-assembly-design.md)，Observe 详细执行见[Observe 报告提交设计](./observe-report-submission-design.md)。

## 5. 两仓完整改造范围

以下文件路径相对相应仓根。已有文件用于定位当前实现；拟新增的公开协议和宿主模块名称遵循两份独立设计，具体实现可复用现有类和入口。

### 5.1 ctx-weft — 公共契约、召回调度和模板编译

| 改造范围 | 主要位置（src/ctx_weft/） | 目标与实施边界 |
|---|---|---|
| Source 公共接口 | protocols、protocols/__init__.py、__init__.py | 公开 ContextSource 的 name/version/schema/fetch 及宿主可读取的 ContextRequest 契约。公开协议沿现有分层，内部执行模型继续由 core 持有。 |
| 模板公共接口 | protocols/template.py、providers/agent_template_local/_loader.py、既有模板查找路径 | 增加 PromptTemplate、SourceRequirement、PromptTemplateProvider 及 AgentTemplate.prompt_template_id；旧配置使用 SDK 默认资源。核对 Agent 的 template_id 序列化和冷恢复，按现有方式取得 AgentTemplate，不改 Agent 归属。 |
| Runtime 实例装配 | core/runtime.py、core/registry.py、core/loop/driver.py | 接入 PromptTemplateProvider、实例级 Source 注册及 _build_assembler；按当前合法 Provider 集合、稳定输入、模板版本和注册快照建立每次装配。原 ProviderContext 对应 Step 的事件作用域继续有效。 |
| Source 统一收集 | core/assembler/assembler.py、core/assembler/sources/ | 在同一次 TaskGroup 中调度 CapabilitySource、其他 SDK Source 及宿主 Source。按依赖和 SDK 执行需要选择，逐条校验和稳定汇总，保留 Memory 引用、staged 记录及现有召回语义。 |
| 能力召回和后置绑定 | core/assembler/sources/capability.py、core/loop/steps/_capabilities.py、core/capabilities/resolver.py、cache.py | CapabilitySource 触发内置、required 和 Provider.retrieve 解析，实际能力对象保存在本次 SDK 私有召回结果内。全部 Source 收集与校验成功后，调用共享绑定阶段校验 Pin、注册 session 控制工具、写 Agent 快照及禁用策略。保留独立 resolve_and_bind 供 Reconcile 和其他恢复入口复用。 |
| 正常执行入口 | core/loop/steps/prepare.py、observe.py、recognize_intent.py、compact.py、reconcile.py、core/loop/llm_gateway.py | Prepare 加载选定模板，发起 assemble 后取得已绑定的实际能力集合，继续保存原 bound_capabilities 复用语义。Observe、RecognizeIntent、Compact 按各自用途装配或复用合法能力；后续模型请求复用已确认的输入、模板及必要的请求级工具引用。 |
| 默认及外置 Jinja 加载 | core/assembler/prompts.py、core/assembler/prompt_assets/steps/ | 现有用途 Jinja 作为 SDK 默认版本化资源，Provider 返回本次只读文件快照。按固定入口、资源依赖、Schema 和模板访问约束编译，runtime/ 的原运行话术宏沿用既有独立路径。 |
| PromptBuilder、历史格式化 | core/assembler/builder.py、core/loop/steps/compact.py 及相关 history 调用位置 | 输入实际模板及 sources，保留原消息组织、原子裁剪、工具预算、trim/reuse 及解码语义。统一 history 用途资源与同步编译调用之间的版本接线。 |
| PromptContext V2 | core/assembler/context.py、assembler.py、core/loop/llm_gateway.py | 以 scope、prompt_template、sources、budget、appended_messages、tool_refs 保存实际编译输入，准确区分模板资源与 AgentTemplate 归属，保留 V1 读写／编译过渡路径和实际模型请求引用。 |
| 冷诊断、引用及恢复 | core/prompt_diagnostics.py、core/memory_seed.py、core/loop/llm_gateway.py（externalize_prompt_images）、现有恢复调用点 | V2 按记录的确切模板资源版本和已确认 Source 数据编译，复用已记录的合法 Memory/Capability 引用；历史读取无需重新执行 Source 动态查询。保留 V1 与更早 legacy 诊断路径。 |

拆分能力逻辑时复用原解析器和缓存；Assembler 通过内部窄依赖调用共享绑定阶段，保持 Provider 层与 Step 层的分层关系。普通 Prepare 中原先在 assemble 前调用的 resolve_and_bind 调整为 Source 阶段触发解析及汇合后的绑定两步。StepDriver 的调度、任务处置、提交、HITL、Compact 和恢复仍采用现有执行契约。

### 5.2 NetLiveCoworkPy — Prompt Source、数据服务和模板资源

| 改造范围 | 主要位置（src/netlivecowork/） | 目标与实施边界 |
|---|---|---|
| 宿主 Prompt Source | providers/prompt_sources/（新增，首个 similar_tasks.py） | 所有宿主扩展 ContextSource 集中于此，负责 name/version/schema、业务请求数据提取及结构化数据输出。SimilarTasksSource 注入现有 KnowledgeDataSource；未来其他领域 Source 使用各自业务服务。 |
| GBrain 能力召回 | services/gbrain_service/sources/capability.py、providers/capability/scope.py、providers/capability/mcp/unified.py | 保留 CapabilityDataSource、Provider.retrieve 接入及派生 ProviderContext 的单次召回共享。SDK CapabilitySource 通过现有合法 Provider 路径触发召回。后置执行绑定由 SDK 完成。 |
| GBrain 相似任务召回 | services/gbrain_service/sources/knowledge.py、同服务的 runtime.py、binding.py、client.py | 复用 get_similar_tasks、身份与 workspace 范围、缓存、超时、后台同步及按需客户端准备。新 Source 从 SimilarTaskSnapshot 生成结构化数据；原 SimilarTaskKnowledgeProvider 兼容路径按迁移策略逐步收敛。 |
| AgentTemplate 配置 | providers/templates/provider.py、providers/templates/syncer.py、providers/cloud_cowork.py、SDK TemplateLoader | 确认 AgentTemplate 对 prompt_template_id 的可选声明和读取方式；继承现有 Cowork 归属、目录与身份 facet 加载规则。 |
| PromptTemplate 读取 | 建议新增 providers/prompt_templates/ | 实现公开 PromptTemplateProvider，依据资源 ID、Purpose、locale、精确版本和本次授权范围返回完整的 Jinja 文件与 Source 依赖快照。 |
| 模板资源管理 | 宿主模板资源目录、services/templates.py（或其中相应管理职责）、既有 Cowork 交付及安装路径（如采用套件分发） | 管理草稿、已验证版本、发布和历史版本的读取；在宿主授权的资源编辑能力中更新模板。资源管理 API 和产品展示按实际管理入口的需求确定。 |
| 两端装配 | bootstrap/assembly.py、bootstrap/cloud.py | 显式注入各自的数据服务、SDK PromptTemplateProvider、宿主 Source。CapabilityDataSource 与 KnowledgeDataSource 由既有 KnowledgeRuntime 管理，地端与云端保持各自授权范围。 |
| 持久化 V1/V2 兼容 | persistence/blob_refs.py、persistence/postgres/event_store.py、prompt_links.py 等实际事件消费者 | 更新 Prompt 记忆和 blob 引用扫描及查询条件，核对 SQLite/PostgreSQL 的旧数据和新事件读写。Prompt 关联继续沿用信封 request_id、turn、tool_names、position 等实际识别字段。 |
| 产品投影与诊断 | services/session_prompts.py、agent_runtime/session.py、session_events.py 等调用方 | 继续通过公开 SDK inspect_prompt 读取历史诊断，核对普通历史、SSE、回放及冷恢复。客户端协议的改动以实际展示契约为准。 |

NetLive 的 GBrain 服务聚合负责底层数据源；宿主 Prompt Source 包只承担 SDK 的上下文数据适配。启动装配仍由 bootstrap 显式持有依赖。相似任务从旧 KnowledgeProvider 迁移到 SimilarTasksSource 后，同一次请求使用其中一个业务召回路径。

### 5.3 地端与云端装配示意

以下为拟议的公开接入方式，具体参数名称在公开 API 评审时确定。地端和云端分别在自己的 Runtime 实例上使用已授权的模板资源仓库及 KnowledgeRuntime（存在 GBrain 配置时）。

~~~python
runtime = CtxWeftRuntime(
    # 现有 providers、memory、event store、LLM 等配置
    prompt_templates=NetLivePromptTemplateProvider(template_repository),
)
# build_knowledge 沿现有 bootstrap 装配并持有 KnowledgeRuntime。
if knowledge is not None:
    runtime.register_context_source(SimilarTasksSource(knowledge.knowledge_source))
~~~

AgentTemplateProvider 的既有 AgentCapabilityProvider 路径继续提供 AgentTemplate，选择 prompt_template_id 并维护 loop_config。SDK 自行注册内置 Source，能力召回后沿用现有 Registry、授权和缓存机制绑定。SDK 默认模板随 SDK 发布，NetLive 可以从自己的版本化模板资源目录按 Purpose 与 locale 加载一个资源 manifest、SourceRequirement 列表及该次 Jinja 文件。下例为单版本内容布局，版本归档和发布指针的具体存储方式见待明确事项：

~~~text
resources/prompt_templates/
  default/
    act/
      zh/
        template.yaml
        steps/act.zh.jinja
        steps/_shared.zh.jinja
    observe/
      zh/
        template.yaml
        steps/observe.zh.jinja
        ...
    # 其他 Purpose/locale 按 Provider 的资源布局提供
~~~

地端和云端分别从各自既有装配入口取得明确授权的 Source 和模板服务。本地安装资源继续受地端执行范围约束，云端通过其已授权的发布资产及资源路径访问。授权由各 Provider 解释。NetLive Session、HTTP/SSE 和展示投影保留现有职责。

## 6. 实施顺序与交付检查点

建议按以下顺序交付。前两阶段以行为兼容及默认模板为工程基线；真正启用新增 Source 数据及模板资源的运行，须满足后续的版本和持久化读写配套条件。

| 阶段 | ctx-weft 先行工作 | NetLiveCoworkPy 配套工作 | 完成条件 |
|---|---|---|---|
| 1. 统一并发及后置绑定 | 拆分解析与绑定阶段，CapabilitySource 从统一 assemble 触发解析，召回汇合后绑定。保留现有内置 Source、Jinja 和 V1 事件格式的兼容装配结果。 | 复用现有 GBrain CapabilityDataSource、KnowledgeDataSource 和旧 KnowledgeProvider 接入；同步 SDK 并用真实地端、云端装配验证两路 GBrain 查询并发。 | 能力召回与相似任务召回同时进行；绑定只在召回成功后应用，工具 Pin、禁用、冷恢复、后台用途及预算行为通过。 |
| 2. 公开 Source 契约及默认 PromptTemplate | 开放 ContextSource/ContextRequest 公共接入、Schema、实例注册；增加 PromptTemplate/SourceRequirement/Provider 和 AgentTemplate 可选引用。将现有五个用途/格式化入口迁为可定位版本的默认模板，完成数据编译与兼容测试。 | 在 providers/prompt_sources/ 准备 SimilarTasksSource，以现有 KnowledgeDataSource 为依赖，验证结构化结果和原 Prompt 呈现语义；准备地端、云端 Source 装配。 | 宿主仅通过公开 SDK 接口注册 Source；同一默认模板资源与依赖快照可稳定编译。过渡期间使用 V1 能完整表达的默认输入，新增结构化数据按 V2 发布检查点启用。 |
| 3. V2 兼容读与版本定位 | 实现 PromptContext V1/V2 与 legacy 读/编译兼容，精确模板定位、请求工具快照、Memory/Capability 引用及 blob 保留；建立新格式写入和恢复的测试用例。 | 更新两端 blob 引用扫描及相关诊断、历史、事件投影消费者，针对现有 SQLite/PostgreSQL 数据验证 V1/V2 读写与真实冷恢复。 | V2 新事件所需的模板版本在 Provider 中可读，所有相关消费者支持 V1/V2；旧事件保持原有读取语义。 |
| 4. 联合启用 V2 和宿主资源 | 完成宿主模板的安全编译约束，以已验证的默认/宿主 Provider 选择模板，启用 V2 正式写入；保持每次实际装配、工具续轮和历史诊断持有所需版本快照。 | 注册 NetLive 模板 Provider 与所需 Prompt Source，迁移实际使用的模板依赖并切换相似任务接入；启用通过校验的模板资源，复核两端授权、事件和展示。 | 相同任务召回单次执行；新版实际事件可冷读、重编译、恢复引用。宿主日常入口均使用与该格式配套的 SDK。 |
| 5. 资源编辑与发布 | 复用已经验证的模板校验、不可变版本选择和安全编译约束，按最终确认的版本更新边界使用新资源。 | 实现模板资源授权、编辑、验证、发布和历史版本保留；按确认的管理与分发入口接入。 | 合法更新在预期编译边界生效，已确认的历史与在途请求可使用原模板版本，云端资源范围得到验证。 |

阶段 1 可以使用当前生产事实验证性能变化，无需等待模板外置、PromptContext V2、Task 胶囊或 Observe 报告提交。阶段 2 至 4 联合开发时，新增 Source 数据契约必须能够保存到最终事件中；采用现有 V1 格式只能表达原有数据形状。正式写入 V2 的发布版本应同时包含两端兼容消费者，避免只升级 SDK 就产生现有宿主无法保留引用的新事件。PromptContext V2 继续保存于既有事件 JSON payload，旧事件保留原样，关系表变更仅在最终选定的宿主模板版本仓确有存储需求时另行设计；已有 SQLite 和 PostgreSQL 数据均须验证兼容读写和引用保留。

每完成一个可交付的 SDK 改造阶段，按 ctx-weft ARCHITECTURE.md 选取对应测试并验证，再在 NetLiveCoworkPy 执行 `python dev/sync_ctx_weft.py ../Loome-02/ctx-weft`（或显式指定实际 SDK 源码仓路径），核对 vendor wheel、lock 及实际安装副本。随后执行宿主地端/云端回归；正式发布沿用既有 wheel 同步及打包约定。本轮设计评审不涉及发布。

Task 胶囊和 Observe 报告提交属于独立实施线，可与上述阶段并行推进，也可分别交付。Task 胶囊线明确 Task.user_prompt opening、typed history、实际交付与整体总结，新增 TaskRecapPublished 及 MemoryProvider 对已提交事实的摄取；Observe 线将报告接纳迁入 TaskManager，保留现有 Observe 事件发送及恢复路径。联合启用时 Task 胶囊的真实历史由对应 Source 提供，Observe 的固定事实继续由 SDK observation Source 表达。Task.history 和 task_summary 依照已提交任务、recap 及终结事实恢复，验证两端旧数据、重复报告、摄取失败和重启恢复。

## 7. 待明确的设计细节

以下事项是从两份独立设计与当前实际实现交叉核对后仍需明确的契约。建议方案用于评审，最终选择确定后同步到对应独立设计，并作为实施与测试依据。

### 7.1 在进入统一召回改造前确定

| 事项 | 当前实现与设计缺口 | 建议确定的契约 |
|---|---|---|
| SDK 能力候选对象传递与绑定入口 | 现有 resolve_capabilities 依赖 LoopState/LoopContext，现行 CapabilitySource 读 Cache；后置绑定需要真实对象及合法 Provider 范围。 | 解析接口改用本次稳定执行输入与 ProviderContext，真实候选对象经 SDK 私有的单次装配结果接力。共享绑定入口依据这份结果应用 Pin 和 Cache，Prepare 取得已确认绑定供后续 Step 使用；保留 Reconcile 的独立准备路径。 |
| 绑定失败及并发一致性 | revalidate_pins、register_global、put 目前顺序调用，前两者可能在最后 put 失败前更新部分缓存；并发运行还可能增加或释放 Pin。 | 明确绑定结果的适用范围和一次完整应用的边界，检查冲突、过期版本及当前 Pin 所有权后更新。Source 批次失败时本次绑定尚未应用，绑定中断时保证后续执行只接受合法完整集合；既有宿主召回诊断和业务查询缓存按原语义维护。 |
| 各执行用途的能力刷新／复用 | 当前 Prepare 每次调用 resolve_and_bind，Observe、RecognizeIntent、Compact、Reconcile 采用各自已有路径。 | 保留逐用途、逐执行边界的实际刷新及复用策略，在 SDK 调度 CapabilitySource 时显式确定。后台复用快照继续固定真实请求范围，避免前台与后台的绑定所有权混淆。需逐入口确认是否查询、复用、仅校验 Pin 及何时回收。 |
| Source 公开请求契约 | 当前 ContextRequest 包含 core 内部 Task、Agent、Session 和可变 extra；宿主需读取如 user_prompt、description、purpose、scope 等。 | 为外部 Source 确定稳定的只读请求数据和必要的公开字段，保留 SDK 内部请求及执行专用输入。ContextSource 对外依赖 protocols，确定 staged、观察快照和任务输入的访问范围，并通过 ProviderContext 解释授权。 |
| 空结果与降级表达 | fetch 是 AsyncIterator；空迭代自然表示 []，示例中的 KnowledgeDataSource 还可能返回 None、部分结果或失败状态。 | 明确正常空结果、授权内合法缺失、超时、部分成功、取消和契约错误的传递方式；建议以显式不可用／降级结果或异常区分 None 与 []，保留实际诊断，required 的执行准入及 Schema 失败按各自契约处理。确定 JSON Schema dialect、版本变更、注册缓存失效规则及正在装配的注册快照稳定性。 |

### 7.2 在模板资源和 V2 联合启用前确定

| 事项 | 当前实现与设计缺口 | 建议确定的契约 |
|---|---|---|
| 默认模板、旧 Agent 与相似任务迁移 | 旧 AgentTemplate 缺少 prompt_template_id，SDK 默认使用 knowledge Source；NetLive 计划由 similar_tasks Source 提供结构化数据。 | 明确旧 Agent 的默认模板、NetLive 默认资源及原 KnowledgeProvider 兼容期。建议保留旧 Agent 的默认 SDK 路径及必要的原知识适配，显式使用 NetLive 模板的请求声明 similar_tasks 并完成单一召回切换；确认后续是否统一迁移产品默认资源引用。 |
| 资源 ID、作用域及配置落点 | AgentTemplate 已是 provider 规范引用，PromptTemplate.id 仍需明确宿主中 user／Cowork／公共资源重名的定位规则；当前 SDK TemplateLoader 读取 SOUL.md 等目录内容。 | 明确 prompt_template_id 的声明位置、资源规范 ID、Provider 分派、同名授权范围，以及未配置、显式资源不可用和指定历史版本不可用时的行为。建议沿既有资源归属解析，旧配置按缺省资源处理。 |
| 模板版本仓及多用途更新 | 现有资源文件通过目录读取；尚未确定不可变版本的具体存储、当前版本切换、共享宏变更及分发方式。 | 选择地端／云端可读的版本仓布局和原子发布机制，以 (id, purpose, locale, version) 定位完整文件快照。决定共享宏影响的版本范围、多个用途是否联合发布、旧版本保留及删除规则，保证已提交事件引用的实际版本可读。 |
| Purpose/locale 及 history 入口 | SDK 当前 recognize_intent 对应 metadata.en/zh.jinja；compile_history 为同步入口，同时用于历史投影、压缩估算和 Compact 选择。 | 确定 recognize_intent 的实际资源入口迁移映射及 locale 缺省策略。history 的资源由上游异步准备并传入同步编译路径，需确定主用途共享的历史宏、独立 history 版本及预算估算之间的一致性；如果请求依赖多个独立模板版本，明确事件中的实际版本定位方式。 |
| 模板版本生效的安全边界 | Prepare 基础输入会被多次模型续轮复用，后台 Observe/RecognizeIntent 可能延后启动，Compact 后可能再次 Prepare。 | 明确当前有效版本在哪个实际装配边界读取；推荐在首次装配时固定版本，在途请求和已确认输入按固定版本继续，后续重新装配可选择当前有效版本。需确认已持久调度但尚未编译的后台工作、Compact 续跑和冷恢复的具体版本规则。 |
| Jinja 的安全执行与发布校验 | 当前使用普通 Environment，render_purpose 直接收到 PromptBuilder 和 context。外置资源将允许授权主体或 LLM 编辑模板。 | 确定受限的 Jinja 执行环境和可调用编译接口，限定文件依赖、动态访问、循环资源及可见数据；保留 StrictUndefined 并补充加载校验和渲染验证。工具定义、实际授权、protected 消息、SDK 固定义务及预算由 SDK 维护。明确什么校验在发布前执行，实际数据错误如何在编译时报出。 |
| V2 领域引用和历史数据 | 普通外部 Source 可提供顶层 memory_id 引用，标准 Source 目前有专门的 _prompt_facts 处理。staged record、图片和历史清理涉及多种读取入口。 | 明确外部 Source 如何读取经 SDK 校验的 MemoryRecord 内容供 Jinja 编译；内联暂存记录须来自真实 SDK 暂存事实并验证 scope/id。统一 V1/V2 引用收集、内联图片/blob 外置及保留规则，验证历史版本/记录不可用时的明确诊断。 |
| V2 启用与宿主资源编辑入口 | 旧 V1 只保存原有来源分类，新的通用 sources 和模板版本需要完整记录；宿主模板管理目前以 AgentTemplate 为主。 | 确定 V2 新写入的联合发布节点、旧格式读取与旧版本资源保留周期。宿主资源编辑能力确定授权主体、编辑事务、校验／发布步骤和管理入口（如需要产品 UI 或 HTTP，再按对应入口实施）。 |

优先在阶段 1 前确定能力刷新／复用与绑定一致性，在公共 Source 开放前确定请求及降级契约；资源版本、默认迁移和历史版本定位应在模板 Provider 及 V2 持久化契约冻结前确定。GBrain DataSource 的现有查询、身份认证、缓存、发布及生命周期管理已可复用，重点评审它与统一召回、后置绑定的调用边界。

## 8. 验收条件与跨仓回归

| 范围 | 必须验证 |
|---|---|
| 并发召回 | 通过同一 assemble 的调度与实际数据服务调用，验证 CapabilitySource 与相似任务召回真正同时开始；通过同步栅栏等方式验证后置绑定发生在全部所需召回及校验之后。保留当前超时、query、cache 与 Scope，同时验证异常、取消及绑定失败的一致性 |
| Source 扩展 | 外部注册、版本不符、必需/可选缺失、实际 Source 返回数据值与 schema 不符均有预期行为；两端 Scope 隔离 |
| 模板加载/编译 | Provider 返回的 Purpose/locale/version 不匹配、缺失入口、重复/未知 Source、必需缺失、可选缺失、Source 版本或实际 Source 返回值不满足 Schema、跨 include 引用、运行字段不符和预算均可定位；LLM 修改的新模板经校验后在安全编译边界生效 |
| SDK 内部 Step | 保留八个内部 Step 的职责、原有 StepOutcome 及前后台执行；普通工具续轮、纯文本回复、任务停驻、观察判决、Compact 恢复、PENDING 合法再次派发；调整 Jinja 即可引导模型规划/验证等业务行为 |
| 通用执行 | 工具调用与恢复、消息配对、真实预算、压缩后轮数累计、等待用户、HITL、任务切换、轮数耗尽 |
| Task 胶囊 | 保留原 user_prompt opening 的原格式、旧记录读取与去重；单一 typed history 中的多次用户输入及多条 recap、异步跨 user turn 的逻辑排序、多模态引用、短 raw/终结 recap、整体 summary 独立于实际输出、Compact/重启后恢复、地端/云端无历史数据迁移 |
| 观察与记忆 | report_observation 直接向 TaskManager 提交，正常/非法/陈旧/重复报告；前台判决、后台 recap、terminal assessment、旧 Task 范围、短段阈值、无判决、无交付成功、已等待的 waiting；报告提交和工具结果失败、记忆折叠和状态发布失败、取消/抢先新用户回合、重启后的同一报告恢复和重新派发 |
| PromptContext 与引用兼容 | version 1 旧 LLMPromptSent 诊断/重编译、原有 legacy 查询路径、version 2 结构化 sources 快照、普通数据/空/缺失、staged inline record、已 superseded MemoryRecord、图片/blob 保留、当前合法能力引用及 Pin、追加消息与请求工具快照；两版引用扫描、恢复与不重复动态召回 |
| 持久与宿主 | 原有提交失败、冷恢复、Session 执行投影、地端/云端旧事件的兼容读取与资源授权；使用公开 SDK 事实，无底层历史数据批量改写 |

优先复用下列已存在的行为回归，按实施阶段覆盖其范围，并为统一并发及后置绑定的新增时序补充现有用例无法覆盖的回归断言。

| 仓库 | 范围 | 现有验证入口 |
|---|---|---|
| ctx-weft | 能力、绑定、Prepare 和恢复 | tests/unit/test_capability_binding.py、test_capability_single_source.py、test_capability_cache_qualified.py、test_prepare_untrimmed.py、test_prepare_budget_compact.py；tests/integration/test_crash_recovery_reconcile.py |
| ctx-weft | Source、模板编译、公开接口 | tests/unit/test_prompt_program_sources.py、test_prompt_builder.py、test_prompt_responsibility_boundaries.py、test_provider_layer_boundary.py、test_runtime_public_api.py |
| ctx-weft | 持久化、诊断及后台用途 | tests/unit/test_prompt_input_snapshot.py、test_persist_multimodal_prompt.py、test_public_prompt_diagnostics.py、test_session_prompt_event_replay.py、test_observe_recovery_ownership.py、test_compact_step_transitions.py |
| NetLiveCoworkPy | 实际 GBrain 召回与资源范围 | tests/test_gbrain_sources.py、tests/test_capability_catalog.py、tests/test_similar_task_recall.py、tests/test_task_capability_recall.py、tests/test_cloud_only_skill_runtime.py、tests/test_cloud_local_unified_e2e.py |
| NetLiveCoworkPy | 两端装配、持久化及诊断投影 | tests/test_application_explicit_wiring.py、tests/test_application_service_boundaries.py、tests/test_blob_wiring.py、tests/test_prompt_input_snapshot.py、tests/test_startup_recovery_and_prompt_search.py、tests/test_sse_prompt_stub.py |

当前交付仅是整体方案和待评审事项的整理，生产代码、测试、wheel、数据库尚未改动。实现阶段按照两仓架构文档和上述实际测试入口完成对应验证。
