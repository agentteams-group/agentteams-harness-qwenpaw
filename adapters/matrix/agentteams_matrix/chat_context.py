"""Controller-authenticated, on-demand context access for QwenPaw 2."""
import asyncio
import hmac
from dataclasses import dataclass, field

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter(include_in_schema=False)


@dataclass
class RoomControl:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    active: tuple[str, str] | None = None
    last_message: tuple[str, str] | None = None
    job: asyncio.Task | None = None
    compacting: bool = False
    failed: bool = False
    retired: bool = False


def room_control(tracker, room):
    # The tracker survives channel reloads. Use exactly the delivery lock, not
    # a second lock which could race native session saves.
    if not hasattr(tracker, "_agentteams_context_controls"):
        tracker._agentteams_context_controls = {}
    return tracker._agentteams_context_controls.setdefault(room, RoomControl())


async def _usage(channel, room, session_id):
    from qwenpaw.token_usage.turn_usage import _load_agent_state, snapshot_context_usage_for_state
    from qwenpaw.config.config import load_agent_config

    ws = channel._workspace
    state = await _load_agent_state(session=ws.session, session_id=session_id,
                                    user_id=room, channel=channel.channel)
    if not state or not (state.context or state.summary):
        return {}
    # Match QwenPaw's own /history and console instead of accumulating billed tokens.
    stats = await snapshot_context_usage_for_state(state, ws.agent_id)
    if not stats:
        return {}
    config = load_agent_config(ws.agent_id)
    result = {"used_tokens": stats["estimated_tokens"], "window_tokens": stats["max_input_length"]}
    if not config.running.light_context_config.context_compact_config.enabled:
        result["read_only"] = True
    return result


async def _compact(channel, room):
    from qwenpaw.app.agent_context import scoped_session_id
    from qwenpaw.runtime.builtin_commands import collect_builtin_command_specs
    from qwenpaw.runtime.hooks import HookContext
    from qwenpaw.schemas import AgentRequest

    ws = channel._workspace
    session_id = "matrix:" + room
    request = AgentRequest(session_id=session_id, user_id=room, channel=channel.channel)
    ctx = HookContext(request=request, session_id=session_id, agent_id=ws.agent_id,
                      root_session_id=session_id, root_agent_id=ws.agent_id,
                      workspace_dir=ws.workspace_dir, workspace=ws,
                      app_services=getattr(ws, "app_services", None))
    # The built-in command owns model setup, scroll bookkeeping and persistence.
    command = next(spec for spec in collect_builtin_command_specs() if spec.name == "compact")
    with scoped_session_id(session_id):
        result = await command.handler(ctx, "")
    # QwenPaw also reports disabled/no-op/model error as a normal Msg.
    if not result or not (result.get_text_content() or "").startswith("✅ **Compact Complete!**"):
        raise RuntimeError("Native compact did not complete")


async def _room_session(channel, room):
    if not channel._client or room not in channel._client.rooms or channel._managed_sync:
        return False
    if channel.share_session_in_group:
        return True
    # Sender-isolated groups have no single room session. Never select one
    # participant's history for a room-level operation.
    members = await channel._client.joined_members(room)
    return len(getattr(members, "members", [])) == 2


async def _run(control, manager, channel, room):
    try:
        async with control.lock:
            control.compacting = True
            ws = channel._workspace
            if manager.get_loaded_agent(ws.agent_id) is not ws or not await _room_session(channel, room):
                raise RuntimeError("Matrix session changed")
            usage = await _usage(channel, room, "matrix:" + room)
            if not usage or usage.get("read_only"):
                raise RuntimeError("No writable context")
            await _compact(channel, room)
    except Exception:
        control.failed = True
    finally:
        if control.job is asyncio.current_task():
            control.job = None
            control.compacting = False


async def _request(manager, channel, room, action):
    if room not in channel._client.rooms:
        return {"status": "unavailable"}
    control = room_control(channel._workspace.task_tracker, room)
    # Managed message/task sessions are fenced recovery caches, not reusable
    # room threads. The last completed room message remains readable only.
    if channel._managed_sync:
        binding = control.active or control.last_message
        if not binding or binding[1] != room:
            return {"status": "unavailable"}
        if action != "get":
            return {"status": "unsupported", "read_only": True}
        usage = await _usage(channel, room, binding[0])
        if (control.active or control.last_message) is not binding:
            return {"status": "unavailable"}
        if not control.active and not usage:
            return {"status": "unavailable"}
        return {**usage, "status": "busy" if control.active else "ready", "read_only": True}
    if not await _room_session(channel, room):
        return {"status": "unsupported", "read_only": True}
    usage = await _usage(channel, room, "matrix:" + room)
    if action == "cancel" and control.job and not control.compacting:
        control.job.cancel()
        control.job = None
    busy = control.lock.locked()
    if action == "compact" and not control.job:
        if usage.get("read_only"):
            return {"status": "unsupported", "read_only": True}
        if not usage and not busy:
            return {"status": "unavailable"}
        control.failed = False
        control.compacting = not busy
        control.job = asyncio.create_task(_run(control, manager, channel, room))
    if control.job:
        status = "compacting" if control.compacting else "queued"
    elif busy:
        status = "busy"
    elif control.failed:
        status = "failed"
    else:
        status = "ready" if usage else "unavailable"
    return {**usage, "status": status}


@router.post("/context/purge")
async def purge_context(request: Request):
    from .assistant_topics import purge

    manager = request.app.state.multi_agent_manager
    ws = manager.get_loaded_agent("default")
    channel = await ws.channel_manager.get_channel("agentteams_matrix") if ws and ws.channel_manager else None
    token = getattr(channel and channel._client, "access_token", None)
    try:
        if not 0 < int(request.headers.get("Content-Length", "0")) <= 4096:
            return JSONResponse({}, status_code=400)
        room = (await request.json())["room_id"]
        if not isinstance(room, str) or not room.startswith("!") or len(room) > 255:
            return JSONResponse({}, status_code=400)
    except (KeyError, TypeError, ValueError, RecursionError):
        return JSONResponse({}, status_code=400)
    if not token or not hmac.compare_digest(
        request.headers.get("Authorization", "").encode(),
        b"Bearer " + hmac.digest(token.encode(), ("agentteams:topic-purge:v1:" + room).encode(), "sha256").hex().encode(),
    ):
        return JSONResponse({}, status_code=401)
    try:
        ok = await purge(channel, room, room_control(ws.task_tracker, room))
    except Exception:
        return JSONResponse({"purged": False}, status_code=503)
    return JSONResponse({"purged": ok}, status_code=200 if ok else 409)


@router.get("/context")
@router.post("/context/compact")
@router.post("/context/cancel")
async def chat_context(request: Request):
    manager = request.app.state.multi_agent_manager
    ws = manager.get_loaded_agent("default")
    channel = await ws.channel_manager.get_channel("agentteams_matrix") if ws and ws.channel_manager else None
    token = getattr(channel and channel._client, "access_token", None)
    if not token or not hmac.compare_digest(
        request.headers.get("Authorization", "").encode(),
        b"Bearer " + hmac.digest(token.encode(), b"agentteams:chat-context:v1", "sha256").hex().encode(),
    ):
        return JSONResponse({}, status_code=401)
    try:
        if request.method == "GET":
            room, = request.query_params.getlist("room_id")
            action = "get"
        else:
            if not 0 < int(request.headers.get("Content-Length", "0")) <= 4096:
                return JSONResponse({}, status_code=400)
            room = (await request.json())["room_id"]
            action = request.url.path.rsplit("/", 1)[-1]
        if not isinstance(room, str) or not room.startswith("!") or len(room) > 255:
            return JSONResponse({}, status_code=400)
    except (KeyError, TypeError, ValueError, RecursionError):
        return JSONResponse({}, status_code=400)
    try:
        result = await _request(manager, channel, room, action)
    except Exception:
        return JSONResponse({"status": "unavailable"}, status_code=503)
    return JSONResponse(result, headers={"Cache-Control": "no-store"})
