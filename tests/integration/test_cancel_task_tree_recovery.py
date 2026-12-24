
from tests._recovery import recover_fixture_session
"""cancel_agent cancels the current task tree without selecting unrelated tasks."""

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest

from ctx_weft.core.assembler.assembler import AssemblerDeps
from ctx_weft.core.control.reducers import prune_view_for_snapshot, rebuild_view, reduce_events
from ctx_weft.protocols import MemoryAddress, MemoryKind, MemoryScope, ProviderContext, load_records
from ctx_weft.providers.events.store.sql import open_sqlite_event_store
from ctx_weft.providers.memory.sql.provider import open_sqlite_memory
from tests._initialization import initialize_all
from tests._snapshot_helpers import seed_snapshot
from tests.assembler_testkit import compile_prompt, prompt_request, recalled_blocks
from tests.integration._cancel_tree_worker import make_tree_runtime

WORKER = Path(__file__).with_name("_cancel_tree_worker.py")
BASELINE = None


async def run_tree(path, cut, *, recovering=False, task_api=False):
    modes = (["recover"] if recovering else []) + (["task-api"] if task_api else [])
    result = await asyncio.to_thread(subprocess.run, [sys.executable, str(WORKER), str(path), cut, *modes],
        capture_output=True, text=True, cwd=WORKER.parents[2], timeout=35)
    assert result.returncode == (0 if cut == "none" or cut.endswith("commit_failed") else 73), result.stdout + result.stderr


async def recover(store, memory, snapshot):
    if snapshot:
        await seed_snapshot(store, "tree-session", prune_view_for_snapshot(await rebuild_view(store, "tree-session")),
                            cut=await store.committed_head("tree-session"))
    rt, llm = make_tree_runtime(store, memory, recovering=True)
    await initialize_all(rt)
    root = (await rt.get_session("tree-session")).data.root_agent_id
    await recover_fixture_session(rt, root, session_id="tree-session")
    tm = rt._task_managers["tree-session"]
    while tm._background_asyncio_tasks:
        await asyncio.gather(*list(tm._background_asyncio_tasks))
    assert llm.actors == 0
    return rt, root


async def cancel_content(store, memory):
    rows = await store.read_range("tree-session")
    view = reduce_events([r.event for r in rows], "")
    tree = [t for t in view.tasks.values() if str(t.user_prompt).startswith("TREE")]
    names = {t.id: str(t.user_prompt) for t in tree}
    result = []
    for aid in {t.assigned_agent_id or t.creator_agent_id for t in tree}:
        records = await load_records(memory, MemoryAddress(session_id="tree-session", agent_id=aid),
            MemoryScope.AGENT, ProviderContext(session_id="tree-session", tenant_id="default"),
            kinds=[MemoryKind.CONVERSATION_TURN])
        for record in records:
            if record.metadata.get("finish_policy", {}).get("outcome") != "cancelled":
                continue
            content = str(record.content)
            for tid, name in names.items():
                content = content.replace(tid, name)
            result.append((names[record.metadata["origin_task_id"]], record.role, content))
    return sorted(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("snapshot", [False, True])
@pytest.mark.parametrize("cut", ["none", "agent_terminated", "root_canceled", "descendant_canceled", "cancel_slot", "finalized",
    "agent_commit_failed", "task_cancel_commit_failed", "task_cancel_commit_failed_crash",
    "child_cancel_commit_failed", "child_cancel_commit_failed_crash",
    "finalized_commit_failed", "finalized_commit_failed_crash", "recovery_cancel_slot", "recovery_finalized"])
async def test_task_tree_cancellation_recovers(tmp_path, tmp_path_factory, snapshot, cut):
    global BASELINE
    if BASELINE is None:
        baseline_path = tmp_path_factory.mktemp("normal_cancel_tree")
        await run_tree(baseline_path, "none")
        async with open_sqlite_event_store(baseline_path / "events.db") as store:
            async with open_sqlite_memory(baseline_path / "memory.db") as memory:
                BASELINE = await cancel_content(store, memory)
    expected = BASELINE
    if cut.startswith("recovery_"):
        await run_tree(tmp_path, "agent_terminated")
        await run_tree(tmp_path, cut.removeprefix("recovery_"), recovering=True)
    else:
        await run_tree(tmp_path, cut)
    async with open_sqlite_event_store(tmp_path / "events.db") as store:
        async with open_sqlite_memory(tmp_path / "memory.db") as memory:
            rt, root = await recover(store, memory, snapshot)
            rows = await store.read_range("tree-session")
            view = reduce_events([r.event for r in rows], "")
            tree = [t for t in view.tasks.values() if str(t.user_prompt).startswith("TREE")]
            unrelated = [t for t in view.tasks.values() if str(t.user_prompt).startswith("UNRELATED")]
            assert len(tree) == 3 and all(t.status == "CANCELED" and t.finalized for t in tree)
            assert len(unrelated) == 2 and all(t.status != "CANCELED" for t in unrelated)
            assert view.agents[root].status == "terminated"
            terminated, = [r for r in rows if r.event.type == "AgentTerminated"]
            assert terminated.event.agent_id == root
            assert all(a.status != "terminated" for aid, a in view.agents.items() if aid != root)
            assert all(rt._agent_lifecycle_manager.status_of(aid) != "terminated"
                       for aid in view.agents if aid != root)
            assert all(view.agents[t.assigned_agent_id].status != "terminated" for t in unrelated)
            assert not view.pending_observe and not view.hitl.pending and not view.open_runs
            for task in tree:
                canceled, = [r for r in rows if r.event.type == "TaskCanceled" and r.event.task_id == task.id]
                finalized, = [r for r in rows if r.event.type == "TaskFinalized"
                              and r.event.task_id == task.id and r.event.payload.get("outcome") == "cancelled"]
                assert terminated.position < canceled.position < finalized.position
                runs = [r.event.run_id for r in rows if r.event.type == "RunStarted"
                        and r.event.origin != "loop.background_observe" and r.event.task_id == task.id]
                for run in runs:
                    finished = next(r for r in rows if r.event.type == "RunFinished" and r.event.run_id == run)
                    assert finished.position < canceled.position
            assert await cancel_content(store, memory) == expected
            head = await store.committed_head("tree-session")
            await recover(store, memory, False)
            assert await store.committed_head("tree-session") == head
            assert await cancel_content(store, memory) == expected


@pytest.mark.parametrize("cut", ["root_canceled", "cancel_slot", "cancel_observe_completed"])
@pytest.mark.parametrize("snapshot", [False, True])
async def test_public_cancel_task_recovers_memory_without_terminating_root(tmp_path, snapshot, cut):
    normal = tmp_path / "normal"
    normal.mkdir()
    await run_tree(normal, "none", task_api=True)
    async with open_sqlite_event_store(normal / "events.db") as store:
        async with open_sqlite_memory(normal / "memory.db") as memory:
            expected = await cancel_content(store, memory)
    assert len(expected) == 6

    await run_tree(tmp_path, cut, task_api=True)
    sid = "tree-session"
    async with open_sqlite_event_store(tmp_path / "events.db") as store:
        async with open_sqlite_memory(tmp_path / "memory.db") as memory:
            rt, root = await recover(store, memory, snapshot)
            rows = await store.read_range(sid)
            view = reduce_events([row.event for row in rows], sid)
            tasks = [task for task in view.tasks.values() if str(task.user_prompt).startswith("TREE")]
            assert len(tasks) == 3 and all(task.status == "CANCELED" and task.finalized for task in tasks)
            requests = [row for row in rows
                        if row.event.type == "ObserveRequested" and row.event.payload.get("boundary") == "cancel_recap"]
            assert len(requests) == 1
            request_event = requests[0]
            canceled = [row for row in rows
                        if row.event.type == "TaskCanceled" and row.event.task_id == request_event.event.task_id]
            assert len(canceled) == 1 and canceled[0].position + 1 == request_event.position
            assert canceled[0].event.payload["reason"] == "cancel tree"
            assert (await rt.get_task(sid, request_event.event.task_id)).data.error == "cancel tree"
            assert not rt._task_managers[sid]._pending_task_cancels
            assert (await rt.get_agent(root, session_id=sid)).data.state.status == "idle"
            assert not view.hitl.pending and not view.open_runs
            assert await cancel_content(store, memory) == expected

            next_id = "next-scheduled-task"
            scope = MemoryAddress(session_id=sid, agent_id=root, task_id=next_id)
            ctx = ProviderContext(session_id=sid, tenant_id="default", agent_id=root, task_id=next_id)
            request = prompt_request(task_id=next_id, scope=scope)
            request.task.user_prompt = "Next scheduled round"
            request.task.user_prompt_in_memory = False
            blocks = await recalled_blocks(request, AssemblerDeps(memory, [], ctx))
            assembled = compile_prompt(blocks, request)
            text = "\n".join(str(message.content) for message in assembled.messages)
            old_root = next(task for task in tasks if task.assigned_agent_id == root and not task.parent_task_id)
            marker = f'<task_finish task_id="{old_root.id}"'
            assert text.count(marker) == 1
            assert 'outcome="cancelled"' in text.split(marker, 1)[1].split(">", 1)[0]
            assert text.index(marker) < text.index("Next scheduled round")
            assert text.count("CANCEL RECAP FROM MODEL") == 1

            head = await store.committed_head(sid)
            await recover(store, memory, False)
            assert await store.committed_head(sid) == head
            assert await cancel_content(store, memory) == expected


async def test_task_cancel_signal_is_lost_on_crash_before_terminal_commit(tmp_path):
    await run_tree(tmp_path, "stop_signal", task_api=True)
    sid = "tree-session"
    async with open_sqlite_event_store(tmp_path / "events.db") as store:
        async with open_sqlite_memory(tmp_path / "memory.db") as memory:
            rt, _ = await recover(store, memory, False)
            events = [row.event for row in await store.read_range(sid)]
            assert not any(event.type in {"TaskCanceled", "TaskCancelRequested"} for event in events)
            assert not any(event.type == "ObserveRequested" and event.payload.get("boundary") == "cancel_recap"
                           for event in events)
            view = await rebuild_view(store, sid)
            root = next(task for task in view.tasks.values() if str(task.user_prompt) == "TREE ROOT")
            assert root.status in {"SUSPENDED", "INTERRUPTED"}
            assert root.error != "cancel tree"
            assert not rt._task_managers[sid]._pending_task_cancels
