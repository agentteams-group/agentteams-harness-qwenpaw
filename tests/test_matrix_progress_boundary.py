"""Native outgoing progress is marked at its producer, not filtered heuristically."""
import asyncio
from importlib.util import find_spec
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agentteams_matrix.channel import AgentTeamsMatrixChannel, _MATRIX_OWN_THREAD_ROOT_KEY


@pytest.mark.skipif(not find_spec("group_matrix"), reason="shared group control protocol unavailable")
@pytest.mark.parametrize("heartbeat", [False, True])
def test_group_stop_awaits_the_native_stream_cleanup_before_acknowledging(monkeypatch, heartbeat):
    from group_matrix import GroupRun
    from agentteams_matrix.group_controls import stream
    from agentteams_matrix.session_receipts import SessionReceiptMiddleware
    from qwenpaw.runtime.heartbeat import _iter_with_heartbeat

    async def run():
        group = Mock()
        stop = {"action": "stop", "event_id": "$stop"}
        group.poll.return_value = []
        monkeypatch.setattr(GroupRun, "start", Mock(return_value=group))
        timeline = []
        group.settle.side_effect = lambda _, status: timeline.append(status)
        matrix = Mock()
        matrix.message_cancel.side_effect = lambda _: timeline.append("cancelled")
        identity = {"event_key": "original"}
        turn = {"identity": identity}
        messages = SimpleNamespace(matrix=matrix, turns={"original": turn})
        channel = SimpleNamespace(_group_runs={}, _task_execution=SimpleNamespace(messages=messages))
        payload = {"meta": {"room_id": "!team:test", "sender_id": "@human:test", "message_execution": identity}}
        middleware = SessionReceiptMiddleware(SimpleNamespace(
            request=SimpleNamespace(channel_meta=payload["meta"])))
        middleware._message_turn = AsyncMock(return_value=(matrix, turn))

        async def native():
            try:
                group.poll.return_value = [stop]
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0.05)
                timeline.append("native closed")
            yield "progress"

        async def consume():
            reply = middleware.on_reply(None, {}, native)
            source = _iter_with_heartbeat(reply, 1) if heartbeat else reply
            async for _ in stream(channel, payload, source, "message-run"):
                pass

        with pytest.raises(asyncio.CancelledError):
            await asyncio.create_task(consume())
        assert timeline == ["native closed", "cancelled", "stopped"]
        assert not channel._group_runs
        group.close.assert_called_once_with("stopped")

    asyncio.run(run())


@pytest.mark.skipif(not find_spec("group_matrix"), reason="shared group control protocol unavailable")
def test_task_stop_reports_a_blocker_after_native_cleanup(monkeypatch):
    from group_matrix import GroupRun
    from agentteams_matrix import group_controls

    async def run():
        group = Mock()
        stop = {"action": "stop", "event_id": "$stop"}
        group.poll.return_value = []
        advertise = Mock(return_value=group)
        monkeypatch.setattr(GroupRun, "start", advertise)
        timeline = []
        group.settle.side_effect = lambda _, status: timeline.append(status)
        report = Mock(side_effect=lambda _: timeline.append("blocked") or True)
        monkeypatch.setattr(group_controls, "report_task_stop", report)
        task = {"task_id": "exec-test", "team_id": "team", "generation": 1}
        channel = SimpleNamespace(_group_runs={}, _task_execution=SimpleNamespace(messages=Mock()))
        payload = {"meta": {"room_id": "!task:test", "sender_id": "@leader:test", "task_execution": task}}

        async def native():
            try:
                group.poll.return_value = [stop]
                await asyncio.Event().wait()
            finally:
                timeline.append("native closed")
            yield "progress"

        async for _ in group_controls.stream(channel, payload, native(), "current-task"):
            pass
        assert timeline == ["native closed", "blocked", "stopped"]
        assert not channel._group_runs
        assert advertise.call_args.kwargs["task"] == task
        report.assert_called_once_with(task)
        group.close.assert_called_once_with("stopped")

    asyncio.run(run())


def test_group_supplements_keep_both_event_ids_and_the_current_request():
    from agentteams_matrix.group_controls import before_reasoning

    async def run():
        controls = [{'key': key, 'event_id': '$' + key, 'body': 'same text', 'sender': '@human:test'}
                    for key in ('one', 'two')]
        group = Mock(scope={'room': '!team:test'})
        context = []
        async def observe(message):
            context.append(message.model_dump(mode='json'))
        agent = SimpleNamespace(observe=observe, state_dict=lambda: {'state': {'context': context}})
        store = SimpleNamespace(save_session_state=AsyncMock(),
                                get_session_state_dict=AsyncMock(return_value={'agent': agent.state_dict()}))
        channel = SimpleNamespace(channel='agentteams_matrix', _workspace=SimpleNamespace(session=store),
                                  _group_runs={'active': (group, list(controls))})
        ctx = SimpleNamespace(session_id='native-session', mode_state=None)
        store.save_session_state.side_effect = OSError('snapshot failed')
        with pytest.raises(OSError, match='snapshot failed'):
            await before_reasoning(channel, {'event_key': 'active'}, ctx, agent)
        group.settle.assert_not_called()
        store.save_session_state.side_effect = None
        await before_reasoning(channel, {'event_key': 'active'}, ctx, agent)
        assert [row['metadata']['matrix_event_id'] for row in context] == ['$one', '$two']
        assert [row['id'] for row in context] == ['matrix:one', 'matrix:two']
        for row in context:
            prompt = row['content'][0]['text']
            assert 'Keep earlier requirements' in prompt and 'one final response' in prompt
            assert prompt.endswith('same text')
        assert [call.args for call in group.settle.call_args_list] == [(control, 'accepted') for control in controls]

    asyncio.run(run())


@pytest.mark.parametrize("attachment", [None, "/workspace/photo.jpg"])
def test_direct_supplement_waits_for_the_current_tool_checkpoint(attachment):
    from nio import JoinedMembersResponse
    from worker_matrix_state import matrix_event_key

    room, sender, worker = "!dm:test", "@human:test", "@worker:test"
    original = {"identity": {"event_key": matrix_event_key(room, "$original")}}
    matrix = Mock()
    matrix.message.return_value = {"recovery": "verify"}
    channel = AgentTeamsMatrixChannel.__new__(AgentTeamsMatrixChannel)
    channel._user_id = worker
    channel._direct_runs = {room: ("$original", sender, Mock(done=lambda: False), [], [])}
    channel._extract_query_from_payload = lambda _: "Keep this request too"
    channel._access_control_gate = AsyncMock(return_value=False)
    channel._send_plain_text = AsyncMock()
    channel._client = SimpleNamespace(joined_members=AsyncMock(
        return_value=JoinedMembersResponse.from_dict({"joined": {worker: {}, sender: {}}}, room)))
    channel._managed_sync = SimpleNamespace(messages=SimpleNamespace(
        matrix=matrix, turns={original["identity"]["event_key"]: original}))
    event = SimpleNamespace(source={"content": {"com.agentteams.control": {
        "action": "steer", "run_id": "$original", "agent_id": worker,
    }}})
    payload = {"meta": {"room_id": room, "sender_id": sender, "is_dm": True,
                        "event_id": "$supplement", "shared_input_keys": ["supplement-key"]}}

    expected = "Keep this request too"
    if attachment:
        event.body = "Check the photo"
        payload["meta"]["steer_attachment"] = attachment
        expected = f"Check the photo\nMatrix attachment: {attachment}"
    assert asyncio.run(channel._handle_direct_control(payload, event)) is True
    assert original["direct_supplements"]["supplement-key"]["body"] == expected
    assert payload["meta"]["direct_supplement_queued"]
    assert original["direct_supplements"]["supplement-key"]["event_id"] == "$supplement"
    matrix.message_cancel.assert_not_called()


def test_sync_does_not_reclaim_a_supplement_owned_by_the_native_turn():
    from agentteams_matrix.managed_sync import ManagedNioSync

    async def run():
        runtime = ManagedNioSync.__new__(ManagedNioSync)
        runtime.handler = Mock(return_value=AsyncMock())
        runtime.acl_denial = AsyncMock(return_value=False)
        runtime.execution = SimpleNamespace(supplement=AsyncMock(return_value=False))
        runtime.messages = SimpleNamespace(
            admission_lock=asyncio.Lock(), admit=AsyncMock(),
            turns={"original": {"direct_supplements": {"supplement": {}}}},
        )
        room = "!dm:test"
        raw = {"content": {"body": "Keep this request too"}}
        event = SimpleNamespace(sender="@human:test", source=raw)
        await runtime.dispatch_message("supplement", room, {"input": raw}, (room, event))
        runtime.execution.supplement.assert_not_awaited()
        runtime.messages.admit.assert_not_awaited()

    asyncio.run(run())


def test_sync_resumes_a_retained_stop_only_for_the_matching_run(monkeypatch):
    from agentteams_matrix import managed_sync

    async def run():
        room, sender, worker = "!dm:test", "@human:test", "@worker:test"
        runtime = managed_sync.ManagedNioSync.__new__(managed_sync.ManagedNioSync)
        runtime.waiting, runtime.assignments = {}, None
        runtime.context_keys = set()
        runtime.messages, runtime.matrix = Mock(), Mock()
        runtime.client = SimpleNamespace(rooms={room: object()}, user_id=worker)
        runtime.channel = SimpleNamespace(_direct_runs={room: ("$original", sender, Mock(done=lambda: False))})
        handler = AsyncMock()
        runtime.handler = Mock(return_value=handler)
        control = {"action": "stop", "agent_id": worker, "run_id": "$other"}
        source = {"sender": sender, "content": {"com.agentteams.control": control}}
        runtime.matrix.input.return_value = {"intent": "control", "room_id": room,
            "event_id": "$stop", "input": source}
        event = object()
        monkeypatch.setattr(managed_sync.Event, "parse_event", Mock(return_value=event))
        snapshot = {"state": {"pending": ["stop-key"], "rooms": {}}}

        await runtime.dispatch(snapshot)
        handler.assert_not_awaited()
        control["run_id"] = "$original"
        await runtime.dispatch(snapshot)
        handler.assert_awaited_once_with(runtime.client.rooms[room], event, input_key="stop-key")

    asyncio.run(run())


def test_tool_thinking_and_placeholder_are_progress_but_business_text_is_not():
    channel = AgentTeamsMatrixChannel.__new__(AgentTeamsMatrixChannel)
    channel._client = object()
    channel._active_thread_roots = {}
    channel._write_attachment_context = lambda *args: None
    channel._room_send_with_retry = AsyncMock(return_value=SimpleNamespace(event_id='$progress'))
    channel.send_content_parts = AsyncMock()
    async def run():
        meta = {}
        await channel._ensure_thread_root('!task:test', meta)
        assert channel._room_send_with_retry.call_args.args[2]['org.agentteams.progress_only'] is True
        await channel._send_or_queue_thread_parts('!task:test', ['actual-tool-event'], meta)
        forwarded = channel.send_content_parts.call_args.args[2]
        assert forwarded['org.agentteams.progress_only'] is True
        tool = channel._matrix_text_content('!task:test', 'Tool input/output', forwarded, 'm.text')
        assert tool['org.agentteams.progress_only'] is True
        assert tool['m.mentions']['user_ids'] == []
        await channel._send_streaming_thread_text('!task:test', meta, 'Thinking')
        assert channel._room_send_with_retry.call_args.args[2]['org.agentteams.progress_only'] is True
        final = channel._matrix_text_content('!task:test', 'Business result', meta, 'm.text')
        assert 'org.agentteams.progress_only' not in final
        assert meta[_MATRIX_OWN_THREAD_ROOT_KEY] == '$progress'
    asyncio.run(run())


def test_internal_handoff_notice_reaches_the_verified_ingress():
    channel = AgentTeamsMatrixChannel.__new__(AgentTeamsMatrixChannel)
    channel._on_room_event = AsyncMock()
    event = SimpleNamespace(source={'content': {'org.agentteams.coordination': {
        'channel_meta': {'teamharness_coordination': {'kind': 'handoff'}}}}})
    room = SimpleNamespace(room_id='!task:test')
    asyncio.run(channel._on_coordination_notice(room, event))
    channel._on_room_event.assert_awaited_once_with(room, event)
    event.source['content']['org.agentteams.coordination']['channel_meta']['teamharness_coordination']['kind'] = 'forged'
    asyncio.run(channel._on_coordination_notice(room, event))
    channel._on_room_event.assert_awaited_once()


def test_handoff_with_main_task_does_not_duplicate_its_session_suffix(monkeypatch):
    import task_coordination
    channel = AgentTeamsMatrixChannel.__new__(AgentTeamsMatrixChannel)
    channel._user_id = '@leader:test'
    channel._task_execution = object()
    channel._teamharness_self_trigger = lambda *args: None
    channel._is_dm_room = AsyncMock(side_effect=RuntimeError('verified handoff admitted'))
    event_id = 'a' * 32
    meta = {'sender_id': '@leader:test', 'agent_matrix_user_id': '@leader:test',
            'room_id': '!task:test', 'teamharness_coordination': {
                'id': event_id, 'kind': 'handoff', 'main_task_id': 'main'}}
    control = {'session_id': 'coordination-handoff:' + event_id, 'channel_meta': meta,
               'input': [{'content': [{'text': 'Plan the admitted main Task'}]}]}
    monkeypatch.setattr(task_coordination, 'notification', lambda *args, **kwargs: {
        'session_id': control['session_id'], 'meta': meta, 'text': 'Plan the admitted main Task'})
    event = SimpleNamespace(source={'content': {'org.agentteams.coordination': control}},
        event_id='$handoff', sender='@leader:test', body='Internal planning wakeup')
    room = SimpleNamespace(room_id='!task:test')
    import pytest
    with pytest.raises(RuntimeError, match='verified handoff admitted'):
        asyncio.run(channel._on_room_event(room, event))
    channel._is_dm_room.assert_awaited_once()
    channel._is_dm_room.reset_mock()
    control['session_id'] += ':' + event_id
    asyncio.run(channel._on_room_event(room, event))
    channel._is_dm_room.assert_not_awaited()


@pytest.mark.parametrize("error", [None, {"message": "sensitive upstream detail"}])
def test_direct_message_reports_native_response_error_without_leaking_it(error, monkeypatch):
    from agentteams_matrix.channel import DIRECT_EXECUTION_KEY, _MATRIX_STREAMING_FINAL_TEXT_KEY, logger
    from agentteams_matrix.message_execution import MessageExecution

    # Exercise BaseChannel itself. It calls _on_consume_error for response.error
    # and then returns normally, unlike a raised exception.
    channel = AgentTeamsMatrixChannel.__new__(AgentTeamsMatrixChannel)
    channel._session_receipts = channel._managed_sync = channel._on_reply_sent = None
    channel._direct_runs = {}
    channel._room_send_with_retry = AsyncMock()
    channel._send_typing = AsyncMock()
    channel._before_consume_process = channel._finish_response_cycle = AsyncMock()
    channel._clear_session_turn_usage = Mock()
    channel._commit_turn_usage = AsyncMock(return_value=[])
    channel._serialize_event_for_sse = Mock(return_value="{}")
    channel.streaming_enabled = False
    channel._workspace = SimpleNamespace(task_tracker=SimpleNamespace())
    matrix = Mock()
    execution = channel._task_execution = SimpleNamespace(matrix=matrix, sessions=Mock())
    messages = execution.messages = MessageExecution(channel, execution)
    identity = {"event_key": "key"}
    messages.turns["key"] = {"identity": identity}
    meta = {"is_dm": True, "room_id": "!dm:test", "event_id": "$input",
            "message_execution": identity, _MATRIX_STREAMING_FINAL_TEXT_KEY: "NO_REPLY"}

    async def process(request):
        yield SimpleNamespace(object="response", status="completed", error=error)

    async def run():
        channel._process = process
        async for _ in channel._stream_matrix_payload({"meta": meta, "sender_id": "@user:test"}):
            pass

    info = Mock()
    monkeypatch.setattr(logger, "info", info)
    asyncio.run(run())
    sent = [call.args[2] for call in channel._room_send_with_retry.await_args_list]
    assert [item[DIRECT_EXECUTION_KEY]["status"] for item in sent] == ["running", "failed" if error else "completed"]
    assert sent[-1][DIRECT_EXECUTION_KEY]["run_id"] == "$input"
    if error:
        assert "$input" in sent[-1]["body"] and "QWENPAW_RESPONSE_ERROR" in sent[-1]["body"]
        assert "sensitive upstream detail" not in str(sent)
        matrix.message_cancel.assert_not_called()
    else:
        matrix.message_cancel.assert_called_once_with(identity)
        assert any("NO_REPLY" in call.args[0] and "$input" in call.args for call in info.call_args_list)
    matrix.message_save_reply.assert_not_called()


def test_internal_coordination_does_not_advertise_private_conversation_controls(monkeypatch):
    channel = AgentTeamsMatrixChannel.__new__(AgentTeamsMatrixChannel)
    channel._direct_runs = {}
    channel._publish_direct_execution = AsyncMock()
    async def native_stream(self, payload):
        yield 'native tool progress'
    monkeypatch.setattr(AgentTeamsMatrixChannel.__mro__[1], '_stream_with_tracker', native_stream)
    async def run():
        payload = {'meta': {'room_id': '!task:test', 'event_id': '$control', 'is_dm': True,
                            'teamharness_matrix_coordination': True}}
        assert [part async for part in channel._stream_matrix_payload(payload)] == ['native tool progress']
    asyncio.run(run())
    channel._publish_direct_execution.assert_not_awaited()


def test_planning_control_uses_source_identity_without_a_chat_placeholder():
    from unittest.mock import Mock

    channel = AgentTeamsMatrixChannel.__new__(AgentTeamsMatrixChannel)
    channel._enqueue = Mock()
    channel._room_send_with_retry = AsyncMock()
    channel._client = object()
    meta = {'room_id': '!task:test', 'event_id': '$planning',
            'teamharness_matrix_coordination': True,
            'teamharness_coordination': {'kind': 'handoff'}}
    channel._enqueue_matrix_input({'meta': meta}, None)
    assert meta['org.agentteams.run_id'] == 'qwenpaw:message:!task:test:$planning'
    asyncio.run(channel._ensure_thread_root('!task:test', meta))
    channel._room_send_with_retry.assert_not_awaited()


@pytest.mark.parametrize('kind,session', [
    ('task_submitted', 'coordination-review:child:s1'),
    ('main_task_ready', 'coordination-close-task:main'),
])
def test_internal_review_replay_uses_verified_ingress_and_existing_input(monkeypatch, kind, session):
    from functools import partial
    from nio import Event
    import task_coordination
    from worker_matrix_state import WorkerMatrix
    from agentteams_matrix.managed_sync import ManagedNioSync

    room, sender, own = '!task:test', '@worker:test', '@leader:test'
    key, identity = 'org.agentteams.coordination', 'a' * 32
    assignment = {'id': identity, 'kind': kind, 'main_task_id': 'main'}
    if kind == 'task_submitted':
        assignment.update(task_id='child', submission_id='s1')
    packet = {'session_id': session + ':' + identity,
              'channel_meta': {'room_id': room, 'sender_id': sender, 'agent_matrix_user_id': own,
                               'teamharness_coordination': assignment},
              'input': [{'content': [{'text': 'Review'}]}]}
    records = {
        'coordination/events/' + identity: {'protocol': 'task/v1', 'control': packet, 'status': 'completed', 'actor': sender,
                                           'recipient': own, 'room_id': room, 'native_id': 'matrix:$current'},
        'tasks/child/meta': {'status': 'submitted', 'submission_id': 's1', 'main_task_id': 'main'},
        'tasks/main/meta': {'status': 'in_progress', 'task_kind': 'main',
                            'tasks': [{'task_id': 'child', 'status': 'completed'}]},
    }
    monkeypatch.setattr(task_coordination, 'notification',
                        partial(task_coordination.notification, fetch=records.__getitem__))
    channel = AgentTeamsMatrixChannel.__new__(AgentTeamsMatrixChannel)
    channel._client = SimpleNamespace(rooms={room: SimpleNamespace(room_id=room)})
    channel._user_id = own
    channel._is_dm_room = AsyncMock(return_value=True)
    channel._is_channel_disabled = Mock(return_value=False)
    channel._targeted_readiness_probe_reply = Mock(return_value=None)
    channel._strip_mention_prefix = Mock(return_value='Review')
    matrix = WorkerMatrix.__new__(WorkerMatrix)
    matrix.input = Mock(return_value=None)
    channel._task_execution = SimpleNamespace(matrix=matrix, lock=asyncio.Lock())
    sync = ManagedNioSync(channel, channel._task_execution)
    sync.acl_denial = AsyncMock(return_value=None)

    def event(event_id, actor=sender):
        return Event.parse_event({'type': key, 'event_id': event_id, 'room_id': room, 'sender': actor,
                                  'origin_server_ts': 1000, 'content': {key: packet, 'body': 'Review'}})

    async def run():
        assert await sync.inputs(room, [event('$old'), event('$current', '@other:test')]) == []
        current = event('$current')
        accepted, = await sync.inputs(room, [current])
        assert accepted['intent'] == 'control'
        assert 'work' not in accepted
        matrix.input.return_value = accepted
        channel._on_room_event = AsyncMock()
        input_key, = sync.waiting
        snapshot = {'state': {'rooms': {}, 'pending': [input_key]}}
        await sync.dispatch(snapshot)
        channel._on_room_event.assert_awaited_once_with(channel._client.rooms[room], current, input_key=input_key)
        assert await sync.inputs(room, [current]) == [accepted]
        await sync.dispatch(snapshot)
        channel._on_room_event.assert_awaited_once()
        assignment['kind'] = 'unrelated'
        assert sync.handler(event('$other')) is None

    asyncio.run(run())
