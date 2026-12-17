"""Native admission honors completed inputs from a different Manager runtime."""
import asyncio
from types import SimpleNamespace

from agentteams_receipts import Receipts
from agentteams_matrix.channel import AgentTeamsMatrixChannel
from agentteams_matrix.session_receipts import SessionReceipts


def test_completed_manager_source_does_not_reenter_native_dispatch(tmp_path):
    outbox = Receipts(tmp_path)
    outbox.enqueue('!private:test', '$done', 'completed')
    receipts = SessionReceipts.__new__(SessionReceipts)
    receipts._manager_outbox = outbox
    channel = AgentTeamsMatrixChannel.__new__(AgentTeamsMatrixChannel)
    channel._session_receipts = receipts
    asyncio.run(channel._on_room_event(SimpleNamespace(room_id='!private:test'),
                                      SimpleNamespace(event_id='$done')))


def test_interrupted_manager_dm_resumes_once_with_the_same_matrix_id(tmp_path):
    from unittest.mock import AsyncMock, patch
    from nio import RoomMessageText

    async def restart():
        agent, sender, room = "@manager:test", "@alice:test", "!private:test"
        store = Receipts(tmp_path)
        store.start_direct(agent, room, "$source", sender)
        event = RoomMessageText.from_dict({"event_id": "$source", "sender": sender, "origin_server_ts": 1000,
                                           "type": "m.room.message", "content": {"body": "hello", "msgtype": "m.text"}})
        client = SimpleNamespace(rooms={room: SimpleNamespace(room_id=room)},
            room_get_event=AsyncMock(return_value=SimpleNamespace(event=event)),
            joined_members=AsyncMock(return_value=SimpleNamespace(members=[SimpleNamespace(user_id=u) for u in [agent, sender]])))
        channel = SimpleNamespace(_user_id=agent, _client=client, _on_room_event=AsyncMock())
        with patch.dict("os.environ", AGENTTEAMS_AGENT_ROLE="manager", AGENTTEAMS_WORKER_HOME=str(tmp_path)):
            receipts = SessionReceipts(channel, tmp_path)
            await receipts.start()
            await receipts.stop()
            await receipts.resume_direct()
            await receipts.resume_direct()
            channel._on_room_event.assert_awaited_once_with(client.rooms[room], event)
            assert store.pending_direct(agent) == [(room, "$source", sender)]
            store.enqueue(room, "$source", "completed")
            assert store.pending_direct(agent) == []

    asyncio.run(restart())


def test_manager_shutdown_keeps_input_but_stop_does_not(tmp_path):
    from unittest.mock import AsyncMock, patch
    from agentteams_matrix.channel import BaseChannel

    async def check():
        store = Receipts(tmp_path)
        channel = AgentTeamsMatrixChannel.__new__(AgentTeamsMatrixChannel)
        channel._user_id = "@manager:test"
        channel._session_receipts = SimpleNamespace(_manager_outbox=store)
        channel._active_thread_roots = {}
        channel._direct_runs = {}
        channel._publish_direct_execution = AsyncMock()
        channel._send_typing = AsyncMock()
        meta = dict(is_dm=True, room_id="!dm:test", event_id="$source", sender_id="@alice:test")
        entered = asyncio.Event()

        async def running(self, payload):
            entered.set()
            await asyncio.Event().wait()
            yield None

        async def consume():
            async for _ in channel._stream_matrix_payload_native({"meta": meta}):
                pass

        with patch.object(BaseChannel, "_stream_with_tracker", running):
            for reason in [None, "user"]:
                entered.clear()
                task = asyncio.create_task(consume())
                await asyncio.wait_for(entered.wait(), 3)
                assert len(store.pending_direct(channel._user_id)) == 1
                task.cancel(reason)
                await asyncio.gather(task, return_exceptions=True)
                assert bool(store.pending_direct(channel._user_id)) == (reason is None)

    asyncio.run(check())
