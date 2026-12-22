"""Task-scoped capability pins."""

from __future__ import annotations

import asyncio
import logging
from copy import deepcopy
from dataclasses import dataclass, field

from ctx_weft.core.events.provider_emitter import provider_call
from ctx_weft.protocols.capability import Capability, SkillCapability
from ctx_weft.protocols.events import PersistenceUnavailableError
from ctx_weft.protocols.context import ProviderContext

logger = logging.getLogger(__name__)


class DuplicateCapabilityName(Exception):
    pass


def pin_reference(capability: Capability) -> dict:
    """The identity needed to revalidate an accepted pin after restart."""
    ref = {"provider": capability.provider, "id": capability.id,
           "qualified_name": capability.qualified_name, "binding_revision": capability.binding_revision,
           "purposes": list(capability.purposes)}
    if isinstance(capability, SkillCapability):
        ref["version"] = capability.version
    return ref


def pin_identity(capability: Capability) -> tuple:
    return (capability.provider, capability.id, capability.kind, capability.name,
            capability.qualified_name, capability.binding_revision, getattr(capability, "version", None))


def matches_pin_reference(ref: dict, cap: Capability) -> bool:
    actual = pin_reference(cap)
    return all(actual.get(key) == ref[key]
               for key in ("provider", "id", "qualified_name", "binding_revision", "version") if key in ref)


def forbidden_by_template(template) -> set[str] | None:
    if template is None:
        return None
    return {ref.capability_id for ref in getattr(template, "capability_refs", ()) if ref.mode == "forbidden"}


@dataclass(frozen=True)
class _TaskPin:
    """One accepted binding, even when its live provider is temporarily unavailable."""

    reference: dict
    capability: Capability | None = None

    @property
    def id(self) -> str:
        return self.reference["id"]


@dataclass
class CapabilityCache:
    """A task accumulates capability pins across Prepare, recovery and tool discovery."""

    # CapabilityCachePool 按 tenant/session 分区；本槽只在该分区内跨 agent/run 共享。
    # All task capabilities use the same pins, independent of the discovery source.
    _pinned: dict[str, list[_TaskPin]] = field(default_factory=dict)
    _restored_tasks: set[str] = field(default_factory=set)
    # Singleton groups represent independent pins. Shared members use one slot.
    _pin_groups: dict[str, set[frozenset[str]]] = field(default_factory=dict)
    # Serialize the durable pin acceptance and prompt snapshot for a task.
    _publication_locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    # Standalone callers may supply a default policy. Runs pass their own template policy.
    _forbidden: dict[str, set[str]] = field(default_factory=dict)
    # 默认不限制任务累计数量。单次发现的返回规模由 Provider 控制。
    max_pins: int | None = None

    def set_forbidden(self, agent_id: str, forbidden_ids: set[str]) -> None:
        self._forbidden[agent_id] = set(forbidden_ids)

    def pins_restored(self, task_id: str) -> bool:
        return task_id in self._restored_tasks

    def mark_pins_restored(self, task_id: str) -> None:
        self._restored_tasks.add(task_id)

    def publication_lock(self, task_id: str) -> asyncio.Lock:
        return self._publication_locks.setdefault(task_id, asyncio.Lock())

    def pin_snapshot(self, agent_id: str, task_id: str) -> list[dict]:
        """Freeze all accepted identities, including temporarily unavailable bindings."""
        pins = self._pinned.get(task_id, ())
        by_id = {pin.id: pin for pin in pins}
        order = {pin.id: i for i, pin in enumerate(pins)}
        groups = [group for group in self._pin_groups.get(task_id, ()) if group <= by_id.keys()]
        groups.sort(key=lambda group: sorted(order[cid] for cid in group))
        return [{"atomic": len(group) > 1,
                 "capabilities": [deepcopy(by_id[cid].reference) for cid in sorted(group, key=order.get)]}
                for group in groups]

    def references(self, task_id: str) -> dict[tuple[str, str], dict]:
        return {(pin.reference["provider"], pin.id): pin.reference for pin in self._pinned.get(task_id, ())}

    @staticmethod
    def _matches(pin, cap):
        return (pin is not None and matches_pin_reference(pin.reference, cap)
                and (pin.capability is None or pin_identity(pin.capability) == pin_identity(cap)))

    def matches_pin(self, task_id: str, cap: Capability, *, agent_id="", forbidden=None) -> bool:
        pin = next((pin for pin in self._pinned.get(task_id, ()) if pin.id == cap.id), None)
        return self._matches(pin, cap) and not cap.matches_policy(self._policy(agent_id, forbidden))

    def pin_reference_by_name(self, task_id, qualified_name, *, candidates=()):
        for pin in self._pinned.get(task_id, ()):
            if pin.reference.get("qualified_name") == qualified_name:
                return pin.reference
        # Legacy references may not have a stored qualified name until Prepare.
        for cap in candidates:
            if cap.qualified_name == qualified_name and self.matches_pin(task_id, cap):
                return self.references(task_id)[(cap.provider, cap.id)]
        return None

    def visible_pins(self, agent_id, task_id, capabilities, *, owners=None, forbidden=None):
        """Filter a run's already validated definitions using current in-memory membership."""
        policy = self._policy(agent_id, forbidden)
        current = {pin.id: pin for pin in self._pinned.get(task_id, ())}
        visible = [cap for cap in capabilities if self._matches(current.get(cap.id), cap)
                   and (owners is None or cap.provider in owners) and not cap.matches_policy(policy)]
        _, retained = self._complete_groups(visible, self._pin_groups.get(task_id, ()))
        return [cap for cap in visible if cap.id in retained]

    def materialize_pins(self, task_id, capabilities):
        """Hydrate the accepted bindings during foreground Prepare without changing groups."""
        found = {cap.id: cap for cap in capabilities}
        slot = self._pinned.get(task_id)
        if slot is not None:
            self._pinned[task_id] = [
                _TaskPin(pin_reference(cap), cap) if (cap := found.get(pin.id)) is not None and self._matches(pin, cap)
                else pin for pin in slot]

    def _policy(self, agent_id: str, forbidden: set[str] | None) -> set[str]:
        return self._forbidden.get(agent_id, set()) if forbidden is None else forbidden

    def get_by_qualified_name(
        self, agent_id: str, qualified_name: str, task_id: str = "", *, forbidden=None,
    ) -> Capability | None:
        """Look up a visible tool in the task's pins."""
        return next((cap for cap in self.available(agent_id, task_id, forbidden=forbidden)
                     if cap.qualified_name == qualified_name), None)

    # ── per-task pin 区 ───────────────────────────────────────────────────────

    def pin(self, agent_id: str, task_id: str, caps: list[Capability], *, atomic: bool = False,
            forbidden=None, replace_binding: bool = False) -> list[str]:
        """运行期把能力加进当前 task 的可用面（provider 的 `pin` 事件经 gateway 落到这里）。

        按 id 去重并遵守模板禁用。显式配置 max_pins 时，超限的原子组整批拒绝；
        非原子批次只接受剩余容量内的新能力。返回本批中最终保留的 ID，含先前已固定的项。
        """
        return self._pin(agent_id, task_id, caps, atomic=atomic, apply=True,
                         forbidden=forbidden, replace_binding=replace_binding)

    def preview_pin(self, agent_id: str, task_id: str, caps: list[Capability], *, atomic: bool = False,
                    forbidden=None) -> list[str]:
        return self._pin(agent_id, task_id, caps, atomic=atomic, apply=False, forbidden=forbidden)

    def _pin(self, agent_id, task_id, caps, *, atomic, apply, forbidden, replace_binding=False):
        if not task_id or not caps:
            return []
        forbidden = self._policy(agent_id, forbidden)
        slot = list(self._pinned.get(task_id, ()))
        by_name = {p.reference["qualified_name"]: p.id for p in slot if p.reference.get("qualified_name")}
        index = {pin.id: i for i, pin in enumerate(slot)}
        attempted = {}
        for cap in caps:
            if cap.matches_policy(forbidden):
                continue
            identity = pin_identity(cap)
            if by_name.get(cap.qualified_name, cap.id) != cap.id or attempted.setdefault(cap.id, identity) != identity:
                raise DuplicateCapabilityName(f"Conflicting pin for {cap.id!r}")
            candidate = _TaskPin(pin_reference(cap), cap)
            if cap.id in index:
                old = slot[index[cap.id]]
                if (old.reference["provider"] != cap.provider
                        or (old.capability is not None and old.capability.kind != cap.kind)
                        or (not replace_binding and (not matches_pin_reference(old.reference, cap)
                            or (old.capability is not None and pin_identity(old.capability) != identity)))):
                    raise DuplicateCapabilityName(f"Conflicting pin for {cap.id!r}")
                if replace_binding or old.capability is None:
                    by_name.pop(old.reference.get("qualified_name"), None)
                    slot[index[cap.id]] = candidate
            else:
                index[cap.id] = len(slot)
                slot.append(candidate)
            by_name[cap.qualified_name] = cap.id
        excess = 0 if self.max_pins is None else max(0, len(slot) - self.max_pins)
        if atomic and (excess or any(c.matches_policy(forbidden) for c in caps)):
            raise ValueError("Cannot pin the complete group")
        if excess:
            slot = slot[:max(len(self._pinned.get(task_id, ())), self.max_pins)]
        groups = set(self._pin_groups.get(task_id, ()))
        added = frozenset(c.id for c in caps if not c.matches_policy(forbidden))
        if atomic:
            groups.add(added)
        else:
            groups.update(frozenset((cid,)) for cid in added)
        complete, retained = self._complete_groups(slot, groups)
        accepted = list(dict.fromkeys(c.id for c in caps if c.id in added and c.id in retained))
        if apply:
            self._pin_groups[task_id] = complete
            self._pinned[task_id] = [pin for pin in slot if pin.id in retained]
            logger.info("Capability pin accepted: task=%s batch=%d total=%d",
                        task_id, len(accepted), len(retained))
        return accepted

    @staticmethod
    def _complete_groups(slot, groups):
        ids = {cap.id for cap in slot}
        complete = {g for g in groups if g and g <= ids}
        return complete, set().union(*complete)

    def restore_references(self, task_id: str, groups: list[dict]) -> None:
        """Keep committed references in the task slot before resolving their live definitions."""
        slot = {pin.id: pin for pin in self._pinned.get(task_id, ())}
        accepted_groups = set(self._pin_groups.get(task_id, ()))
        names = {pin.reference["qualified_name"]: pin.id for pin in slot.values()
                 if pin.reference.get("qualified_name")}
        for group in groups:
            refs = group.get("capabilities", [])
            eligible = {}
            group_names = dict(names)
            for ref in refs:
                if not isinstance(ref, dict) or not ref.get("id") or not ref.get("provider"):
                    continue
                cid, name = ref["id"], ref.get("qualified_name")
                old = slot.get(cid)
                if old is not None and any(ref.get(key) != old.reference[key]
                                           for key in ("provider", "qualified_name", "binding_revision", "version")
                                           if key in ref and key in old.reference):
                    continue
                if name and group_names.get(name, cid) != cid:
                    continue
                if old is not None and old.capability is None:
                    eligible[cid] = _TaskPin({**old.reference, **deepcopy(ref)})
                else:
                    eligible[cid] = old or _TaskPin(deepcopy(ref))
                if name:
                    group_names[name] = cid
            if group.get("atomic") is True and len(eligible) != len(refs):
                continue
            if group.get("atomic") is True and eligible:
                accepted_groups.add(frozenset(eligible))
            else:
                accepted_groups.update(frozenset((cid,)) for cid in eligible)
            slot.update(eligible)
            names.update({pin.reference["qualified_name"]: pin.id for pin in eligible.values()
                          if pin.reference.get("qualified_name")})
        if slot:
            self._pinned[task_id] = list(slot.values())
            self._pin_groups[task_id] = accepted_groups

    async def revalidate_pins(self, agent_id, task_id, ctx, *, owners, forbidden=None, selected=()):
        """Validate a run's pins, reusing definitions already fetched by this Prepare."""
        slot = self._pinned.get(task_id)
        if not slot:
            return []
        forbidden = self._policy(agent_id, forbidden)
        by_name = {c.qualified_name: c.id for c in selected}
        by_id = {c.id: c for c in selected}
        known = {(cap.provider, cap.id): cap for cap in selected}
        requests = {}
        for old in slot:
            name = old.reference["provider"]
            if name in owners and (name, old.id) not in known and old.id not in forbidden:
                requests.setdefault(name, []).append(old.id)
        async def listing(name, ids):
            owner = owners.get(name)
            if owner is None:
                return {}
            try:
                with provider_call(ctx, owner):
                    rows = await owner.get(ids, ctx)
                indexed = {}
                for row in rows:
                    if row.id in ids:
                        row.validate_for(name)
                        indexed[row.id] = row if row.id not in indexed else None
                return indexed
            except PersistenceUnavailableError:
                raise
            except Exception:
                logger.warning("Cannot revalidate pins from %s", name, exc_info=True)
                return {}

        results = await asyncio.gather(*(listing(name, ids) for name, ids in requests.items()),
                                       return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        listings = dict(zip(requests, results, strict=True))
        valid = []
        for old in slot:
            name = old.reference["provider"]
            cap = known.get((name, old.id)) or listings.get(name, {}).get(old.id)
            if cap is None or name not in owners:
                continue
            if (not matches_pin_reference(old.reference, cap) or cap.matches_policy(forbidden)
                    or (old.capability is not None and pin_identity(old.capability) != pin_identity(cap))
                    or by_name.get(cap.qualified_name, cap.id) != cap.id
                    or pin_identity(by_id.get(cap.id, cap)) != pin_identity(cap)):
                continue
            valid.append(cap)
        # A foreground Prepare may update a binding while validation awaits I/O.
        async with self.publication_lock(task_id):
            return self.visible_pins(agent_id, task_id, valid, owners=owners, forbidden=forbidden)

    def clear_pins(self, task_id: str) -> None:
        """清掉该 task 的 pin。幂等（重复清、清不存在的 task 都安全）。

        正常路径由任务终态钩子或后台执行退出回调确认可以清理后调用。
        压缩续跑和重试保留同一任务的 pin。
        绕开终态回调的异常路径可能留下残余，随会话缓存分区一起回收。
        """
        self._pinned.pop(task_id, None)
        self._pin_groups.pop(task_id, None)
        self._restored_tasks.discard(task_id)
        lock = self._publication_locks.get(task_id)
        if lock is not None and not lock.locked():
            self._publication_locks.pop(task_id, None)

    def available(self, agent_id: str, task_id: str, *, forbidden=None) -> list[Capability]:
        """Return the visible task pins."""
        policy = self._policy(agent_id, forbidden)
        visible = [pin.capability for pin in self._pinned.get(task_id, ()) if pin.capability is not None
                   and not pin.capability.matches_policy(policy)]
        _, retained = self._complete_groups(visible, self._pin_groups.get(task_id, ()))
        return [cap for cap in visible if cap.id in retained]


@dataclass
class CapabilityCachePool:
    """Runtime-owned tenant/session partitions; never resolve a scope by agent ID."""

    _scopes: dict[tuple[str, str], CapabilityCache] = field(default_factory=dict)

    def for_context(self, ctx: ProviderContext) -> CapabilityCache:
        key = (ctx.tenant_id, ctx.session_id)
        if key not in self._scopes:
            self._scopes[key] = CapabilityCache()
        return self._scopes[key]

    def forget_session(self, session_id: str) -> None:
        for key in [key for key in self._scopes if key[1] == session_id]:
            del self._scopes[key]
