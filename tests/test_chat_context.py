import asyncio
import hmac
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI

from agentteams_matrix import chat_context as context


ROOM = "!a+b:example"
TOKEN = "agent-matrix"
AUTH = {"Authorization": "Bearer " + hmac.digest(TOKEN.encode(), b"agentteams:chat-context:v1", "sha256").hex()}
PATH = "/api/v1/chat/context"


def channel_app():
    tracker = SimpleNamespace()
    channel = SimpleNamespace(channel="agentteams_matrix", _managed_sync=None, share_session_in_group=True,
                              _client=SimpleNamespace(access_token=TOKEN, rooms={ROOM: object()}))
    ws = SimpleNamespace(agent_id="default", task_tracker=tracker,
                         channel_manager=SimpleNamespace(get_channel=AsyncMock(return_value=channel)))
    channel._workspace = ws
    app = FastAPI()
    app.state.multi_agent_manager = SimpleNamespace(get_loaded_agent=lambda _: ws)
    app.include_router(context.router, prefix="/api/v1/chat")
    return channel, app


def test_auth_session_scope_and_read_only(monkeypatch):
    async def run():
        channel, app = channel_app()
        usage = AsyncMock(return_value={"used_tokens": 34, "window_tokens": 100})
        monkeypatch.setattr(context, "_usage", usage)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as c:
            assert (await c.get(PATH, params={"room_id": ROOM})).status_code == 401
            assert (await c.post(PATH + "/compact", headers={"Authorization": "Bearer " + TOKEN},
                                 json={"room_id": ROOM})).status_code == 401
            assert (await c.post(PATH + "/compact", headers=AUTH, json={"room_id": 99})).status_code == 400
            assert (await c.get(PATH, params={"room_id": "!other:s"}, headers=AUTH)).json()["status"] == "unavailable"
            usage.assert_not_awaited()
            response = await c.get(PATH, params={"room_id": ROOM}, headers=AUTH)
            assert response.headers["cache-control"] == "no-store"
            assert response.json() == {"status": "ready", "used_tokens": 34, "window_tokens": 100}
            usage.assert_awaited_once_with(channel, ROOM, "matrix:" + ROOM)
            channel._managed_sync = object()
            assert (await c.get(PATH, params={"room_id": ROOM}, headers=AUTH)).json()["status"] == "unavailable"
            control = context.room_control(channel._workspace.task_tracker, ROOM)
            control.active = ("matrix:message:cache", ROOM)
            result = (await c.get(PATH, params={"room_id": ROOM}, headers=AUTH)).json()
            assert result["read_only"] and result["status"] == "busy"
            assert (await c.post(PATH + "/compact", headers=AUTH, json={"room_id": ROOM})).json()["status"] == "unsupported"
            assert not control.job
            control.active = ("matrix:" + ROOM, "@other:s")
            assert (await c.get(PATH, params={"room_id": ROOM}, headers=AUTH)).json()["status"] == "unavailable"
    asyncio.run(run())


def test_managed_room_keeps_last_message_usage_read_only(monkeypatch):
    async def run():
        channel, _ = channel_app()
        channel._managed_sync = object()
        control = context.room_control(channel._workspace.task_tracker, ROOM)
        from agentteams_matrix.channel import AgentTeamsMatrixChannel, BaseChannel

        ws = channel._workspace
        ws._manager = SimpleNamespace(get_loaded_agent=lambda _: ws)
        ws.chat_manager = SimpleNamespace(get_or_create_chat=AsyncMock(return_value=SimpleNamespace(id="chat")))
        ws.task_tracker.snapshot_active_tasks = AsyncMock(return_value={})
        channel._extract_chat_name = lambda _: "room"
        monkeypatch.setattr(BaseChannel, "_consume_with_tracker", AsyncMock())
        for session in ("matrix:message:one", "matrix:task:two"):
            request = SimpleNamespace(session_id=session, user_id=ROOM, channel_meta={"room_id": ROOM})
            await AgentTeamsMatrixChannel._consume_with_tracker(channel, request, {})
        assert control.active is None
        usage = AsyncMock(return_value={"used_tokens": 34, "window_tokens": 100})
        monkeypatch.setattr(context, "_usage", usage)
        result = await context._request(None, channel, ROOM, "get")
        assert result == {"status": "ready", "read_only": True, "used_tokens": 34, "window_tokens": 100}
        usage.assert_awaited_once_with(channel, ROOM, "matrix:message:one")
        assert (await context._request(None, channel, ROOM, "compact"))["status"] == "unsupported"
        control.active = ("matrix:message:two", ROOM)
        assert (await context._request(None, channel, ROOM, "get"))["status"] == "busy"
        usage.assert_awaited_with(channel, ROOM, "matrix:message:two")
        control.active = None
        control.last_message = ("matrix:message:other", "!other:s")
        assert (await context._request(None, channel, ROOM, "get"))["status"] == "unavailable"
    asyncio.run(run())


def test_queue_cancellation_serialization_and_failure(monkeypatch):
    async def run():
        channel, app = channel_app()
        control = context.room_control(channel._workspace.task_tracker, ROOM)
        monkeypatch.setattr(context, "_usage", AsyncMock(return_value={"used_tokens": 35, "window_tokens": 50}))
        entered, finish = asyncio.Event(), asyncio.Event()

        async def compact(*_):
            entered.set()
            await finish.wait()

        native = AsyncMock(side_effect=compact)
        monkeypatch.setattr(context, "_compact", native)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as c:
            async def post(action):
                return (await c.post(PATH + "/" + action, headers=AUTH, json={"room_id": ROOM})).json()["status"]

            async with control.lock:
                assert await post("compact") == "queued"
                assert await post("cancel") == "busy"
                assert await post("compact") == "queued"
                assert await post("compact") == "queued"
                native.assert_not_awaited()
            await asyncio.wait_for(entered.wait(), timeout=2)
            assert control.lock.locked()
            assert await post("cancel") == "compacting"
            finish.set()
            await control.job
            native.assert_awaited_once()
            native.side_effect = RuntimeError("private")
            assert await post("compact") == "compacting"
            await control.job
            assert (await c.get(PATH, params={"room_id": ROOM}, headers=AUTH)).json()["status"] == "failed"
    asyncio.run(run())


def test_pinned_qwenpaw_session_and_compact_command(monkeypatch, tmp_path):
    """Real QwenPaw estimator, command dispatcher, and session store; no live model."""
    from agentscope.message import Msg
    from agentscope.state import AgentState
    from qwenpaw.agents import command_handler
    from qwenpaw.app.chats.session import SafeJSONSession
    from qwenpaw.config import config
    from qwenpaw.runtime._state_utils import StateProxy

    settings = SimpleNamespace(id="default", name="sample", running=SimpleNamespace(
        light_context_config=config.LightContextConfig(strategy="native")))
    monkeypatch.setattr(config, "load_agent_config", lambda _: settings)
    monkeypatch.setattr(config, "get_model_max_input_length", lambda _: 10000)
    monkeypatch.setattr(command_handler, "load_agent_config", lambda _: settings)

    async def model(self, _):
        async def compress(*args, **kwargs):
            self._state.summary = "Earlier context"
            self._state.context = self._state.context[-1:]
        return SimpleNamespace(compress_context=compress)

    monkeypatch.setattr(command_handler.CommandHandler, "_build_tmp_agent", model)

    async def run():
        channel, _ = channel_app()
        ws = channel._workspace
        ws.session = SafeJSONSession(str(tmp_path))
        ws.workspace_dir = tmp_path
        state = AgentState()
        state.context.extend([Msg(name="human", role="user", content=[{"type":"text", "text":"earlier " * 500}]),
                              Msg(name="bot", role="assistant", content=[{"type":"text", "text":"recent"}])])
        proxy = StateProxy()
        proxy.data = {"state": state.model_dump(mode="json"), "mode_state": {"mode": "coding"}}
        key = dict(session_id="matrix:" + ROOM, user_id=ROOM, channel=channel.channel)
        await ws.session.save_session_state(**key, agent=proxy)
        before = await context._usage(channel, ROOM, key["session_id"])
        assert before["window_tokens"] == 10000 and before["used_tokens"] > 100
        await context._compact(channel, ROOM)
        after = await context._usage(channel, ROOM, key["session_id"])
        assert 0 < after["used_tokens"] < before["used_tokens"]
        saved = (await ws.session.get_session_state_dict(**key))["agent"]
        assert saved["mode_state"] == {"mode": "coding"}
        assert saved["state"]["summary"] == "Earlier context" and len(saved["state"]["context"]) == 1

    asyncio.run(run())


def test_native_plugin_mounts_authenticated_api():
    from adapters.matrix.plugin import plugin
    from qwenpaw.plugins.api import PluginApi
    from qwenpaw.plugins.registry import PluginRegistry

    async def run():
        app = FastAPI()
        channel, mock_app = channel_app()
        app.state.multi_agent_manager = mock_app.state.multi_agent_manager
        registry = PluginRegistry()
        registry.set_plugin_http_app(app)
        api = PluginApi("agentteams_matrix", {})
        api.set_registry(registry)
        plugin.register(api)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as c:
            assert (await c.get(PATH, params={"room_id": ROOM})).status_code == 401
            result = await c.get(PATH, params={"room_id": "!other:s"}, headers=AUTH)
            assert result.json() == {"status": "unavailable"}

    asyncio.run(run())


def test_automatic_compaction_uses_current_run_and_never_publishes_a_threshold_check():
    from agentteams_matrix.session_receipts import SessionReceiptMiddleware
    from agentteams_matrix.channel import AgentTeamsMatrixChannel

    async def run():
        channel, _ = channel_app()
        channel._room_send_with_retry = AsyncMock()
        channel.show_tool_calls = True
        channel._progress_for_run = lambda *args: AgentTeamsMatrixChannel._progress_for_run(channel, *args)
        meta = {"event_id": "$start", "room_id": ROOM, "org.agentteams.run_id": "active"}
        middleware = SessionReceiptMiddleware(SimpleNamespace(
            workspace=channel._workspace, request=SimpleNamespace(channel_meta=meta)))
        agent = SimpleNamespace(state=SimpleNamespace(context=[], summary="private"))
        await middleware.on_compress_context(agent, {}, AsyncMock())
        channel._room_send_with_retry.assert_not_awaited()

        async def summarize():
            agent.state.summary = "new private summary"

        await middleware.on_compress_context(agent, {}, summarize)
        channel._room_send_with_retry.assert_awaited_once()
        content = channel._room_send_with_retry.await_args.args[2]
        assert "private" not in str(content)
        event = content["org.agentteams.run"]
        assert event["run_id"] == "active"
        block, = event["blocks"]
        assert block["tool_name"] == "context_compaction" and block["status"] == "succeeded"

    asyncio.run(run())
