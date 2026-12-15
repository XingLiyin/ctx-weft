"""ProviderRegistry：宿主注册的 Provider 及其授权器。

公共 API 不变：`from ctx_weft import ProviderRegistry` 与
`from ctx_weft.core import ProviderRegistry` 照旧。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import TYPE_CHECKING
from weakref import ref

from ctx_weft.protocols import (
    Authorizer,
    RerunAuthorizer,
    CapabilityProvider,
    ProviderContext,
    ProviderResolver,
    ProviderSet,
    ToolRegistration,
    ToolCapabilityProvider,
    SessionScopedCapabilityProvider,
    SkillCapabilityProvider,
    AgentCapabilityProvider,
    KnowledgeProvider,
    LLMClientResolver,
    MemoryProvider,
)

if TYPE_CHECKING:
    from ctx_weft.protocols import MemoryBlobStore
    from ctx_weft.protocols.events import EventBlobStore


@dataclass(frozen=True)
class ResolvedProviders:
    providers: tuple[CapabilityProvider, ...]
    by_name: Mapping[str, CapabilityProvider]
    authorizers: Mapping[str, Authorizer]
    rerun_authorizers: Mapping[str, RerunAuthorizer]
    tool_owners: Mapping[str, str]

    @staticmethod
    def for_context(ctx: ProviderContext | None) -> ResolvedProviders | None:
        """Recover the existing execution binding without resolving again."""
        binding = getattr(ctx, "_resolved_ref", None)
        return binding() if binding is not None else None


def _check_name(provider, names):
    name = getattr(provider, "name", None)
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Missing capability provider name")
    if name in names:
        raise ValueError(f"Duplicate capability provider {name!r}")


class ProviderRegistry:
    """Provider 注册表。

    四种 provider 类型：
      memory     — 唯一；重复注册覆盖
      knowledge  — 有序列表，按 priority 升序（数字小 = 优先级高）
      capability — 有序列表；发现与解析由调用方携带上下文执行
      llm        — 唯一；重复注册覆盖
    """

    def __init__(self) -> None:
        self._resolver: ProviderResolver | None = None
        self._memory: MemoryProvider | None = None
        self._knowledge: list[tuple[int, KnowledgeProvider]] = []  # (priority, provider)
        self._capabilities: list[CapabilityProvider] = []
        self._registered_auth_keys: dict[str, tuple[set[str], set[str]]] = {}
        self._capability_authorizers: dict[str, Authorizer] = {}  # provider_name or capability_id → Authorizer
        #: 重跑授权（spec: tool-operations）——**独立通道**，与事前授权分开注册。
        #: 两个问题不同、时刻不同：authorize 每次调用都问，authorize_rerun 只在崩溃恢复
        #: 时问。合用一个对象会逼出包装器，而包装器碰 `HumanGatedAuthorizer` 这个
        #: runtime_checkable 会误判（方法存在即被认成实现了）。同一个类想两边都管，
        #: 继承两个 ABC、注册两次即可。**未注册 = 不重跑**，无 isinstance 探测。
        self._capability_rerun_authorizers: dict[str, "RerunAuthorizer"] = {}
        self._llm_provider: LLMClientResolver | None = None
        self._blob_store: "MemoryBlobStore | None" = None
        self._null_blob_store: "MemoryBlobStore | None" = None
        self._event_blob_store: "EventBlobStore | None" = None
        self._null_event_blob_store: "EventBlobStore | None" = None

    # ── Memory ────────────────────────────────────────────────────────────────

    def register_memory(self, provider: MemoryProvider) -> None:
        self._memory = provider

    def get_memory(self) -> MemoryProvider:
        if self._memory is None:
            raise RuntimeError("MemoryProvider not registered")
        return self._memory

    # ── Knowledge ─────────────────────────────────────────────────────────────

    def register_knowledge(self, provider: KnowledgeProvider, *, priority: int = 0) -> None:
        """注册知识源。priority 升序决定查询顺序（0 最高，数字越小越先查询）。"""
        self._knowledge.append((priority, provider))
        self._knowledge.sort(key=lambda t: t[0])

    def get_knowledge_providers(self) -> list[KnowledgeProvider]:
        return [p for _, p in self._knowledge]

    # ── Capability ────────────────────────────────────────────────────────────

    def register_capability(
        self,
        provider: CapabilityProvider,
        *,
        authorizer: Authorizer | None = None,
        tool_authorizers: dict[str, Authorizer] | None = None,
        rerun_authorizer: "RerunAuthorizer | None" = None,
        tool_rerun_authorizers: "dict[str, RerunAuthorizer] | None" = None,
    ) -> None:
        _check_name(provider, (p.name for p in self._capabilities))
        self._registered_auth_keys[provider.name] = (
            set(tool_authorizers or {}), set(tool_rerun_authorizers or {}))
        self._capabilities.append(provider)
        if authorizer is not None:
            self._capability_authorizers[provider.name] = authorizer
        if tool_authorizers:
            self._capability_authorizers.update(tool_authorizers)
        # spec: tool-operations——重跑授权走自己的两个位，与事前授权同构（provider 级 +
        # 逐工具级）。刻意**不**在这里探测 isinstance(authorizer, RerunAuthorizer) 把它
        # 顺手挂过来：那就又成了「同一个角色两条发现路径」。
        if rerun_authorizer is not None:
            self._capability_rerun_authorizers[provider.name] = rerun_authorizer
        if tool_rerun_authorizers:
            self._capability_rerun_authorizers.update(tool_rerun_authorizers)
        # recovery_policy 的取值校验在 resolver 的异步面做（那里能 await provider.list）。

    def register_resolver(self, resolver: ProviderResolver) -> None:
        """Configure a single host callback. It never mutates static registrations."""
        if self._resolver is not None:
            raise ValueError("Provider resolver already registered")
        if not callable(getattr(resolver, "resolve", None)):
            raise TypeError("Expected a provider resolver")
        self._resolver = resolver

    def _snapshot(self):
        members = {}
        for provider in self._capabilities:
            _check_name(provider, members)
            members[provider.name] = provider
        return members, self.get_capability_authorizers(), self.get_capability_rerun_authorizers()

    async def resolve(self, ctx: ProviderContext) -> ResolvedProviders:
        """Build one isolated registration set. Only the runtime calls this entry."""
        ctx._resolved_ref = None
        snapshot = self._snapshot()
        resolver = self._resolver
        extra = (await resolver.resolve(replace(ctx, extra=dict(ctx.extra)))
                 if resolver is not None else ProviderSet())
        if not isinstance(extra, ProviderSet) or not isinstance(extra.tools, tuple):
            raise TypeError("Resolver must return ProviderSet with a tuple of registrations")
        members, auth, rerun = snapshot
        owners = {}
        for item in extra.tools:
            if not isinstance(item, ToolRegistration):
                raise TypeError("Expected ToolRegistration")
            p = item.provider
            if (not isinstance(p, ToolCapabilityProvider) or
                    isinstance(p, (SessionScopedCapabilityProvider, SkillCapabilityProvider, AgentCapabilityProvider))):
                raise TypeError("Dynamic providers must be ordinary tool providers")
            _check_name(p, members)
            if p.name in owners:
                raise ValueError(f"Conflicting tool and provider keys: {p.name!r}")
            members[p.name] = p
            for target, policy, tools in (
                (auth, item.authorizer, item.tool_authorizers),
                (rerun, item.rerun_authorizer, item.tool_rerun_authorizers),
            ):
                if policy is not None:
                    if p.name in target:
                        raise ValueError(f"Conflicting provider policy for {p.name!r}")
                    target[p.name] = policy
                for key, value in tools.items():
                    if (not isinstance(key, str) or not key.strip() or key in members or key in target
                            or owners.setdefault(key, p.name) != p.name or value is None):
                        raise ValueError(f"Conflicting tool policy for {key!r}")
                    target[key] = value
        result = ResolvedProviders(
            providers=tuple(members.values()), by_name=MappingProxyType(members),
            authorizers=MappingProxyType(auth), rerun_authorizers=MappingProxyType(rerun),
            tool_owners=MappingProxyType(owners),
        )
        ctx._resolved_ref = ref(result)
        return result

    def deregister_capability(self, provider_name: str) -> bool:
        before = len(self._capabilities)
        self._capabilities = [p for p in self._capabilities if p.name != provider_name]
        keys = self._registered_auth_keys.pop(provider_name, (set(), set()))
        for reg, owned in zip((self._capability_authorizers, self._capability_rerun_authorizers), keys):
            for key in owned | {provider_name}:
                reg.pop(key, None)
        return len(self._capabilities) < before

    def get_capability_providers(self) -> list[CapabilityProvider]:
        return list(self._capabilities)

    def set_capability_authorizer(self, key: str, authorizer: Authorizer) -> None:
        """注册或覆盖单个 authorizer，key 可以是 provider_name 或完整 capability_id。"""
        self._capability_authorizers[key] = authorizer

    def get_capability_authorizers(self) -> dict[str, Authorizer]:
        """provider_name → Authorizer 映射，供 CapabilityGateway 使用。"""
        return dict(self._capability_authorizers)

    def set_capability_rerun_authorizer(self, key: str, authorizer: "RerunAuthorizer") -> None:
        """注册或覆盖单个重跑授权，key 可以是 provider_name 或完整 capability_id。

        逐工具粒度的用处在于给**自己不控制的 provider** 挂——`mcp-github:create_issue`
        知道怎么查证，同 provider 的其它工具不必受影响。
        """
        self._capability_rerun_authorizers[key] = authorizer

    def get_capability_rerun_authorizers(self) -> "dict[str, RerunAuthorizer]":
        """provider_name / capability_id → RerunAuthorizer，供 CapabilityGateway 使用。"""
        return dict(self._capability_rerun_authorizers)

    # ── LLM ──────────────────────────────────────────────────────────────────

    def register_llm_provider(self, provider: LLMClientResolver) -> None:
        self._llm_provider = provider

    def get_llm_provider(self) -> LLMClientResolver:
        if self._llm_provider is None:
            raise RuntimeError("LLMProvider not registered")
        return self._llm_provider

    def has_llm_provider(self) -> bool:
        return self._llm_provider is not None

    # ── MemoryBlobStore ──────────────────────────────────────────────────────

    def register_memory_blob_store(self, store: "MemoryBlobStore") -> None:
        """注册二进制内容存储。未注册时 get_memory_blob_store() 返回 NullMemoryBlobStore。"""
        self._blob_store = store

    def get_memory_blob_store(self) -> "MemoryBlobStore":
        """取 memory 侧 blob store。**只有两级：显式注册 > NullMemoryBlobStore。**

        与 `get_event_blob_store()` 完全对称。曾经这里有第三级——「memory provider 自己
        实现了 MemoryBlobStore 且 can_externalize 就用它」——那一级的唯一服务对象是
        `SqlMemoryProvider` 的字节存储；字节已移出 RDBMS（spec 2026-08-29 §5），
        该级无对象可服务，一并删除。

        自动解析删掉之后，「字节放哪」这件事只由接线代码表达，不再藏在解析规则里：
        宿主要 blob 能力就显式 `register_memory_blob_store(FsBlobStore(...))`。
        不注册就是 `NullMemoryBlobStore`，行为与不接 blob 的宿主逐字节一致。

        `NullMemoryBlobStore` 实例只建一次，重复调用返回同一对象。
        """
        if self._blob_store is not None:
            return self._blob_store
        if self._null_blob_store is None:
            from ctx_weft.protocols import NullMemoryBlobStore
            self._null_blob_store = NullMemoryBlobStore()
        return self._null_blob_store

    # ── EventBlobStore ───────────────────────────────────────────────────────

    def register_event_blob_store(self, store: "EventBlobStore") -> None:
        """注册事件流侧的二进制存储。未注册时 get_event_blob_store() 返回 NullEventBlobStore。"""
        self._event_blob_store = store

    def get_event_blob_store(self) -> "EventBlobStore":
        """取 event blob store。**只有两级：显式注册 > NullEventBlobStore。**

        与 `get_memory_blob_store()` 完全对称——两侧都**刻意不**自动解析到 memory
        provider（spec §4；memory 侧那条已删除的中间级见 spec 2026-08-29 §5.3）：
        自动解析会让「共用」成为隐式默认，而双 store 的出发点正是让两者**可分**。
        host 要共用就把同一个实例注册两次——意图写在接线代码里，而不是藏在解析规则里。

        「可分」的实质不在解析规则，而在 ref 命名空间：两个 store 的 ref 是两个
        独立的命名空间，即便 host 把同一个实例注册两次也不改变这一点——core 从不
        比较两侧的 ref，也从不拿一侧的 ref 去另一侧解析。

        `NullEventBlobStore` 实例只建一次，重复调用返回同一对象。
        """
        if self._event_blob_store is not None:
            return self._event_blob_store
        if self._null_event_blob_store is None:
            from ctx_weft.protocols.events import NullEventBlobStore
            self._null_event_blob_store = NullEventBlobStore()
        return self._null_event_blob_store
