"""Host-supplied tool registrations for one execution."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol

from .capability import Authorizer, RerunAuthorizer, ToolCapabilityProvider
from .context import ProviderContext


@dataclass(frozen=True)
class ToolRegistration:
    provider: ToolCapabilityProvider
    authorizer: Authorizer | None = None
    tool_authorizers: Mapping[str, Authorizer] = field(default_factory=dict)
    rerun_authorizer: RerunAuthorizer | None = None
    tool_rerun_authorizers: Mapping[str, RerunAuthorizer] = field(default_factory=dict)


@dataclass(frozen=True)
class ProviderSet:
    """Additional registrations only. Empty is a successful resolution."""
    tools: tuple[ToolRegistration, ...] = ()


class ProviderResolver(Protocol):
    async def resolve(self, ctx: ProviderContext) -> ProviderSet: ...
