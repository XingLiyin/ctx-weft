# PromptTemplate 外置与 Jinja 编译契约设计

> 状态 — 设计草案，待评审。本文为原整体方案拆分后的独立设计，涉及 ctx-weft 及 NetLiveCoworkPy 地端、云端；生产实现尚未改变。
>
> 配套 — [两仓实施方案与待评审契约](./context-source-prompt-implementation-plan.md)。

## 1. 改造范围与依赖

本项负责把 SDK 内置的用途 Jinja 模板开放给宿主管理，定义 PromptTemplate、SourceRequirement、PromptTemplateProvider 及模板编译校验。AgentTemplate 增加模板资源引用，原有 LoopConfig、MemoryConfig、Purpose 和八个内部 Step 继续承担执行策略和调度。LLM 通过宿主授权的资源编辑能力更新模板，后续编译采用已验证版本。

- 接口依赖 [ContextSource 与上下文编译设计](./context-source-assembly-design.md) 的 ContextSource 注册名、版本和 Schema，以及按 Source 名提供的编译输入。实现可先使用 SDK 内置模板，待 Source 契约稳定后启用 NetLive Provider。
- 本项拥有模板选择、加载、版本、依赖声明和 Jinja 校验。配套 Source 设计负责上下文数据召回、PromptContext 事件格式与引用收集，并明确 SDK 执行准备与能力上下文数据的边界。
- Task 胶囊及 Observe 报告入口改造可以独立交付；本项复用现有 Task/Observe 生命周期。与 Source 改造共同启用新版 PromptContext 时，模板 Provider 必须能够按已记录的实际版本返回资源。

## 2. PromptTemplate — 单一用途的 Jinja 资源与上下文依赖

### 2.1 一个 PromptTemplate 对应一个 Purpose

PromptTemplate 表达 SDK 可以直接编译的、特定 Purpose 与 locale 下的 Jinja 模板资源。AgentTemplate 引用同一模板资源标识；Provider 在内部组织不同 Purpose、locale 与版本。SDK 在 Prepare/Observe 等现有入口发起明确用途的编译请求，每次获得一个 PromptTemplate。

复用当前 SDK 已有 Jinja 实现。core/assembler/prompts.py 使用 Jinja Environment、StrictUndefined、jinja2.ext.do 及 steps/{purpose}.{locale}.jinja 入口约定；PromptBuilder.compile 运行用途模板的 builder 操作并生成 AssembledPrompt。本设计由 Provider 提供用途模板内容，SDK 继续维护实际编译机制。

### 2.2 数据结构

只需一个模板资源对象、一个 Source 依赖值对象和一个模板提供协议。

~~~python
@dataclass(frozen=True)
class SourceRequirement:
    name: str
    version: str
    required: bool = True

@dataclass(frozen=True)
class PromptTemplate:
    id: str
    version: str
    purpose: str
    locale: str
    jinja_files: Mapping[str, str]
    source_requirements: tuple[SourceRequirement, ...]
~~~

| PromptTemplate 字段 | 契约 |
|---|---|
| id | AgentTemplate 引用的模板资源标识；Provider 在资源下组织具体用途、语言 |
| version | 当前用途与语言模板的稳定版本；有效 Jinja 或 Source 依赖变化产生新版本 |
| purpose | 本次编译用途，等于 SDK 请求的用途；采用已有 act/observe/recognize_intent/compact 及 history 编译入口 |
| locale | 本次编译语言，等于 SDK 请求的语言；沿用 SDK 支持的 en、zh 与现有默认策略 |
| jinja_files | 资源内相对路径到 Jinja 原文本的映射，包括当前主模板及 include/import/extends 所需文件 |
| source_requirements | 当前用途的 SourceRequirement 有序列表，Python 资源快照使用 tuple |

实际模板变体由 (id, purpose, locale, version) 确定。Provider 可以管理多个模板共享的宏和发布版本；返回对象仅包含当前用途及语言所需的文件和 Source 契约。主模板路径由 SDK 固定约定确定，例如 act/zh 对应 steps/act.zh.jinja。共有宏路径保持既有引用方式，例如 steps/_shared.zh.jinja。SDK 自身 runtime_prompt 产生的运行话术及领域语义继续沿用现有独立机制。

### 2.3 SourceRequirement 的具体契约

| 字段 | 含义 |
|---|---|
| name | Source 的注册名，等于 ContextSource.name |
| version | 该 Source 数据契约的预期版本，与本次注册的 ContextSource.version 准确匹配 |
| required | 是否允许缺失这个 Source，默认为 true |

SourceRequirement 仅描述本次编译需要的数据依赖。查询构造、召回超时、cache、授权、服务依赖和具体降级规则由 Source 及相应 Provider 自身管理。ContextSource.schema 直接定义每次 fetch 产生的数据值契约；SDK 可计算 Schema 摘要供缓存失效/诊断使用，无需模板再声明一份 Schema 或摘要。

capability 是 SDK 内置的数据 Source，通过现有 CapabilityResolver 和 Provider 召回、解析能力，与其他 Source 统一并发。SDK 决定当前执行需要的能力刷新或复用策略，并在召回批次完成后负责实际绑定及 Pin 校验。声明 capability 依赖，模板可以访问绑定确认后的能力引用及其合法编译事实（例如 capability_sections）；省略该依赖时，SDK 仍根据实际 Purpose 将执行必需的 CapabilitySource 加入同一召回批次并管理可用能力。模板对 capability 的 required 声明只表达上下文数据的可用性要求，SDK 的执行准入及能力权限继续遵循原有规则。

required=true 要求 Source 可用且完成合法召回，实际产出的每条数据均须符合 schema；正常召回零条数据是有效结果。required=false 允许 Source 未安装或当次命中既有合理降级路径，sources 中的对应值可为 None。对已经返回而不符合 Schema 的数据，无论是否必需，都应明确报告契约错误。可选 Source 仍保留其真实超时/异常诊断。

同一 PromptTemplate 内禁止重复 Source 名，包含重复声明不同版本的同名 Source。声明顺序用于稳定的结果汇总与诊断；CapabilitySource 与其他 Source 在同一个 TaskGroup 中并发执行，每个 Source 调度一次。召回成功后 SDK 复用已解析的能力对象完成绑定，最终汇总该模板声明的数据。如果某用途只用 SDK 已提供的材料（例如仅格式化 history 的记录参数），该列表可以为空。

**模板加载与召回触发时机**

宿主启动时注册模板 Provider、Source 及其稳定数据服务。SDK 在本次执行准备时确认 ProviderContext、合法 Provider 集合及当前 PromptTemplate，从模板依赖和 SDK 执行需要中确定统一召回批次。ContextAssembler.assemble 是实际召回入口，各 Source.fetch 在同一批次并行触发各自数据源准备、查询、缓存读取和数据解析。在 NetLive 接入中，CapabilitySource 经 SDK Resolver 和能力 Provider 进入 CapabilityDataSource，宿主 providers/prompt_sources/ 中的 SimilarTasksSource 经 KnowledgeDataSource 查找相似任务；两者均在 fetch 阶段按需调用 GBrain。模板 Provider 的加载职责为返回已确定用途、语言和版本的资源快照。

SDK 在全部需要的 Source 完成召回且数据校验成功后，使用本次 CapabilitySource 已解析的实际对象执行能力绑定及 Pin 校验，汇总最终 PromptContext，随后运行 Jinja 编译。详细数据源准备及调用时序见[ContextSource 与上下文编译设计](./context-source-assembly-design.md)。

### 2.4 PromptTemplateProvider

~~~python
class PromptTemplateProvider(Protocol):
    async def get_template(
        self,
        template_id: str,
        purpose: str,
        locale: str,
        ctx: ProviderContext,
        *,
        version: str | None = None,
    ) -> PromptTemplate | None:
        ...
~~~

| 入参 / 返回 | 契约 |
|---|---|
| template_id | AgentTemplate.prompt_template_id，缺省时 SDK 选择默认模板资源 |
| purpose | SDK 当前编译入口确定的用途 |
| locale | SDK 当前语言选择 |
| ctx | 本次资源范围、身份、授权上下文，Provider 负责解释 |
| version=None | 获取该用途和语言的当前有效版本 |
| version=指定值 | 获取具体版本，例如重新编译已确认的历史执行事实 |
| PromptTemplate | 请求的资源、用途、语言及版本的完整 Jinja 快照和 Source 依赖 |
| None | 对应变体不可用，SDK 按必需用途的配置错误或已有可选工作的降级机制处理 |

例如：

~~~python
template = await prompt_templates.get_template(
    template_id="netlive.default",
    purpose="act",
    locale="zh",
    ctx=provider_ctx,
)
~~~

SDK 核验返回 id、purpose、locale 和显式指定 version 的一致性。Provider 只负责读取完整模板对象，SDK 内置默认 Provider 可从现有资源目录读取内容并返回相同结构；NetLive 可从自己的模板存储返回。写入、编辑、发布或版本管理由宿主已有资源管理服务承担。

### 2.5 Purpose 与现有 SDK 入口

| 用途 | SDK 编译位置 |
|---|---|
| act | PrepareStep 为 Act 执行段准备输入；保持 NormalTaskSettings.purpose 的现有兼容用途 |
| observe | ObserveStep 为已确认的前台、后台观察请求装配 |
| recognize_intent | RecognizeIntentStep 为元信息补全请求装配 |
| compact | CompactStep 根据 SDK 选定材料编译压缩摘要请求 |
| history | SDK 历史记录的格式化入口，无额外 LLM 调用 |

复用已有 Purpose/PromptIntent；history 是现有编译入口名称。SDK 根据自己的调用位置确定实际用途，模板请求不负责执行阶段调度。SDK 默认 Provider 覆盖标准用途；选择宿主资源时，在加载/首次使用所需用途时校验具体 PromptTemplate，不引入额外模板集合 DTO。

### 2.6 配置与资源示例

资源目录按 template_id 组织各用途和语言。其存储布局是 Provider 的实现选择，返回值始终等于一个具体 Purpose 和 locale 的 PromptTemplate。

例如 act/zh 的单个模板 manifest：

~~~yaml
id: netlive.default
version: "1"
purpose: act
locale: zh

source_requirements:
  - {name: identity, version: "1"}
  - {name: task_spec, version: "1"}
  - {name: capability, version: "1"}
  - {name: agent_recall, version: "1"}
  - {name: blackboard, version: "1"}
  - {name: guidance, version: "1"}
  - {name: similar_tasks, version: "1", required: false}
~~~

Provider 读取该声明及实质文件内容，构成 PromptTemplate.jinja_files（例如 steps/act.zh.jinja、steps/_shared.zh.jinja 等）。observe/zh 可以管理另一份具有独立版本、依赖列表的资源：

~~~yaml
id: netlive.default
version: "2"
purpose: observe
locale: zh
source_requirements:
  - {name: identity, version: "1"}
  - {name: task_spec, version: "1"}
  - {name: observation, version: "1"}
  - {name: capability, version: "1"}
  - {name: agent_recall, version: "1"}
~~~

Source 清单是示例。实际迁移仍须核对各用途当前的身份、能力、长短记忆、项目上下文、Blackboard、Skill directive、观察材料及原有呈现方式。identity 和 task_spec 提供实际身份与任务内容，Task 胶囊可以通过相应 Source 提供；capability 提供 SDK 已确认能力的上下文信息，模板实际使用能力说明时应声明此依赖。SDK 的活动对话、真实工具集合及工具配对继续用已有执行和装配机制提供。observe 的 observation 是 SDK 必需 Source。Compact 与 history 使用 SDK 已选定的实际压缩材料/历史记录。

### 2.7 模板修改及版本边界

LLM 以后可通过宿主授权能力修改特定用途的 Jinja、共享宏和 Source 依赖，改变规划、验证及业务指导。新增和变更文件产生对应 PromptTemplate 的有效版本；共享宏的修改应影响其被实际引用的各模板版本及完整文件快照。

新一轮需要实际装配的安全边界可加载当前合法版本。已生成的 AssembledPrompt、在途模型请求、工具调用和已提交编译输入保持已选定的模板内容和绑定。版本改变导致依赖变化时，按新 source_requirements 重新收集并编译对应的上下文数据。能力刷新和绑定时机仍由 SDK 执行准备规则决定。历史重现使用原已确认版本和输入事实。模板编辑权限不会自动扩大资源或工具执行权限。

## 3. AgentTemplate 与 LoopConfig

### 3.1 AgentTemplate 接口

当前 AgentTemplate 通过 AgentCapabilityProvider.get_template 等既有能力发现路径加载。保留 ID、name、version、identity、capability_refs、memory_config、loop_config 等字段及原有实例化和复原方式，仅增加可选 PromptTemplate 资源引用。

~~~python
@dataclass
class AgentTemplate:
    id: str
    name: str
    version: str
    identity: dict[Purpose, IdentityFacet]
    capability_refs: list[CapabilityRef]
    memory_config: MemoryConfig
    loop_config: LoopConfig
    description: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    prompt_template_id: str | None = None
~~~

ID 与 Provider 归属沿用已有规范引用语义。prompt_template_id 确定 Provider 内的模板资源标识；SDK 还根据本次 Purpose 和 locale 选取一个实际 PromptTemplate，决定模型上下文如何编译。Agent 的身份 facet、能力范围、模型选择及 Provider 权限继续由现有实例化、ModelResolver 和执行机制决定。未指定 prompt_template_id 的 Agent 使用 SDK 默认模板，旧数据可使用该缺省值。

### 3.2 LoopConfig 继续为执行策略来源

LoopConfig 已有以下机制，保留其语义、字段和 Agent 快照/恢复方式，无需新增按业务节点配置的策略。

| 执行场景 | 既有配置或 SDK 规则 |
|---|---|
| Act 模型与工具循环 | max_turns_per_act，默认 50 |
| Observe 观察循环 | max_turns_per_observe，默认 5；已有 RuntimeConfig 的观察 idle timeout |
| RecognizeIntent | 单次逻辑模型请求及尽力执行语义 |
| 运行异常、派发深度 | failure_threshold、max_spawn_depth 及已有恢复规则 |
| 预压缩、真实窗口停机线与恢复 | compact_token_ratio、compact_target_ratio、predispatch_compact_token_ratio、context_limit_stop_ratio、max_context_recoveries |
| 短任务、短段及保留内容 | short_task_token_threshold、short_task_turn_cap、short_segment_token_threshold、compact_keep_last、collapse_keep_last 等 |
| Memory 的访问及保留范围 | MemoryConfig |
| 可用工具、Skill、子 Agent | capability_refs、Provider 用途过滤和资源授权 |

~~~yaml
prompt_template_id: netlive.default
loop_config:
  max_turns_per_act: 50
  max_turns_per_observe: 5
  compact_token_ratio: 0.8
  max_context_recoveries: 2
~~~

所有默认值及 Actor 压缩恢复前后累计轮数语义保持。观察报告属于确定的 SDK 生命周期义务，PromptTemplate 可以改变提示词指导，SDK 仍维护实际合法性校验。Session 的交互端口、Task.unattended、现有 HITL 行为决定任务回复是否让位用户；保留已有 SDK 行为，无需追加 Task 或 Agent 策略标志。

## 4. SDK 内部 Step 与模板的职责边界

### 4.1 SDK 内部执行接口和固定调度

保留现有 Step 与 StepOutcome 接口，以及 Runtime._build_step_driver() 内部装配。

~~~python
class Step(Protocol):
    name: str

    async def execute(
        self,
        state: LoopState,
        ctx: LoopContext,
    ) -> StepOutcome:
        ...

@dataclass
class StepOutcome:
    next_step: str | None
    state_patch: dict[str, Any] = field(default_factory=dict)
    events: list[Event] = field(default_factory=list)
    request_pause: bool = False
    next_step_options: dict[str, Any] = field(default_factory=dict)
~~~

StepDriver.run/execute/start_durable/start 继续负责前台调用、应用状态补丁、后继、事件及后台执行快照；ExecutionRegistry 继续管理后台工作所有权、取消、等待及恢复关联。StepExecution 的 mode、options、started_at 表达具体执行的作用域。内部 next_step 仍由已有真实执行结果与 SDK 维护规则选择。宿主无需注册或描述 Step，PromptTemplate 版本变更也不改写当前 StepDriver。

~~~mermaid
flowchart TD
    A[Prepare] --> B[Act]
    A -->|预算超限| C[Compact]
    C --> A
    B -->|工具续轮| B
    B -->|无人值守收尾或机械观察边界| O[Observe 前台]
    O --> F[Finalize]
    B -->|派发、等待| S[Suspend]
    B -->|用户停驻、切换或已提交的段观察| E[Observe 后台]
    A -->|元信息需求且本轮提交| R[RecognizeIntent 后台]
    F --> T[TaskManager 确认处置]
    E --> T
    T -->|合法继续重新派发| A
    Q[Reconcile / 恢复] --> A
~~~

该图展示典型 SDK 路径。实际中断、取消、任务切换、上下文恢复、HITL 等分支保留现有 StepDriver 和任务状态机语义。Step 运行标识、事件 origin、前后台以及诊断格式继续使用公开执行事件。新模板资源只提供同一用途的新上下文与提示指引。

SDK 的组件共享策略是优先复用已有 LLM Gateway、CapabilityGateway、消息收集、Token 估算与提交接口。在明确重复且语义相同的行为处抽取辅助逻辑，保留 Act、Observe、RecognizeIntent 各自的具体执行契约。

### 4.2 ActStep — 实际任务执行语义

ActStep 继续处理任务对话及多轮模型与工具循环。其 ContextRequest/AssembledPrompt 使用外置 act 模板；模型规划、读取、检索、执行、验证等行为由实际提示词指导，并随模板版本演进。

| 当前 Act 逻辑 | 改造后责任 |
|---|---|
| 使用 Prepare 产生的输入与 act 指导 | ActStep + PromptTemplate、PromptCompiler |
| 流式文本、工具调用、Usage、消息配对 | ActStep 及已有 LLM Gateway、CapabilityGateway，可抽取相同的收集/统计逻辑 |
| max_turns、Compact 后累计轮数 | 当前 LoopConfig、ActStep 已有运行状态 |
| pending_act_turn、真实窗口线、派发前压缩 | ActStep 与 Compact / Prepare 恢复机制 |
| 实际任务输出、对话停驻、HITL | 现有任务交互和 Actor 对话记录语义；TaskManager 确认领域事实 |
| 正常退出后的 Observe | 保留 SDK 已有前台/后台观察分支 |
| 派发、任务切换、取消及中断 | CapabilityGateway、ActStep 的安全边界以及 TaskManager 处置 |

有人值守且存在合法 HITL 时，纯文本收尾可先让位用户并启动后台 Observe；无人值守等普通收尾场景保留前台 Observe。普通工具结果继续 Act 的 ReAct 循环。任务切换、派发子任务等沿已有控制操作和 Suspend/Finalize 路径，真实交付来自任务实际结果。

现有 actor_done、suspend_requested/switch_requested 等标志属于 SDK 内部实现及待处理任务操作；根据实际重构需要可在已有运行机制中收敛，TaskManager 的公开任务领域字段无需为具体 Step 设计完成标志。

### 4.3 RecognizeIntentStep — 单次后台元信息

当前 RecognizeIntentStep 在根 Task 未命名、已合法绑定相应用途的工具且对应执行提交成功后启动，可与 Act 并发。改造后保留 SDK 的元信息判据、commit 延后启动及后台 StepDriver.start，使用 recognize_intent PromptTemplate，并复用 Prepare 已合法绑定的能力。

维持单次逻辑模型请求、元信息工具用途过滤、目前最多处理最后一个 tool call、独立取消、无输入时跳过、运行失败 best effort 及持久化失败恢复等已有语义。update_task_metadata 完成实际元信息更新，沿既有运行/任务元信息事实提交。该后台执行不会推进或覆盖前台链。相同的 LLM 流收集、事件封装等可以复用已有 Gateway/辅助逻辑。

### 4.4 Reconcile、Compact、Suspend、Finalize

四个内部 Step 保持现有 SDK 调度与恢复入口。

| Step | 固定职责 |
|---|---|
| Reconcile | 按已提交事实和 pending effects 对账、恢复未完成工具调用及执行状态 |
| Compact | SDK 预算触发、等待必要的观察、选择真实压缩材料、使用 compact Prompt 生成摘要及应用、返回原恢复位置 |
| Suspend | 既有等待子任务、HITL、挂起、合法恢复机制 |
| Finalize | 根据领域判决完成必要任务记忆、胶囊归档、输出、父任务/Blackboard 及资源收尾；TaskManager 确认实际状态 |

history 格式化由 SDK 的现有编译路径使用外置 history 入口。Compact、Finalize 等操作的任务与记忆语义继续由 SDK 维护。模型所需提示和实际数据格式化允许宿主修改，在相应 Source、控制能力和用途中接受契约校验。关闭资源所有权、Task 状态事件、Agent 投影和运行异常恢复保持兼容。

Prepare 确认本次 PromptTemplate 后发起 ContextAssembler 装配请求，Assembler 调度 CapabilitySource 与其他 Source，统一由 fetch 触发本次实际数据源准备及召回。SDK 在全部所需召回成功汇合并校验后，直接使用本次能力解析结果确认绑定与 Pin，再汇总上下文并按既有预算规则进入后继步骤。恢复未完成工具调用时，Reconcile 沿已有共享能力准备入口获取执行所需的能力。具体职责及预算边界见[ContextSource 与上下文编译设计](./context-source-assembly-design.md)。Observe 的请求、领域报告与前后台运行见[Observe 报告提交设计](./observe-report-submission-design.md)。

## 5. Jinja 实际访问和编译校验

本次 Jinja 接收 PromptContext.sources，按 Source 注册名读取每条已经过 Schema 校验的业务数据。普通结构化 Source 直接使用字段，例如：

~~~jinja
{% set similar = sources["similar_tasks"] %}
{% if similar %}
  {% set reference_text %}
These past tasks may be relevant:
{% for item in similar if item.selected %}
- {{ item.title }} · {{ item.slug }}
  {{ item.prompt_excerpt }}
{% endfor %}
  {% endset %}
  {% do prompt.system(reference_text, priority=70) %}
{% endif %}
~~~

示例保留 PromptBuilder 实际操作方式，原有知识块的位置/优先级迁移时核对默认模板。sources 映射给出的业务值与持久化结构相同；现有 SDK history、capability_sections、ctx.task 和身份等编译事实来自已确认的 Source 数据、scope 与领域引用处理。Jinja 直接读取普通业务数据以及 SDK 提供的合法引用编译事实。实际工具列表及其预算由 SDK 已确认的能力集合和用途过滤构造；能力相关的 Jinja 数据来自模板声明的 capability Source。MemoryProvider 或 CapabilityProvider 的查询和工具执行权限由 SDK 管理。

**模板加载与 Source 匹配**

- 校验 PromptTemplateProvider 返回 id、purpose、locale、显式指定 version 与请求一致；存在固定入口 steps/{purpose}.{locale}.jinja。Jinja 文件、宏、include/import/extends 须属于合法资源快照或 SDK 固定依赖。
- 校验 source_requirements 名称唯一、必需 Source 已注册、实际的 source.version 与 SourceRequirement.version 一致、schema 为合法 JSON Schema。可选 Source 未安装走明确缺失处理。
- 校验可达 Jinja 中可静态识别的 sources.name / sources["name"] 引用属于该模板依赖。无需构造通用 Jinja 表达式分析器；具体数据类型及动态访问在运行期核验。
- 能力上下文信息及其派生事实来自 SDK 确认并提供的 capability Source 数据，引用按该模板依赖校验。SDK 根据实际用途确认模型工具集合及其预算；传给 Jinja 的 PromptBuilder 操作限于消息及呈现、裁剪等编译职责，工具列表由 SDK 设置并在请求构造时核验。
- 复用当前 SDK Purpose、领域请求、控制能力和固定编译材料校验。observe 要求 SDK 提供合法的 observation Source，并在每轮校验恰好一条符合[ContextSource 与上下文编译设计](./context-source-assembly-design.md)的 observation Schema 且与实际观察请求一致的数据；compact 要求由 SDK 固定的 scope.memory_scope 为 task 或 agent。scope 和实际工具授权由 SDK 确认。缓存按模板版本、完整文件、相关 Source 注册实例/版本/schema 摘要固定，并随变化失效。

**每次装配、编译及持久化校验**

| 阶段 | 处理 |
|---|---|
| Source 调度 | 模板及合法 Provider 集合准备完成后，ContextAssembler.assemble 根据 SourceRequirement 及 SDK 执行需要，在同一个 TaskGroup 内调用 CapabilitySource 与其他 Source 的 fetch，触发实际数据源准备和查询 |
| 召回及数据校验 | 等待所有需要的 Source 结束，逐条 JSON 规范化并按该 Source.schema 验证实际返回值；合法空 [] 与可选缺失 None 各有意义，已返回的坏数据仍报错 |
| SDK 能力绑定 | 本次召回及数据校验成功汇合后，SDK 用 CapabilitySource 已解析的实际对象完成 Pin 校验、绑定及 Cache 更新；汇总最终能力上下文数据 |
| 引用 | SDK 根据上述明确的领域引用取得合法记录和能力，校验 Scope、可用性及固定输入；识别暂存记录和实际工具引用 |
| Jinja | 使用当前 StrictUndefined、已声明的 sources 映射和 SDK 固定合法编译事实；未知名称、字段、非法文件、散落输出均按现有编译失败语义报告 |
| PromptBuilder | 基于 Jinja 生成模型消息，采用 SDK 确认的工具集合及请求级工具快照，保留图像、消息配对、Token 预算、trim/reuse 等执行语义 |
| 事件 | 确认可序列化的版控输入及引用，生成 LLMPromptSent，沿现有提交边界持久化 |

Schema 只验证 Source 逐条返回的数据值，无额外 Source-list Schema、Block schema 或通用投影层。动态 Jinja 分支可能在实际渲染时才暴露未知字段，由 StrictUndefined 定位。诊断至少提供实际模板 id/purpose/locale/version、Source 名、契约版本、回传条目的顺序位置及失败字段路径，模板错误提供文件和行号。合法缺失的可选 Source 与实际返回数据不符合 Schema 的错误须具有不同处理语义。

Assembler 的完整 assemble/compile 方法签名及 PromptContext 结构见[ContextSource 与上下文编译设计](./context-source-assembly-design.md)；本章负责模板与编译输入的匹配及渲染校验。

## 6. NetLive 模板资源与接入

AgentTemplateProvider 的既有 AgentCapabilityProvider 路径继续提供 AgentTemplate，选择 prompt_template_id 并维护 loop_config。SDK 自行注册 capability 等内置 Source，能力召回和解析经 CapabilitySource 与其他 Source 统一并发，SDK 继续通过现有 Registry、授权和缓存机制在召回完成后确认能力绑定与 Pin。NetLive 模板使用 capability 依赖获取最终已确认的能力信息。默认模板可随 SDK 发布，NetLive 可以从自己的模板资源目录按 Purpose 与 locale 加载一个资源 manifest、SourceRequirement 列表及该次 Jinja 文件：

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

NetLive 宿主扩展的 ContextSource 统一实现于 src/netlivecowork/providers/prompt_sources/，包含 Source 的注册名、版本、Schema 和业务数据适配。模板 Provider 返回的 SourceRequirement 引用这些已注册的 Source 契约，Assembler 负责选择和调度，具体业务召回由 Source 及其注入的数据服务完成。已有 GBrain CapabilityDataSource、KnowledgeDataSource 继续由 services/gbrain_service/ 管理，作为各召回路径的底层数据服务使用。模块组织及装配见[ContextSource 与上下文编译设计](./context-source-assembly-design.md)的 NetLive 接入章节。

地端和云端应分别从各自既有装配入口传入明确授权范围内的 Source 和模板服务。本地安装的技能及能力不得通过 Source 注册、模板用途、缓存复用或同名回退扩散至云端。授权继续由各 Provider 解释。NetLive Session、HTTP/SSE 和展示投影保留现有职责。

实际 Runtime Provider 与 Source 的装配及跨仓实施顺序见[两仓实施方案](./context-source-prompt-implementation-plan.md)。地端与云端按各自授权的模板仓库和已注册 Source 运行；旧 AgentTemplate 缺少 prompt_template_id 时走 SDK 默认模板。

## 7. 独立验收条件

- SDK 默认 Provider 与 NetLive Provider 都能按 id、purpose、locale、version 加载合法的 Jinja 文件集；旧 AgentTemplate 的缺省路径可用。
- SourceRequirement 重名、必需缺失、版本不匹配、未声明 Source 访问、非法 include、运行字段不符及预算错误均明确诊断。合法可选缺失保持既有编译语义。
- 验证从模板加载、统一 Source 调度，到数据源按需准备及 GBrain 查询的触发顺序。CapabilitySource 负责能力召回与解析，与其他 Source 在同一批次并发，SDK 在需要的 Source 全部完成且数据校验成功后复用本次解析结果执行绑定和 Pin 校验。
- 模板增删 capability 依赖时，实际工具授权、用途过滤、绑定及工具输入预算继续由 SDK 决定，事件 tool_refs 仍记录当次实际工具集合。
- 新模板或共享宏版本经校验在安全编译边界生效，已有请求继续使用原版本。两端按各自作用域访问资源，旧事件由 Source 设计的兼容路径读取。
- 八个内部 Step、前后台观察、工具续轮、任务停驻、Compact 和恢复继续遵循 SDK 现有执行契约。
