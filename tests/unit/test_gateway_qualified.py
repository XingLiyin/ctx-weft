"""Gateway resolves by qualified name; no bare fallback; control classification."""

from __future__ import annotations

from tests.model_testkit import model_snapshot

from collections.abc import AsyncIterator
from types import SimpleNamespace

from ctx_weft.providers.events import InProcessEventBus
from ctx_weft.core.loop.capability_gateway import (
    DISPATCH_TOOLS,
    SILENT_TOOLS,
    CapabilityGateway,
)
from ctx_weft.core.loop.driver import LoopContext, LoopState
from ctx_weft.core.capabilities.cache import CapabilityCache
from ctx_weft.protocols import MemoryAddress, ProviderContext
from ctx_weft.protocols.capability import (
    CapabilityEvent,
    CapabilityProviderInfo,
    ToolCapability,
    ToolCapabilityProvider,
)
from ctx_weft.providers.memory.in_memory import InMemoryMemoryProvider


class _Echo(ToolCapabilityProvider):
    name = "mcp:a"

    def __init__(self) -> None:
        self.invoked_with: ToolCapability | None = None

    def _cap(self) -> ToolCapability:
        return ToolCapability(provider="mcp:a", id="mcp:a:search", name="search", description="s")

    async def list(self, ctx): return [self._cap()]
    async def retrieve(self, ctx): return [self._cap()]
    async def describe(self, ctx): return CapabilityProviderInfo(name=self.name, capability_count=1)

    def invoke(self, capability, arguments, ctx) -> AsyncIterator[CapabilityEvent]:
        async def _run():
            self.invoked_with = capability
            self.invocation_context = ctx
            yield CapabilityEvent(kind="result", payload={"content": "ok"})
        return _run()

    async def cancel(self, invocation_id, ctx) -> None: return None


def _state_ctx():
    mem = InMemoryMemoryProvider()
    scope = MemoryAddress(session_id="s1", task_id="tsk_1", agent_id="agt_1")
    state = LoopState(
        run_id="r1", session=SimpleNamespace(id="s1", tenant_id="default"),
        task=SimpleNamespace(id="tsk_1"), agent=SimpleNamespace(id="agt_1", template_id="t"),
        scope=scope,
        resolved_model=model_snapshot(model="mock", account=""),
    )
    ctx = LoopContext(
        assembler=None, llm=None, memory=mem, event_bus=InProcessEventBus(),
        provider_ctx=ProviderContext(session_id="s1", tenant_id="default", task_id="tsk_1", agent_id="agt_1"),
    )
    return mem, state, ctx


def _gw(provider, mem):
    cache = CapabilityCache()
    cache.pin("agt_1", "tsk_1", [provider._cap()])
    return CapabilityGateway(
        capability_cache=cache, capability_providers=[provider],
        memory=mem, event_bus=InProcessEventBus(),
    )


async def test_resolves_qualified_and_dispatches_by_cap_id() -> None:
    p = _Echo()
    mem, state, ctx = _state_ctx()
    res = await _gw(p, mem).invoke("mcp__a__search", {"q": "x"}, state, ctx)
    assert res.is_error is False
    assert p.invoked_with.id == "mcp:a:search"  # execution dispatched by cap.id


async def test_gateway_checks_tool_purpose():
    from dataclasses import replace
    from ctx_weft.protocols.events import EventOrigin

    class ObserveOnly(_Echo):
        def _cap(self):
            return replace(super()._cap(), purposes=["observe"])

    p = ObserveOnly()
    mem, state, ctx = _state_ctx()
    gateway = _gw(p, mem)
    state.origin = EventOrigin.LOOP_ACT
    result = await gateway.invoke("mcp__a__search", {}, state, ctx)
    assert result.is_error
    assert p.invoked_with is None
    state.origin = EventOrigin.LOOP_BACKGROUND_OBSERVE
    result = await gateway.invoke("mcp__a__search", {}, state, ctx)
    assert not result.is_error
    assert p.invoked_with == p._cap()


async def test_gateway_gets_only_invoked_tool_even_in_atomic_pin_batch():
    from dataclasses import replace
    from unittest.mock import AsyncMock
    from ctx_weft.core.registry import ProviderRegistry
    from ctx_weft.protocols.events import EventOrigin

    class Other(_Echo):
        name = "mcp:b"

        def _cap(self):
            return replace(super()._cap(), provider=self.name, id="mcp:b:search", qualified_name="mcp__b__search")

    p, unrelated = _Echo(), Other()
    p.get = AsyncMock(wraps=p.get)
    unrelated.get = AsyncMock(side_effect=AssertionError("Unrelated provider must not be queried"))
    mem, state, ctx = _state_ctx()
    state.origin = EventOrigin.LOOP_ACT
    registry = ProviderRegistry()
    registry.register_capability(p)
    registry.register_capability(unrelated)
    resolved = await registry.resolve(ctx.provider_ctx)
    cache = CapabilityCache()
    cache.pin(state.agent.id, state.task.id, [p._cap(), unrelated._cap()], atomic=True)
    gw = CapabilityGateway(capability_cache=cache, capability_providers=resolved.providers,
                           resolved=resolved, memory=mem, event_bus=ctx.event_bus)
    result = await gw.invoke("mcp__a__search", {}, state, ctx)
    assert not result.is_error and p.invoked_with == p._cap()
    p.get.assert_awaited_once_with("mcp:a:search", ctx.provider_ctx)
    unrelated.get.assert_not_awaited()


async def test_bare_name_does_not_resolve() -> None:
    p = _Echo()
    mem, state, ctx = _state_ctx()
    res = await _gw(p, mem).invoke("search", {}, state, ctx)  # bare — no fallback
    assert res.is_error is True
    assert "unknown tool" in res.content
    assert p.invoked_with is None


def test_classification_sets_are_qualified() -> None:
    assert "control__delegate_task" in DISPATCH_TOOLS
    assert "control__finish_task" not in SILENT_TOOLS
    # background observe 终止工具：silent，不入 task 对话（task close 后才跑，否则污染冻结对话）
    assert "control__report_observation" in SILENT_TOOLS
    assert "delegate_task" not in DISPATCH_TOOLS  # bare no longer matches


async def test_control_tool_resolves_from_task_pins() -> None:
    from ctx_weft.core.capabilities.control_tools import ControlCapabilityProvider

    mem, state, ctx = _state_ctx()
    provider = ControlCapabilityProvider()
    cache = CapabilityCache()
    cache.pin(state.agent.id, state.task.id, await provider.list(ctx.provider_ctx))
    gw = CapabilityGateway(
        capability_cache=cache, capability_providers=[provider],
        memory=mem, event_bus=InProcessEventBus(),
    )
    res = await gw.invoke(
        "control__report_observation",
        {"task_status": "success", "act_recap": "段总结X"}, state, ctx,
    )
    assert res.is_error is False, f"expected resolved via task pins, got: {res.content}"
    assert res.metadata["observer_act_recap"] == "段总结X"


async def test_observer_report_silent_no_task_ingest() -> None:
    """report_observation 是 SILENT：gateway 不把 TOOL_INVOCATION/TOOL_RESULT 写进 task 对话
    （否则 background observe 在 task close 后调用会污染冻结对话、泄漏进后续 task prompt），
    但仍正常返回 ControlResult.content——background observe 据此取报告落 close 槽。"""
    from ctx_weft.core.capabilities.control_tools import ControlCapabilityProvider
    from ctx_weft.protocols import MemoryEventType

    mem, state, ctx = _state_ctx()
    provider = ControlCapabilityProvider()
    cache = CapabilityCache()
    cache.pin(state.agent.id, state.task.id, await provider.list(ctx.provider_ctx))
    gw = CapabilityGateway(
        capability_cache=cache, capability_providers=[provider],
        memory=mem, event_bus=InProcessEventBus(),
    )
    res = await gw.invoke(
        "control__report_observation",
        {"task_status": "success", "act_recap": "段总结Y"}, state, ctx,
    )
    assert res.is_error is False
    assert res.metadata["observer_act_recap"] == "段总结Y"  # SILENT does not discard metadata

    scope = MemoryAddress(session_id="s1", task_id="tsk_1", agent_id="agt_1")
    tool_recs = await mem.recall_recent(
        scope, [MemoryEventType.TOOL_INVOCATION, MemoryEventType.TOOL_RESULT], 100, ctx.provider_ctx)
    assert tool_recs == [], (
        f"report_observation 不得把 TOOL_INVOCATION/TOOL_RESULT 写进 task 对话; "
        f"found {[(r.type, r.content[:30]) for r in tool_recs]}"
    )


async def test_non_control_tool_still_unknown_when_uncached() -> None:
    """A registered provider does not grant a tool until the task pins it."""
    p = _Echo()
    mem, state, ctx = _state_ctx()
    cache = CapabilityCache()  # empty — provider exists but agent not bound to it
    gw = CapabilityGateway(
        capability_cache=cache, capability_providers=[p],
        memory=mem, event_bus=InProcessEventBus(),
    )
    res = await gw.invoke("mcp__a__search", {}, state, ctx)
    assert res.is_error is True
    assert "unknown tool" in res.content
