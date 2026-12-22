"""CapabilityCache: qualified-name lookup + cap.id-based duplicate detection."""

from __future__ import annotations

from dataclasses import replace

import pytest

from ctx_weft.core.capabilities.cache import (
    CapabilityCache,
    CapabilityCachePool,
    DuplicateCapabilityName,
)
from ctx_weft.protocols.capability import ToolCapability


def _cap(cid: str, name: str) -> ToolCapability:
    return ToolCapability(provider=cid.rsplit(":", 1)[0], id=cid, name=name, description="d")


def test_two_mcp_tools_same_bare_name_coexist() -> None:
    cache = CapabilityCache()
    caps = [_cap("mcp:a:search", "search"), _cap("mcp:b:search", "search")]
    cache.pin("agt_1", "t", caps)  # must NOT raise on duplicate bare name
    assert cache.get_by_qualified_name("agt_1", "mcp__a__search", "t").id == "mcp:a:search"
    assert cache.get_by_qualified_name("agt_1", "mcp__b__search", "t").id == "mcp:b:search"


def test_get_by_qualified_name_miss_returns_none() -> None:
    cache = CapabilityCache()
    cache.pin("agt_1", "t", [_cap("mcp:a:search", "search")])
    assert cache.get_by_qualified_name("agt_1", "search", "t") is None  # bare does not resolve


def test_duplicate_cap_id_still_raises() -> None:
    cache = CapabilityCache()
    with pytest.raises(DuplicateCapabilityName):
        cache.pin("agt_1", "t", [_cap("mcp:a:search", "search"), _cap("mcp:a:search", "dup")])


def test_accumulation_keeps_old_pins_and_failed_addition_is_atomic():
    cache = CapabilityCache()
    old = _cap("mcp:a:search", "search")
    cache.set_forbidden("a", {"mcp:a:blocked"})
    cache.pin("a", "t", [old])
    with pytest.raises(DuplicateCapabilityName):
        cache.pin("a", "t", [replace(old, id="mcp:b:search")])
    assert cache.get_by_qualified_name("a", "mcp__a__search", "t") is old
    cache.pin("a", "t", [_cap("mcp:a:blocked", "blocked")])
    assert cache.available("a", "t") == [old]
    new = _cap("mcp:a:fetch", "fetch")
    cache.pin("a", "t", [new])
    assert cache.available("a", "t") == [old, new]


def test_same_agent_task_and_tool_names_are_isolated_by_tenant_and_session():
    from ctx_weft.protocols import ProviderContext

    pool = CapabilityCachePool()
    contexts = [ProviderContext(session_id=sid, tenant_id=tenant)
                for tenant, sid in (("u1:alpha", "s"), ("u2:alpha", "s"), ("u1:alpha", "other"))]
    caches = [pool.for_context(ctx) for ctx in contexts]
    for i, cache in enumerate(caches):
        cap = _cap("mcp:knowledge:search", "search")
        cap.description = str(i)
        cache.set_forbidden("a", {"mcp:knowledge:denied"} if i == 0 else set())
        cache.pin("a", "t", [cap])
        cache.pin("a", "t", [_cap("mcp:knowledge:denied", "denied")])
    assert [c.get_by_qualified_name("a", "mcp__knowledge__search", "t").description for c in caches] == ["0", "1", "2"]
    assert len(caches[0].available("a", "t")) == 1
    assert len(caches[1].available("a", "t")) == 2
    caches[1].clear_pins("t")
    caches[0].clear_pins("t")
    assert len(caches[2].available("a", "t")) == 2
    assert pool.for_context(contexts[0]) is caches[0]
    pool.forget_session("s")
    assert pool.for_context(contexts[0]).available("a", "t") == []
    assert pool.for_context(contexts[2]) is caches[2]


# ─── 控制工具与业务能力共享 Task pin 生命周期 ────────────────────────────────────

async def test_background_execution_retains_complete_task_binding() -> None:
    import asyncio
    from types import SimpleNamespace
    from ctx_weft.core.loop.driver import ExecutionRegistry

    cache = CapabilityCache()
    cache.pin("agt_1", "t", [_cap("control:report_observation", "report_observation")])
    cache.pin("agt_1", "t", [_cap("mcp:a:search", "search")])
    registry = ExecutionRegistry()
    owner = SimpleNamespace(id="t", status="FINISHED")
    older_done, newer_done = asyncio.Event(), asyncio.Event()
    older = asyncio.create_task(older_done.wait())
    newer = asyncio.create_task(newer_done.wait())
    for run, execution in (("older", older), ("newer", newer)):
        registry.register(run, "t", "observe", execution, agent_id="agt_1", observe_id=run,
                          on_complete=lambda: registry.clear_terminal_pins(cache, owner))
    assert cache.get_by_qualified_name("agt_1", "control__report_observation", "t").id == "control:report_observation"
    assert cache.get_by_qualified_name("agt_1", "mcp__a__search", "t").id == "mcp:a:search"
    registry.clear_terminal_pins(cache, owner)
    assert len(cache.available("agt_1", "t")) == 2
    newer_done.set()
    await newer
    assert registry.pending_run_id("t", "observe") is None
    assert registry.has_running_steps("t")
    assert len(cache.available("agt_1", "t")) == 2
    older_done.set()
    await older
    assert not registry.has_running_steps("t")
    assert cache.get_by_qualified_name("agt_1", "control__report_observation", "t") is None
    assert cache.get_by_qualified_name("agt_1", "mcp__a__search", "t") is None


def test_control_tools_are_task_pins() -> None:
    cache = CapabilityCache()
    cache.pin("agt_1", "t", [_cap("control:report_observation", "report_observation")])
    cache.pin("agt_1", "t", [_cap("mcp:a:search", "search")])
    ids = {c.id for c in cache.available("agt_1", "t")}
    assert ids == {"mcp:a:search", "control:report_observation"}


def test_control_tools_do_not_leak_to_other_tasks() -> None:
    cache = CapabilityCache()
    cache.pin("agt_1", "t", [_cap("control:finish_task", "finish_task")])
    cache.pin("agt_1", "t", [_cap("mcp:a:search", "search")])
    cache.clear_pins("t")
    assert cache.get_by_qualified_name("agt_2", "control__finish_task", "other-task") is None


def test_available_degrades_for_unknown_or_finished_task() -> None:
    cache = CapabilityCache()
    cache.pin("agt_1", "t", [_cap("control:finish_task", "finish_task")])
    assert cache.available("agt_2", "other-task") == []
    cache.pin("agt_1", "t", [_cap("mcp:a:search", "search")])
    cache.clear_pins("t")
    assert cache.available("agt_1", "t") == []


async def test_read_only_validation_retains_pins_across_provider_rosters_and_failures():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from ctx_weft.protocols import ProviderContext

    cache = CapabilityCache()
    a, b = _cap("mcp:a:search", "search"), _cap("mcp:b:search", "search")
    cache.pin("a", "t", [a, b])
    context = ProviderContext(session_id="s", task_id="t", agent_id="a")
    owner_a = SimpleNamespace(name=a.provider, get=AsyncMock(return_value=[a]))
    owner_b = SimpleNamespace(name=b.provider, get=AsyncMock(side_effect=TimeoutError()))
    owners = {a.provider: owner_a, b.provider: owner_b}
    original = cache.pin_snapshot("a", "t")
    assert await cache.revalidate_pins("a", "t", context, owners={a.provider: owner_a}) == [a]
    assert await cache.revalidate_pins("a", "t", context, owners=owners) == [a]
    owner_b.get.side_effect = None
    owner_b.get.return_value = [b]
    assert await cache.revalidate_pins("a", "t", context, owners=owners, forbidden={a.id}) == [b]
    assert await cache.revalidate_pins("a", "t", context, owners=owners) == [a, b]
    assert cache.pin_snapshot("a", "t") == original

    updated = replace(b, binding_revision="new")
    owner_b.get.return_value = [updated]
    assert await cache.revalidate_pins("a", "t", context, owners=owners) == [a]
    with pytest.raises(DuplicateCapabilityName):
        cache.pin("a", "t", [updated])
    cache.pin("a", "t", [updated], replace_binding=True)
    assert await cache.revalidate_pins("a", "t", context, owners=owners) == [a, updated]
