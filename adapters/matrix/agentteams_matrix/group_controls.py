"""Route Matrix supplements through QwenPaw's active session writer."""

import asyncio
from importlib.util import find_spec
import os
from pathlib import Path
import sys
from types import SimpleNamespace

from task_recovery import Recovery, RecoveryConflict


def control_key(identity):
    if "event_key" in identity:
        return identity["event_key"]
    return identity["team_id"], identity["task_id"], identity["generation"]


def report_task_stop(identity):
    common = Path(os.getenv("AGENTTEAMS_PLUGIN_DIR", "/opt/agentteams/plugins/teamharness")) / "mcp/common"
    if str(common) not in sys.path:
        sys.path.insert(0, str(common))
    from task_cli import run
    from task_receipt import task_receipt

    task_id = identity["task_id"]
    result = run({"action": "submit", "taskId": task_id, "team": identity["team_id"],
                  "status": "BLOCKED", "summary": "An authorized operator stopped the current execution."})
    return (task_receipt(result, task_id, "submit") is not None
            and result["task"].get("resultStatus") == "BLOCKED")


async def stream(channel, payload, native, message_run):
    meta = payload["meta"]
    task = meta.get("task_execution")
    group = None
    if not find_spec("group_matrix"):
        async for item in native:
            yield item
        return
    from group_matrix import GroupRun
    if not task:
        group = await asyncio.to_thread(GroupRun.start, "qwenpaw", meta["room_id"],
                                        meta.get("sender_id"), message_run, steer_media=True)
    if not group and not task:
        async for item in native:
            yield item
        return

    identity = task or meta["message_execution"]
    key = control_key(identity)
    messages = channel._task_execution.messages
    turn = {} if task else messages.turns[key]
    turn["group_reply_task"] = None
    pending = []
    producer = asyncio.current_task()
    done = asyncio.Event()
    stop = None
    status = "failed"

    async def watch():
        nonlocal group, stop
        while not done.is_set():
            if not group:
                group = await asyncio.to_thread(GroupRun.start, "qwenpaw", meta["room_id"],
                                                meta.get("sender_id"), message_run, task=task, steer_media=True)
                if group:
                    channel._group_runs[key] = (group, pending)
                else:
                    try:
                        await asyncio.wait_for(done.wait(), 2)
                    except TimeoutError:
                        pass
                    continue
            for control in await asyncio.to_thread(group.poll):
                if stop or done.is_set():
                    await asyncio.to_thread(group.settle, control, "rejected", "run_ending")
                elif control["action"] == "steer":
                    pending.append(control)
                else:
                    stop = control
                    turn["group_stopping"] = True
                    # QwenPaw's heartbeat awaits the SDK in a child task.
                    # Cancel that pull so the stream waits for its cleanup.
                    (turn["group_reply_task"] or producer).cancel()
            if stop:
                return
            try:
                await asyncio.wait_for(done.wait(), 0.5)
            except TimeoutError:
                pass

    if group:
        channel._group_runs[key] = (group, pending)
    watcher = asyncio.create_task(watch())
    try:
        async for item in native:
            if not stop:
                yield item
        if stop:
            raise asyncio.CancelledError
        status = "completed"
    except asyncio.CancelledError:
        if not (task and stop):
            raise
    finally:
        done.set()
        try:
            await watcher
            await native.aclose()
            for control in pending:
                reason = "run_ended" if control.get("native_attempted") else "run_ending"
                await asyncio.to_thread(group.settle, control, "rejected", reason)
            if stop:
                if task:
                    if not await asyncio.to_thread(report_task_stop, identity):
                        await asyncio.to_thread(group.settle, stop, "rejected", "task_report_unconfirmed")
                        raise RecoveryConflict("Interrupted Task report could not be confirmed")
                else:
                    await asyncio.to_thread(messages.matrix.message_cancel, identity)
                await asyncio.to_thread(group.settle, stop, "stopped")
                status = "stopped"
        finally:
            channel._group_runs.pop(key, None)
            if group:
                await asyncio.to_thread(group.close, status)


async def before_reasoning(channel, identity, ctx, agent):
    state = channel._group_runs.get(control_key(identity))
    if not state or not state[1]:
        return
    group, pending = state
    while pending:
        control = pending[0]
        source = control
        if control.get("kind") in {"image", "file"}:
            path = await channel._download_mxc(control["mxc_url"], control["filename"])
            if not path:
                await asyncio.to_thread(group.settle, control, "rejected", "run_ending")
                pending.pop(0)
                continue
            source = {**control, "body": f"{control['body']}\nMatrix attachment: {path}"}
        control["native_attempted"] = True
        await persist_supplement(channel, ctx, agent, group.ledger, group.scope["room"], source)
        await asyncio.to_thread(group.settle, control, "accepted")
        pending.pop(0)


async def persist_supplement(channel, ctx, agent, matrix, room, control):
    from agentscope.message import UserMsg
    from qwenpaw_worker.prompt_origin import revoke

    ref = ctx.session_id
    store = channel._workspace.session
    address = {"session_id": ref, "user_id": room, "channel": channel.channel}
    revoke(room)
    key = control["key"]
    text = (f"[Matrix {control['event_id']}]\nThis is a supplement to the current request. "
            "Keep earlier requirements unless the user explicitly changes them and preserve completed work. "
            "Address the original request and all applicable supplements in one final response.\n\n"
            + control["body"])
    metadata = {"matrix_room_id": room, "matrix_event_id": control["event_id"]}
    message = UserMsg(control["sender"], text, id="matrix:" + key, metadata=metadata)
    native = agent.state_dict()
    original = next((row for row in reversed(native["state"]["context"])
                     if row.get("role") == "user" and row.get("id") != message.id), {})
    if not any(row.get("id") == message.id for row in native["state"]["context"]):
        await agent.observe(message)
        native = agent.state_dict()
    snapshot = {**native, "mode_state": ctx.mode_state}
    await store.save_session_state(**address, agent=SimpleNamespace(state_dict=lambda: snapshot))
    saved = await store.get_session_state_dict(**address, allow_not_exist=False)
    rows = saved["agent"]["state"]["context"]
    matches = [row for row in rows if row.get("id") == message.id]
    if (len(matches) != 1 or matches[0].get("metadata") != metadata
            or [part.get("text") for part in matches[0]["content"]] != [text]):
        raise RecoveryConflict("QwenPaw did not retain the Matrix supplement")
    view = await asyncio.to_thread(matrix.native_input, key)
    await asyncio.to_thread(matrix.native_committed, key, view, ref, Recovery.digest(saved))
    if continue_progress := getattr(channel, "_continue_progress", None):
        continue_progress(ctx, room, control, "\n".join(part.get("text", "") for part in original.get("content", [])
                                                         if part.get("type") == "text"))
