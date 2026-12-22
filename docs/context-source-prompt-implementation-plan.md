# ContextSource 与 PromptTemplate 跨仓实施方案

> 状态：待评审。本文整理 ctx-weft 与 NetLiveCoworkPy 的实施范围和顺序，单列需要进一步确定的契约。生产代码尚未改动。
>
> 设计依据：[ContextSource 与上下文编译](./context-source-assembly-design.md)、[PromptTemplate 外置](./prompt-template-provider-design.md)。[Task 胶囊](./task-capsule-design.md)与[Observe 报告提交](./observe-report-submission-design.md)继续独立实施。

## 1. 已确认的目标流程

~~~mermaid
flowchart TD
    A[SDK 加载本次 PromptTemplate] --> B[ContextAssembler.assemble]
    B --> C[CapabilitySource.fetch]
    B --> D[SimilarTasksSource.fetch]
    B --> E[其他 Source.fetch]
    C --> R[SDK Resolver / 宿主 CapabilityProvider]
    R --> CD[CapabilityDataSource]
    D --> KD[KnowledgeDataSource]
    CD --> G[GBrain 能力目录检索]
    KD --> H[GBrain 相似任务检索]
    G --> J[全部 Source 汇合及数据校验]
    H --> J
    E --> J
    J --> K[SDK 能力绑定和 Pin 校验]
    K --> P[PromptContext]
    P --> Q[Jinja + PromptBuilder]
    Q --> L[LLMRequest]
~~~

- SDK 根据实际 Purpose、选定的 PromptTemplate 和执行需要确定召回批次。各 Source 通过同一个 TaskGroup 并发执行；各自数据源的授权、客户端准备、缓存查询及按需 GBrain 检索处于 fetch 阶段。
- SDK 的 CapabilitySource 负责能力召回和解析，全部 Source 汇合后再由 SDK 绑定能力。实际候选 Capability 对象在当次装配内直接传递给绑定阶段，模板的 capability 依赖控制能力上下文数据是否进入 PromptContext。
- NetLive 的扩展 Source 集中于 providers/prompt_sources/，现有 CapabilityDataSource、KnowledgeDataSource 及其生命周期管理继续复用。
- PromptTemplateProvider 提供版本化的 Jinja 文件及 SourceRequirement；SDK 继续负责八个内部 Step、工具授权、预算、提交和恢复。

## 2. 两仓改造范围

### 2.1 ctx-weft

下列路径相对 src/ctx_weft/。

| 模块 | 实施内容 |
|---|---|
| protocols、公开导出 | 公开 ContextSource、ContextRequest、SourceRequirement、PromptTemplate、PromptTemplateProvider。增加 AgentTemplate.prompt_template_id 可选字段。 |
| core/runtime.py、core/registry.py | 实例级 Source 注册，注入模板 Provider，确定当次模板资源、合法 Provider 成员和装配快照。 |
| core/assembler/assembler.py、sources/ | 按模板依赖及执行需要统一选择、并发收集、校验 Source；在召回汇合后调用 SDK 能力绑定，汇总最终数据。 |
| core/loop/steps/_capabilities.py、core/capabilities/resolver.py、cache.py | 拆分解析和绑定，复用现有 Resolver、Pin 校验及 Cache 机制，保持 Reconcile 的独立能力准备入口。 |
| core/loop/steps/prepare.py、observe.py、recognize_intent.py、compact.py、core/loop/llm_gateway.py | 接入统一 assemble、用途模板选择及已确认能力快照复用，保持各执行用途的现有生命周期。 |
| core/assembler/prompts.py、builder.py、prompt_assets/steps/ | 提供 SDK 默认版本化模板，按 Provider 返回的快照加载 Jinja，保留原有消息、原子裁剪、工具预算和五个用途／格式化入口。 |
| protocols/template.py、providers/agent_template_local/_loader.py | 解析 PromptTemplate 资源引用，兼容旧 AgentTemplate 配置。 |
| core/assembler/context.py、core/prompt_diagnostics.py、core/memory_seed.py、core/loop/llm_gateway.py | PromptContext V1/V2 兼容、版本定位、实际工具引用、Memory/图片引用收集及历史诊断、冷恢复。 |

### 2.2 NetLiveCoworkPy

下列路径相对 src/netlivecowork/。

| 模块 | 实施内容 |
|---|---|
| providers/prompt_sources/ | 新增集中适配包，首先实现 SimilarTasksSource，后续宿主扩展 Source 统一在此维护注册名、版本、Schema 和结构化数据转换。 |
| services/gbrain_service/sources/capability.py、knowledge.py、runtime.py | 复用 CapabilityDataSource、KnowledgeDataSource 及现有 GBrain 数据服务；核对能力选择结果与 SDK 绑定确认的协作时机，沿用现有超时、缓存和授权语义。 |
| providers/capability/scope.py、mcp/unified.py、相关 Skill Provider | 保持能力 Provider 的召回接入和单次解析共享；执行时使用 SDK 已确认的实际能力身份及资源授权。 |
| bootstrap/assembly.py、bootstrap/cloud.py | 显式装配各自的 Prompt Source 与模板 Provider；SimilarTasksSource 注入 knowledge.knowledge_source 并注册到本次 Runtime。 |
| providers/templates/、providers/cloud_cowork.py | 读取 AgentTemplate 的可选模板资源引用，沿用现有 Cowork 范围规则。 |
| providers/prompt_templates/（拟新增） | 实现宿主 PromptTemplateProvider，支持精确资源版本、用途、语言和授权读取。 |
| services/templates.py 及相应资源管理入口 | 管理模板资源校验、编辑、版本保存和发布；套件交付方式在资源版本方案确定后接入。 |
| persistence/blob_refs.py、相关事件消费者及诊断入口 | 兼容 V1/V2 的引用扫描、历史查询和公开 SDK 诊断；验证 SQLite/PostgreSQL 已有数据、冷恢复和 blob 保留。 |

NetLive 的包组织保持如下边界：

~~~text
providers/prompt_sources/       # 宿主 ContextSource 适配
providers/prompt_templates/     # 宿主 PromptTemplateProvider（拟新增）
services/gbrain_service/        # GBrain 数据服务和生命周期
bootstrap/                      # 地端、云端显式装配与注册
~~~

## 3. 实施顺序

| 阶段 | SDK 实施 | 宿主实施及检查点 |
|---|---|---|
| 1. 统一并发与绑定后置 | 在当前 Source、默认 Jinja 及 V1 事件兼容路径下拆分能力解析、绑定。CapabilitySource 与原其他 Source 并发。 | 复用原 KnowledgeProvider 与两个 GBrain DataSource，验证能力查询与相似任务查询重叠，工具及冷恢复行为可靠。 |
| 2. Source 公共契约与默认 PromptTemplate | 开放注册、Schema、公开请求和模板 Provider，迁移 SDK 默认用途资源及编译接口。 | 实现集中式 SimilarTasksSource，准备宿主 Provider 及两端注册；在新数据格式具备发布条件前保留可完整持久化的原有输入路径。 |
| 3. PromptContext V2 及兼容读取 | 实现 V1/V2 和 legacy 兼容、模板版本重载、实际工具引用及 Memory/blob 引用处理。 | 更新两端引用扫描、诊断及事件消费者，验证旧数据及新格式。 |
| 4. 联合启用 V2 与宿主模板 | 使用已验证的模板资源和 Source 契约，启用 V2 写入。 | 接入实际 NetLive 模板版本与 Source，切换相似任务召回，验证两端授权、冷恢复和展示。 |
| 5. 编辑与发布 | 复用模板安全编译、版本定位和校验机制。 | 完成授权编辑、版本发布、保留及管理入口。 |

阶段 1 可以独立交付。每个可交付 SDK 阶段先在 ctx-weft 验证，再通过 NetLiveCoworkPy 的 dev/sync_ctx_weft.py 构建并同步 wheel、lock 及安装副本，完成宿主地端和云端的对应回归。正式启用 V2 写入须与宿主兼容消费者配套，历史事件继续使用原 JSON payload。

## 4. 当前讨论：能力绑定失败及并发一致性

### 4.1 问题来自现有执行缓存和宿主选择快照

当前 _capabilities.resolve_and_bind 依次调用 resolve_capabilities、CapabilityCache.revalidate_pins、register_global、put。revalidate_pins 中会等待 Provider.get 并可能更新当前任务的 Pin 集合；register_global 会更新控制工具；put 在写入 Agent 快照前验证重复 ID、qualified_name 等约束。因此若最后 put 校验失败，前面的缓存操作可能已经应用。

现有 CapabilityCache.revalidate_pins 已使用任务 Pin 列表的对象身份检查异步等待期间是否发生修改。此次重构需要延续这一原则，并明确整个新绑定应用的成功边界。

另一个需要评审的跨仓事实是：NetLive 的 CapabilityDataSource._finish_resolution 在确认召回事件后会写入 SkillBindings.automatic。宿主 CoworkSkillProvider._matches_reference 使用 selected_skill 校验技能资源的 ID 和版本。因此即使 SDK 绑定尚未应用，宿主新召回的 Skill 选择也可能已经替换了旧选择。这部分会影响实际 Skill 的加载／执行，需要和 SDK 绑定确认协调。

### 4.2 建议：将异步校验与同步绑定应用分开

1. **统一召回。** CapabilitySource 和其他 Source 并发获取数据；解析出的原始能力及业务召回结果属于当次准备。
2. **计算绑定结果。** 全部 Source 数据校验成功后，SDK 读取当前任务 Pin 快照，调用原 Provider 进行精确校验，计算新控制工具、Agent 能力、禁用策略和完整有效的 Pin 分组。所有异步读取结束前，SDK 的当次绑定尚未应用。
3. **一次同步应用。** 在 Runtime 所属执行循环中确认本次执行仍具备绑定所有权、当前相关 Pin 快照及全局控制工具索引符合预期，完成重复 ID、名称及冲突预检，然后在无 await 的同步步骤内应用本次有效绑定。复用现有 Cache 索引与生命周期管理。

| 场景 | 建议语义 |
|---|---|
| Source 失败、Schema 错误、召回取消 | 结束当次召回，保留原 SDK 有效绑定；真实的查询诊断、结果缓存按各原属数据服务规则维护。 |
| 原 Pin 失效、禁用或授权失效 | 根据已有校验规则将其从本次有效集合移除；需要全部成员的 Pin 组作为整体判断。 |
| 绑定校验失败或确认前取消 | 当次 SDK 绑定仍未应用；通过现有 Prepare 异常、取消及恢复路径处理。 |
| Pin 校验等待期间发生并发 pin/clear | 使用现有 Pin 快照身份检查。若当前任务和执行归属仍合法且 Pin 快照已变化，基于最新 Pin 再校验；任务已经终止或执行归属已变化时结束当次准备。 |
| 绑定完成后 Prompt 编译失败 | Cache 中属于当次的完整合法绑定由既有 run 失败清理路径处置；执行只有在准备成功后才进入正常模型请求。 |

建议利用异步读取后进行快照检查及同步应用的方式解决问题，保持 Cache 按 tenant/session、Agent、Task 的原分区生命周期。实际工具调用按 Gateway 的合法性校验继续执行。

### 4.3 宿主 Skill 选择如何确认（仍需决定）

| 方案 | 说明 |
|---|---|
| SDK 已确认能力作为实际选择凭据（推荐） | 召回阶段的 GBrain Skill 选择只属于候选数据。在 SDK 绑定完成后，为需要读取 Skill 定义、资源或执行脚本的合法 Provider 提供本次已确认能力的只读引用（含 provider、id、qualified_name、binding_revision 及实际 SkillCapability.version），宿主依此核验真正选中的 Skill。现有 CapabilityGateway 已在 skill_executor 调用中构造内部 `_bound_skills` 身份集合，可评估将相应合法绑定信息整理为明确的公开 Provider 契约，并覆盖编译时 load_definition 路径；宿主接口使用确认后的公开契约。 |
| 绑定成功后确认宿主选择快照 | CapabilityDataSource 在召回时暂存当次 automatic 选择；SDK 完成绑定后通过明确的 Provider 协作入口确认对应快照，失败和取消时丢弃候选。需明确确认入口的所有权、失败处理和两侧时序。 |

两种方案均由 SDK 的实际绑定决定执行范围，宿主继续核验真实 Skill 资源及版本。推荐先核对现有 Skill 执行、定义加载和 Pin 路径，选择是否可以复用 SDK 已确认的能力引用，减少额外的选择状态同步。这个问题应在统一召回提交应用前明确。

## 5. 当前讨论：Source 公开请求契约

### 5.1 当前问题

现有 core/assembler/assembler.py 的 ContextRequest 直接持有内部 Task、Agent、Session、AgentTemplate、ResolvedModel、bound_capabilities、token_counter、extra 和 Intent。这些字段同时承担执行准备、Data Source 调用与编译职责，部分对象可变。公开给宿主 Source 时需要一个稳定的数据读取契约。

SDK 已经存在公开的 TaskDetail 与 TaskSettingsView；core/control/converters.py 的 task_detail(task) 可以从现有 Task 构造任务快照，并复制 user_prompt 和 outputs。ProviderContext 也已提供 tenant_id、session_id、task_id、agent_id、agent_template_id、skill_name 及 Provider 授权上下文。

### 5.2 建议：复用公开任务快照作为请求的基础

第一版宿主 Source 公开接口可从以下最小数据结构开始。字段集合待评审确认。

~~~python
@dataclass(frozen=True)
class ContextRequest:
    purpose: Purpose
    scope: MemoryAddress
    task: TaskDetail

class ContextSource(Protocol):
    name: str
    version: str
    schema: Mapping[str, Any]

    def fetch(self, request: ContextRequest, ctx: ProviderContext) -> AsyncIterator[Any]:
        ...
~~~

| 数据 | 使用方式 |
|---|---|
| request.purpose | 本次真实 SDK 编译用途 |
| request.scope | SDK 确认的本次内存访问地址 |
| request.task | 当前实际任务或已冻结任务范围的公开快照，可读取 title、description、user_prompt、settings 等字段 |
| ctx | 本次 Provider 调用的身份、真实资源范围、事件及合法 Provider 上下文 |

SDK 在装配开始时从当前执行输入构造稳定快照，后台观察采用已有的冻结请求事实。外部 Source 一般可以从 request.task 和 ctx 构造业务 query；需要其他数据时注入相应 Provider 或宿主业务服务。任务、Agent 与 Session 的执行所有权仍由 SDK 管理。

当前 SDK 内置 Source 需要的 staged memory、能力候选结果、实际模型信息、观察范围和内部 Intent 等继续通过 SDK 内部装配请求及其明确的依赖传递。公共 ContextRequest 使用已有公开数据值，具体内部请求表示在实现时根据调用点明确命名，避免 core 类型进入 SDK protocols 依赖。

### 5.3 需要确认的请求细节

- 是否按上述最小字段集起步。后续宿主 Source 若确实需要 Agent 或 Session 其他稳定属性，再评估复用 AgentDetail、SessionDetail 或已有公开查询。
- Source 间需要隔离可变输入。TaskDetail 是冻结 dataclass，但 user_prompt、outputs 等内部值可以是可变集合；需明确深复制或只读值策略。ProviderContext 的临时 extra 同样应按对应 Source 调整作用域。能力解析内部的多个 Provider 继续共享同一个派生 ProviderContext，以保留 CapabilityDataSource 的单次召回结果共享。
- 明确返回值中正常空、可选不可用、部分成功与错误的表示。建议保持逐条 yield 的 JSON 数据契约，为合法不可用／降级另外确定显式处理语义，避免将授权失败、错误和空结果混为一类。

## 6. 其余待评审事项

| 事项 | 需要确定的内容 |
|---|---|
| 默认模板及旧相似任务接入迁移 | 旧 AgentTemplate 缺少 prompt_template_id 时的缺省策略，以及 SDK knowledge 与 NetLive similar_tasks 之间的单一召回切换规则。 |
| 模板资源标识及版本仓 | prompt_template_id 的配置位置、资源归属与重名处理、不可变版本存储、共享宏更新、历史版本保留和发布范围。 |
| Purpose/locale/history | recognize_intent 与当前 metadata 文件入口的映射、语言缺省、同步 history 编译如何获得异步加载的模板版本，以及压缩估算与实际呈现的一致性。 |
| 版本生效边界 | 在途 Act、Compact 后的重新装配、已调度后台 Observe 和冷恢复各自使用哪个实际模板版本。 |
| 外置 Jinja 校验 | 可访问数据、可调用 Builder 操作、文件依赖、渲染资源限制及编辑发布前的验证。 |
| V2 引用和启用 | 外部 Source 记忆引用的内容访问方式、真实 staged 记录与 blob 保留、旧数据兼容、两端消费者升级与 V2 联合写入。 |

阶段 1 前优先确认第 4 节的能力绑定契约与各用途刷新／复用策略。公共 Source 开放前确认第 5 节的数据边界；其余事项在模板版本和 V2 协议冻结之前完成评审。

## 7. 验收入口

- ctx-weft：统一并发时序、能力绑定及 Pin、一致性、Prepare/Compact、Reconcile 冷恢复、公开接口分层、实际模板渲染和历史诊断。优先复用 test_capability_binding.py、test_capability_single_source.py、test_capability_cache_qualified.py、test_prepare_budget_compact.py、test_prompt_program_sources.py、test_prompt_input_snapshot.py、test_public_prompt_diagnostics.py 及 test_crash_recovery_reconcile.py。
- NetLiveCoworkPy：实际 GBrain 查询、地端与云端身份资源隔离、相似任务迁移、Skill 确认及事件引用。优先复用 test_task_capability_recall.py、test_similar_task_recall.py、test_gbrain_sources.py、test_capability_catalog.py、test_cloud_only_skill_runtime.py、test_cloud_local_unified_e2e.py、test_blob_wiring.py 和 test_prompt_input_snapshot.py。
- 每批按两仓 ARCHITECTURE.md 核对对应测试。纯文档评审阶段尚未运行生产行为回归。
