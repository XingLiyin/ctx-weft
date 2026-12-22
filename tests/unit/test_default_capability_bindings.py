"""Direct SDK listings carry the same identity as a runtime binding."""
import re
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from ctx_weft.protocols.capability import ToolCapability
from ctx_weft.core.capabilities.control_tools import ControlCapabilityProvider
from ctx_weft.core.capabilities.skill_executor import SkillExecutorCapabilityProvider
from ctx_weft.core.media.capability import MediaCapabilityProvider
from ctx_weft.protocols.capability import qualify
from ctx_weft.protocols.context import ProviderContext
from ctx_weft.providers.agent_template_local.provider import LocalAgentTemplateProvider
from ctx_weft.providers.capability_builtin.provider import BuiltinToolsCapabilityProvider
from ctx_weft.providers.capability_filesystem.provider import FilesystemToolsProvider
from ctx_weft.providers.capability_mcp.provider import MCPCapabilityProvider, MCPServerConfig
from ctx_weft.providers.capability_results.provider import ResultsCapabilityProvider
from ctx_weft.providers.capability_skill_local.provider import LocalSkillCapabilityProvider


@pytest.mark.parametrize("factory", [
    BuiltinToolsCapabilityProvider, FilesystemToolsProvider, ResultsCapabilityProvider,
    ControlCapabilityProvider, lambda: SkillExecutorCapabilityProvider(NS()),
    lambda: MediaCapabilityProvider(NS(get_memory_blob_store=lambda: NS(can_externalize=True))),
])
async def test_direct_tool_list_and_retrieve_are_bound_and_isolated(factory):
    provider = factory()
    ctx = ProviderContext(session_id="session")
    if isinstance(provider, SkillExecutorCapabilityProvider):
        assert await provider.retrieve(ctx) == []
        assert await provider.get(["skill_executor:list_files"], ctx) == []
        ctx = ctx.derive(skill_name="skills__reports")
    caps = await provider.list(ctx)
    assert caps and caps == await provider.retrieve(ctx)
    for cap in caps:
        assert cap.provider == provider.name
        assert cap.qualified_name == provider.qualify(cap) == qualify(cap.id)
        assert cap.kind == "tool"
        cap.validate_for(provider.name)
    caps[0].qualified_name = "changed"
    assert (await factory().list(ctx))[0].qualified_name != "changed"


async def test_local_skill_and_agent_honor_provider_qualification(tmp_path):
    class Skills(LocalSkillCapabilityProvider):
        def qualify(self, capability):
            return "skill_" + capability.name

    class Agents(LocalAgentTemplateProvider):
        def qualify(self, capability):
            return "agent_" + capability.name

    ctx = ProviderContext(session_id="session")
    folder = tmp_path / "reports"
    folder.mkdir()
    for filename in ("SKILL.md", "SOUL.md"):
        (folder / filename).write_text("---\nname: reports\ndescription: reports\nversion: 1.0.0\n---\nBody", encoding="utf8")
    skills, agents = Skills(tmp_path), Agents(tmp_path)
    skill, = await skills.retrieve(ctx)
    agent, = await agents.list(ctx)
    assert (skill.provider, skill.qualified_name) == (skills.name, "skill_reports")
    assert (agent.provider, agent.qualified_name) == (agents.name, "agent_reports")
    assert (await skills.load_definition("reports", ctx)).skill_id == skill.id
    assert (await agents.get_template("reports", None, ctx)).id == agent.id
    assert await agents.retrieve(ctx) == []


async def test_mcp_alias_only_affects_model_name_and_never_mutates_cached_discovery():
    ctx = ProviderContext(session_id="session")
    provider = MCPCapabilityProvider(MCPServerConfig(name="demo"))
    names = ["short", "lookup:part", "lookup.part", "x" * 80 + "1", "x" * 80 + "2"]
    tools = [NS(name=name, description="", inputSchema={}) for name in names]
    provider._ensure_connected = AsyncMock()
    session = provider._session = NS(
        list_tools=AsyncMock(return_value=NS(tools=tools, nextCursor=None)),
        call_tool=AsyncMock(return_value=NS(content=[], structuredContent=None, isError=False)),
    )
    caps = await provider.list(ctx)
    assert caps[0].qualified_name == "mcp__demo__short"
    assert len(set(cap.qualified_name for cap in caps)) == len(names)
    for cap, name in zip(caps, names, strict=True):
        assert cap.provider == provider.name and cap.id == f"mcp:demo:{name}"
        assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", cap.qualified_name)
        assert [event.kind async for event in provider.invoke(cap, {}, ctx)] == ["result"]
        session.call_tool.assert_awaited_with(name, arguments={})
    caps[0].provider = "wrong"
    again = await provider.retrieve(ctx)
    assert again[0].provider == "mcp:demo"
    assert again[1:] == caps[1:]
    session.list_tools.assert_awaited_once()
    assert [event.kind async for event in provider.invoke(ToolCapability(provider="mcp:other", id="mcp:other:short", name="short"), {}, ctx)] == ["error"]
    assert session.call_tool.await_count == len(names)
