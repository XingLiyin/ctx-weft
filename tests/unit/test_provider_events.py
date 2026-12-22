"""Exercise real provider entry points and the standard event commit path."""
import asyncio
from dataclasses import asdict
from types import SimpleNamespace as NS

import pytest

from ctx_weft.core.assembler.assembler import AssemblerDeps, ContextAssembler
from ctx_weft.core.assembler.sources.knowledge import KnowledgeRetrievalSource
from ctx_weft.core.assembler.sources.long_memory import SemanticRecallSource
from ctx_weft.core.capabilities.cache import CapabilityCache
from ctx_weft.core.events.commit_gate import CommitGate
from ctx_weft.core.events.provider_emitter import bind_provider_events, provider_call
from ctx_weft.core.loop.capability_gateway import CapabilityGateway
from ctx_weft.core.loop.driver import StepDriver, StepOutcome
from tests.assembler_testkit import recall_task_capabilities
from ctx_weft.core.utils.event import new_event
from ctx_weft.protocols import CapabilityEvent, EventType, KnowledgeDoc, ProviderContext
from ctx_weft.protocols.events import EventOrigin, PersistenceUnavailableError
from ctx_weft.providers.events import InMemoryEventStore, InProcessEventBus
from ctx_weft.providers.events.store.sql import open_sqlite_event_store
from ctx_weft.providers.memory.in_memory import InMemoryMemoryProvider
from tests.integration.test_session_lifecycle_forget_rebuild import _make_runtime, _run_one_round
from tests.unit.test_assembled_prompt_live_tools import _req
from tests.unit.test_gateway_qualified import _Echo, _state_ctx


def collect(events):
    async def receive(event):
        events.append(event)
    return receive


async def test_injected_factory_and_nested_calls_without_loop_or_assembler():
    root = ProviderContext("session")
    bus = InProcessEventBus()
    built, sent = [], []
    bus.subscribe(EventType.PROVIDER_EVENT, collect(sent))

    def create_event(payload):
        event = new_event(EventType.PROVIDER_EVENT, session_id=root.session_id,
                          tenant_id=root.tenant_id, origin="factory", payload=payload)
        built.append(event)
        return event

    with bind_provider_events(root, bus, create_event) as bound:
        await bound.emit_event("outside_call", {})
        with provider_call(bound, NS(name="outer")):
            await root.emit_event("unbound", {})
            with provider_call(bound, NS(name="inner")):
                await bound.emit_event("match", {"ids": [1]})
                assert len(sent) == len(built) == 1
                assert sent[0] is built[0]
            await bound.emit_event("done", {})
    with provider_call(bound, NS(name="late")):
        await bound.emit_event("expired", {})

    assert sent == built
    assert [(e.payload["provider"], e.payload["name"]) for e in sent] == [
        ("inner", "match"), ("outer", "done")]


class Knowledge:
    name = "archive"

    async def retrieve(self, query, ctx):
        data = {"query": query.text, "hits": [{"id": "one"}]}
        await ctx.emit_event("example.search", data, version=2)
        data["hits"][0]["id"] = "changed"
        yield KnowledgeDoc("one", "first", 1.0, self.name)


def recall_driver(ctx, providers):
    ctx.capability_providers = providers

    async def execute(state, local):
        state.extra["template"] = NS(id="t", capability_refs=[])
        state.task.settings = None
        await recall_task_capabilities(state, local)
        return StepOutcome(None)

    return StepDriver({name: NS(name=name, execute=execute) for name in ("prepare", "reconcile")})


async def test_real_runtime_recall_query_and_cold_rebuild():
    rt = _make_runtime()
    rt.providers.register_knowledge(Knowledge())
    seen = []

    class Tool(_Echo):
        async def retrieve(self, ctx):
            await ctx.emit_event("example.match", {"ids": []})
            return []

    rt.providers.register_capability(Tool())
    rt.event_bus.subscribe(EventType.PROVIDER_EVENT, collect(seen))
    try:
        sid, aid, tid = await _run_one_round(rt)
        rows = await rt.event_store.read_range(sid, related_task_id=tid)
        start = next(r.event for r in rows if r.event.type == EventType.STEP_STARTED
                     and r.event.payload["step_name"] == "prepare")
        events = [e for e in seen if e.causation_id == start.id]
        assert [e.payload["provider"] for e in events] == ["mcp:a", "archive"]
        assert events[0].payload == {"provider": "mcp:a", "name": "example.match",
                                     "data": {"ids": []}, "version": 1}
        assert events[1].payload == {"provider": "archive", "name": "example.search",
                                     "data": {"query": "hi", "hits": [{"id": "one"}]}, "version": 2}
        assert start.sequence < events[0].sequence < events[1].sequence
        for e in events:
            assert (e.session_id, e.agent_id, e.task_id, e.run_id, e.tenant_id) == (
                sid, aid, tid, start.run_id, start.tenant_id)
            assert e.origin == EventOrigin.LOOP_PREPARE
        hot = (await rt.get_session(sid)).data.state
        assert rt.forget_session(sid)
        await rt.rebuild_session(sid)
        assert (await rt.get_session(sid)).data.state == hot
        stored = await rt.event_store.read_range(
            sid, related_task_id=tid, include_types=(EventType.PROVIDER_EVENT,),
            payload_equals=(("name",), "example.search"))
        assert [r.event.id for r in stored] == [
            e.id for e in seen if e.payload["name"] == "example.search"]
    finally:
        await rt.close()


@pytest.mark.parametrize("commit", [True, False])
async def test_round_gate_and_snapshot(tmp_path, commit):
    _, state, ctx = _state_ctx()
    bus = ctx.event_bus
    provisional, confirmed = [], []
    bus.subscribe(EventType.PROVIDER_EVENT, collect(provisional), provisional=True)
    bus.subscribe(EventType.PROVIDER_EVENT, collect(confirmed))
    bus.begin_provisional(state.task.id)

    class Tool(_Echo):
        async def retrieve(self, ctx):
            data = {"nested": [1]}
            await ctx.emit_event("TaskFinished", data)
            data["nested"].append(2)
            return []

    async with open_sqlite_event_store(tmp_path / "events.sqlite") as store:
        bus.attach_commit_gate(CommitGate(store))
        await recall_driver(ctx, [Tool()]).execute("prepare", state, ctx)
        assert len(provisional) == 1 and not confirmed
        assert not await store.read_range("s1")
        if not commit:
            bus.discard_provisional(state.task.id)
            assert not confirmed and not await store.read_range("s1")
            return
        await bus.commit_provisional(state.task.id)
        assert confirmed == provisional
        rows = await store.read_range("s1", related_task_id=state.task.id,
                                      include_types=(EventType.PROVIDER_EVENT,),
                                      payload_equals=(("name",), "TaskFinished"))
        assert [r.event for r in rows] == confirmed
        assert confirmed[0].payload["data"] == {"nested": [1]}
        assert not await store.read_range("s1", include_types=(EventType.TASK_FINISHED,))


async def test_provider_events_preserve_llm_request_ids_and_finalize_order():
    class Tool(_Echo):
        async def retrieve(self, ctx):
            return await self.list(ctx)

        async def list(self, ctx):
            await ctx.emit_event("listed", {})
            return await super().list(ctx)

    class Memory(InMemoryMemoryProvider):
        async def ingest(self, event, ctx):
            await ctx.emit_event("ingesting", {})
            return await super().ingest(event, ctx)

    rt = _make_runtime()
    rt.providers.register_capability(Tool())
    rt.providers.register_memory(Memory())
    try:
        sid, _, _ = await _run_one_round(rt)
        events = [row.event for row in await rt.event_store.read_range(sid)]
        listed = [e for e in events if e.type == EventType.PROVIDER_EVENT and e.payload["name"] == "listed"]
        assert listed and all(e.origin == EventOrigin.LOOP_PREPARE for e in listed)
        published = next(e for e in events if e.type == EventType.BLACKBOARD_PUBLISHED)
        assert any(e.type == EventType.PROVIDER_EVENT and e.payload["name"] == "ingesting"
                   and e.run_id == published.run_id and e.origin == published.origin for e in events)
        started = {e.payload["request_id"] for e in events if e.type == EventType.LLM_REQUEST_STARTED}
        finished = {e.payload["request_id"] for e in events if e.type == EventType.LLM_RESPONSE_FINISHED}
        assert started and started == finished
        for run in {e.run_id for e in events if e.run_id}:
            seq = [e.sequence for e in events if e.run_id == run]
            assert seq == sorted(set(seq))
    finally:
        await rt.close()


async def test_cancellation_expires_sender_without_confirming_the_round():
    _, state, ctx = _state_ctx()
    bus = ctx.event_bus
    seen, captured = [], []
    entered = asyncio.Event()
    bus.subscribe(EventType.PROVIDER_EVENT, collect(seen), provisional=True)
    bus.begin_provisional(state.task.id)

    class Tool(_Echo):
        async def retrieve(self, ctx):
            captured.append(ctx.derive())
            await ctx.emit_event("started", {})
            entered.set()
            await asyncio.Future()

    task = asyncio.create_task(recall_driver(ctx, [Tool()]).execute("prepare", state, ctx))
    await asyncio.wait_for(entered.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    bus.discard_provisional(state.task.id)
    await captured[0].emit_event("expired", {})
    assert [e.payload["name"] for e in seen] == ["started"]


async def test_context_lifetime_validation_and_shared_recall():
    _, state, ctx = _state_ctx()
    seen, contexts, delayed = [], [], []
    release = asyncio.Event()
    ctx.event_bus.subscribe(None, collect(seen))
    await ProviderContext("offline").emit_event("outside", {})

    class Tool(_Echo):
        async def retrieve(self, ctx):
            contexts.append(ctx)
            assert "_event_emitter_ref" not in asdict(ctx)
            for key in ("session_id", "tenant_id", "agent_id", "task_id", "agent_template_id"):
                await ctx.derive(**{key: "other"}).emit_event("foreign", {})
            for name, data, version in [
                ("", {}, 1), ("a", [], 1), ("a", {}, True), ("a", {}, 0),
                ("a", {"x": float("nan")}, 1), ("a", {"a": [{2: "x"}]}, 1),
            ]:
                with pytest.raises((ValueError, TypeError)):
                    await ctx.emit_event(name, data, version=version)
            child = ctx.derive(invocation_id="call")
            await child.emit_event("ok", {})

            async def late():
                await release.wait()
                await child.emit_event("late", {})

            delayed.append(asyncio.create_task(late()))
            return []

    class Second(_Echo):
        name = "second"

        async def list(self, ctx):
            return []

        async def retrieve(self, ctx):
            contexts.append(ctx)
            release.set()
            await asyncio.gather(*delayed)
            await ctx.emit_event("ok", {})
            return []

    driver = recall_driver(ctx, [Tool(), Second()])
    await driver.execute("reconcile", state, ctx)
    assert contexts[0] is contexts[1]
    await contexts[0].emit_event("expired", {})
    assert [e.sequence for e in seen] == [1, 2, 3, 4]
    assert [e.payload["provider"] for e in seen[1:3]] == ["mcp:a", "second"]
    assert all(e.origin == EventOrigin.LOOP_RECONCILE for e in seen[1:3])
    ctx.provider_ctx.extra["prompt_diagnostic"] = True
    class Diagnostic(_Echo):
        async def retrieve(self, ctx):
            await ctx.emit_event("diagnostic", {})
            return []

    await recall_driver(ctx, [Diagnostic()]).execute("prepare", state, ctx)
    assert len(seen) == 6


async def test_gateway_emits_before_tool_result():
    memory, state, ctx = _state_ctx()
    seen = []
    ctx.event_bus.subscribe(None, collect(seen))

    class Tool(_Echo):
        async def invoke(self, capability, arguments, ctx):
            await ctx.emit_event("progress", {"call": ctx.invocation_id})
            assert seen[-1].type == EventType.PROVIDER_EVENT
            yield CapabilityEvent(kind="result", payload={"content": "ok"})

    tool = Tool()
    cache = CapabilityCache()
    cache.pin(state.agent.id, state.task.id, [tool._cap()])
    gateway = CapabilityGateway(capability_cache=cache, capability_providers=[tool],
                                memory=memory, event_bus=ctx.event_bus)

    async def execute(state, local):
        result = await gateway.invoke("mcp__a__search", {}, state, local)
        assert not result.is_error
        return StepOutcome(None)

    await StepDriver({"act": NS(name="act", execute=execute)}).execute("act", state, ctx)
    assert [e.type for e in seen] == [
        EventType.STEP_STARTED, EventType.CAPABILITY_INVOKED, EventType.PROVIDER_EVENT,
        EventType.CAPABILITY_FINISHED, EventType.STEP_COMPLETED]
    assert seen[2].origin == EventOrigin.LOOP_ACT
    assert seen[2].payload["data"]["call"] == seen[1].payload["invocation_id"]


async def test_parallel_sources_and_background_run_are_isolated():
    memory, state, ctx = _state_ctx()
    seen = []
    ctx.event_bus.subscribe(None, collect(seen))
    state.task.status = "ACTIVE"
    barrier = asyncio.Barrier(4)

    class ParallelKnowledge(Knowledge):
        async def retrieve(self, query, ctx):
            await barrier.wait()
            async for doc in super().retrieve(query, ctx):
                yield doc

    async def recall_semantic(*, ctx, **kwargs):
        await barrier.wait()
        await ctx.emit_event("semantic", {})
        return []

    memory.recall_semantic = recall_semantic
    ctx.assembler = ContextAssembler(
        [KnowledgeRetrievalSource(), SemanticRecallSource()],
        AssemblerDeps(memory, [ParallelKnowledge()], ctx.provider_ctx))

    async def execute(state, local):
        await local.assembler.assemble(_req("act"))
        return StepOutcome(None)

    driver = StepDriver({n: NS(name=n, execute=execute) for n in ("prepare", "observe")})
    async with asyncio.timeout(5):
        await asyncio.gather(driver.start("observe", state, ctx), driver.execute("prepare", state, ctx))
    assert ctx.assembler.deps.provider_ctx is ctx.provider_ctx
    for origin in (EventOrigin.LOOP_PREPARE, EventOrigin.LOOP_BACKGROUND_OBSERVE):
        rows = [e for e in seen if e.type == EventType.PROVIDER_EVENT and e.origin == origin]
        assert {e.payload["provider"] for e in rows} == {"archive", memory.name}
        assert [e.sequence for e in rows] == [2, 3]
        if origin == EventOrigin.LOOP_PREPARE:
            start = next(e for e in seen if e.type == EventType.STEP_STARTED)
            assert all(e.run_id == state.run_id and e.causation_id == start.id for e in rows)
        else:
            assert all(e.run_id != state.run_id and e.causation_id is None for e in rows)


@pytest.mark.parametrize("source", ["capability", "knowledge"])
async def test_failed_commit_survives_provider_fallback_and_task_group(source):
    class Store(InMemoryEventStore):
        failed = None

        async def append_batch(self, session_id, batch_id, events):
            if events[0].type == EventType.PROVIDER_EVENT and self.failed is None:
                self.failed = events[0]
                raise OSError("offline")
            return await super().append_batch(session_id, batch_id, events)

    class Tool(_Echo):
        async def retrieve(self, ctx):
            try:
                await ctx.emit_event("unavailable", {})
            except Exception:
                return []

    memory, state, ctx = _state_ctx()
    store = Store()
    ctx.event_bus.attach_commit_gate(CommitGate(store))
    seen = []
    ctx.event_bus.subscribe(None, collect(seen))
    if source == "capability":
        driver = recall_driver(ctx, [Tool()])
    else:
        ctx.assembler = ContextAssembler([KnowledgeRetrievalSource()],
                                         AssemblerDeps(memory, [Knowledge()], ctx.provider_ctx))

        async def execute(state, local):
            await local.assembler.assemble(_req("act"))
            return StepOutcome(None)

        driver = StepDriver({"prepare": NS(name="prepare", execute=execute)})
    with pytest.raises(PersistenceUnavailableError):
        await driver.execute("prepare", state, ctx)
    assert [e.type for e in seen] == [EventType.STEP_STARTED]
    await ctx.event_bus.confirm_pending_storage(state.session.id)
    assert seen[1:] == [store.failed]
    assert [r.event for r in await store.read_range("s1")] == seen
