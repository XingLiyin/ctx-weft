"""The first input shares the same commit boundary as later rounds."""


from __future__ import annotations

import asyncio

import pytest

from ctx_weft.core.models.config import RuntimeConfig
from ctx_weft.core.runtime import SessionStartParams
from ctx_weft.protocols import LLMChunk, ToolCall
from ctx_weft.protocols.events import EventType
from ctx_weft.providers.llm.adapters.mock import MockLLMAdapter, MockResponse
from ctx_weft.providers.memory.in_memory import InMemoryMemoryProvider
from tests._event_helpers import all_events
from tests._initialization import initialize_all
from tests.integration.test_minimal_loop import (
    InlineAgentTemplateProvider,
    make_echo_template,
    make_runtime,
)


_MOCK_CONTEXT_LIMIT = 100_000


class _StallsFirstActLLM(MockLLMAdapter):
    """第一次 act 调用卡在首个 chunk 之前；`stalling` 关掉后一切照常。

    `recognize_intent` 那一路不卡——它是旁路快照，本用例正要看它有没有起飞。
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.stalling = True
        self.stalled = asyncio.Event()
        self.sidecar_calls = 0

    @staticmethod
    def _is_sidecar(request) -> bool:
        tools = getattr(request, "tools", None) or []
        return any(getattr(t, "name", "") == "control__update_task_metadata" for t in tools)

    def complete(self, request, stream=True):
        self.last_request = request
        if self._is_sidecar(request):
            self.sidecar_calls += 1
            return super().complete(request, stream=stream)
        if not self.stalling:
            return super().complete(request, stream=stream)

        async def _gen():
            self.stalled.set()
            await asyncio.Event().wait()
            yield LLMChunk(kind="token", text="unreachable")  # pragma: no cover

        return _gen()


class _NamesTasksLLM(_StallsFirstActLLM):
    """Fill real metadata without consuming the actor's response script."""

    def complete(self, request, stream=True):
        if self._is_sidecar(request):
            self.sidecar_calls += 1
            return self._stream(MockResponse(tool_calls=[ToolCall(
                id=f"metadata_{self.sidecar_calls}",
                name="control__update_task_metadata",
                arguments={"title": f"Task {self.sidecar_calls}",
                           "description": f"Goal {self.sidecar_calls}",
                           "session_goal": f"Session goal {self.sidecar_calls}"},
            )]), request)
        return super().complete(request, stream=stream)


def _runtime(llm):
    resolver = InlineAgentTemplateProvider()
    resolver.register(make_echo_template())
    rt = make_runtime(llm=llm, agent_provider=resolver,
                      config=RuntimeConfig(llm_self_heal_max_attempts=1))
    rt.providers.register_memory(InMemoryMemoryProvider())
    return rt


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_for_model", [False, True])
@pytest.mark.parametrize("unattended", [False, True])
async def test_pause_discards_first_message(wait_for_model: bool, unattended: bool) -> None:
    llm = _StallsFirstActLLM(
        responses=[MockResponse(text="replacement answer") for _ in range(8)],
        observer_verdict="success",
        context_limit=_MOCK_CONTEXT_LIMIT,
    )
    rt = _runtime(llm)
    try:
        original = "withdrawn first request"
        first = await rt.start_session(SessionStartParams.create(
            template_id="agent:tpl_echo", user_prompt=original, unattended=unattended))
        sid, aid = first.session_id, first.agent_id
        tm = rt._task_managers[sid]
        assert tm.is_round_open(first.task_id)

        if wait_for_model:
            await asyncio.wait_for(llm.stalled.wait(), timeout=5)
            assert rt._agent_lifecycle_manager.record_of(aid).status == "running"

        assert await rt.pause_session(sid) is True
        async with asyncio.timeout(5):
            while tm.get_task(first.task_id) is not None:
                await asyncio.sleep(0.01)

        events = await all_events(rt.event_store, sid)
        assert [event.type for event in events] == [
            EventType.SESSION_CREATED, EventType.AGENT_INSTANTIATED,
        ]
        assert events[0].payload["user_prompt"] == ""
        assert llm.sidecar_calls == 0
        assert sid not in rt._pausing and sid not in rt._pause_claimed
        assert not await rt.list_pending_hitl(session_id=sid)
        root = (await rt.get_session(sid)).data.state.root_agent
        assert root.agent_id == aid and root.state.status == "idle"
        assert root.state.current_task is None

        llm.stalling = False
        replacement = await rt.send_message(aid, "replacement request", session_id=sid)
        assert replacement.task_id != first.task_id
        await replacement.wait_for_finish(timeout=5)
        events = await all_events(rt.event_store, sid)
        assert [event.task_id for event in events if event.type == EventType.TASK_CREATED] == [
            replacement.task_id,
        ]
        assert all(original not in str(event.payload) for event in events)
        assert llm.sidecar_calls >= 1
    finally:
        await rt.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("pause_before_commit", [False, True])
async def test_new_task_branch_recognizes_intent_after_commit(pause_before_commit) -> None:
    """Each new user task gets metadata; a discarded turn never launches recognition."""
    # `observer_verdict="success"`：actor 回一段正文就收尾，而 2026-09-28 起纯文本不再被机械
    # 判 success（`_mechanical_verdict` 判 continue）——下面那句「前提：root task 已终态」
    # 需要它真的终结。
    llm = _NamesTasksLLM(
        responses=[MockResponse(text=f"answer {i}") for i in range(12)],
        observer_verdict="success",
        context_limit=_MOCK_CONTEXT_LIMIT)
    llm.stalling = False
    rt = _runtime(llm)

    # `unattended=True` → root task 的纯文本回合即产出，跑完落终态。
    await initialize_all(rt)
    handle = await rt.start_session(SessionStartParams.create(
        template_id="agent:tpl_echo", user_prompt="第一句",
         unattended=True))
    sid, aid = handle.session_id, handle.agent_id
    await asyncio.sleep(0.8)

    tm = rt._task_managers[sid]
    root_task_id = rt._agent_lifecycle_manager.record_of(aid).current_task_id
    assert tm.get_task(root_task_id).status == "FINISHED", "前提：root task 已终态"
    root_task = tm.get_task(root_task_id)
    assert root_task.title == "Task 1"
    assert llm.sidecar_calls == 1

    # root 已终态 → 这条新消息走「新建 task」那条分支，**会开未提交窗口**。
    llm.stalling = pause_before_commit
    await initialize_all(rt)
    turn = await rt.send_message(aid, "第二句", session_id=sid)
    new_task = tm.get_task(turn.task_id)
    assert new_task is not None and new_task.parent_task_id is None
    assert new_task.user_prompt == "第二句"

    if pause_before_commit:
        await asyncio.wait_for(llm.stalled.wait(), timeout=5.0)
        assert new_task.title == ""
        assert tm.is_round_open(new_task.id)
        assert llm.sidecar_calls == 1
        await initialize_all(rt)
        assert await rt.pause_session(sid) is True
        async with asyncio.timeout(5.0):
            while tm.get_task(new_task.id) is not None:
                await asyncio.sleep(0.02)
        assert llm.sidecar_calls == 1
        events = await all_events(rt.event_store, sid)
        assert not any(e.task_id == new_task.id for e in events)

        # A later accepted message must still get its own metadata.
        llm.stalling = False
        await initialize_all(rt)
        turn = await rt.send_message(aid, "第三句", session_id=sid)
        new_task = tm.get_task(turn.task_id)
        assert new_task is not None

    async with asyncio.timeout(5.0):
        while new_task.title != "Task 2" or new_task.status != "FINISHED":
            await asyncio.sleep(0.02)
    assert llm.sidecar_calls == 2
    assert new_task.description == "Goal 2"
    assert root_task.title == "Task 1"
    events = await all_events(rt.event_store, sid)
    task_events = [e for e in events if e.task_id == new_task.id]
    created = next(e for e in task_events if e.type == EventType.TASK_CREATED)
    assert created.payload["task"]["title"] == ""
    types = [e.type for e in task_events]
    assert types.index(EventType.TASK_CREATED) < types.index(EventType.RECOGNIZE_INTENT_STARTED)
    assert types.count(EventType.RECOGNIZE_INTENT_STARTED) == 1
