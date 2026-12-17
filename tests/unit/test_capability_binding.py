"""Stable ids can be unrelated to the provider and the model-facing name."""
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from ctx_weft.core.assembler.sources.capability import build_llm_tools, capability_ref, resolve_capabilities
from ctx_weft.core.capabilities.cache import CapabilityCache, DuplicateCapabilityName
from ctx_weft.core.capabilities.resolver import CapabilityResolver
from ctx_weft.core.loop.capability_gateway import CapabilityGateway
from ctx_weft.core.registry import ProviderRegistry
from ctx_weft.protocols.capability import ToolCapability
from tests.unit.test_gateway_qualified import _Echo, _state_ctx


class Routed(_Echo):
    name = "mcp:cloud"

    def __init__(self):
        super().__init__()
        self.calls = 0
        self.raw = ToolCapability(
            provider=self.name, id="mcp:stable-id:lookup", name="lookup",
            binding_revision="v1", description="live",
        )
        self.raw.qualified_name = self.qualify(self.raw)

    def _cap(self):
        return self.raw

    def qualify(self, capability):
        self.calls += 1
        return "finance__" + capability.name


@pytest.mark.parametrize("required", [False, True])
async def test_stable_id_routing_and_authorization(required):
    p = Routed()
    memory, state, ctx = _state_ctx()
    template = NS(id="t", capability_refs=[NS(mode="required", capability_id=p.raw.id)] if required else [])
    bound, = await CapabilityResolver().resolve(template, state.task, [p], ctx.provider_ctx)
    assert bound is p.raw
    assert bound.qualified_name == "finance__lookup"
    deps = NS(capability_provider_index={p.name: p}, provider_ctx=ctx.provider_ctx)
    resolved, errors = await resolve_capabilities([capability_ref(bound)], deps)
    assert not errors and resolved[p.name, bound.id] is bound
    assert capability_ref(bound) == {"provider": "mcp:cloud", "id": p.raw.id}
    assert build_llm_tools([bound], "act")[0].name == "finance__lookup"
    cache = CapabilityCache()
    cache.put(state.agent.id, [bound])
    gw = CapabilityGateway(capability_cache=cache, capability_providers=[p],
                           memory=memory, event_bus=ctx.event_bus)
    res = await gw.invoke("finance__lookup", {}, state, ctx)
    assert p.calls == 1
    assert not res.is_error and p.invoked_with is bound
    assert p.invoked_with.binding_revision == "v1"
    assert not hasattr(p.invocation_context, "binding_revision")
    assert cache.get_by_qualified_name(state.agent.id, "mcp__stable-id__lookup") is None
    specific, owner, wrong = object(), object(), object()
    for mapping, lookup in ((gw._provider_authorizers, gw._get_authorizer),
                            (gw._rerun_authorizers, gw._get_rerun_authorizer)):
        mapping.update({"mcp:stable-id": wrong, p.name: owner})
        assert lookup(bound.id, bound.provider) is owner
        mapping[bound.id] = specific
        assert lookup(bound.id, bound.provider) is specific


async def test_pin_uses_live_owner_and_rejects_replacement():
    p = Routed()
    mem, state, ctx = _state_ctx()
    cache = CapabilityCache()
    gw = CapabilityGateway(capability_cache=cache, capability_providers=[p],
                           memory=mem, event_bus=ctx.event_bus)
    proposed = replace(p.raw, provider=p.name, description="untrusted")
    pin, = await gw._validate_pins([proposed], ctx.provider_ctx)
    assert pin is p.raw and p.calls == 1
    assert pin.description == "live" and pin.provider == p.name
    for invalid in (replace(proposed, provider="kb"), replace(proposed, binding_revision="v0"),
                    replace(proposed, qualified_name="wrong"), replace(proposed, id="missing")):
        with pytest.raises(ValueError):
            await gw._validate_pins([proposed, invalid], ctx.provider_ctx)
    with pytest.raises(DuplicateCapabilityName):
        cache.pin(state.agent.id, state.task.id, [pin, replace(pin, id="other")])
    assert not cache.available(state.agent.id, state.task.id)
    with pytest.raises(ValueError):
        replace(proposed, provider="kb").validate_for(p.name)


def test_provider_required_and_qualified_name_stored():
    with pytest.raises(TypeError):
        ToolCapability(id="opaque", name="lookup")
    with pytest.raises(ValueError):
        ToolCapability(id="opaque", name="lookup", provider="")
    cap = ToolCapability(id="example:lookup", name="lookup", provider="other")
    assert vars(cap)["qualified_name"] == "example__lookup"
    assert replace(cap, id="opaque").qualified_name == "example__lookup"


@pytest.mark.parametrize("invalid", [{"provider": "kb"}, {"qualified_name": "bad name"}, {"qualified_name": "x" * 65}])
async def test_resolver_rejects_invalid_listing(invalid):
    p = Routed()
    p.raw = replace(p.raw, **invalid)
    _, state, ctx = _state_ctx()
    with pytest.raises(ValueError):
        await CapabilityResolver().resolve(NS(id="t", capability_refs=[]), state.task, [p], ctx.provider_ctx)


def test_registration_owns_exact_authorizers_independently_of_id_prefix():
    reg = ProviderRegistry()
    p = Routed()
    reg.register_capability(p, tool_authorizers={p.raw.id: object()},
                            tool_rerun_authorizers={p.raw.id: object()})
    with pytest.raises(ValueError):
        reg.register_capability(Routed())
    reg.deregister_capability(p.name)
    assert not reg.get_capability_authorizers()
    assert not reg.get_capability_rerun_authorizers()


async def test_changed_binding_prevents_reconcile_even_when_idempotent():
    from ctx_weft.core.loop.steps.reconcile import ReconcileStep
    from tests.unit.test_operation_recovery_policy import _mk_fixture

    tool, _, _, state, ctx, _ = await _mk_fixture(policy="idempotent")
    # The old invocation lacks proof that it targeted this version.
    current = replace(tool._cap(), binding_revision="replacement")
    ctx.capability_gateway._cache.put(state.agent.id, [current])
    await ReconcileStep().execute(state, ctx)
    assert tool.executions == 0


async def test_required_ref_cannot_bypass_gated_retrieval():
    p = Routed()
    p.raw = replace(p.raw, requires_retrieval=True)
    memory, state, ctx = _state_ctx()
    template = NS(id="t", capability_refs=[NS(mode="required", capability_id=p.raw.id)])
    resolver = CapabilityResolver()
    bound, = await resolver.resolve(template, state.task, [p], ctx.provider_ctx)
    async def denied(ctx):
        return []
    p.retrieve = denied
    assert not await resolver.resolve(template, state.task, [p], ctx.provider_ctx)
    cache = CapabilityCache()
    cache.put(state.agent.id, [bound])
    gw = CapabilityGateway(capability_cache=cache, capability_providers=[p], memory=memory, event_bus=ctx.event_bus)
    result = await gw.invoke(bound.qualified_name, {}, state, ctx)
    assert result.is_error and not p.invoked_with


def test_atomic_pin_does_not_evict_partial_groups():
    cache = CapabilityCache(max_pins=1)
    p = Routed()
    cap = p.raw
    cache.pin("a", "t", [cap], atomic=True)
    with pytest.raises(ValueError):
        cache.pin("a", "t", [replace(cap, id="other", qualified_name="other")], atomic=True)
    assert cache.available("a", "t") == [cap]
