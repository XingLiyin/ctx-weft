"""CapabilityResolver：从 Provider 召回能力，以及精确解析已保存的能力引用。

三阶段流程：
  1. required  — 强制加载 CapabilityRef.mode="required" 的 capability（按 Provider 批量 get）
  2. retrieve  — 调用各 provider.retrieve(ctx) 召回上下文相关 capability
  3. forbidden — 从合并结果中删除 CapabilityRef.mode="forbidden" 的 capability
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING

from ctx_weft.core.capabilities.cache import CapabilityCache, matches_pin_reference
from ctx_weft.core.events.provider_emitter import provider_call
from ctx_weft.protocols.events import PersistenceUnavailableError
from ctx_weft.protocols.capability import Capability, CapabilityProvider

if TYPE_CHECKING:
    from ctx_weft.core.models.task import Task
    from ctx_weft.protocols.context import ProviderContext
    from ctx_weft.protocols.template import AgentTemplate

logger = logging.getLogger(__name__)


def capability_ref(capability: Capability) -> dict[str, str]:
    return {"provider": capability.provider, "id": capability.id}


class CapabilityResolver:

    async def resolve(
        self,
        template: AgentTemplate | None,
        task: Task,
        providers: list[CapabilityProvider],
        ctx: ProviderContext,
    ) -> list[Capability]:
        """三阶段解析：required → retrieve → 去 forbidden。"""
        refs = getattr(template, "capability_refs", ())
        refs_by_id = {ref.capability_id: ref for ref in refs}
        forbidden_ids = {
            ref.capability_id
            for ref in refs
            if ref.mode == "forbidden"
        }

        # ── 1. 加载 required capability ──────────────────────────────────────
        required = list(dict.fromkeys(
            ref.capability_id for ref in refs if ref.mode == "required"
        ))
        required_caps = await self._required(required, providers, ctx, template.id) if required else []

        # ── 2. 用 ctx 召回相关 capability ────────────────────────────────────
        retrieved: list[Capability] = []
        for provider, candidates in await self._provider_results(providers, ctx, "retrieve"):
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

    @staticmethod
    async def resolve_refs(
        refs: list[dict], *, providers: Mapping[str, CapabilityProvider], ctx: ProviderContext,
        cache: CapabilityCache | None = None,
    ):
        """Resolve fixed references through get(), never repeat relevance retrieval."""
        provider_names = list(dict.fromkeys(ref["provider"] for ref in refs))

        async def listed(name):
            provider = providers.get(name)
            if provider is None:
                return {}, "Provider is not registered"
            try:
                if getattr(provider, "name", name) != name:
                    raise ValueError(f"Provider registration mismatch for {name!r}")
                wanted = dict.fromkeys(ref["id"] for ref in refs if ref["provider"] == name)
                with provider_call(ctx, provider):
                    caps = await provider.get(list(wanted), ctx)
                found = {}
                for cap in caps:
                    if cap.id in wanted:
                        if cap.id in found:
                            raise ValueError(f"Ambiguous capability {cap.id!r}")
                        cap.validate_for(name)
                        found[cap.id] = cap
                return found, None
            except PersistenceUnavailableError:
                raise
            except Exception as exc:
                return {}, f"provider.get() failed: {exc}"

        bound = cache.references(getattr(ctx, "task_id", "")) if isinstance(cache, CapabilityCache) else {}
        results = await asyncio.gather(*(listed(n) for n in provider_names))
        listings = dict(zip(provider_names, results, strict=True))
        resolved, errors = {}, []
        seen = set()
        for ref in refs:
            name, cid = ref["provider"], ref["id"]
            key = (name, cid)
            if key in seen:
                continue
            seen.add(key)
            capabilities, error = listings[name]
            cap = capabilities.get(cid)
            original = bound.get(key)
            if cap is not None and original is not None and not matches_pin_reference(original, cap):
                cap, error = None, "Capability binding changed since selection"
            if cap is not None:
                resolved[key] = cap
                continue
            error = error or "Capability was not returned by provider.get()"
            logger.warning("capability unavailable: provider=%s capability_id=%s: %s", name, cid, error)
            errors.append({"provider": name, "id": cid, "error": error})
        return resolved, errors

    async def _required(self, ids, providers, ctx, template_id) -> list[Capability]:
        # Provider names need not be prefixes of their IDs. Check every owner once.
        matches = dict.fromkeys(ids)
        for provider, caps in await self._provider_results(providers, ctx, "get", ids):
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

    @staticmethod
    async def _provider_results(providers, ctx, operation, *args):
        """Run one call per provider using the shared resolution context and order."""
        async def read(provider):
            try:
                with provider_call(ctx, provider):
                    return await getattr(provider, operation)(*args, ctx)
            except PersistenceUnavailableError:
                raise
            except Exception:
                logger.exception("CapabilityResolver: provider '%s'.%s() failed", provider.name, operation)
                return []

        results = await asyncio.gather(*(read(provider) for provider in providers), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        return zip(providers, results, strict=True)
