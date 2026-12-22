from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as Obj
from unittest import TestCase, IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from agentteams_matrix.chat_context import RoomControl

from agentteams_matrix.assistant_topics import classify, purge


class IdentityTests(TestCase):
    def test_tampered_rooms_are_not_private(self):
        events = [
            dict(type="m.room.create", state_key="", sender="@agent:a"),
            dict(type="room.meta", state_key="", sender="@agent:a",
                 content=dict(roomKind="assistant_topic", ownerId="@a:a", conversationId="t", assistantId="@agent:a")),
        ]
        self.assertEqual(classify(events, "@agent:a", "@a:a", "manager"), "manager")
        self.assertEqual(classify(events, "@agent:a", "@a:a", "team_leader"), "leader")
        self.assertEqual(classify(events, "@agent:a", "@a:a", "worker"), "deny")
        self.assertEqual(classify(events, "@agent:a", "@b:a", "manager"), "deny")
        self.assertEqual(classify(events, "@agent:b", "@a:a", "manager"), "deny")
        for item in events:
            item["sender"] = "@b:a"
            self.assertEqual(classify(events, "@agent:a", "@a:a", "manager"), "deny")
            item["sender"] = "@agent:a"
        self.assertEqual(classify([], "@agent:a", "@a:a", "manager"), "ordinary")



class PurgeTests(IsolatedAsyncioTestCase):
    async def test_busy_restart_and_retry(self):
        from qwenpaw.app.chats.session import SafeJSONSession
        with TemporaryDirectory() as tmp:
            session = SafeJSONSession(tmp)
            spec = Obj(id="one", channel="matrix", user_id="!topic:s", session_id="matrix:message:123")
            manager = Obj(list_chats=AsyncMock(return_value=[spec]), delete_chats=AsyncMock(return_value=True))
            ws = Obj(chat_manager=manager, session=session, task_tracker=Obj(snapshot_active_tasks=AsyncMock(return_value={})))
            channel = Obj(_workspace=ws, channel=spec.channel)
            target = Path(session._get_save_path(spec.session_id, spec.user_id, channel.channel))
            main = Path(session._get_save_path(spec.session_id, "!main:s", channel.channel))
            for path in (target, main):
                path.write_text("example")
            control = RoomControl()
            async with control.lock:
                self.assertFalse(await purge(channel, spec.user_id, control))
            self.assertTrue(target.exists())
            self.assertTrue(await purge(channel, spec.user_id, control))
            manager.delete_chats.assert_awaited_once_with(["one"])
            manager.list_chats.return_value = []
            self.assertTrue(await purge(channel, spec.user_id, RoomControl()))
            self.assertFalse(target.exists())
            self.assertTrue(main.exists())

    async def test_purge_signature_cannot_be_replayed_for_another_room(self):
        import hmac
        import httpx
        from fastapi import FastAPI
        from agentteams_matrix.chat_context import router
        channel = Obj(channel="matrix", _client=Obj(access_token="key"))
        ws = Obj(task_tracker=Obj(snapshot_active_tasks=AsyncMock(return_value={})),
                 session=Obj(save_dir="/unused"),
                 chat_manager=Obj(list_chats=AsyncMock(return_value=[])),
                 channel_manager=Obj(get_channel=AsyncMock(return_value=channel)))
        channel._workspace = ws
        app = FastAPI()
        app.include_router(router)
        app.state.multi_agent_manager = Obj(get_loaded_agent=lambda _: ws)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            signed = "Bearer " + hmac.digest(b"key", b"agentteams:topic-purge:v1:!one:s", "sha256").hex()
            for room, status in (("!two:s", 401), ("!one:s", 200)):
                with TemporaryDirectory() as directory:
                    ws.session.save_dir = directory
                    result = await client.post("/context/purge", json={"room_id": room}, headers={"Authorization": signed})
                    self.assertEqual(result.status_code, status)


class StandaloneTests(IsolatedAsyncioTestCase):
    async def test_unmanaged_channel_needs_no_private_room_module(self):
        import os
        import sys
        from unittest.mock import patch
        from agentteams_matrix import channel

        with patch.dict(os.environ), patch.dict(sys.modules, {"agentteams_matrix.assistant_topics": None}), \
                patch.object(channel, "__package__", ""):
            os.environ.pop("TEAMHARNESS_RUNTIME_CONFIG", None)
            self.assertEqual(await channel._private_admission(True, "!r:s", "@a:s", "@b:s"), "ordinary")
            os.environ["TEAMHARNESS_RUNTIME_CONFIG"] = "managed"
            self.assertEqual(await channel._private_admission(False, "!r:s", "@a:s", "@b:s"), "ordinary")
