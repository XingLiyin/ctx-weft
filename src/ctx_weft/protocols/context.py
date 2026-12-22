"""Provider call context and knowledge citations.

Text and image content is defined in protocols.content.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from .capability import CapabilityProvider

# ── Citation（KnowledgeDoc 引用信息）────────────────────────────────────────────


@dataclass
class Citation:
    """知识检索结果的引用信息。"""

    url: str | None = None
    title: str | None = None
    anchor: str | None = None  # 段落锚点
    metadata: dict[str, Any] = field(default_factory=dict)


# ── ProviderContext ────────────────────────────────────────────────────────────


class ProviderEventEmitter(Protocol):
    """Execution-owned event writer. Providers use ProviderContext.emit_event."""

    async def emit(self, name: str, data: dict[str, Any], *, version: int = 1) -> None: ...


@dataclass
class ProviderContext:
    """Provider 调用上下文。core 在每次 provider 操作时构造并注入。

    携带：
    - 当前 session/task/agent 标识 + agent 模板 id（限定操作范围 / 授权维度）
    - tenant_id（多租户预留）
    - trace_id（全链路追踪）
    - invocation_id（capability invoke 时分配，用于 cancel）
    - 时间戳

    When the SDK loads or calls an assigned bound skill, ``extra["_bound_skill"]``
    contains (provider, canonical id, skill name, version) from its verified
    capability binding. The Skill Provider must still validate its current scope
    and version before performing the operation.
    """

    session_id: str
    tenant_id: str = "default"
    task_id: str | None = None
    agent_id: str | None = None
    agent_template_id: str = ""  # 该 agent 的模板 id；授权按模板维度做策略（AllowListAuthorizer）
    trace_id: str | None = None
    invocation_id: str | None = None
    request_id: str | None = None
    timestamp: datetime | None = None  # None 时 provider 自填 now
    skill_name: str = ""  # 供 SkillExecutorCapabilityProvider 读取
    extra: dict[str, Any] = field(default_factory=dict)

    async def emit_event(self, name: str, data: dict[str, Any], *, version: int = 1) -> None:
        """Publish JSON data through the current step's bus and round gate.

        No-op outside an active provider call, including historical diagnostics.
        The engine owns the envelope and identifies the calling provider.
        """
        ref = getattr(self, "_event_emitter_ref", None)
        emitter: ProviderEventEmitter | None = ref() if ref is not None else None
        if emitter is not None and not self.extra.get("prompt_diagnostic"):
            await emitter.emit(name, data, version=version)

    @property
    def capability_providers(self) -> tuple[CapabilityProvider, ...]:
        """Ordered execution members. Empty before resolution or after release."""
        # Keep the runtime binding out of dataclass fields, repr and asdict.
        ref = getattr(self, "_resolved_ref", None)
        resolved = ref() if ref is not None else None
        return resolved.providers if resolved is not None else ()

    def derive(self, **changes) -> ProviderContext:
        """Make a call context without carrying membership across execution scopes."""
        child = replace(self, **changes)
        scope = ("tenant_id", "session_id", "task_id", "agent_id", "agent_template_id")
        if all(getattr(self, k) == getattr(child, k) for k in scope):
            child._resolved_ref = getattr(self, "_resolved_ref", None)
            child._event_emitter_ref = getattr(self, "_event_emitter_ref", None)
        return child
