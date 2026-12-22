"""Isolation, ownership, lifetime and tool pins of one resolved registration set."""
import asyncio
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest

from ctx_weft import ProviderRegistry
from ctx_weft.core.capabilities.cache import CapabilityCache
from ctx_weft.protocols import ProviderContext, ProviderSet, ToolRegistration
from tests.unit.test_gateway_qualified import _Echo
from tests.integration.test_session_lifecycle_forget_rebuild import _make_runtime, _run_one_round


def resolver(callback):
    return SimpleNamespace(resolve=callback)


async def test_concurrent_scopes_are_read_only_and_not_persisted():
    registry = ProviderRegistry()
    async def resolve(ctx):
        assert ctx.capability_providers == ()
        await asyncio.sleep(0)
        return ProviderSet((ToolRegistration(_Echo(), authorizer=ctx.session_id,
                                            tool_rerun_authorizers={"mcp:a:search": ctx.task_id}),))
    registry.register_resolver(resolver(resolve))
    with pytest.raises(ValueError):
        registry.register_resolver(resolver(resolve))
    contexts = [ProviderContext(k, task_id=k) for k in ("a", "b")]
    first, second = await asyncio.gather(*(registry.resolve(c) for c in contexts))
    assert first.by_name["mcp:a"] is not second.by_name["mcp:a"]
    assert first.authorizers["mcp:a"] == "a"
    assert second.rerun_authorizers["mcp:a:search"] == "b"
    assert not registry.get_capability_providers() and not registry.get_capability_authorizers()
    ctx = contexts[0]
    assert ctx.capability_providers is first.providers
    assert ctx.derive(invocation_id="1").capability_providers is first.providers
    assert ctx.derive(task_id="other").capability_providers == ()
    assert isinstance(first.providers, tuple) and first.by_name["mcp:a"] is first.providers[0]
    with pytest.raises(AttributeError):
        ctx.capability_providers = ()
    assert asdict(ctx) == asdict(ProviderContext("a", task_id="a"))
    with pytest.raises(TypeError):
        first.by_name["other"] = None


async def test_membership_expires_and_failed_resolution_cannot_reuse_previous_members():
    registry = ProviderRegistry()
    registry.register_capability(_Echo())
    ctx = ProviderContext("s")
    result = await registry.resolve(ctx)
    child = ctx.derive(invocation_id="1")
    assert child.capability_providers is ctx.capability_providers is result.providers
    assert not hasattr(ctx, "authorizers") and not hasattr(ctx, "rerun_authorizers")

    async def fail(ctx):
        assert ctx.capability_providers == ()
        raise RuntimeError("failed resolution")

    registry.register_resolver(resolver(fail))
    with pytest.raises(RuntimeError, match="failed resolution"):
        await registry.resolve(ctx)
    assert ctx.capability_providers == ()
    assert child.capability_providers is result.providers
    del result
    assert child.capability_providers == ()


async def test_snapshot_precedes_await_and_failure_is_atomic():
    registry = ProviderRegistry()
    static = _Echo()
    entered, release = asyncio.Event(), asyncio.Event()
    async def resolve(ctx):
        entered.set()
        await release.wait()
        return ProviderSet((ToolRegistration(_Echo()),))
    registry.register_resolver(resolver(resolve))
    task = asyncio.create_task(registry.resolve(ProviderContext("a")))
    await entered.wait()
    registry.register_capability(static)
    release.set()
    assert (await task).providers[0] is not static
    ctx = ProviderContext("b")
    with pytest.raises(ValueError, match="Duplicate"):
        await registry.resolve(ctx)
    assert ctx.capability_providers == () and registry.get_capability_providers() == [static]


async def test_cancellation_does_not_leave_members_or_policies():
    registry = ProviderRegistry()
    started = asyncio.Event()
    async def resolve(ctx):
        started.set()
        await asyncio.Future()
    registry.register_resolver(resolver(resolve))
    ctx = ProviderContext("a")
    future = asyncio.create_task(registry.resolve(ctx))
    await started.wait()
    future.cancel()
    with pytest.raises(asyncio.CancelledError):
        await future
    assert ctx.capability_providers == () and registry.get_capability_providers() == []


async def test_one_resolution_for_real_dispatch_and_call_context():
    runtime = _make_runtime()
    seen, recalled = [], []
    class Tool(_Echo):
        async def retrieve(self, ctx):
            assert self in ctx.capability_providers
            recalled.append(ctx.task_id)
            return await self.list(ctx)
    async def resolve(ctx):
        seen.append(ctx.task_id)
        return ProviderSet((ToolRegistration(Tool()),))
    runtime.providers.register_resolver(resolver(resolve))
    try:
        _, _, task = await _run_one_round(runtime)
        assert seen == [task] and task in recalled
        assert all(p.name != "mcp:a" for p in runtime.providers.get_capability_providers())
    finally:
        await runtime.close()


async def test_atomic_group_revalidated_without_losing_independent_pin():
    cache = CapabilityCache()
    registry = ProviderRegistry()
    p = _Echo()
    a = p._cap()
    b = replace(a, id="mcp:a:other", name="other", qualified_name="mcp__a__other")
    c = replace(a, id="mcp:a:another", name="another", qualified_name="mcp__a__another")
    async def listing(ctx):
        return [replace(a, binding_revision="changed"), b, c]
    p.list = listing
    registry.register_capability(p)
    ctx = ProviderContext("s", task_id="t", agent_id="a")
    resolved = await registry.resolve(ctx)
    assert resolved.providers is ctx.capability_providers
    cache.pin("a", "t", [a, b], atomic=True)
    cache.pin("a", "t", [b, c], atomic=True)
    assert await cache.revalidate_pins("a", "t", ctx, owners=resolved.by_name) == [b, c]
    assert cache.available("a", "t") == [a, b, c]
    assert cache.available("a", "other") == []
    assert not await cache.revalidate_pins("a", "t", ctx, owners=resolved.by_name, forbidden={b.id})
    assert cache.available("a", "t") == [a, b, c]
    cache.pin("a", "t", [c])
    registry.deregister_capability(p.name)
    empty = await registry.resolve(ctx)
    assert ctx.capability_providers == ()
    assert not await cache.revalidate_pins("a", "t", ctx, owners=empty.by_name)
    assert cache.available("a", "t") == [a, b, c]


@pytest.mark.parametrize("grouped", [False, True])
async def test_two_prepares_share_membership_but_not_recall_and_pin_changes_only_tools(grouped):
    from unittest.mock import AsyncMock
    from ctx_weft.protocols import CapabilityGroup
    from ctx_weft.core.assembler.assembler import AssemblerDeps, ContextAssembler
    from ctx_weft.core.assembler.sources.capability import CapabilitySource
    from ctx_weft.core.loop.capability_gateway import CapabilityGateway
    from ctx_weft.core.loop.llm_gateway import build_llm_request
    from ctx_weft.protocols.capability import CapabilityEvent, CapabilityProviderInfo
    from ctx_weft.providers.llm.tokenizer import HeuristicTokenizer
    from tests.unit.test_assembled_prompt_live_tools import _req
    from tests.unit.test_gateway_qualified import _state_ctx

    calls, recalls = [], []

    class Candidate(_Echo):
        def _cap(self):
            cap = super()._cap()
            if grouped:
                return replace(cap, group=CapabilityGroup("inventory", "Assets", "Inventory instructions"))
            return cap

        async def retrieve(self, ctx):
            assert self in ctx.capability_providers
            assert "batch" not in ctx.extra
            ctx.extra["batch"] = True
            recalls.append(ctx.task_id)
            return []

        async def describe(self, ctx):
            assert not grouped
            return CapabilityProviderInfo(name=self.name, description="Inventory instructions")

    candidate = Candidate()

    class Find(_Echo):
        name = "kb"

        def _cap(self):
            return replace(super()._cap(), provider=self.name, id="kb:find",
                           name="find", qualified_name="kb__find")

        async def invoke(self, capability, arguments, ctx):
            target, = (p for p in ctx.capability_providers if p.name == candidate.name)
            pin = CapabilityEvent(kind="pin", payload={"capabilities": await target.list(ctx), "atomic": True})
            yield pin
            yield CapabilityEvent(kind="result", payload={"content": ",".join(pin.payload["accepted_ids"])})

    async def resolve(ctx):
        calls.append(ctx.task_id)
        return ProviderSet((ToolRegistration(candidate),))

    finder = Find()
    finder.get = AsyncMock(wraps=finder.get)
    candidate.get = AsyncMock(wraps=candidate.get)
    registry = ProviderRegistry()
    registry.register_capability(finder)
    registry.register_resolver(resolver(resolve))
    memory, state, ctx = _state_ctx()
    result = await registry.resolve(ctx.provider_ctx)
    state.task.settings = None
    ctx.capability_providers = result.providers
    ctx.capability_cache = cache = CapabilityCache()
    ctx.assembler = ContextAssembler([CapabilitySource()], AssemblerDeps(
        memory, [], ctx.provider_ctx, capability_cache=cache, capability_provider_index=result.by_name))
    ctx.llm = SimpleNamespace(tokenizer=HeuristicTokenizer(), context_limit=100_000)
    gateway = CapabilityGateway(capability_cache=cache, capability_providers=result.providers,
                                memory=memory, event_bus=ctx.event_bus, resolved=result)

    async def prepare():
        request = _req("act")
        request.template = SimpleNamespace(id="", capability_refs=[])
        request.recall_capabilities = True
        return await ctx.assembler.assemble(request)

    base = await prepare()
    await ctx.assembler.compile(base, reuse=True, trim=False)
    first = await build_llm_request(ctx, state, base)
    assert [t.name for t in first.tools] == ["kb__find"]
    finder.get.assert_not_awaited()
    candidate.get.assert_not_awaited()
    found = await gateway.invoke("kb__find", {}, state, ctx)
    assert not found.is_error and found.content == "mcp:a:search"
    assert [call.args[0] for call in finder.get.await_args_list] == ["kb:find"]
    assert [call.args[0] for call in candidate.get.await_args_list] == [["mcp:a:search"]]
    second = await build_llm_request(ctx, state, base, turn=2)
    assert {t.name for t in second.tools} == {"kb__find", "mcp__a__search"}
    assert first.system == second.system and first.messages == second.messages
    assert "Inventory instructions" not in str(second.messages) + second.system
    assert finder.get.await_count == candidate.get.await_count == 1
    third_base = await prepare()
    await ctx.assembler.compile(third_base, reuse=True, trim=False)
    third = await build_llm_request(ctx, state, third_base, turn=3)
    assert finder.get.await_count == 1
    assert [call.args[0] for call in candidate.get.await_args_list] == [["mcp:a:search"], ["mcp:a:search"]]
    assert "Inventory instructions" in str(third.messages) + third.system
    assert [t.name for t in third.tools].count("mcp__a__search") == 1
    assert calls == [state.task.id] and recalls == [state.task.id] * 2
