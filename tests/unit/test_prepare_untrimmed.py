
from tests.model_testkit import model_snapshot

"""Compact sees full inputs; only the sending gateway enforces the prompt budget."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from ctx_weft.core.assembler import ContextAssembler, ContextRequest
from ctx_weft.core.assembler.assembler import AssemblerDeps
from ctx_weft.core.assembler.sources.agent_recall import AgentRecallSource
from ctx_weft.core.loop.driver import LoopContext, LoopState, StepDriver
from ctx_weft.core.loop.llm_gateway import build_llm_request
from ctx_weft.core.loop.steps.compact import CompactStep
from ctx_weft.core.loop.steps.compact import _CompactResult as CompactionResult
from ctx_weft.core.loop.steps.compact import _LevelResult as LevelResult
from ctx_weft.core.loop.steps.prepare import PrepareStep
from ctx_weft.core.models.agent import Agent, LoopGuard
from ctx_weft.core.models.errors import ContextOverflowError
from ctx_weft.core.models.session import Session
from ctx_weft.core.models.task import Task
from ctx_weft.core.utils.estimate import estimate_assembled_tokens
from ctx_weft.protocols import MemoryAddress, MemoryEvent, MemoryKind, MemoryScope, ProviderContext
from ctx_weft.providers.memory.in_memory import InMemoryMemoryProvider


async def harness(*, current_is_large=False):
    memory = InMemoryMemoryProvider()
    scope = MemoryAddress(session_id="s", task_id="current", agent_id="a")
    provider_ctx = ProviderContext(session_id="s", task_id="current", agent_id="a")
    now = datetime(2026, 1, 1, tzinfo=UTC)
    for task_id, body in (("previous", "OLD_HISTORY " + "x" * 12000),
                          ("current", "CURRENT " + ("y" * 12000 if current_is_large else "hello"))):
        await memory.ingest(MemoryEvent(
            id=task_id, kind=MemoryKind.CONVERSATION_TURN, scope=MemoryScope.TASK,
            address=MemoryAddress(session_id="s", task_id=task_id, agent_id="a"),
            role="user", content=body, timestamp=now,
            metadata={"task_id": task_id}), provider_ctx)
        now += timedelta(seconds=1)
    session = Session(id="s", user_prompt="")
    task = Task(id="current", session_id="s", status="ACTIVE", title="Current task",
                user_prompt_in_memory=True)
    agent = Agent(id="a", session_id="s", template_id="none",
                  loop_guard=LoopGuard())
    state = LoopState(run_id="r", session=session, task=task, agent=agent, scope=scope,
                      resolved_model=model_snapshot(model="mock", account="", context_limit=6000, output_reserve=256))
    ctx = LoopContext(
        assembler=ContextAssembler([AgentRecallSource()], AssemblerDeps(memory, [], provider_ctx)),
        memory=memory, provider_ctx=provider_ctx, event_bus=NS(emit=AsyncMock()),
        llm=NS(tokenizer=NS(count=len), context_limit=6000))
    return state, ctx


async def assemble(state, ctx):
    return await ctx.assembler.assemble(ContextRequest(resolved_model=state.resolved_model,
        purpose="act", scope=state.scope, task=state.task, agent=state.agent,
        session=state.session, template=None, bound_capabilities=[]))


async def test_prepare_recalls_all_sources_and_providers_once_per_pass(monkeypatch):
    import asyncio
    from ctx_weft.core.assembler.sources.capability import CapabilitySource
    from ctx_weft.core.assembler.sources.knowledge import KnowledgeRetrievalSource
    from ctx_weft.core.capabilities.cache import CapabilityCache
    from ctx_weft.core.capabilities.control_tools import ControlCapabilityProvider
    from ctx_weft.core.capabilities.skill_executor import SkillExecutorCapabilityProvider
    from ctx_weft.protocols import KnowledgeDoc
    from ctx_weft.protocols.capability import CapabilityProvider, CapabilityProviderInfo, ToolCapability

    state, ctx = await harness()
    state.task.user_prompt = "Find previous reports"
    state.extra["template"] = None
    cache = ctx.capability_cache = CapabilityCache()
    controls = ControlCapabilityProvider()
    skill_executor = SkillExecutorCapabilityProvider(NS())
    arrived = []
    contexts = []
    barrier = asyncio.Barrier(6)

    async def meet(name, call_ctx, capability=False):
        arrived.append(name)
        if capability:
            contexts.append(call_ctx)
        await asyncio.wait_for(barrier.wait(), timeout=3)

    class Provider(CapabilityProvider):
        def __init__(self, name):
            self.name = name
            self.cap = ToolCapability(id=f"{name}:lookup", provider=name, name="lookup")
            self.calls = 0

        async def retrieve(self, call_ctx):
            self.calls += 1
            await meet(self.name, call_ctx, capability=True)
            return [self.cap] if self.calls == 1 else []

        async def list(self, call_ctx):
            return [self.cap]

        async def describe(self, call_ctx):
            return CapabilityProviderInfo(name=self.name)

    class Knowledge:
        def __init__(self, name):
            self.name = name

        async def retrieve(self, query, call_ctx):
            assert query.text == "Find previous reports"
            await meet(self.name, call_ctx)
            yield KnowledgeDoc(self.name, self.name, 1.0, self.name)

    def watch(provider):
        original = provider.retrieve

        async def retrieve(call_ctx):
            await meet(provider.name, call_ctx, capability=True)
            return await original(call_ctx)

        return AsyncMock(side_effect=retrieve)

    controls.retrieve = watch(controls)
    skill_executor.retrieve = watch(skill_executor)
    providers = [Provider("one"), Provider("two"), controls, skill_executor]
    ctx.assembler = ContextAssembler([CapabilitySource(), KnowledgeRetrievalSource(), AgentRecallSource()],
        AssemblerDeps(ctx.memory, [Knowledge("similar_tasks"), Knowledge("archive")], ctx.provider_ctx,
                      capability_cache=cache, capability_provider_index={p.name: p for p in providers}))
    monkeypatch.setattr(PrepareStep, "_should_compact", AsyncMock(return_value=False))

    step = PrepareStep()
    first = await step.execute(state, ctx)
    second = await step.execute(state, ctx)
    expected = {"one", "two", "control", "skill_executor", "similar_tasks", "archive"}
    assert set(arrived[:6]) == set(arrived[6:]) == expected
    assert len(arrived) == 12
    assert all(item is contexts[0] for item in contexts[:4])
    assert all(item is contexts[4] for item in contexts[4:])
    assert contexts[0] is not contexts[4]
    assert controls.retrieve.await_count == skill_executor.retrieve.await_count == 2
    assert {"one:lookup", "two:lookup"} <= {cap.id for cap in cache.available(state.agent.id, state.task.id)}
    assert not any(cap.provider == "skill_executor" for cap in cache.available(state.agent.id, state.task.id))
    for outcome in (first, second):
        assert outcome.next_step == "act"
        assert [doc["metadata"]["doc_id"] for doc in outcome.state_patch["prompt_inputs"].knowledge] == [
            "similar_tasks", "archive"]


@pytest.mark.parametrize("compact", [False, True])
async def test_prepare_completed_records_all_task_purposes(monkeypatch, compact):
    from ctx_weft.core.capabilities.cache import CapabilityCache, pin_reference
    from ctx_weft.protocols.capability import ToolCapability
    from ctx_weft.protocols.events import EventType
    from ctx_weft.providers.events import InMemoryEventStore

    state, ctx = await harness()
    ctx.capability_cache = CapabilityCache()
    ctx.event_store = InMemoryEventStore()
    actor = ToolCapability(id="p:act", name="act", provider="p", purposes=["act"])
    observer = ToolCapability(id="p:observe", name="observe", provider="p", purposes=["observe"])
    control = ToolCapability(id="control:report_observation", name="report_observation",
                             provider="control", purposes=["observe"])
    ctx.capability_cache.pin(state.agent.id, state.task.id, [control])
    ctx.capability_cache.pin(state.agent.id, state.task.id, [actor, observer], atomic=True)
    monkeypatch.setattr(PrepareStep, "_should_compact", AsyncMock(return_value=compact))
    monkeypatch.setattr("ctx_weft.core.loop.steps.prepare.commit_round", AsyncMock())
    outcome = await PrepareStep().execute(state, ctx)
    assert outcome.next_step == ("compact" if compact else "act")
    event = next(event for event in outcome.events if event.type == EventType.PREPARE_COMPLETED)
    assert event.payload["capability_pins"] == [
        {"atomic": False, "capabilities": [pin_reference(control)]},
        {"atomic": True, "capabilities": [pin_reference(actor), pin_reference(observer)]}]
    assert "task_pins" not in event.payload
    assert event.payload["pin_snapshot_position"] == 0


@pytest.mark.parametrize("baseline", [0, 100])
async def test_compact_estimates_history_that_sending_would_discard(monkeypatch, baseline):
    state, ctx = await harness()
    initial = await assemble(state, ctx)
    bounded = await ctx.assembler.compile(initial, token_counter=len)
    threshold = state.resolved_model.effective_input_limit * 0.8
    assert estimate_assembled_tokens(bounded, len) < threshold
    assert "OLD_HISTORY" not in str(bounded.messages)
    state.agent.loop_guard.context_tokens = baseline
    state.agent.loop_guard.context_message_count = 2
    compact = AsyncMock(side_effect=_noop_compaction)
    monkeypatch.setattr("ctx_weft.core.loop.steps.prepare.commit_round", AsyncMock())
    monkeypatch.setattr("ctx_weft.core.loop.steps.compact._run_compact", compact)

    outcome = await PrepareStep().execute(state, ctx)

    assert outcome.next_step == "compact"
    assert outcome.next_step_options["token_estimate"] > threshold
    driver = StepDriver({"prepare": PrepareStep(), "compact": CompactStep()})
    state, folded = await driver._execute_foreground("compact", state, ctx, options=outcome.next_step_options)
    state, outcome = await driver._execute_foreground("prepare", state, ctx, options=folded.next_step_options)
    compact.assert_awaited_once()
    assert compact.await_args.kwargs["token_estimate"] > threshold
    inputs = outcome.state_patch["prompt_inputs"]
    untrimmed = inputs._compiled_base[-1]
    assert untrimmed.token_budget == 0
    assert "OLD_HISTORY" in str(untrimmed.messages)
    assert untrimmed.token_count > state.resolved_model.context_limit
    request = await build_llm_request(ctx, state, inputs)
    assert inputs._compiled_base[-1].token_budget == 5744
    assert "OLD_HISTORY" not in str(request.messages)
    assert "CURRENT" in str(request.messages)
    assert request.messages != untrimmed.messages
    # Re-expanding a saved request still compiles with the normal window budget.
    restored = await ctx.assembler.compile(inputs.for_request([], request.tool_refs).to_payload())
    assert restored.system == request.system and restored.messages == request.messages


async def test_required_overflow_can_be_compacted_before_sending(monkeypatch):
    state, ctx = await harness(current_is_large=True)

    async def compact(state, ctx, *, token_estimate, target_tokens, **kwargs):
        assert token_estimate > state.resolved_model.context_limit
        await ctx.memory.fold(["current", "previous"], [MemoryEvent(
            id="summary", kind=MemoryKind.SUMMARY, scope=MemoryScope.TASK, address=state.scope,
            role="user", content="COMPACTED summary", timestamp=datetime.now(UTC),
            metadata={"task_id": state.task.id})], ctx.provider_ctx)
        return CompactionResult(token_estimate, 10, target_tokens, (LevelResult("collapse", "task", 2, token_estimate - 10),), "target")

    monkeypatch.setattr("ctx_weft.core.loop.steps.prepare.commit_round", AsyncMock())
    compact_mock = AsyncMock(side_effect=compact)
    monkeypatch.setattr("ctx_weft.core.loop.steps.compact._run_compact", compact_mock)

    outcome = await PrepareStep().execute(state, ctx)

    assert outcome.next_step == "compact"
    driver = StepDriver({"prepare": PrepareStep(), "compact": CompactStep()})
    state, folded = await driver._execute_foreground("compact", state, ctx, options=outcome.next_step_options)
    state, outcome = await driver._execute_foreground("prepare", state, ctx, options=folded.next_step_options)
    compact_mock.assert_awaited_once()
    request = await build_llm_request(ctx, state, outcome.state_patch["prompt_inputs"])
    assert "COMPACTED summary" in str(request.messages)
    assert "OLD_HISTORY" not in str(request.messages)


async def test_untrimmed_cache_cannot_bypass_required_overflow_at_gateway():
    state, ctx = await harness(current_is_large=True)
    inputs = await assemble(state, ctx)
    untrimmed = await ctx.assembler.compile(inputs, token_counter=len, trim=False, reuse=True)
    assert untrimmed.token_count > state.resolved_model.context_limit
    with pytest.raises(ContextOverflowError):
        await build_llm_request(ctx, state, inputs)
    ctx.event_bus.emit.assert_not_awaited()


async def test_compiling_for_estimation_and_sending_reads_records_once():
    state, ctx = await harness()
    inputs = await assemble(state, ctx)
    ctx.memory.read_records = AsyncMock(wraps=ctx.memory.read_records)
    await ctx.assembler.compile(inputs, token_counter=len, trim=False, reuse=True)
    first = await build_llm_request(ctx, state, inputs)
    second = await build_llm_request(ctx, state, inputs)
    assert first.messages == second.messages
    ctx.memory.read_records.assert_awaited_once()


async def test_cached_compilation_tracks_the_numeric_budget():
    state, ctx = await harness()
    inputs = await assemble(state, ctx)
    unbounded = await ctx.assembler.compile(inputs, token_counter=len, trim=False, reuse=True)
    assert unbounded.token_budget == 0
    assert "OLD_HISTORY" in str(unbounded.messages)

    bounded = await ctx.assembler.compile(inputs, token_counter=len, reuse=True)
    assert bounded.token_budget == 5744
    assert bounded is not unbounded
    assert "OLD_HISTORY" not in str(bounded.messages)
    # The same numeric budget shares the compiled result.
    assert await ctx.assembler.compile(inputs, token_counter=len, reuse=True) is bounded

    inputs.context_limit = 20_000
    expanded = await ctx.assembler.compile(inputs, token_counter=len, reuse=True)
    assert expanded.token_budget == 19_744
    assert expanded is not bounded
    assert "OLD_HISTORY" in str(expanded.messages)


async def test_exhausted_context_budget_cannot_reuse_unbounded_cache():
    state, ctx = await harness()
    inputs = await assemble(state, ctx)
    inputs.reserved_output_tokens = inputs.context_limit
    unbounded = await ctx.assembler.compile(inputs, token_counter=len, trim=False, reuse=True)
    assert unbounded.token_budget == 0
    with pytest.raises(ContextOverflowError) as exc:
        await ctx.assembler.compile(inputs, token_counter=len, reuse=True)
    assert exc.value.effective_limit == 0


async def test_tighter_budget_can_reuse_bounded_result_that_still_fits():
    state, ctx = await harness()
    inputs = await assemble(state, ctx)
    bounded = await ctx.assembler.compile(inputs, token_counter=len, reuse=True)
    assert "OLD_HISTORY" not in str(bounded.messages)
    assert bounded.token_budget == 5744
    inputs.context_limit = bounded.token_count + inputs.reserved_output_tokens
    assert inputs.context_limit < 6000
    assert await ctx.assembler.compile(inputs, token_counter=len, reuse=True) is bounded
    # Preserve the actual compilation budget, even when reused under a tighter one.
    assert bounded.token_budget == 5744


async def test_untrimmed_compilation_restores_discarded_history():
    state, ctx = await harness()
    inputs = await assemble(state, ctx)
    bounded = await ctx.assembler.compile(inputs, token_counter=len, reuse=True)
    assert "OLD_HISTORY" not in str(bounded.messages)
    complete = await ctx.assembler.compile(inputs, token_counter=len, trim=False, reuse=True)
    assert complete is not bounded
    assert complete.token_budget == 0
    assert "OLD_HISTORY" in str(complete.messages)


async def _noop_compaction(state, ctx, *, token_estimate, target_tokens, **kwargs):
    return CompactionResult(token_estimate, token_estimate, target_tokens)
