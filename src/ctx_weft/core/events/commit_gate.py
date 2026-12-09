"""提交门（spec: event-commit；change reliability-wp3，可靠性方案 §4.5/§4.7）。

required 模式的提交确认点：事件先经本门确认存储提交（WP2 的 ``append_batch``），
成功返回带 position 的 StoredEvent，失败先标记会话健康再抛
``PersistenceUnavailableError``——**通知成功从此等价于提交成功**。

位置：编排层（core/），由 Runtime 构造期经 ``EventBus.attach_commit_gate`` 接进
emit 路径；Provider/总线实现不反向依赖本模块。best_effort 模式不接本门（退回
``attach_persistence`` 的旧观察者路径并告警）——本门只有 required 语义，无双实现。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import Any, Callable

from ctx_weft.protocols.content import extract_blob_refs, retain_blob_refs
from ctx_weft.protocols.events import (
    TRANSIENT_EVENT_TYPES,
    Event,
    EventConflictError,
    EventType,
    PersistenceUnavailableError,
    StoredEvent,
    TransientPersistenceError,
)

logger = logging.getLogger(__name__)

__all__ = ["CommitGate"]

# 会话不可用回调：(session_id, 原始异常) → 由 Runtime 侧标记健康表（先标记后抛，
# 保证任何并发路径读到的健康状态与异常一致）。
OnUnavailable = Callable[[str, BaseException], None]

_BLOB_CONTENT_PATHS = {
    EventType.SESSION_CREATED: ("user_prompt",),
    EventType.SESSION_RESUMED: ("user_prompt",),
    EventType.TASK_CREATED: ("task", "user_prompt"),
    EventType.TASK_REQUEUED: ("user_prompt",),
    EventType.TASK_REVIEWING: ("successor", "task", "user_prompt"),
    EventType.TASK_MESSAGE_APPENDED: ("content",),
    EventType.HITL_RESOLVED: ("message",),
    EventType.HITL_ANSWERED: ("message",),
}


def _published_blob_refs(events):
    # Snapshots and diagnostics can repeat old references; this only holds
    # references published by content and seed writes.
    for event in events:
        if event.type == EventType.AGENT_MEMORY_SEED_REQUESTED:
            for record in event.payload.get("records", ()):
                yield from extract_blob_refs(record["content"])
                for blob in record.get("retained_blobs", ()):
                    yield blob["event_ref"]
        elif (path := _BLOB_CONTENT_PATHS.get(event.type)) is not None:
            content = event.payload
            for key in path:
                content = content.get(key) if isinstance(content, dict) else None
            if isinstance(content, list):
                yield from extract_blob_refs(content)


def retryable_storage_error(error: BaseException) -> bool:
    return isinstance(error, (TransientPersistenceError, ConnectionError, TimeoutError))


def _operation_field(event: Event) -> str | None:
    if event.type == EventType.AGENT_MEMORY_SEED_APPLIED:
        return "seed_id"
    if event.type == EventType.REPLY_FORK_CHECKPOINT_PREPARED or (
        event.type == EventType.OBSERVE_APPLIED and event.payload.get("fork_checkpoint")
    ):
        return "observe_id"
    return None


def _same_operation(left: Event, right: Event) -> bool:
    # These system operations are identified by their envelope and payload.
    # The winning writer owns any delivery metadata added by its event store.
    return replace(left, id=right.id, metadata=right.metadata) == right


@dataclass
class _PendingCommit:
    events: tuple[Event, ...]
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    records: tuple[StoredEvent, ...] | None = None
    confirmed: asyncio.Event = field(default_factory=asyncio.Event)
    attempted: bool = False


class CommitGate:
    """Confirm immutable batches; serialize retries of the same batch only.

    Per-batch locks never enclose event notification. Provider transactions end
    before backoff, and failed/canceled submissions remain available for recovery.
    """

    def __init__(self, event_store: Any, *, on_unavailable: OnUnavailable | None = None,
                 get_blob_store: Callable | None = None,
                 max_attempts: int = 1, base_delay: float = 0.1):
        self._store = event_store
        self._on_unavailable = on_unavailable
        self._get_blob_store = get_blob_store
        self._max_attempts = max_attempts
        self._base_delay = base_delay
        # Include in-flight submissions: recovery cannot clear isolation while
        # an older concurrent commit still has no receipt.
        self._pending: dict[tuple[str, str], _PendingCommit] = {}

    def has_pending(self, session_id: str) -> bool:
        return any(sid == session_id for sid, _ in self._pending)

    async def confirm_pending(self, session_id: str) -> None:
        for (sid, bid), pending in list(self._pending.items()):
            if sid == session_id:
                await self.commit(list(pending.events), batch_id=bid)

    async def wait_confirmation(self, session_id, batch_id):
        pending = self._pending.get((session_id, batch_id))
        if pending is not None:
            await pending.confirmed.wait()

    @staticmethod
    def operation_batch_id(events) -> str | None:
        if len(events) != 1:
            return None
        event = events[0]
        field_name = _operation_field(event)
        if field_name is None:
            return None
        operation_id = event.payload.get(field_name)
        if not isinstance(operation_id, str) or not operation_id:
            raise ValueError(f"{event.type} requires {field_name}")
        key = json.dumps([event.session_id, event.type, operation_id], separators=(",", ":"))
        return "op:" + hashlib.sha256(key.encode()).hexdigest()[:60]

    @staticmethod
    def same_submission(left, right, *, operation: bool = False) -> bool:
        if operation:
            return len(left) == len(right) == 1 and _same_operation(left[0], right[0])
        return tuple(left) == tuple(right)

    async def _read_operation(self, event: Event) -> StoredEvent | None:
        field_name = _operation_field(event)
        rows = await self._store.read_range(
            event.session_id, include_types=(event.type,),
            payload_equals=((field_name,), event.payload[field_name]),
        )
        if not rows:
            return None
        if len(rows) != 1 or not _same_operation(rows[0].event, event):
            raise EventConflictError(f"Conflicting {event.type} for {field_name}={event.payload[field_name]!r}")
        return rows[0]

    async def _submit(self, session_id, bid, pending, *, operation):
        if operation and not pending.attempted:
            existing = await self._read_operation(pending.events[0])
            if existing is not None:
                return (existing,)
        pending.attempted = True
        try:
            blob_store = self._get_blob_store() if self._get_blob_store is not None else None
            async with retain_blob_refs(blob_store, _published_blob_refs(pending.events)):
                receipt = await self._store.append_batch(session_id, bid, list(deepcopy(pending.events)))
        except EventConflictError:
            if operation:
                existing = await self._read_operation(pending.events[0])
                if existing is not None:
                    return (existing,)
            raise
        return receipt.records

    def _unavailable(self, session_id, bid, count, exc):
        logger.error(
            "CommitGate: store append failed for session %s batch %s (%d events): %r",
            session_id, bid, count, exc, exc_info=True)
        if self._on_unavailable is not None:
            try:
                self._on_unavailable(session_id, exc)
            except Exception:
                logger.exception("CommitGate: on_unavailable callback failed")

    async def commit(
        self, events: list[Event], *, batch_id: str = "",
    ) -> list[StoredEvent]:
        """确认一批事件的存储提交。

        - 瞬态事件跳过（返回 []）——它们只为实时流而发，不是持久事实；
        - 单事件调用（窗口外 emit）：batch_id 缺省取 event.id（与 ``append`` 兼容键一致）；
        - 批次调用（commit_provisional）：bus 传入 round batch_id，重试不换；
        - 失败先标记隔离；仅识别出的临时故障按预算原样重试，不执行工具；
        - 预算耗尽保留原批次并抛 ``PersistenceUnavailableError``，不通知成功。
        """
        non_transient = [e for e in events if e.type not in TRANSIENT_EVENT_TYPES]
        if not non_transient:
            return []
        session_id = non_transient[0].session_id
        for e in non_transient:
            if e.session_id != session_id:
                raise ValueError(
                    f"CommitGate: batch spans sessions ({session_id!r} vs "
                    f"{e.session_id!r})——一个批次必须同属一个 session")
        operation_id = self.operation_batch_id(non_transient)
        operation = operation_id is not None and batch_id in ("", non_transient[0].id, operation_id)
        bid = operation_id if operation else batch_id or non_transient[0].id
        key = (session_id, bid)
        pending = self._pending.setdefault(key, _PendingCommit(tuple(deepcopy(non_transient))))
        if not self.same_submission(pending.events, non_transient, operation=operation):
            raise EventConflictError(f"Unconfirmed batch {bid!r} cannot be changed")
        async with pending.lock:
            if pending.records is not None:
                return list(pending.records)
            for attempt in range(self._max_attempts):
                try:
                    records = await self._submit(session_id, bid, pending, operation=operation)
                except asyncio.CancelledError as exc:
                    self._unavailable(session_id, bid, len(non_transient), exc)
                    raise
                except Exception as exc:
                    if operation and isinstance(exc, EventConflictError):
                        if self._pending.get(key) is pending:
                            self._pending.pop(key)
                        raise
                    self._unavailable(session_id, bid, len(non_transient), exc)
                    if retryable_storage_error(exc) and attempt + 1 < self._max_attempts:
                        await asyncio.sleep(min(self._base_delay * 2 ** attempt, 5.0))
                        continue
                    raise PersistenceUnavailableError(
                        f"event commit not confirmed for session {session_id!r} "
                        f"(batch {bid!r}, {len(non_transient)} events); session enters "
                        f"storage_unavailable isolation") from exc
                pending.records = tuple(records)
                pending.confirmed.set()
                if self._pending.get(key) is pending:
                    self._pending.pop(key)
                return list(pending.records)
        raise AssertionError("CommitGate max_attempts must be positive")
