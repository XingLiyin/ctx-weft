"""CapabilitySource：按 cap.kind 分三路产出 capabilities blocks。

  kind="tool"   → raw ToolCapability
  kind="skill"  → raw SkillCapability
  kind="agent"  → raw AgentCapability

Source 从 cache 的当前可用面返回原始能力；无 cache 的独立使用场景回退到
request.bound_capabilities。purpose 模板负责用途过滤、分组、排版和落位。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

from ctx_weft.core.events.provider_emitter import provider_call
from ctx_weft.core.models.status import TERMINAL_TASK_STATUSES
from ctx_weft.core.utils.ids import generate_id
from ctx_weft.protocols.capability import (
    AgentCapability,
    Capability,
    SkillCapability,
    ToolCapability,
)
from ctx_weft.protocols.llm import LLMTool

if TYPE_CHECKING:
    from ctx_weft.core.assembler.assembler import AssemblerDeps, ContextBlock, ContextRequest


async def provider_descriptions(names, deps):
    """Read descriptions in the same explicit context as capability discovery."""
    index = getattr(deps, "capability_provider_index", None) or {}
    selected = {name: index[name] for name in dict.fromkeys(names) if name in index}

    async def describe(provider):
        with provider_call(deps.provider_ctx, provider):
            info = await provider.describe(deps.provider_ctx)
        return info.description or ""

    results = await asyncio.gather(*(describe(provider) for provider in selected.values()),
                                   return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return dict(zip(selected, results, strict=True))


async def capability_blocks(refs, resolved, deps):
    """Transient rendering facts, excluded from PromptContext's event payload."""
    from ctx_weft.core.assembler.context import json_value

    descriptions = await provider_descriptions(
        [ref["provider"] for ref in refs
         if (cap := resolved.get((ref["provider"], ref["id"]))) is not None and cap.group is None], deps)
    blocks = []
    for ref in refs:
        cap = resolved.get((ref["provider"], ref["id"]))
        if cap is not None:
            blocks.append({"definition": json_value(cap), "metadata": {
                "provider_name": ref["provider"],
                "provider_description": descriptions.get(ref["provider"], ""),
            }})
    return blocks


def build_llm_tools(caps: list[Capability], purpose: str, *, terminal_only: bool = False) -> list[LLMTool]:
    """Build the frozen LLM tool snapshot for one purpose."""
    tools = []
    for cap in caps:
        definition = cap if isinstance(cap, dict) else vars(cap)
        if definition.get("kind") == "tool" and purpose in definition.get("purposes", []):
            tools.append(LLMTool(name=definition["qualified_name"],
                                 description=definition["description"],
                                 input_schema=definition["input_schema"]))

    if terminal_only:
        from copy import deepcopy

        from ctx_weft.core.capabilities.control_tools import REPORT_OBSERVATION_NAME

        for tool in tools:
            if tool.name != REPORT_OBSERVATION_NAME:
                continue
            tool.input_schema = deepcopy(tool.input_schema)
            props = tool.input_schema.get("properties", {})
            if "task_status" in props:
                props["task_status"] = {"type": "string", "enum": ["success", "fail"],
                                        "description": "Final verdict on the old goal; continue and waiting are not allowed."}
                props.get("next_step_hint", {}).update(description="Leave empty: the old task will not resume.")
                props["task_failure_reason"] = {"type": "string", "description": "Required for fail: explain the unfinished original goal and the user topic switch. Empty for success."}
                required = tool.input_schema.setdefault("required", [])
                if "task_status" not in required:
                    required.append("task_status")
    return tools


class CapabilitySource:
    name = "capability"

    async def _recall(self, request: "ContextRequest", deps: "AssemblerDeps") -> list[Capability]:
        from ctx_weft.core.capabilities.cache import forbidden_by_template
        from ctx_weft.core.capabilities.control_tools import ControlCapabilityProvider
        from ctx_weft.core.capabilities.recovery import restore_task_pin_references
        from ctx_weft.core.capabilities.resolver import CapabilityResolver
        from ctx_weft.core.capabilities.skill_executor import SkillExecutorCapabilityProvider

        ctx = deps.provider_ctx
        owners = deps.capability_provider_index
        # One context per Prepare, shared by all members of a joint provider recall.
        call_ctx = ctx.derive(extra=dict(ctx.extra))
        bound = await CapabilityResolver().resolve(request.template, request.task, list(owners.values()), call_ctx)
        builtin = {p.name for p in owners.values()
                   if isinstance(p, (ControlCapabilityProvider, SkillExecutorCapabilityProvider))}
        bound.sort(key=lambda cap: cap.provider not in builtin)

        cache = deps.capability_cache
        if cache is None:
            return bound
        agent_id, task_id = request.agent.id, request.task.id
        forbidden = forbidden_by_template(request.template)
        if getattr(request.task, "status", None) not in TERMINAL_TASK_STATUSES:
            await restore_task_pin_references(request, deps)
            async with cache.publication_lock(task_id):
                if getattr(request.task, "status", None) not in TERMINAL_TASK_STATUSES:
                    cache.pin(agent_id, task_id, bound, forbidden=forbidden, replace_binding=True)
        visible = await cache.revalidate_pins(agent_id, task_id, ctx, owners=owners, forbidden=forbidden, selected=bound)
        async with cache.publication_lock(task_id):
            visible = cache.visible_pins(agent_id, task_id, visible, owners=owners, forbidden=forbidden)
            if getattr(request.task, "status", None) not in TERMINAL_TASK_STATUSES:
                cache.materialize_pins(task_id, visible)
        return visible

    async def fetch(
        self,
        request: "ContextRequest",
        deps: "AssemblerDeps",
    ) -> AsyncIterator["ContextBlock"]:
        from ctx_weft.core.assembler.assembler import ContextBlock
        from ctx_weft.core.capabilities.cache import forbidden_by_template, pin_identity

        cache = getattr(deps, "capability_cache", None)
        extra = getattr(request, "extra", {})
        observe_refs = extra.get("observe_capability_refs") if request.purpose == "observe" else None
        if getattr(request, "recall_capabilities", False):
            capabilities = await self._recall(request, deps)
            request.bound_capabilities = capabilities
        elif cache is None or observe_refs is not None:
            capabilities = request.bound_capabilities
        else:
            agent_id = getattr(request.agent, "id", "") or request.scope.agent_id
            task_id = getattr(request.task, "id", "") or request.scope.task_id
            forbidden = forbidden_by_template(getattr(request, "template", None))
            if extra.get("use_bound_capabilities"):
                capabilities = cache.visible_pins(agent_id, task_id, request.bound_capabilities,
                                                   owners=deps.capability_provider_index, forbidden=forbidden)
            else:
                capabilities = cache.available(agent_id, task_id, forbidden=forbidden)
        if observe_refs is not None:
            capabilities = [cap for cap in capabilities if "observe" in cap.purposes
                            and pin_identity(cap) in observe_refs]

        tools: list[ToolCapability] = []
        skills: list[SkillCapability] = []
        agents: list[AgentCapability] = []
        for cap in capabilities:
            if isinstance(cap, ToolCapability):
                tools.append(cap)
            elif isinstance(cap, SkillCapability):
                skills.append(cap)
            elif isinstance(cap, AgentCapability):
                agents.append(cap)

        # ── kind="tool" → LLMTool ────────────────────────────────────────────
        # provider_name → description（live：MCP connect 后才有；deps 持有 provider 对象）
        descriptions = await provider_descriptions(
            [cap.provider for cap in capabilities if cap.group is None], deps)

        def _provider_meta(cap: Capability) -> tuple[str, str]:
            pname = cap.provider
            return pname, descriptions.get(pname, "")

        for cap in tools:
            qname = cap.qualified_name
            provider_name, provider_description = _provider_meta(cap)
            yield ContextBlock(
                id=generate_id("blk"),
                source="capability",
                kind="capabilities",
                metadata={
                    "capability_id": cap.id,
                    "capability_name": qname,  # qualified: rendered into "Available Tools" prose
                    "capability_kind": "tool",
                    "input_schema": cap.input_schema,
                    "side_effects": cap.side_effects,
                    "provider_name": provider_name,
                    "provider_description": provider_description,
                },
                value=cap,
            )

        # ── kind="skill" → 每个 skill 独立 block，由 composer 聚合成列表 ──────
        for cap in skills:
            provider_name, provider_description = _provider_meta(cap)
            yield ContextBlock(
                id=generate_id("blk"),
                source="capability",
                kind="capabilities",
                metadata={
                    "capability_id": cap.id,
                    "capability_name": cap.qualified_name,
                    "capability_kind": "skill",
                    "provider_name": provider_name,
                    "provider_description": provider_description,
                },
                value=cap,
            )

        for cap in agents:
            provider_name, provider_description = _provider_meta(cap)
            yield ContextBlock(
                id=generate_id("blk"),
                source="capability",
                kind="capabilities",
                metadata={
                    "capability_id": cap.id,
                    "capability_name": cap.qualified_name,
                    "capability_kind": "agent",
                    "provider_name": provider_name,
                    "provider_description": provider_description,
                },
                value=cap,
            )
