"""Authorize private assistant rooms against immutable Matrix creator and live metadata."""
import asyncio
import os
from urllib.parse import quote


def classify(events, agent, sender, role):
    state = {e["type"]: e for e in events if e.get("state_key") == "" and e.get("type")}
    meta = state.get("room.meta", {})
    data = meta.get("content") or {}
    kind = data.get("roomKind")
    if kind != "assistant_topic" and not (kind == "direct_room" and role == "manager" and data.get("managerName")):
        return "ordinary"
    if meta.get("sender") != agent or state.get("m.room.create", {}).get("sender") != agent:
        return "deny"
    if kind == "assistant_topic":
        if data.get("assistantId") != agent or not data.get("conversationId"):
            return "deny"
        owner = data.get("ownerId")
    else:
        if (data.get("manager") or {}).get("userId") != agent:
            return "deny"
        owner = (data.get("admin") or {}).get("userId")
    if not sender or not sender.startswith("@") or owner != sender or sender == agent:
        return "deny"
    return "manager" if role == "manager" else "leader" if role in ("leader", "team_leader") else "deny"


async def admission(room, agent, sender):
    if not os.getenv("TEAMHARNESS_RUNTIME_CONFIG"):
        return "ordinary"
    from group_matrix import GroupRun, _config
    member = (await asyncio.to_thread(_config)).get("member") or {}
    if room == member.get("personalRoomId"):
        return "ordinary"
    state = await asyncio.to_thread(GroupRun._matrix_request, "GET",
                                    "/_matrix/client/v3/rooms/" + quote(room, safe="") + "/state")
    return classify(state, agent, sender, member.get("role"))


MANAGER_CONTEXT = ("Verified private Manager conversation. For credential setup use gateway-management in "
                   "this room with the Matrix sender as recipient. The Controller verifies admin/L1 access.\n")


async def purge(channel, room, control):
    from pathlib import Path
    from qwenpaw.app.chats.session import session_relative_paths

    ws = channel._workspace
    pending = getattr(ws.task_tracker, "_agentteams_matrix_deliveries", {})
    if (control.active or control.job or control.lock.locked()
            or any(uid == room and not task.done() for (_, uid, _), task in pending.items())):
        return False
    async with control.lock:
        chats = await ws.chat_manager.list_chats(user_id=room, channel=channel.channel)
        active = await ws.task_tracker.snapshot_active_tasks()
        if any(c.id in active or c.user_id != room or c.channel != channel.channel for c in chats):
            return False
        root = Path(ws.session.save_dir).resolve()
        # The SDK's delete_chats removes only the routing index. Delete both
        # legacy and current transcript paths before dropping the retry key.
        for session in {"matrix:" + room, *(c.session_id for c in chats)}:
            for relative in session_relative_paths(session, room, channel.channel):
                path = root / relative
                if not path.resolve().is_relative_to(root):
                    return False
                path.unlink(missing_ok=True)
        if chats and not await ws.chat_manager.delete_chats([c.id for c in chats]):
            return False
        control.last_message = None
        control.retired = True
        return True
