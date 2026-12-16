"""Step-scoped ProviderEvent delivery through the ordinary run event path."""

from __future__ import annotations

import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from ctx_weft.protocols.context import ProviderContext
from ctx_weft.protocols.events import (
    Event,
    EventBus,
    PersistenceUnavailableError,
    _snapshot_object,
)

_EventFactory = Callable[[dict[str, Any]], Event]


@dataclass
class _Call:
    name: str
    active: bool = True


class _ProviderEmitter:
    def __init__(self, bus: EventBus, create_event: _EventFactory):
        self.bus = bus
        self.create_event = create_event
        self.failure: PersistenceUnavailableError | None = None
        # Concurrent source collection and sequential shared-context retrieval
        # must both keep the caller's identity across awaits.
        self.caller = ContextVar[_Call | None]("provider_call", default=None)
        self.active = True

    async def emit(self, name: str, data: dict[str, Any], *, version: int = 1) -> None:
        call = self.caller.get()
        if not self.active or call is None or not call.active:
            return
        if self.failure is not None:
            raise self.failure
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Provider event name must be a non-empty string")
        if type(version) is not int or version < 1:
            raise ValueError("Provider event version must be a positive integer")
        if not isinstance(data, dict):
            raise TypeError("Provider event data must be a JSON object")
        payload = {"provider": call.name, "name": name, "version": version,
                   "data": _snapshot_object(data)}
        event = self.create_event(payload)
        try:
            await self.bus.emit(event)
        except PersistenceUnavailableError as exc:
            # Preserve the original failure even across provider fallbacks or
            # TaskGroup's ExceptionGroup. Never retry by creating a new event.
            self.failure = exc
            raise


@contextmanager
def bind_provider_events(
    root: ProviderContext, bus: EventBus, create_event: _EventFactory,
) -> Iterator[ProviderContext]:
    """Scope delivery to a derived context without retaining the caller's run."""
    events = _ProviderEmitter(bus, create_event)
    bound = root.derive()
    bound._event_emitter_ref = weakref.ref(events)
    try:
        yield bound
    finally:
        events.active = False
        if events.failure is not None:
            raise events.failure


@contextmanager
def provider_call(ctx: ProviderContext, provider):
    """Bind the engine-selected provider without changing ctx identity or extra."""
    ref = getattr(ctx, "_event_emitter_ref", None)
    events = ref() if ref is not None else None
    if events is None or not events.active:
        yield
        return
    if events.failure is not None:
        raise events.failure
    call = _Call(getattr(provider, "name", None) or type(provider).__name__)
    token = events.caller.set(call)
    try:
        yield
    finally:
        call.active = False
        events.caller.reset(token)
        if events.failure is not None:
            raise events.failure
