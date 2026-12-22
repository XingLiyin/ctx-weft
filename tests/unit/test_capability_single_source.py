"""Task-scoped capability pins and live tool selection."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from ctx_weft.core.assembler.sources.capability import build_llm_tools
from ctx_weft.core.capabilities.cache import CapabilityCache, pin_identity
from ctx_weft.protocols.capability import CapabilityEvent, SkillCapability, ToolCapability


def _tool(cid: str, name: str = "", purposes: list[str] | None = None) -> ToolCapability:
    return ToolCapability(
        provider=cid.rsplit(":", 1)[0],
        id=cid,
        name=name or cid.rsplit(":", 1)[-1],
        description=f"desc of {cid}",
        input_schema={"type": "object"},
        purposes=purposes or ["act"],
    )


# ── pin 查找 ──────────────────────────────────────────────────────────────────


def test_pinned_capability_is_resolvable_only_with_task_id() -> None:
    """pin 进来的能力经 task_id 才可见：不传 task_id 的旧调用点行为一字不变。"""
    cache = CapabilityCache()
    cache.pin("agt_1", "tsk_1", [_tool("mcp:a:search")])
    cache.pin("agt_1", "tsk_1", [_tool("mcp:b:pinned")])

    assert cache.get_by_qualified_name("agt_1", "mcp__b__pinned", "tsk_1").id == "mcp:b:pinned"
    assert cache.get_by_qualified_name("agt_1", "mcp__b__pinned") is None
    # 另一个 task 看不到别人的 pin
    assert cache.get_by_qualified_name("agt_1", "mcp__b__pinned", "tsk_2") is None


def test_pin_respects_template_forbidden() -> None:
    """模板 forbidden 是硬边界：运行期 pin 不能绕过它。"""
    cache = CapabilityCache()
    cache.set_forbidden("agt_1", {"mcp:x:danger"})
    cache.pin("agt_1", "tsk_1", [_tool("mcp:a:search")])
    accepted = cache.pin("agt_1", "tsk_1", [_tool("mcp:x:danger"), _tool("mcp:y:ok")])
    assert accepted == ["mcp:y:ok"]
    assert cache.pin("agt_1", "tsk_1", [_tool("mcp:x:danger")]) == []
    assert cache.pin("agt_1", "tsk_1", [_tool("mcp:y:ok")]) == accepted

    ids = {c.id for c in cache.available("agt_1", "tsk_1")}
    assert "mcp:x:danger" not in ids
    assert "mcp:y:ok" in ids


# ── 生命周期：put / evict 不碰 pin ─────────────────────────────────────────────


def test_prepare_addition_does_not_clear_pins() -> None:
    """同 task 的 retry 会重跑 prepare（重新召回），pin 必须留着。"""
    cache = CapabilityCache()
    cache.pin("agt_1", "tsk_1", [_tool("mcp:a:search")])
    cache.pin("agt_1", "tsk_1", [_tool("mcp:b:pinned")])

    cache.pin("agt_1", "tsk_1", [_tool("mcp:a:search")])  # retry 的 prepare

    assert cache.get_by_qualified_name("agt_1", "mcp__b__pinned", "tsk_1") is not None


def test_task_pins_accumulate_across_prepares() -> None:
    """New Prepare results append to previous task pins."""
    cache = CapabilityCache()
    cache.pin("agt_1", "tsk_1", [_tool("mcp:a:search")])
    cache.pin("agt_1", "tsk_1", [_tool("mcp:b:pinned")])

    cache.pin("agt_1", "tsk_1", [_tool("mcp:c:new")])

    assert cache.get_by_qualified_name("agt_1", "mcp__a__search", "tsk_1") is not None
    assert cache.get_by_qualified_name("agt_1", "mcp__b__pinned", "tsk_1") is not None


def test_clear_pins_drops_them_and_is_idempotent() -> None:
    cache = CapabilityCache()
    cache.pin("agt_1", "tsk_1", [_tool("mcp:b:pinned")])
    cache.clear_pins("tsk_1")
    assert cache.available("agt_1", "tsk_1") == []
    cache.clear_pins("tsk_1")        # 重复清幂等
    cache.clear_pins("tsk_never")    # 不存在的 task 也幂等


@pytest.mark.parametrize("atomic", [False, True])
def test_default_pins_accumulate_across_overlapping_batches(atomic: bool) -> None:
    cache = CapabilityCache()
    tools = [_tool(f"mcp:p:t{i}") for i in range(15)]
    cache.pin("a", "task", tools[:8], atomic=atomic)
    cache.pin("a", "task", tools[7:], atomic=atomic)
    assert cache.available("a", "task") == tools
    assert cache.available("a", "other") == []
    cache.clear_pins("task")
    assert cache.available("a", "task") == []


def test_unlimited_pins_still_reject_forbidden_atomic_group() -> None:
    cache = CapabilityCache()
    cache.set_forbidden("a", {"mcp:p:denied"})
    first = _tool("mcp:p:first")
    cache.pin("a", "task", [first], atomic=True)
    with pytest.raises(ValueError, match="Cannot pin the complete group"):
        cache.pin("a", "task", [_tool("mcp:p:ok"), _tool("mcp:p:denied")], atomic=True)
    assert cache.available("a", "task") == [first]


def test_pin_receipt_excludes_unaccepted_and_repeated_entries() -> None:
    cache = CapabilityCache(max_pins=2)
    a, b, c = [_tool(f"mcp:p:t{i}") for i in range(3)]
    assert cache.pin("a", "task", [a, b, c, b]) == [a.id, b.id]
    assert cache.available("a", "task") == [a, b]


def test_pin_limit_does_not_remove_existing_capabilities() -> None:
    cache = CapabilityCache(max_pins=3)
    for i in range(5):
        cache.pin("agt_1", "tsk_1", [_tool(f"mcp:p:t{i}")])

    ids = [c.id for c in cache.available("agt_1", "tsk_1")]
    assert len(ids) == 3
    assert ids == ["mcp:p:t0", "mcp:p:t1", "mcp:p:t2"]


def test_pin_dedupes_by_id() -> None:
    cache = CapabilityCache(max_pins=8)
    cache.pin("agt_1", "tsk_1", [_tool("mcp:p:t0")])
    cache.pin("agt_1", "tsk_1", [_tool("mcp:p:t0"), _tool("mcp:p:t1")])
    assert [c.id for c in cache.available("agt_1", "tsk_1")] == ["mcp:p:t0", "mcp:p:t1"]


def test_available_includes_controls_only_for_the_pinned_task() -> None:
    cache = CapabilityCache()
    cache.pin("agt_1", "tsk_1", [_tool("control:finish_task")])
    cache.pin("agt_1", "tsk_1", [_tool("mcp:a:search")])
    cache.pin("agt_1", "tsk_1", [_tool("mcp:b:pinned")])

    assert cache.available("agt_1", "other") == []
    assert {c.id for c in cache.available("agt_1", "tsk_1")} == {
        "mcp:a:search", "control:finish_task", "mcp:b:pinned",
    }


@pytest.mark.parametrize("legacy", [True, False])
async def test_prepare_restores_last_prompt_and_subsequent_pins_and_accumulates_new_hits(legacy):
    from unittest.mock import AsyncMock
    from tests.assembler_testkit import recall_task_capabilities
    from ctx_weft.core.utils.clock import now_utc
    from ctx_weft.protocols import MemoryAddress, ProviderContext
    from ctx_weft.protocols.capability import CapabilityProvider, CapabilityProviderInfo
    from ctx_weft.protocols.events import Event, EventOrigin, EventType
    from ctx_weft.providers.events.store.in_memory.store import InMemoryEventStore
    from ctx_weft.providers.memory.in_memory import InMemoryMemoryProvider
    from tests._event_helpers import append_one

    old, pinned, current, later, foreign, observe = [_tool(f"mcp:p:{name}")
        for name in ("old", "pinned", "current", "later", "foreign", "observe")]

    class Provider(CapabilityProvider):
        name = "mcp:p"

        async def list(self, ctx):
            return [old, pinned, current, later, foreign, observe]

        async def describe(self, ctx):
            return CapabilityProviderInfo(name=self.name)

    provider = Provider()
    provider.retrieve = AsyncMock(side_effect=[[current], [later], []])
    provider.get = AsyncMock(wraps=provider.get)
    store = InMemoryEventStore()
    latest_refs = [{"provider": provider.name, "id": pinned.id},
                   {"provider": provider.name, "id": "mcp:p:missing"}]
    latest_prompt = {"tools": latest_refs} if legacy else {
        "task_pins": [{"atomic": False, "capabilities": latest_refs}],
        "pin_snapshot_position": 1,
    }
    for seq, task_id, kind, payload in (
        (1, "t", EventType.LLM_PROMPT_SENT, {"capabilities": [{"provider": provider.name, "id": old.id}]}),
        (2, "t", EventType.CAPABILITY_PINNED, {"atomic": False, "capabilities": [
            {"provider": provider.name, "id": later.id}]}),
        (3, "t", EventType.LLM_PROMPT_SENT, latest_prompt),
        (4, "other-task", EventType.LLM_PROMPT_SENT, {"tools": [{"provider": provider.name, "id": foreign.id}]}),
        (5, "t", EventType.LLM_PROMPT_SENT, {"purpose": "observe", "capabilities": [{"provider": provider.name, "id": observe.id}]}),
        (6, "t", EventType.CAPABILITY_PINNED, {"atomic": False, "capabilities": [
            {"provider": provider.name, "id": observe.id}]}),
        (7, "other-task", EventType.CAPABILITY_PINNED, {"capabilities": [
            {"provider": provider.name, "id": foreign.id}]}),
    ):
        await append_one(store, Event(id=f"prompt-{seq}", run_id="previous", sequence=seq,
                                     timestamp=now_utc(), session_id="s", task_id=task_id,
                                     agent_id="a", type=kind, payload=payload,
                                     origin=EventOrigin.LOOP_OBSERVE if seq == 5 else EventOrigin.LOOP_ACT))
    state = SimpleNamespace(agent=SimpleNamespace(id="a"), task=SimpleNamespace(id="t", settings=None),
                            scope=MemoryAddress(session_id="s", task_id="t", agent_id="a"),
                            extra={"template": SimpleNamespace(id="template", capability_refs=[])})
    ctx = SimpleNamespace(capability_cache=CapabilityCache(), capability_providers=[provider],
                          provider_ctx=ProviderContext(session_id="s", task_id="t", agent_id="a"),
                          event_store=store, memory=InMemoryMemoryProvider())
    expected = [pinned, observe, current] if legacy else [pinned, later, observe, current]
    assert await recall_task_capabilities(state, ctx) == expected
    if legacy:
        expected = [*expected, later]
    assert await recall_task_capabilities(state, ctx) == expected
    assert await recall_task_capabilities(state, ctx) == expected
    assert provider.retrieve.await_count == 3
    requested = [pinned.id, "mcp:p:missing"]
    if not legacy:
        requested.append(later.id)
    assert provider.get.await_args_list[0].args[0] == [*requested, observe.id]
    ctx.capability_cache.clear_pins("t")
    assert not ctx.capability_cache.available("a", "t")


@pytest.fixture(params=["memory", "sqlite"])
async def pin_event_store(request, tmp_path):
    if request.param == "memory":
        from ctx_weft.providers.events import InMemoryEventStore
        yield InMemoryEventStore()
    else:
        from ctx_weft.providers.events.store.sql import open_sqlite_event_store
        async with open_sqlite_event_store(tmp_path / "observe-pins.sqlite") as store:
            yield store


@pytest.mark.parametrize("mixed_version", [False, True])
async def test_restore_newer_prepare_snapshot_keeps_unavailable_references(pin_event_store, mixed_version):
    from unittest.mock import AsyncMock
    from tests.assembler_testkit import recall_task_capabilities
    from ctx_weft.core.capabilities.cache import pin_reference
    from ctx_weft.core.utils.clock import now_utc
    from ctx_weft.protocols import MemoryAddress, ProviderContext
    from ctx_weft.protocols.capability import CapabilityProvider, CapabilityProviderInfo
    from ctx_weft.protocols.events import Event, EventOrigin, EventType
    from ctx_weft.providers.memory.in_memory import InMemoryMemoryProvider
    from tests._event_helpers import append_one

    first, second, receipt = [_tool(f"mcp:p:{name}") for name in ("first", "second", "receipt")]
    class Provider(CapabilityProvider):
        name = "mcp:p"

        async def list(self, ctx):
            return [first, receipt] if self.unavailable else [first, second, receipt]

        async def describe(self, ctx):
            return CapabilityProviderInfo(name=self.name)

    provider = Provider()
    provider.unavailable = True
    provider.retrieve = AsyncMock(return_value=[])
    def group(cap):
        return {"atomic": False, "capabilities": [pin_reference(cap)]}

    for seq, kind, payload in (
        (1, EventType.LLM_PROMPT_SENT, {"task_pins": [group(first)]}),
        (2, EventType.PREPARE_COMPLETED, {"capability_pins": [group(first), group(second)]}),
        (3, EventType.CAPABILITY_PINNED, group(receipt)),
    ):
        await append_one(pin_event_store, Event(id=f"newer-{seq}", run_id="previous", sequence=seq,
            timestamp=now_utc(), session_id="s", task_id="t", agent_id="a", type=kind, payload=payload,
            origin=EventOrigin.LOOP_ACT))
    if mixed_version:
        await append_one(pin_event_store, Event(id="legacy-prepare", run_id="previous", sequence=4,
            timestamp=now_utc(), session_id="s", task_id="t", agent_id="a", type=EventType.PREPARE_COMPLETED,
            payload={"estimated_tokens": 20}, origin=EventOrigin.LOOP_PREPARE))
    state = SimpleNamespace(agent=SimpleNamespace(id="a"), task=SimpleNamespace(id="t", settings=None),
                            scope=MemoryAddress(session_id="s", task_id="t", agent_id="a"),
                            extra={"template": SimpleNamespace(id="template", capability_refs=[])})
    ctx = SimpleNamespace(capability_cache=CapabilityCache(), capability_providers=[provider],
                          provider_ctx=ProviderContext(session_id="s", task_id="t", agent_id="a"),
                          event_store=pin_event_store, memory=InMemoryMemoryProvider())
    assert await recall_task_capabilities(state, ctx) == [first, receipt]
    snapshot = ctx.capability_cache.pin_snapshot("a", "t")
    assert snapshot == [group(first), group(second), group(receipt)]
    await append_one(pin_event_store, Event(id="newer-5", run_id="previous", sequence=5,
        timestamp=now_utc(), session_id="s", task_id="t", agent_id="a", type=EventType.PREPARE_COMPLETED,
        payload={"capability_pins": snapshot}, origin=EventOrigin.LOOP_PREPARE))
    ctx.capability_cache = CapabilityCache()
    provider.unavailable = False
    assert await recall_task_capabilities(state, ctx) == [first, second, receipt]


@pytest.mark.parametrize("status", ["ACTIVE", "FINISHED"])
async def test_cold_observe_does_not_replace_newer_task_binding(pin_event_store, status):
    from dataclasses import replace
    from unittest.mock import AsyncMock
    from ctx_weft.core.capabilities.cache import pin_reference
    from ctx_weft.core.capabilities.recovery import restore_observe_pins
    from ctx_weft.core.utils.clock import now_utc
    from ctx_weft.protocols import MemoryAddress, ProviderContext
    from ctx_weft.protocols.capability import CapabilityProvider, CapabilityProviderInfo
    from ctx_weft.protocols.events import Event, EventOrigin, EventType
    from tests._event_helpers import append_one

    old = _tool("mcp:p:observe", purposes=["observe"])
    current = replace(old, binding_revision="new")
    class Provider(CapabilityProvider):
        name = "mcp:p"

        async def list(self, ctx):
            return [old if self.old_roster else current]

        async def describe(self, ctx):
            return CapabilityProviderInfo(name=self.name)

    provider = Provider()
    provider.old_roster = True
    provider.retrieve = AsyncMock(side_effect=AssertionError("Observe must not retrieve"))
    for position, cap, run in ((1, old, "original"), (2, current, "newer")):
        await append_one(pin_event_store, Event(id=f"binding-{position}", run_id=run, sequence=position,
            timestamp=now_utc(), session_id="s", task_id="t", agent_id="a", type=EventType.PREPARE_COMPLETED,
            payload={"capability_pins": [{"atomic": False, "capabilities": [pin_reference(cap)]}]},
            origin=EventOrigin.LOOP_PREPARE))
    state = SimpleNamespace(agent=SimpleNamespace(id="a"), task=SimpleNamespace(id="t", status=status),
                            scope=MemoryAddress(session_id="s", task_id="t", agent_id="a"),
                            extra={"template": SimpleNamespace(capability_refs=[]), "observe_request_position": 1})
    cache = CapabilityCache()
    ctx = SimpleNamespace(capability_cache=cache, capability_providers=[provider],
                          provider_ctx=ProviderContext(session_id="s", task_id="t", agent_id="a"),
                          event_store=pin_event_store)
    await restore_observe_pins(state, ctx, {"actor_run_id": "original", "observe_id": "obs"})
    assert state.extra["observe_capability_refs"] == set()
    assert cache.references("t")[(current.provider, current.id)] == pin_reference(current)
    provider.old_roster = False
    assert await cache.revalidate_pins("a", "t", ctx.provider_ctx, owners={provider.name: provider}) == [current]


@pytest.mark.parametrize("snapshot_field, atomic", [
    ("capability_pins", False), ("capability_pins", True), ("task_pins", False), (None, False),
])
async def test_observe_restores_original_prepare_and_pin_receipts_without_recall(snapshot_field, atomic, pin_event_store):
    from unittest.mock import AsyncMock
    from ctx_weft.core.capabilities.cache import pin_reference
    from ctx_weft.core.capabilities.recovery import restore_observe_pins
    from ctx_weft.core.utils.clock import now_utc
    from ctx_weft.protocols import MemoryAddress, ProviderContext
    from ctx_weft.protocols.capability import CapabilityProvider, CapabilityProviderInfo
    from ctx_weft.protocols.events import Event, EventOrigin, EventType
    from tests._event_helpers import append_one

    stale, actor, observer, pinned, later, own, actor_extension = [
        _tool(f"mcp:p:{name}", purposes=["act"] if name in {"actor", "pinned"} else ["observe"])
        for name in ("stale", "actor", "observer", "pinned", "later", "own", "actor-extension")]

    class Provider(CapabilityProvider):
        name = "mcp:p"

        async def list(self, ctx):
            return [stale, actor, observer, pinned, later, own, actor_extension]

        async def describe(self, ctx):
            return CapabilityProviderInfo(name=self.name)

    provider = Provider()
    provider.retrieve = AsyncMock(side_effect=AssertionError("Observe must not retrieve"))
    provider.get = AsyncMock(wraps=provider.get)
    store = pin_event_store
    def group(*caps):
        return {"atomic": False, "capabilities": [pin_reference(c) for c in caps]}

    legacy = snapshot_field is None
    latest = ({snapshot_field: [{**group(actor, observer), "atomic": atomic}], "pin_snapshot_position": 1}
              if snapshot_field else {})
    observe_run = "actor" if legacy else "observe-run"
    events = [
        ("actor", EventType.PREPARE_COMPLETED, EventOrigin.LOOP_PREPARE, {"capability_pins": [group(stale)]}),
        ("actor", EventType.CAPABILITY_PINNED, EventOrigin.LOOP_CAPABILITY_GATEWAY, group(pinned)),
        ("actor", EventType.PREPARE_COMPLETED, EventOrigin.LOOP_PREPARE, {} if legacy else latest),
        ("actor", EventType.LLM_PROMPT_SENT, EventOrigin.LOOP_ACT,
         {"capabilities": [pin_reference(actor), pin_reference(observer), pin_reference(pinned)]} if legacy
         else {"tools": [pin_reference(actor)]}),
        ("actor", EventType.CAPABILITY_PINNED, EventOrigin.LOOP_CAPABILITY_GATEWAY, group(actor_extension)),
        ("actor", EventType.OBSERVE_REQUESTED, EventOrigin.LOOP_ACT,
         {"observe_id": "obs", "task_id": "t", "actor_run_id": "actor"}),
        ("later-actor", EventType.PREPARE_COMPLETED, EventOrigin.LOOP_PREPARE, {"capability_pins": [group(later)]}),
        ("later-actor", EventType.CAPABILITY_PINNED, EventOrigin.LOOP_CAPABILITY_GATEWAY, group(later)),
        (observe_run, EventType.OBSERVE_STARTED, EventOrigin.LOOP_BACKGROUND_OBSERVE, {"observe_id": "obs"}),
        (observe_run, EventType.CAPABILITY_PINNED, EventOrigin.LOOP_CAPABILITY_GATEWAY,
         group(own) if legacy else {**group(own), "observe_id": "obs"}),
    ]
    for seq, (run_id, kind, origin, payload) in enumerate(events, 1):
        await append_one(store, Event(id=f"e-{seq}", run_id=run_id, sequence=seq, timestamp=now_utc(),
                                     session_id="s", task_id="t", agent_id="a", origin=origin,
                                     type=kind, payload=payload))
    state = SimpleNamespace(agent=SimpleNamespace(id="a"), task=SimpleNamespace(id="t", status="FINISHED"),
                            scope=MemoryAddress(session_id="s", task_id="t", agent_id="a"),
                            extra={"template": SimpleNamespace(capability_refs=[]), "observe_request_position": 6})
    cache = CapabilityCache()
    ctx = SimpleNamespace(capability_cache=cache, capability_providers=[provider],
                          provider_ctx=ProviderContext(session_id="s", task_id="t", agent_id="a"),
                          event_store=store)
    await restore_observe_pins(state, ctx, {"actor_run_id": "actor", "observe_id": "obs"})
    assert provider.retrieve.await_count == 0
    expected_requests = {observer.id, own.id}
    if legacy:
        expected_requests.update({actor.id, pinned.id})
    if atomic:
        expected_requests.add(actor.id)
    assert set(provider.get.await_args.args[0]) == expected_requests
    assert state.extra["observe_capability_refs"] == {pin_identity(c) for c in (observer, own)}
    assert set(t.name for t in build_llm_tools(cache.available("a", "t"), "observe")) == {
        observer.qualified_name, own.qualified_name}
    assert len(cache.available("a", "t")) == 2 + int(atomic)
    cache.clear_pins("t")
    assert cache.available("a", "t") == []


@pytest.mark.parametrize("restarted", [False, True])
async def test_legacy_observe_restores_its_own_prompt_only(pin_event_store, restarted):
    from unittest.mock import AsyncMock
    from ctx_weft.core.capabilities.recovery import restore_observe_pins
    from ctx_weft.core.utils.clock import now_utc
    from ctx_weft.protocols import MemoryAddress, ProviderContext
    from ctx_weft.protocols.events import Event, EventOrigin, EventType
    from tests._event_helpers import append_one

    old, own, unrelated = [_tool(f"mcp:p:{name}", purposes=["observe"])
                          for name in ("old", "own", "unrelated")]
    provider = SimpleNamespace(name="mcp:p", list=AsyncMock(side_effect=AssertionError("Unexpected listing")),
                               retrieve=AsyncMock(side_effect=AssertionError("Unexpected retrieve")),
                               get=AsyncMock(side_effect=lambda ids, ctx: [
                                   cap for cap in (old, own, unrelated) if cap.id in ids]))
    def prompt(cap, **extra):
        return {"purpose": "observe", "tools": [{"provider": cap.provider, "id": cap.id}], **extra}

    events = [
        ("actor", EventType.PREPARE_COMPLETED, EventOrigin.LOOP_PREPARE, {"estimated_tokens": 20}),
        ("actor", EventType.LLM_PROMPT_SENT, EventOrigin.LOOP_ACT, {"tools": []}),
        ("actor", EventType.OBSERVE_STARTED, EventOrigin.LOOP_OBSERVE, {"observe_id": "obs"}),
        ("actor", EventType.LLM_PROMPT_SENT, EventOrigin.LOOP_OBSERVE, prompt(old if restarted else own)),
        ("actor", EventType.OBSERVE_STARTED, EventOrigin.LOOP_OBSERVE, {"observe_id": "other"}),
        ("actor", EventType.LLM_PROMPT_SENT, EventOrigin.LOOP_OBSERVE, prompt(unrelated)),
    ]
    if restarted:
        events.append(("restarted", EventType.LLM_PROMPT_SENT, EventOrigin.LOOP_BACKGROUND_OBSERVE,
                       prompt(own, observe_id="obs")))
    for seq, (run, kind, origin, payload) in enumerate(events, 1):
        await append_one(pin_event_store, Event(id=f"legacy-obs-{seq}", run_id=run, sequence=seq,
                         timestamp=now_utc(), session_id="s", task_id="t", agent_id="a", origin=origin,
                         type=kind, payload=payload))
    cache = CapabilityCache()
    state = SimpleNamespace(agent=SimpleNamespace(id="a"), task=SimpleNamespace(id="t", status="FINISHED"),
                            scope=MemoryAddress(session_id="s", task_id="t", agent_id="a"),
                            extra={"observe_request_position": 2})
    pctx = ProviderContext(session_id="s", task_id="t", agent_id="a")
    ctx = SimpleNamespace(capability_cache=cache, capability_providers=[provider],
                          provider_ctx=pctx, event_store=pin_event_store)
    await restore_observe_pins(state, ctx, {"actor_run_id": "actor", "observe_id": "obs"})

    provider.get.assert_awaited_once_with([own.id], pctx)
    provider.list.assert_not_awaited()
    provider.retrieve.assert_not_awaited()
    assert state.extra["observe_capability_refs"] == {pin_identity(own)}
    assert cache.available("a", "t") == [own]


@pytest.mark.parametrize("mode", ["legacy_no_prompt", "legacy_actor_prompt", "legacy_pins", "prepared"])
async def test_observe_loads_intrinsic_controls_from_prepare_or_legacy_registration(pin_event_store, mode):
    from unittest.mock import AsyncMock
    from ctx_weft.core.capabilities.cache import pin_reference
    from ctx_weft.core.capabilities.control_tools import ControlCapabilityProvider, REPORT_OBSERVATION_NAME
    from ctx_weft.core.capabilities.recovery import restore_observe_pins
    from ctx_weft.core.utils.clock import now_utc
    from ctx_weft.protocols import MemoryAddress, ProviderContext
    from ctx_weft.protocols.events import Event, EventOrigin, EventType
    from tests._event_helpers import append_one

    store = pin_event_store
    control = ControlCapabilityProvider()
    pctx = ProviderContext(session_id="s", task_id="t", agent_id="a")
    prepared = {"estimated_tokens": 20, "assembled_token_count": 20}
    if mode == "prepared":
        prepared["capability_pins"] = [{"atomic": False, "capabilities": [pin_reference(cap)]}
                                       for cap in await control.list(pctx)]
    elif mode == "legacy_pins":
        prepared["capability_pins"] = []
    events = [(EventType.PREPARE_COMPLETED, EventOrigin.LOOP_PREPARE, prepared)]
    if mode == "legacy_actor_prompt":
        events.append((EventType.LLM_PROMPT_SENT, EventOrigin.LOOP_ACT, {"tools": []}))
    for seq, (kind, origin, payload) in enumerate(events, 1):
        await append_one(store, Event(id=f"legacy-{seq}", run_id="actor", sequence=seq,
                                     timestamp=now_utc(), session_id="s", task_id="t",
                                     agent_id="a", origin=origin, type=kind, payload=payload))

    control.list = AsyncMock(wraps=control.list)
    control.get = AsyncMock(wraps=control.get)
    control.retrieve = AsyncMock(side_effect=AssertionError("Observe must not retrieve"))
    business = SimpleNamespace(name="business", list=AsyncMock(side_effect=AssertionError("Unexpected listing")),
                               get=AsyncMock(side_effect=AssertionError("Unexpected get")),
                               retrieve=AsyncMock(side_effect=AssertionError("Unexpected retrieve")))
    state = SimpleNamespace(agent=SimpleNamespace(id="a"), task=SimpleNamespace(id="t", status="FINISHED"),
                            scope=MemoryAddress(session_id="s", task_id="t", agent_id="a"),
                            extra={"observe_request_position": len(events)})
    cache = CapabilityCache()
    ctx = SimpleNamespace(capability_cache=cache, capability_providers=[control, business],
                          provider_ctx=pctx,
                          event_store=store)

    await restore_observe_pins(state, ctx, {"actor_run_id": "actor", "observe_id": "obs"})

    if mode == "prepared":
        control.get.assert_awaited_once_with(["control:report_observation"], pctx)
    else:
        control.get.assert_not_awaited()
    control.list.assert_awaited_once_with(pctx)
    control.retrieve.assert_not_awaited()
    business.list.assert_not_awaited()
    business.get.assert_not_awaited()
    business.retrieve.assert_not_awaited()
    assert state.extra["observe_capability_refs"] == {pin_identity(cap) for cap in cache.available("a", "t") if cap.id == "control:report_observation"}
    assert [tool.name for tool in build_llm_tools(cache.available("a", "t"), "observe")] == [
        REPORT_OBSERVATION_NAME]
    expected_pins = (prepared["capability_pins"] if mode == "prepared" else
                     [{"atomic": False, "capabilities": [pin_reference(cache.available("a", "t")[0])]}])
    assert cache.pin_snapshot("a", "t") == expected_pins
    cache.clear_pins("t")
    assert cache.available("a", "t") == []


async def test_terminal_observe_can_pin_only_while_run_is_registered():
    import asyncio
    from ctx_weft.core.events.commit_gate import CommitGate
    from ctx_weft.core.loop.capability_gateway import CapabilityGateway
    from ctx_weft.core.loop.driver import ExecutionRegistry
    from ctx_weft.protocols.events import EventOrigin
    from ctx_weft.providers.events import InMemoryEventStore, InProcessEventBus

    cache = CapabilityCache()
    registry = ExecutionRegistry()
    bus = InProcessEventBus()
    bus.attach_commit_gate(CommitGate(InMemoryEventStore()))
    gateway = CapabilityGateway(capability_cache=cache, capability_providers=[], memory=None,
                                event_bus=bus, execution_registry=registry)
    owner = SimpleNamespace(id="t", status="FINISHED")
    state = SimpleNamespace(task=owner, agent=SimpleNamespace(id="a"),
                            session=SimpleNamespace(id="s", tenant_id="default"),
                            run_id="obs-run", sequence_counter=0, origin=EventOrigin.LOOP_BACKGROUND_OBSERVE,
                            extra={"observe_id": "obs", "observe_capability_refs": set()})
    cap = _tool("mcp:p:observe", purposes=["observe"])
    done = asyncio.Event()
    running = asyncio.create_task(done.wait())
    registry.register(state.run_id, owner.id, "observe", running, agent_id="a", observe_id="obs",
                      on_complete=lambda: registry.clear_terminal_pins(cache, owner))
    try:
        assert await gateway._commit_pins(state, "inv", None, [cap], atomic=False) == [cap.id]
        registry.clear_terminal_pins(cache, owner)
        assert cache.available("a", "t") == [cap]
    finally:
        done.set()
        await running
    assert cache.available("a", "t") == []
    assert await gateway._commit_pins(state, "after", None, [cap], atomic=False) == []


# ── 渲染层纯函数 ───────────────────────────────────────────────────────────────


def test_build_llm_tools_filters_by_purpose_and_kind() -> None:
    caps = [
        _tool("mcp:a:act_only", purposes=["act"]),
        _tool("mcp:a:observe_only", purposes=["observe"]),
        SkillCapability(provider="local_skill", id="local_skill:pdf", name="pdf", description="d", purposes=["act"]),
    ]
    names = [t.name for t in build_llm_tools(caps, "act")]
    assert names == ["mcp__a__act_only"]           # skill 不进工具面，observe 专属被 purpose 挡掉

    assert [t.name for t in build_llm_tools(caps, "observe")] == ["mcp__a__observe_only"]

    tool = build_llm_tools(caps, "act")[0]
    assert tool.description == "desc of mcp:a:act_only"
    assert tool.input_schema == {"type": "object"}


# ── gateway：pin 事件不终止流 ─────────────────────────────────────────────────


async def test_gateway_pin_event_pins_and_keeps_consuming() -> None:
    """与 needs_human 相反：pin 不是流的终点，其后的 result 照常被收集。"""
    import asyncio
    from ctx_weft.core.loop.capability_gateway import CapabilityGateway
    from ctx_weft.core.events.commit_gate import CommitGate
    from ctx_weft.protocols.events import EventType
    from ctx_weft.providers.events import InProcessEventBus, InMemoryEventStore
    store = InMemoryEventStore()
    bus = InProcessEventBus()
    bus.attach_commit_gate(CommitGate(store))
    cache = CapabilityCache()
    gateway = CapabilityGateway(
        capability_cache=cache,
        capability_providers=[],
        memory=None,
        event_bus=bus,
    )
    state = SimpleNamespace(agent=SimpleNamespace(id="agt_1"), task=SimpleNamespace(id="tsk_1"),
                            session=SimpleNamespace(id="s", tenant_id="default"),
                            run_id="run", sequence_counter=0)

    async def subscriber(event):
        async with cache.publication_lock("tsk_1"):
            assert cache.get_by_qualified_name("agt_1", "mcp__b__pinned", "tsk_1") is not None
    bus.subscribe(EventType.CAPABILITY_PINNED, subscriber, provisional=True, required=True)

    async def _events():
        pin = CapabilityEvent(kind="pin", payload={"capabilities": [_tool("mcp:b:pinned")]})
        yield pin
        assert pin.payload["accepted_ids"] == ["mcp:b:pinned"]
        assert await store.read_last_of_type("s", EventType.CAPABILITY_PINNED) is not None
        yield CapabilityEvent(kind="result", payload={"content": "done"})

    streamed = await asyncio.wait_for(gateway._stream_events(_events(), state, "inv_1"), timeout=5)

    assert streamed.texts == ["done"]        # pin 之后的事件仍被消费
    assert streamed.parts == []
    assert streamed.is_error is False
    assert streamed.needs_human_ask is None
    assert cache.get_by_qualified_name("agt_1", "mcp__b__pinned", "tsk_1").id == "mcp:b:pinned"
    event = (await store.read_last_of_type("s", EventType.CAPABILITY_PINNED)).event
    assert event.type == EventType.CAPABILITY_PINNED
    assert event.payload["capabilities"][0]["id"] == "mcp:b:pinned"


async def test_gateway_failed_pin_commit_does_not_acknowledge_or_apply():
    from ctx_weft.core.loop.capability_gateway import CapabilityGateway
    from ctx_weft.protocols.events import PersistenceUnavailableError
    from unittest.mock import AsyncMock

    cache = CapabilityCache()
    bus = SimpleNamespace(emit_batch=AsyncMock(side_effect=PersistenceUnavailableError("unavailable")))
    gateway = CapabilityGateway(capability_cache=cache, capability_providers=[], memory=None, event_bus=bus)
    state = SimpleNamespace(agent=SimpleNamespace(id="a"), task=SimpleNamespace(id="t"),
                            session=SimpleNamespace(id="s", tenant_id="default"),
                            run_id="run", sequence_counter=0)
    pin = CapabilityEvent(kind="pin", payload={"capabilities": [_tool("mcp:b:pinned")]})

    async def events():
        yield pin

    with pytest.raises(PersistenceUnavailableError):
        await gateway._stream_events(events(), state, "inv_1")
    assert "accepted_ids" not in pin.payload
    assert cache.available("a", "t") == []


@pytest.mark.parametrize("failure", ["rollback", "lost_receipt", "terminal_after_commit"])
async def test_gateway_sql_pin_commit_recovery_is_atomic(tmp_path, monkeypatch, failure):
    from sqlalchemy import text
    from ctx_weft.core.events.commit_gate import CommitGate
    from ctx_weft.core.loop.capability_gateway import CapabilityGateway
    from ctx_weft.protocols.events import EventType, PersistenceUnavailableError, TransientPersistenceError
    from ctx_weft.providers.events import InProcessEventBus
    from ctx_weft.providers.events.store.sql import open_sqlite_event_store

    async with open_sqlite_event_store(tmp_path / "pins.sqlite") as store:
        bus = InProcessEventBus()
        bus.attach_commit_gate(CommitGate(store))
        cache = CapabilityCache()
        gateway = CapabilityGateway(capability_cache=cache, capability_providers=[], memory=None, event_bus=bus)
        state = SimpleNamespace(agent=SimpleNamespace(id="a"), task=SimpleNamespace(id="t", status="ACTIVE"),
                                session=SimpleNamespace(id="s", tenant_id="default"),
                                run_id="run", sequence_counter=0)
        pin = CapabilityEvent(kind="pin", payload={"capabilities": [_tool("mcp:b:pinned")]})
        if failure == "rollback":
            async with store._factory() as db, db.begin():
                await db.execute(text(
                    "CREATE TRIGGER reject_pin BEFORE INSERT ON events "
                    "WHEN NEW.type = 'CapabilityPinned' BEGIN SELECT RAISE(ABORT, 'reject pin'); END"))
        else:
            append = store.append_batch
            lost = True

            async def lose_receipt(*args, **kwargs):
                nonlocal lost
                receipt = await append(*args, **kwargs)
                if lost:
                    lost = False
                    raise TransientPersistenceError("commit receipt lost")
                return receipt

            monkeypatch.setattr(store, "append_batch", lose_receipt)

        async def events():
            yield pin
            pytest.fail("unconfirmed pin must not resume the provider")

        with pytest.raises(PersistenceUnavailableError):
            await gateway._stream_events(events(), state, "inv_1")
        assert "accepted_ids" not in pin.payload
        assert cache.available("a", "t") == []

        before = 0 if failure == "rollback" else 1
        assert await store.committed_head("s") == before
        assert len(await store.read_range("s")) == before
        async with store._factory() as db, db.begin():
            assert await db.scalar(text("SELECT count(*) FROM event_batches")) == before
            if failure == "rollback":
                await db.execute(text("DROP TRIGGER reject_pin"))
        if failure == "terminal_after_commit":
            state.task.status = "CANCELED"
            cache.clear_pins("t")

        await bus.confirm_pending_storage("s")
        await bus.confirm_pending_storage("s")
        rows = await store.read_range("s")
        assert await store.committed_head("s") == 1
        assert len(rows) == 1 and rows[0].event.type == EventType.CAPABILITY_PINNED
        async with store._factory() as db:
            assert await db.scalar(text("SELECT count(*) FROM event_batches")) == 1
        expected = [] if failure == "terminal_after_commit" else ["mcp:b:pinned"]
        assert [cap.id for cap in cache.available("a", "t")] == expected


async def test_prepare_cannot_change_pins_before_commit_receipt(tmp_path, monkeypatch):
    import asyncio
    from ctx_weft.core.events.commit_gate import CommitGate
    from ctx_weft.core.loop.capability_gateway import CapabilityGateway
    from tests.assembler_testkit import recall_task_capabilities
    from ctx_weft.protocols import MemoryAddress, ProviderContext
    from ctx_weft.protocols.capability import CapabilityProvider, CapabilityProviderInfo
    from ctx_weft.providers.events import InProcessEventBus
    from ctx_weft.providers.events.store.sql import open_sqlite_event_store

    pinned, recalled = _tool("mcp:p:pinned"), _tool("mcp:p:recalled")
    committed, release, retrieved = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Provider(CapabilityProvider):
        name = "mcp:p"

        async def list(self, ctx):
            return [pinned, recalled]

        async def retrieve(self, ctx):
            retrieved.set()
            return [recalled]

        async def describe(self, ctx):
            return CapabilityProviderInfo(name=self.name)

    async with open_sqlite_event_store(tmp_path / "pin-concurrency.sqlite") as store:
        append = store.append_batch

        async def pause_receipt(*args, **kwargs):
            receipt = await append(*args, **kwargs)
            committed.set()
            await release.wait()
            return receipt

        monkeypatch.setattr(store, "append_batch", pause_receipt)
        bus = InProcessEventBus()
        bus.attach_commit_gate(CommitGate(store))
        cache = CapabilityCache(max_pins=1)
        cache.mark_pins_restored("t")
        gateway = CapabilityGateway(capability_cache=cache, capability_providers=[], memory=None, event_bus=bus)
        state = SimpleNamespace(agent=SimpleNamespace(id="a"), task=SimpleNamespace(id="t", status="ACTIVE", settings=None),
                                session=SimpleNamespace(id="s", tenant_id="default"), run_id="run", sequence_counter=0,
                                scope=MemoryAddress(session_id="s", task_id="t", agent_id="a"),
                                extra={"template": SimpleNamespace(id="tpl", capability_refs=[])})
        ctx = SimpleNamespace(capability_cache=cache, capability_providers=[Provider()],
                              provider_ctx=ProviderContext(session_id="s", task_id="t", agent_id="a"),
                              event_store=store)
        pin = CapabilityEvent(kind="pin", payload={"capabilities": [pinned]})

        async def events():
            yield pin

        async with asyncio.TaskGroup() as group:
            group.create_task(gateway._stream_events(events(), state, "inv_1"))
            await committed.wait()
            try:
                preparation = group.create_task(recall_task_capabilities(state, ctx))
                await retrieved.wait()
                assert cache.available("a", "t") == []
                assert "accepted_ids" not in pin.payload
            finally:
                release.set()

        assert pin.payload["accepted_ids"] == [pinned.id]
        assert preparation.result() == [pinned]
        assert cache.available("a", "t") == [pinned]


# ── 回归：活工具面 == 改造前那条流水线的产物 ─────────────────────────────────

async def test_live_tool_surface_matches_pre_refactor_pipeline() -> None:
    """无 pin 时，cache 现算的工具面与改造前逐个元素相同——**顺序也相同**。

    改造的前提是「只换来源，不换内容」，而这条前提此前没有任何测试钉住：
    「不装 tools_fn 就是旧行为」测的是没装闭包那条路，可生产路径上闭包恒装。

    期望值取 `build_llm_tools(bound, "act")`：`bound` 就是 `CapabilitySource` 的返回值，
    也正是改造前喂给 CapabilitySource、经 metadata["llm_tool"] 汇成 tools 数组的那一份。
    两边同一个纯函数，差的只有输入的组装方式（一份直传、一份经 cache 的三个槽重组）——
    这正是要钉的东西：控制工具在前、其余在后的顺序不得因为换了来源而改变
    （tools 数组的 KV cache 前缀会跟着变）。
    """
    from ctx_weft.core.capabilities.control_tools import ControlCapabilityProvider
    from ctx_weft.core.capabilities.skill_executor import SkillExecutorCapabilityProvider
    from tests.assembler_testkit import recall_task_capabilities
    from ctx_weft.core.models.task import NormalTaskSettings
    from ctx_weft.protocols.capability import CapabilityProvider, CapabilityProviderInfo
    from ctx_weft.protocols.context import ProviderContext

    class _Control(ControlCapabilityProvider):
        async def list(self, ctx):
            return [
                _tool("control:finish_task", purposes=["act"]),
                _tool("control:report_observation", purposes=["observe"]),  # act 面看不到
            ]

    class _SkillExec(SkillExecutorCapabilityProvider):
        def __init__(self) -> None:  # 不需要 registry：本测试只用它的 list()
            pass

        async def list(self, ctx):
            return [_tool("skill_executor:load_skill", purposes=["act"])]

    class _Mcp(CapabilityProvider):
        name = "mcp:github"

        async def list(self, ctx):
            return [
                _tool("mcp:github:create_issue", purposes=["act"]),
                _tool("mcp:github:danger", purposes=["act"]),        # 模板 forbidden
                SkillCapability(provider="mcp:github", id="mcp:github:doc", name="doc", description="d"),  # 非 tool
            ]

        async def describe(self, ctx):
            return CapabilityProviderInfo(name=self.name)

    template = SimpleNamespace(
        id="tpl_1",
        capability_refs=[SimpleNamespace(capability_id="mcp:github:danger", mode="forbidden")],
    )
    state = SimpleNamespace(
        agent=SimpleNamespace(id="agt_1"),
        task=SimpleNamespace(id="tsk_1", settings=NormalTaskSettings(skill_name="pdf")),
        extra={"template": template},
    )
    cache = CapabilityCache()
    ctx = SimpleNamespace(
        capability_cache=cache,
        capability_providers=[_Control(), _SkillExec(), _Mcp()],
        provider_ctx=ProviderContext(session_id="s1", task_id="tsk_1", agent_id="agt_1", skill_name="pdf"),
    )

    bound = await recall_task_capabilities(state, ctx)
    assert {ref["id"] for group in cache.pin_snapshot(state.agent.id, state.task.id)
            for ref in group["capabilities"]} == {cap.id for cap in bound}
    assert cache.available(state.agent.id, "other-task") == []

    expected = build_llm_tools(bound, "act")
    assert [t.name for t in expected] == [
        "control__finish_task",            # 控制工具在前（builtin_caps）
        "skill_executor__load_skill",
        "mcp__github__create_issue",
    ]
    assert build_llm_tools(cache.available("agt_1", "tsk_1"), "act") == expected

    # pin 只**追加**在末尾，不打乱既有前缀（KV cache 前缀因此仍然复用）。
    cache.pin("agt_1", "tsk_1", [_tool("mcp:github:pinned")])
    live = build_llm_tools(cache.available("agt_1", "tsk_1"), "act")
    assert live[: len(expected)] == expected
    assert [t.name for t in live[len(expected):]] == ["mcp__github__pinned"]


# ── 模板 forbidden 对控制工具同样是硬边界 ──────────────────────────────────────


def _control_cache() -> CapabilityCache:
    cache = CapabilityCache()
    cache.set_forbidden("agt_root", set())
    cache.pin("agt_root", "tsk_1", [_tool("control:finish_task"), _tool("control:ask_user")])
    cache.set_forbidden("agt_sub", {"control:finish_task"})
    return cache


def test_forbidden_control_tool_is_off_the_sub_agents_tool_surface() -> None:
    cache = _control_cache()

    assert [c.id for c in cache.available("agt_sub", "tsk_1")] == ["control:ask_user"]
    assert {c.id for c in cache.available("agt_root", "tsk_1")} == {
        "control:finish_task", "control:ask_user"}


def test_forbidden_control_tool_is_not_dispatchable() -> None:
    """工具面里没有 ≠ 调不到：gateway 走 get_by_qualified_name，模型凭记忆硬调也得挡住。"""
    cache = _control_cache()

    assert cache.get_by_qualified_name("agt_sub", "control__finish_task", "tsk_1") is None
    assert all(cap.name != "finish_task" for cap in cache.available("agt_sub", "tsk_1"))
    assert cache.get_by_qualified_name("agt_root", "control__finish_task", "tsk_1") is not None


def test_forbidden_control_tool_stays_forbidden_after_cleanup() -> None:
    cache = _control_cache()
    assert [c.id for c in cache.available("agt_sub", "tsk_1")] == ["control:ask_user"]
    assert cache.get_by_qualified_name("agt_sub", "control__finish_task", "tsk_1") is None
    cache.clear_pins("tsk_1")
    assert cache.available("agt_root", "tsk_1") == []
