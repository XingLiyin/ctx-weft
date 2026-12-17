"""CapabilityResolver：每次 PrepareStep 执行时调用，根据 template + task 解析 capability。

注：ControlCapabilityProvider 和 SkillExecutorCapabilityProvider 由 PrepareStep 直接召回，
不会出现在传入的 providers 列表中。

三阶段流程：
  1. required  — 强制加载 CapabilityRef.mode="required" 的 capability（按 Provider 批量 get）
  2. retrieve  — 调用各 provider.retrieve(ctx) 召回上下文相关 capability
  3. forbidden — 从合并结果中删除 CapabilityRef.mode="forbidden" 的 capability
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from ctx_weft.core.events.provider_emitter import provider_call
from ctx_weft.protocols.events import PersistenceUnavailableError
from ctx_weft.protocols.capability import Capability, CapabilityProvider

if TYPE_CHECKING:
    from ctx_weft.core.models.task import Task
    from ctx_weft.protocols.context import ProviderContext
    from ctx_weft.protocols.template import AgentTemplate

logger = logging.getLogger(__name__)


class CapabilityResolver:

    async def resolve(
        self,
        template: AgentTemplate,
        task: Task,
        providers: list[CapabilityProvider],
        ctx: ProviderContext,
        already_bound: "set[str] | None" = None,
    ) -> list[Capability]:
        """三阶段解析：required → retrieve → 去 forbidden。"""
        refs_by_id = {ref.capability_id: ref for ref in template.capability_refs}
        forbidden_ids = {
            ref.capability_id
            for ref in template.capability_refs
            if ref.mode == "forbidden"
        }

        # ── 1. 加载 required capability ──────────────────────────────────────
        required = list(dict.fromkeys(
            ref.capability_id for ref in template.capability_refs
            if ref.mode == "required" and ref.capability_id not in (already_bound or ())
        ))
        required_caps = await self._required(required, providers, ctx, template.id) if required else []

        # ── 2. 用 ctx 召回相关 capability ────────────────────────────────────
        retrieved: list[Capability] = []
        for provider in providers:
            try:
                with provider_call(ctx, provider):
                    candidates = await provider.retrieve(ctx)
            except PersistenceUnavailableError:
                raise
            except Exception:
                logger.exception(
                    "CapabilityResolver: provider '%s'.retrieve() failed", provider.name
                )
                continue
            for cap in candidates:
                cap.validate_for(provider.name)
                retrieved.append(cap)

        # 合并：required 优先，retrieved 去重追加（跳过非 optional 的声明 ref）
        seen = {c.id: c.provider for c in required_caps}
        bound = list(required_caps)
        for cap in retrieved:
            if cap.id in seen:
                if seen[cap.id] != cap.provider:
                    raise ValueError(f"Conflicting providers for capability {cap.id!r}")
                continue
            ref = refs_by_id.get(cap.id)
            if ref is not None and ref.mode != "optional":
                continue
            seen[cap.id] = cap.provider
            bound.append(cap)

        # ── 3. 删除 forbidden capability ─────────────────────────────────────
        bound = [c for c in bound if not c.matches_policy(forbidden_ids)]

        return bound

    async def _required(self, ids, providers, ctx, template_id) -> list[Capability]:
        # Provider names need not be prefixes of their IDs. Check every owner once.
        matches = dict.fromkeys(ids)
        for provider in providers:
            try:
                with provider_call(ctx, provider):
                    caps = await provider.get(ids, ctx)
            except PersistenceUnavailableError:
                raise
            except Exception:
                logger.exception("CapabilityResolver: provider '%s'.get() failed", provider.name)
                continue
            for cap in caps:
                for key in dict.fromkeys((cap.id, *cap.template_aliases)):
                    if key not in matches:
                        continue
                    if matches[key] is not None:
                        raise ValueError(f"Ambiguous required capability {key!r}")
                    cap.validate_for(provider.name)
                    matches[key] = cap
        result = {}
        for key, cap in matches.items():
            if cap is None:
                logger.warning("CapabilityResolver: required '%s' not found (template: %s)", key, template_id)
            elif cap.id in result and result[cap.id].provider != cap.provider:
                raise ValueError(f"Conflicting providers for capability {cap.id!r}")
            else:
                result[cap.id] = cap
        return list(result.values())
