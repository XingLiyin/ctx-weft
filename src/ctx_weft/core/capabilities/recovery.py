"""Restore committed task capability pins and legacy Observe bindings."""

from __future__ import annotations

import logging


from ctx_weft.core.capabilities.cache import forbidden_by_template, pin_identity
from ctx_weft.core.capabilities.control_tools import ControlCapabilityProvider
from ctx_weft.core.capabilities.resolver import CapabilityResolver
from ctx_weft.core.models.status import TERMINAL_TASK_STATUSES
from ctx_weft.core.events.provider_emitter import provider_call
from ctx_weft.core.registry import ResolvedProviders
from ctx_weft.protocols.events import EventOrigin, EventReadProjection, EventType

logger = logging.getLogger(__name__)


def prompt_capability_refs(payload: dict) -> list[dict]:
    """Read saved capability identities, including historical capability blocks."""
    snapshot = payload.get("prompt_snapshot")
    if isinstance(snapshot, dict):
        payload = snapshot
    refs = {}
    for field in ("capabilities", "tools"):
        for item in payload.get(field) or []:
            if not isinstance(item, dict):
                continue
            name, cid = item.get("provider"), item.get("id")
            if field == "capabilities" and isinstance(item.get("definition"), dict):
                name = (item.get("metadata") or {}).get("provider_name")
                cid = item["definition"].get("id")
            if isinstance(name, str) and name and isinstance(cid, str) and cid:
                refs[name, cid] = {"provider": name, "id": cid}
    return list(refs.values())


async def load_builtin_capabilities(provider, ctx, forbidden_ids):
    with provider_call(ctx, provider):
        caps = await provider.list(ctx)
    for cap in caps:
        cap.validate_for(provider.name)
    return [cap for cap in caps if not cap.matches_policy(forbidden_ids)]


async def read_previous_observe_prompt(store, session_id, task_id, tenant_id, observe_id, started, head, projection):
    """Find the last request of this observation, including older run-scoped requests."""
    rows = await store.read_range(
        session_id, task_id=task_id, through_position=head,
        include_types=(EventType.LLM_PROMPT_SENT,), payload_equals=(("observe_id",), observe_id),
        projection=projection)
    for start in started:
        if not start.event.run_id:
            continue
        candidates = await store.read_range(
            session_id, task_id=task_id, run_id=start.event.run_id, after_position=start.position,
            through_position=head, include_types=(EventType.LLM_PROMPT_SENT, EventType.OBSERVE_STARTED,
                                                   "TaskRecapStarted"), projection=projection)
        for row in candidates:
            if row.event.type != EventType.LLM_PROMPT_SENT:
                break
            payload = row.event.payload
            snapshot = payload.get("prompt_snapshot")
            purpose = (snapshot if isinstance(snapshot, dict) else payload).get("purpose")
            if (not payload.get("observe_id") and (purpose == "observe" or row.event.origin in
                    (EventOrigin.LOOP_OBSERVE, EventOrigin.LOOP_BACKGROUND_OBSERVE))):
                rows.append(row)
    return max((row for row in rows if row.event.task_id == task_id
                and (row.event.tenant_id or "default") == tenant_id),
               key=lambda row: row.position, default=None)


async def read_task_pin_groups(state, ctx, *, prefer_prepare=False, actor_run_id="",
                              through_position=None, observe_id=""):
    """Read one task snapshot and the receipts relevant to its consumer."""
    store = getattr(ctx, "event_store", None)
    if store is None:
        return [], False
    task_id = state.task.id
    fields = (("task_pins",), ("pin_snapshot_position",), ("capabilities",), ("tools",), ("purpose",), ("scope",),
              ("observe_id",),
              ("prompt_snapshot", "capabilities"), ("prompt_snapshot", "tools"),
              ("prompt_snapshot", "purpose"), ("prompt_snapshot", "scope"))
    session_id = state.scope.session_id
    head = await store.committed_head(session_id)
    cut_head = head if through_position is None else min(head, through_position)
    projection = EventReadProjection({EventType.LLM_PROMPT_SENT: fields})
    tenant_id = ctx.provider_ctx.tenant_id or "default"
    started = []
    if prefer_prepare and observe_id:
        started = await store.read_range(
            session_id, task_id=task_id, through_position=head,
            include_types=(EventType.OBSERVE_STARTED, "TaskRecapStarted"),
            payload_equals=(("observe_id",), observe_id),
            projection=EventReadProjection({EventType.OBSERVE_STARTED: (), "TaskRecapStarted": ()}))
        started = [row for row in started if row.event.task_id == task_id
                   and (row.event.tenant_id or "default") == tenant_id]
    last = None
    observe_prompt = None
    latest_prepare = await store.read_last_of_type(
        session_id, EventType.PREPARE_COMPLETED, task_id=task_id, run_id=actor_run_id,
        through_position=cut_head, projection=EventReadProjection({
            EventType.PREPARE_COMPLETED: (("capability_pins",), ("task_pins",), ("pin_snapshot_position",)),
        }))
    prepared = latest_prepare
    if prepared is not None:
        payload = prepared.event.payload
        if (not isinstance(payload.get("capability_pins", payload.get("task_pins")), list)
                or (prepared.event.tenant_id or "default") != tenant_id):
            prepared = None
    if prefer_prepare:
        last = prepared
        if last is None and observe_id:
            observe_prompt = await read_previous_observe_prompt(
                store, session_id, task_id, tenant_id, observe_id, started, head, projection)
            if observe_prompt is not None and prompt_capability_refs(observe_prompt.event.payload):
                last = observe_prompt
    if last is None:
        last = await store.read_last_of_type(
            session_id, EventType.LLM_PROMPT_SENT, task_id=task_id, run_id=actor_run_id,
            origin=EventOrigin.LOOP_ACT, through_position=cut_head, projection=projection)
        if last is None:
            last = await store.read_last_of_type(
                session_id, EventType.LLM_PROMPT_SENT, task_id=task_id, run_id=actor_run_id,
                through_position=cut_head, projection=projection)
            if last is not None:
                payload = last.event.payload
                nested = payload.get("prompt_snapshot")
                purpose = (nested if isinstance(nested, dict) else payload).get("purpose")
                other_origins = (EventOrigin.LOOP_OBSERVE, EventOrigin.LOOP_BACKGROUND_OBSERVE,
                                 EventOrigin.LOOP_COMPACT, EventOrigin.LOOP_RECOGNIZE_INTENT)
                if last.event.origin in other_origins or purpose not in (None, "act"):
                    candidates = []
                    for path in (("purpose",), ("prompt_snapshot", "purpose")):
                        candidates.extend(await store.read_range(
                            session_id, task_id=task_id, run_id=actor_run_id,
                            through_position=cut_head, include_types=(EventType.LLM_PROMPT_SENT,),
                            payload_equals=(path, "act"), projection=projection))
                    last = max((row for row in candidates if row.event.task_id == task_id
                                and (row.event.tenant_id or "default") == tenant_id
                                and row.event.origin not in other_origins),
                               key=lambda row: row.position, default=None)
    if not prefer_prepare:
        def complete(row):
            if row is None or (row.event.tenant_id or "default") != tenant_id:
                return False
            payload = row.event.payload
            return isinstance(payload.get("capability_pins", payload.get("task_pins")), list)

        def actor(row):
            payload = row.event.payload
            nested = payload.get("prompt_snapshot")
            purpose = (nested if isinstance(nested, dict) else payload).get("purpose")
            return (row.event.origin not in (EventOrigin.LOOP_OBSERVE, EventOrigin.LOOP_BACKGROUND_OBSERVE,
                                             EventOrigin.LOOP_RECOGNIZE_INTENT, EventOrigin.LOOP_COMPACT)
                    and purpose in (None, "act"))

        snapshots = [row for row in (prepared, last) if complete(row)]
        floor = max((row.position for row in snapshots), default=0)
        # Mixed-version histories may have a newer legacy event lacking a full
        # snapshot. Only scan the projected interval newer than the known full one.
        for row, kind in ((latest_prepare, EventType.PREPARE_COMPLETED), (last, EventType.LLM_PROMPT_SENT)):
            if row is None or complete(row) or row.position <= floor:
                continue
            candidates = await store.read_range(
                session_id, task_id=task_id, run_id=actor_run_id, after_position=floor,
                through_position=row.position - 1, include_types=(kind,), projection=EventReadProjection({
                    kind: (("capability_pins",), ("task_pins",), ("pin_snapshot_position",),
                           ("purpose",), ("prompt_snapshot", "purpose"))}))
            snapshots.extend(item for item in candidates if item.event.task_id == task_id and complete(item)
                             and (kind == EventType.PREPARE_COMPLETED or actor(item)))
        if snapshots:
            last = max(snapshots, key=lambda row: row.position)
    if last is None and actor_run_id:
        # A run interrupted before its first Prepare may inherit the task's
        # preceding committed pins. Keep the original request cut.
        return await read_task_pin_groups(state, ctx, prefer_prepare=prefer_prepare,
                                          through_position=cut_head, observe_id=observe_id)
    groups = []
    position = 0
    prepared_control_refs = False
    if last is not None and (last.event.tenant_id or "default") == tenant_id:
        payload = last.event.payload
        position = last.position
        snapshot = payload.get("capability_pins", payload.get("task_pins"))
        if isinstance(snapshot, list):
            groups.extend(snapshot)
            prepared_control_refs = (last.event.type == EventType.PREPARE_COMPLETED
                                     and "capability_pins" in payload
                                     and any(ref.get("provider") == ControlCapabilityProvider.name
                                             and "observe" in ref.get("purposes", ())
                                             for group in snapshot for ref in group.get("capabilities", ())))
            cut = payload.get("pin_snapshot_position")
            if type(cut) is int and 0 <= cut <= position:
                position = cut
        else:
            groups.extend({"atomic": False, "capabilities": [ref]}
                          for ref in prompt_capability_refs(payload))
            if last is observe_prompt:
                # Prompt references may omit accepted atomic/non-tool pins.
                position = min((row.position for row in started), default=0)
    if prefer_prepare:
        # An observation starts with the completed Prepare binding. Only pins
        # accepted by that observation extend its execution view.
        receipts = []
        if observe_id:
            receipts = await store.read_range(
                session_id, task_id=task_id, after_position=position, through_position=head,
                include_types=(EventType.CAPABILITY_PINNED,), payload_equals=(("observe_id",), observe_id))
            # Older pin receipts identify the executing observation run only.
            for row in started:
                if not row.event.run_id:
                    continue
                legacy = await store.read_range(
                    session_id, task_id=task_id, run_id=row.event.run_id, after_position=row.position,
                    through_position=head, include_types=(EventType.CAPABILITY_PINNED, EventType.OBSERVE_STARTED,
                                                         "TaskRecapStarted"))
                for item in legacy:
                    if item.event.type != EventType.CAPABILITY_PINNED:
                        break
                    if not item.event.payload.get("observe_id"):
                        receipts.append(item)
            receipts = sorted({row.position: row for row in receipts}.values(), key=lambda row: row.position)
    else:
        receipts = await store.read_range(
            session_id, task_id=task_id, after_position=position, through_position=cut_head,
            include_types=(EventType.CAPABILITY_PINNED,))
    groups.extend(row.event.payload for row in receipts
                  if row.event.task_id == task_id and (row.event.tenant_id or "default") == tenant_id)
    return groups, prepared_control_refs


async def restore_pin_groups(state, ctx, owners, selected, groups, *, template=None, observing=False):
    from ctx_weft.core.capabilities.cache import pin_reference, DuplicateCapabilityName

    cache = ctx.capability_cache
    task_id, agent_id = state.task.id, state.agent.id
    if observing:
        # Keep all members of a possible Observe atomic group. Independent
        # Act-only pins need not be looked up by this observer. Legacy references
        # without purposes are resolved and checked against the live definition.
        observe_groups = []
        for group in groups:
            refs = group.get("capabilities", [])
            visible = [ref for ref in refs if not isinstance(ref.get("purposes"), list)
                       or "observe" in ref["purposes"]]
            if visible:
                observe_groups.append(group if group.get("atomic") else {**group, "capabilities": visible})
        groups = observe_groups
    refs = [ref for group in groups for ref in group.get("capabilities", [])
            if isinstance(ref, dict) and ref.get("provider") and ref.get("id")]
    forbidden = forbidden_by_template(template)
    live = cache.available(agent_id, task_id, forbidden=forbidden)
    present = {(cap.provider, cap.id): cap for cap in live}
    known = {(cap.provider, cap.id): cap for cap in selected}
    existing = known if observing else present
    missing = [ref for ref in refs if ref["provider"] in owners
               and (ref["provider"], ref["id"]) not in existing]
    restored, _ = await CapabilityResolver.resolve_refs(
        missing, providers=owners, ctx=ctx.provider_ctx, cache=cache)
    async with cache.publication_lock(task_id):
        if not observing and getattr(state.task, "status", None) in TERMINAL_TASK_STATUSES:
            return set()
        live = cache.available(agent_id, task_id, forbidden=forbidden)
        # Prefer current bindings when historical requests contain conflicting names.
        names = {cap.qualified_name: cap.id for cap in (*live, *selected)}
        ids = {cap.id: (cap.provider, cap.qualified_name, cap.binding_revision) for cap in (*live, *selected)}
        available = {**restored, **known} if observing else {**restored, **{(cap.provider, cap.id): cap for cap in live}}
        accepted_capabilities = {}
        for group in groups:
            eligible = []
            atomic = group.get("atomic") is True
            for ref in group.get("capabilities", []):
                cap = available.get((ref.get("provider"), ref.get("id")))
                if cap is None or cap.matches_policy(forbidden or set()):
                    continue
                if observing and not atomic and "observe" not in cap.purposes:
                    continue
                identity = (cap.provider, cap.qualified_name, cap.binding_revision)
                if names.get(cap.qualified_name, cap.id) != cap.id or ids.get(cap.id, identity) != identity:
                    continue
                actual = pin_reference(cap)
                if any(actual.get(key) != value for key, value in ref.items() if key in
                       {"qualified_name", "binding_revision", "version"}):
                    continue
                eligible.append(cap)
            if atomic and len(eligible) != len(group["capabilities"]):
                continue
            if observing and not any("observe" in cap.purposes for cap in eligible):
                continue
            try:
                accepted = cache.pin(agent_id, task_id, eligible, atomic=atomic, forbidden=forbidden)
            except (DuplicateCapabilityName, ValueError):
                logger.warning("Cannot restore pin group for task %s", task_id, exc_info=True)
                continue
            for cap in eligible:
                if cap.id in accepted:
                    names[cap.qualified_name] = cap.id
                    ids[cap.id] = (cap.provider, cap.qualified_name, cap.binding_revision)
                    accepted_capabilities[(cap.provider, cap.id)] = cap
        return list(accepted_capabilities.values())


async def restore_task_pin_references(state, ctx, *, observing=False):
    """Initialize shared committed membership before any active run binds definitions."""
    cache = ctx.capability_cache
    if cache.pins_restored(state.task.id):
        return []
    async with cache.publication_lock(state.task.id):
        if (cache.pins_restored(state.task.id)
                or (not observing and getattr(state.task, "status", None) in TERMINAL_TASK_STATUSES)):
            return []
        groups, _ = await read_task_pin_groups(state, ctx)
        cache.restore_references(state.task.id, groups)
        cache.mark_pins_restored(state.task.id)
        return groups


async def restore_observe_pins(state, ctx, options):
    """Bind the original Prepare's task pins for a recovered observation."""
    from ctx_weft.core.capabilities.control_tools import PROVIDER_NAME
    from ctx_weft.core.control.reducers import read_observe_request

    cache = ctx.capability_cache
    if cache is None:
        return
    resolved = ResolvedProviders.for_context(ctx.provider_ctx)
    owners = resolved.by_name if resolved is not None else {p.name: p for p in (ctx.capability_providers or ())}
    store = getattr(ctx, "event_store", None)
    actor_run_id = options.get("actor_run_id") or state.extra.get("actor_run_id", "")
    cut = state.extra.get("observe_request_position")
    observe_id = options.get("observe_id", "")
    if store is not None and cut is None and observe_id:
        try:
            request, payload = await read_observe_request(
                store, state.scope.session_id, state.task.id, observe_id,
                through_position=await store.committed_head(state.scope.session_id),
                request_event_id=options.get("request_event_id", ""))
        except RuntimeError as exc:
            # Legacy Started-only observations have no scheduling intent.
            if options.get("request_event_id") or not str(exc).startswith("Missing observe scheduling intent:"):
                raise
        else:
            cut = request.position
            actor_run_id = payload.get("actor_run_id") or actor_run_id
    await restore_task_pin_references(state, ctx, observing=True)
    groups, prepared_control_refs = await read_task_pin_groups(
        state, ctx, prefer_prepare=True, actor_run_id=actor_run_id, through_position=cut, observe_id=observe_id)
    template = state.extra.get("template")
    forbidden = forbidden_by_template(template) or set()
    control = owners.get(PROVIDER_NAME)
    builtin = []
    if control is not None and not prepared_control_refs:
        # Older Prepare/Prompt snapshots did not record all intrinsic controls.
        from ctx_weft.core.capabilities.cache import pin_reference
        builtin = [cap for cap in await load_builtin_capabilities(control, ctx.provider_ctx, forbidden)
                   if "observe" in cap.purposes]
        recorded = {(ref.get("provider"), ref.get("id"))
                    for group in groups for ref in group.get("capabilities", ())}
        groups = [{"atomic": False, "capabilities": [pin_reference(cap)]}
                  for cap in builtin if (cap.provider, cap.id) not in recorded] + groups
    capabilities = await restore_pin_groups(state, ctx, owners, builtin, groups, template=template, observing=True)
    state.extra["bound_capabilities"] = capabilities
    state.extra["observe_capability_refs"] = {pin_identity(cap) for cap in capabilities if "observe" in cap.purposes}
