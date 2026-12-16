"""共享 capability 解析+绑定，供 PrepareStep 与 ReconcileStep 复用。

ReconcileStep 必须在重跑 dangling 工具**之前**绑定 capability：它作为 resume 的 initial_step
跑在 PrepareStep 之前，而 per-agent cache 原本只在 PrepareStep 绑定（spec/07 §6 端到端缺陷修复）。
"""

from __future__ import annotations

import logging


from ctx_weft.core.capabilities.resolver import CapabilityResolver
from ctx_weft.core.capabilities.control_tools import ControlCapabilityProvider
from ctx_weft.core.capabilities.skill_executor import SkillExecutorCapabilityProvider
from ctx_weft.core.models.task import NormalTaskSettings
from ctx_weft.core.events.provider_emitter import provider_call
from ctx_weft.core.registry import ResolvedProviders

logger = logging.getLogger(__name__)


async def resolve_capabilities(state, ctx) -> list:
    """据 template + task + providers 解析该 agent 绑定的 capability 列表。"""
    template = state.extra.get("template")
    if template is None or not ctx.capability_providers:
        return []

    settings = state.task.settings
    skill_name = settings.skill_name if isinstance(settings, NormalTaskSettings) else ""
    forbidden_ids = {
        ref.capability_id for ref in template.capability_refs if ref.mode == "forbidden"
    }

    builtin_caps: list = []
    other_providers: list = []
    for p in ctx.capability_providers:
        if not isinstance(p, (ControlCapabilityProvider, SkillExecutorCapabilityProvider)):
            other_providers.append(p)
            continue
        if isinstance(p, SkillExecutorCapabilityProvider) and not skill_name:
            continue
        with provider_call(ctx.provider_ctx, p):
            caps = await p.list(ctx.provider_ctx)
        for cap in caps:
            cap.validate_for(p.name)
            if not cap.matches_policy(forbidden_ids):
                builtin_caps.append(cap)

    # Recall providers share one scratch space per pass, never across Prepare or Reconcile.
    call_ctx = ctx.provider_ctx
    if hasattr(call_ctx, "derive"):
        call_ctx = call_ctx.derive(extra=dict(call_ctx.extra))
    resolved = await CapabilityResolver().resolve(
        template=template, task=state.task, providers=other_providers, ctx=call_ctx,
        # 内建那批（控制工具 / skill executor）已在上面绑好，但它们被从 `other_providers`
        # 里摘出去了——不告诉 resolver 的话，模板里声明它们为 required 的每一条都会报一条
        # "not found"，而那些工具其实就在工具面里。
        already_bound={c.id for c in builtin_caps},
    )
    return builtin_caps + resolved


async def resolve_and_bind(state, ctx) -> list:
    """解析 capability 并写入 cache，返回绑定列表。

    控制工具是 session 全局的（每个 agent 都拿全部、生命周期为 session），注册到 cache 全局区
    （register_global，不随 per-run evict 逐出）；其余 per-run 解析的能力（skill/mcp/agent）按
    per-agent put。返回的 bound 仍含全部（供本 run 的 assembly）。

    模板的 forbidden 集合一并交给 cache：解析路径靠它把禁用能力过滤掉，而运行期经
    `pin` 加进来的能力不走解析路径——cache 记着这份集合才挡得住（模板禁用是硬边界，
    运行期绕不过去）。
    """
    from ctx_weft.core.capabilities.control_tools import PROVIDER_NAME as _CONTROL
    bound = await resolve_capabilities(state, ctx)
    if ctx.capability_cache is not None:
        template = state.extra.get("template")
        forbidden_ids = {
            ref.capability_id for ref in template.capability_refs if ref.mode == "forbidden"
        } if template is not None else set()
        control = [c for c in bound if c.provider == _CONTROL]
        other = [c for c in bound if c.provider != _CONTROL]
        resolved = ResolvedProviders.for_context(ctx.provider_ctx)
        if resolved is not None:
            await ctx.capability_cache.revalidate_pins(
                state.agent.id, state.task.id, ctx.provider_ctx, owners=resolved.by_name,
                forbidden=forbidden_ids, selected=bound)
        ctx.capability_cache.register_global(control)
        ctx.capability_cache.put(state.agent.id, other, forbidden_ids=forbidden_ids)
    return bound
