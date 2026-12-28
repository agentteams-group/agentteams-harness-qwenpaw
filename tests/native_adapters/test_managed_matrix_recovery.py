import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from nio import JoinResponse, SyncResponse
import pytest

from agentteams_matrix.managed_sync import ManagedNioSync
from agentteams_matrix.message_execution import MessageExecution
from task_recovery import RecoveryConflict


def runner(records):
    channel = SimpleNamespace(_client=SimpleNamespace(rooms={}, user_id="@worker:test"))
    sync = ManagedNioSync(channel, SimpleNamespace(
        matrix=SimpleNamespace(input=Mock(side_effect=lambda key: records[key])),
        lock=asyncio.Lock(), messages=True,
    ))
    return sync


def record(room, event_id, checkpoint=None):
    return {"intent": "message", "room_id": room, "event_id": event_id,
            "input": {"sender": "@human:test", "content": {"body": "@worker please continue"}},
            "execution": {"checkpoint": checkpoint or {}}}


@pytest.mark.asyncio
async def test_degraded_room_dispatches_new_mention_and_saved_reply_bypasses_active_gap(monkeypatch):
    saved = {"delivery": "pending", "result": {"key": "already-generated"}}
    blocked, degraded, healthy = "!blocked:test", "!degraded:test", "!healthy:test"
    rows = {"degraded": record(degraded, "$new-mention"), "blocked": record(blocked, "$blocked"),
            "reply": record(blocked, "$pending-reply", saved), "healthy": record(healthy, "$healthy")}
    sync = runner(rows)
    sync.client.rooms = {room: object() for room in (blocked, degraded, healthy)}
    sync.dispatch_message = AsyncMock()
    monkeypatch.setattr("agentteams_matrix.managed_sync.requires_room_history", Mock(return_value=True))
    state = {"state": {"pending": list(rows), "rooms": {
        blocked: {"gaps": ["a"], "backfill": {"a": {"from_token": "older"}}},
        degraded: {"gaps": ["a"], "backfill": {"a": {"from_token": "older", "boundary": True}}},
    }}}

    await sync.dispatch(state)

    calls = sync.dispatch_message.await_args_list
    assert [call.args[0] for call in calls] == ["degraded", "reply", "healthy"]
    assert [call.kwargs.get("history_degraded", False) for call in calls] == [True, False, False]


@pytest.mark.asyncio
async def test_saved_reply_error_does_not_block_later_same_room_and_unavailable_row_does_not_stop_dispatch():
    healthy = "!healthy:test"
    saved = {"delivery": "pending", "result": {"key": "already-generated"}}
    rows = {"reply": record(healthy, "$reply", saved), "new": record(healthy, "$new")}
    sync = runner(rows)
    sync.client.rooms = {healthy: object()}
    sync.matrix.message_recovery_failed = Mock()
    sync.dispatch_message = AsyncMock(side_effect=[RecoveryConflict("unavailable saved delivery"), None])
    state = {"state": {"pending": ["missing", "reply", "new"], "rooms": {}}}

    await sync.dispatch(state)

    sync.matrix.message_recovery_failed.assert_called_once_with("reply")
    assert [call.args[0] for call in sync.dispatch_message.await_args_list] == ["reply", "new"]


@pytest.mark.asyncio
async def test_degraded_rebuild_does_not_make_another_blocking_history_read():
    room = "!degraded:test"
    sync = runner({})
    sync.client.rooms = {room: object()}
    handle = AsyncMock()
    sync.handler = Mock(return_value=handle)
    sync.acl_denial = AsyncMock(return_value=False)
    sync.execution.supplement = AsyncMock(return_value=False)
    sync.messages = SimpleNamespace(admission_lock=asyncio.Lock(), turns={},
                                    admit=AsyncMock(return_value={"rebuild": True}))
    sync.room_context = AsyncMock(side_effect=OSError("history unavailable"))
    event = SimpleNamespace(sender="@human:test", source={"content": {"body": "hello"}})

    await sync.dispatch_message("new", room, record(room, "$new"), (room, event), history_degraded=True)

    sync.room_context.assert_not_awaited()
    handle.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt", ["staged", "missing", "unavailable"])
async def test_pending_tool_resumes_only_after_reconciling_its_return(tmp_path, monkeypatch, caplog, receipt):
    from native_tool_returns import stage
    from task_operation import begin
    from task_recovery import Recovery, RecoveryUnavailable
    from worker_matrix_state import WorkerMatrix

    runtime_config = tmp_path / "runtime.yaml"
    runtime_config.write_text("{}")
    monkeypatch.setenv("TEAMHARNESS_RUNTIME_CONFIG", str(runtime_config))
    monkeypatch.delenv("AGENTTEAMS_STORAGE_PREFIX", raising=False)
    identity = {"event_key": "pending", "generation": 1, "instance_id": "start", "process_id": "proc"}
    op, cp = begin({}, "pending", [{"id": "call", "name": "execute_shell_command", "arguments": {}}])
    execution = {**identity, "runtime": "qwenpaw", "state": "needs_verification", "checkpoint": cp}
    source = {"runtime": "qwenpaw", "instance_id": "start", "etag": "etag", "recovery": "verify",
              "execution": execution, "input": record("!room:test", "$input")}
    writes = []

    def request(method, path, body=None, *args):
        if method == "POST":
            writes.append(body["action"])
            if body["action"] == "checkpoint":
                execution.update(state="active", checkpoint=body["checkpoint"])
                source["recovery"] = "resume"
        return source

    matrix = WorkerMatrix("qwenpaw", recovery=SimpleNamespace(process="proc", request=request))
    matrix._message_artifact = Mock(return_value={"key": "receipt", "sha256": "hash", "size": 1})
    sessions = SimpleNamespace(load=Mock(side_effect=lambda _: {
        "generation": 1, "checkpoint_digest": Recovery.digest(execution["checkpoint"])}))
    runtime = MessageExecution(SimpleNamespace(_workspace=SimpleNamespace(task_tracker=SimpleNamespace())),
                               SimpleNamespace(matrix=matrix, sessions=sessions,
                                               recovery=SimpleNamespace(discover=lambda: {})))
    if receipt == "staged":
        stage(identity, op, [{"id": "call", "content": "confirmed return"}])
    elif receipt == "unavailable":
        monkeypatch.setattr("native_tool_returns.load", Mock(side_effect=RecoveryUnavailable("storage")))

    turn = await runtime.admit("pending")

    if receipt == "staged":
        assert turn and turn["identity"] == identity
        assert execution["checkpoint"]["operation"]["state"] == "verified"
        assert writes == ["claim", "checkpoint"]
        matrix._message_artifact.assert_called_once()
    else:
        assert turn is None and writes == []
        sessions.load.assert_not_called()
        assert "pending" in caplog.text and "verification" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("view_mode,claim_mode,deliver", [
    ("verify", None, False), ("deliver", "verify", False), ("deliver", "deliver", True)])
async def test_saved_result_delivery_only_obeys_controller_and_never_restarts_inference(view_mode, claim_mode, deliver):
    runtime = MessageExecution.__new__(MessageExecution)
    runtime.turns = {}
    runtime.matrix = SimpleNamespace(message=Mock(return_value={"recovery": view_mode}),
                                     message_claim=Mock(return_value={"recovery": claim_mode}))
    runtime.deliver = AsyncMock()

    await runtime.admit_delivery("old-event")

    assert runtime.matrix.message_claim.call_count == int(view_mode == "deliver")
    assert runtime.deliver.await_count == int(deliver)


@pytest.mark.asyncio
async def test_invites_discovered_after_prior_cursor_and_retried_independently_of_dispatch():
    room1, room2 = "!invite-only-in-discovery:test", "!second:test"
    sync = runner({})
    sync.matrix.load = Mock(return_value={"state": {"rooms": {}, "pending": []}})
    sync.matrix.consumer = Mock(return_value={"token": "durable"})
    sync.matrix.sync = Mock()
    sync.channel.sync_timeout_ms = 100
    sync.channel._e2ee_maintenance = AsyncMock()
    sync.channel._mark_channel_ready = Mock()
    sync.dispatch = AsyncMock()

    sync.client.device_id = "D"
    sync.client.access_token = "test-token"
    sync.client.sync = AsyncMock(return_value=SyncResponse.from_dict(
        {"next_batch": "durable", "rooms": {}}))
    discovery = AsyncMock()
    discovery.__aenter__.return_value = discovery
    discovery.raise_for_status = Mock()
    discovery.json.return_value = {"next_batch": "do-not-adopt", "rooms": {
        "invite": {room1: {}, room2: {}},
    }}
    sync.client.send = AsyncMock(return_value=discovery)

    join_attempts = {}

    async def join(room):
        join_attempts[room] = join_attempts.get(room, 0) + 1
        if room == room1 and join_attempts[room] == 1:
            raise OSError("temporary join failure")
        return JoinResponse(room)

    sync.client.join = AsyncMock(side_effect=join)
    assert await sync.poll()
    assert [call.args[0] for call in sync.client.join.await_args_list] == [room1, room2]
    assert set(sync.pending_invites) == {room1}
    assert sync.client.send.await_count == 1
    assert "since=" not in sync.client.send.call_args.args[1]
    assert sync.client.sync.await_args.kwargs["since"] == "durable"
    sync.pending_invites[room1] = (0, 1)

    assert await sync.poll()

    assert not sync.pending_invites
    assert [call.args[0] for call in sync.client.join.await_args_list] == [room1, room2, room1]
    sync.matrix.sync.assert_not_called()
    sync.dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_later_sync_commits_to_inbox_while_dispatch_is_blocked():
    sync = runner({})
    sync.client.device_id = "D"
    sync.client.sync = AsyncMock(side_effect=[
        SyncResponse.from_dict({"next_batch": token, "rooms": {}}) for token in ("first", "second")
    ])
    sync.channel.sync_timeout_ms = 100
    sync.channel._e2ee_maintenance = AsyncMock()
    sync.channel._mark_channel_ready = Mock()
    sync.invites_discovered = True
    inbox = {"state": {"rooms": {}, "pending": []}}
    sync.matrix.load = Mock(side_effect=lambda: inbox)
    sync.matrix.consumer = Mock(side_effect=lambda *_args, **_kwargs: {
        "token": inbox["state"]["pending"][-1] if inbox["state"]["pending"] else ""
    })

    def commit(snapshot, consumer, token, timelines):
        nonlocal inbox
        inbox = {"state": {"rooms": {}, "pending": [*snapshot["state"]["pending"], token]}}
        return inbox

    sync.matrix.sync = Mock(side_effect=commit)
    dispatch_started = asyncio.Event()
    release_dispatch = asyncio.Event()
    second_dispatch_finished = asyncio.Event()

    async def dispatch(snapshot):
        if snapshot["state"]["pending"] == ["first"]:
            dispatch_started.set()
            await release_dispatch.wait()
        else:
            assert snapshot["state"]["pending"] == ["first", "second"]
            second_dispatch_finished.set()

    sync.dispatch = AsyncMock(side_effect=dispatch)
    dispatch_task = asyncio.create_task(sync.dispatch_loop())
    try:
        assert await sync.poll()
        await asyncio.wait_for(dispatch_started.wait(), timeout=1)
        assert await asyncio.wait_for(sync.poll(), timeout=1)
        assert sync.client.sync.await_args.kwargs["since"] == "first"
        assert inbox["state"]["pending"] == ["first", "second"]
        assert sync.dispatch.await_count == 1
        sync.channel._mark_channel_ready.assert_not_called()

        release_dispatch.set()
        await asyncio.wait_for(second_dispatch_finished.wait(), timeout=1)
        assert sync.dispatch.await_count == 2
        sync.channel._mark_channel_ready.assert_called_once()
    finally:
        dispatch_task.cancel()
        await asyncio.gather(dispatch_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_history_fetch_asks_nio_for_remaining_raw_budget():
    from nio import RoomMessagesResponse

    sync = runner({})
    room = "!history:test"
    sync.client.room_messages = AsyncMock(return_value=RoomMessagesResponse(room, [], "older", "next"))

    assert await sync.fetch_page(room, "older", 7) == ([], "next")
    sync.client.room_messages.assert_awaited_once_with(
        room, start="older", limit=7, message_filter={"not_types": ["com.agentteams.session_receipt"]})


@pytest.mark.asyncio
async def test_leader_intake_keeps_the_work_flag_through_native_acl():
    room = "!team:test"
    sync = runner({})
    sync.client.rooms = {room: object()}
    sync.matrix.input = Mock(return_value=None)
    sync.acl_denial = AsyncMock(return_value=None)
    sync.prepare = AsyncMock(return_value={"intent": "message", "work": {"kind": "message", "leader_intake": True}})
    event = SimpleNamespace(event_id="$human", sender="@human:test",
                            source={"type": "m.room.message", "content": {"body": "Please check"}})

    async def handle(_room, source, *, prepare):
        return await prepare(room, source, "message", leader_intake=True)

    sync.handler = Mock(return_value=handle)
    assert await sync.inputs(room, [event]) == [{"intent": "message", "work": {"kind": "message", "leader_intake": True}}]
    sync.prepare.assert_awaited_once_with(room, event, "message", task_id=None, cached={}, leader_intake=True)


@pytest.mark.asyncio
async def test_display_only_progress_never_prefetches_input():
    sync = runner({})
    sync.matrix.batch_enabled = True
    sync.matrix.read_batch = Mock(return_value={})
    sync.handler = Mock(return_value=AsyncMock())
    event = SimpleNamespace(event_id="$progress", source={
        "type": "m.room.message", "content": {"org.agentteams.progress_only": True}})
    assert await sync.inputs("!r:test", [event]) == []
    sync.matrix.read_batch.assert_called_once_with([])
    sync.matrix.input.assert_not_called()


@pytest.mark.asyncio
async def test_room_context_batches_parent_outside_page_and_skips_progress():
    from nio import RoomContextResponse, RoomMessageText
    from worker_matrix_state import matrix_event_key

    sync = runner({})
    sync.channel.history_limit = 10
    sync.channel.access_control_enabled = False
    room = "!room:test"
    reply = Mock(spec=RoomMessageText, event_id="$reply", sender=sync.client.user_id,
                 source={"type": "m.room.message", "content": {"m.relates_to": {"m.in_reply_to": {"event_id": "$parent"}}}})
    progress = Mock(spec=RoomMessageText, event_id="$progress", sender="@human:test",
                    source={"type": "m.room.message", "content": {"org.agentteams.progress_only": True}})
    sync.client.room_context = AsyncMock(return_value=Mock(spec=RoomContextResponse, room_id=room,
        event=SimpleNamespace(event_id="$new"), events_before=[reply, progress]))
    sync.matrix.batch_enabled = True
    sync.matrix.read_batch = Mock(side_effect=lambda keys: dict.fromkeys(keys))

    assert await sync.room_context(record(room, "$new")) == ""
    sync.matrix.read_batch.assert_called_once_with([matrix_event_key(room, eid) for eid in ("$reply", "$parent")])
    sync.matrix.input.assert_not_called()


@pytest.mark.asyncio
async def test_idle_context_is_not_reread_but_live_inputs_and_waiting_events_are():
    rows = {"old": {"room_id": "!r", "intent": "context"}, "new": record("!r", "$new")}
    sync = runner(rows)
    batches = []
    def read(keys):
        batches.append(list(keys))
        return {key: rows[key] for key in keys}
    sync.matrix.read_batch = read
    snapshot = {"input_batch": True, "state": {"pending": list(rows)}}
    await sync.dispatch(snapshot)
    await sync.dispatch(snapshot)
    sync.waiting["old"] = ("!r", object())
    await sync.dispatch(snapshot)
    sync.waiting.clear()
    await sync.dispatch({"state": {"pending": []}})
    await sync.dispatch(snapshot)
    assert batches == [["old", "new"], ["new"], ["old", "new"], ["old", "new"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("status,required,allowed", [(404, False, True), (404, True, False), (403, False, False)])
async def test_commit_reads_native_snapshots_once_and_only_skips_missing_legacy_rows(status, required, allowed):
    from urllib.error import HTTPError
    from agentteams_matrix.task_execution import TaskExecution
    from worker_matrix_state import matrix_event_key

    room = "!r"
    ids = ["$1", "$2", "$3"]
    keys = [matrix_event_key(room, eid) for eid in ids]
    pending = [{"room_id": room, "event_id": eid} for eid in ids]
    native = {"agent": {"state": {"middle_context": {"agentteams_session_receipts": pending}}}}
    execution = TaskExecution.__new__(TaskExecution)
    execution.channel = Mock()
    execution.channel._workspace.session.get_session_state_dict = AsyncMock(return_value=native)
    execution.matrix = Mock()
    execution.matrix.native_current.return_value = False
    def read(key):
        if key == keys[1]:
            raise RecoveryConflict("read failed") from HTTPError("", status, "", {}, None)
        return {"etag": key}
    execution.matrix.native_input.side_effect = read
    commit = execution.commit_inputs("s", "u", room, ids + ids, keys if required else [keys[2]])
    if allowed:
        await commit
        execution.matrix.input.assert_not_called()
        assert execution.matrix.native_input.call_count == 3
        assert [c.args[0] for c in execution.matrix.native_committed.call_args_list] == [keys[0], keys[2]]
    else:
        with pytest.raises(RecoveryConflict):
            await commit
        execution.matrix.native_committed.assert_not_called()


@pytest.mark.asyncio
async def test_long_room_commits_ordered_native_inputs_in_bounded_batches():
    from agentteams_matrix.task_execution import TaskExecution
    from worker_matrix_state import matrix_event_key

    ids = [f"${n}" for n in range(45)]
    keys = [matrix_event_key("!r", eid) for eid in ids]
    pending = [{"room_id": "!r", "event_id": eid} for eid in ids]
    native = {"agent": {"state": {"middle_context": {"agentteams_session_receipts": pending}}}}
    execution = TaskExecution.__new__(TaskExecution)
    execution.channel = Mock()
    execution.channel._workspace.session.get_session_state_dict = AsyncMock(return_value=native)
    execution.matrix = Mock()
    execution.matrix.native_current.return_value = False
    execution.matrix.native_input.side_effect = lambda key: {"etag": key}
    sizes = []
    execution.matrix.native_committed.side_effect = lambda *_: sizes.append(execution.matrix.native_input.call_count)
    await execution.commit_inputs("s", "u", "!r", ids, [keys[-1]])
    assert sizes == [10] * 10 + [20] * 10 + [30] * 10 + [40] * 10 + [45] * 5
    execution.matrix.input.assert_not_called()
    assert [c.args[0] for c in execution.matrix.native_committed.call_args_list] == keys


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("change", ["none", "body", "time", "sender", "type", "redacted", "acl", "missing"])
async def test_rebuild_after_controller_reclaims_message(batch, change):
    import hashlib
    import json
    from nio import RoomContextResponse, RoomMessageText
    from worker_matrix_state import matrix_event_key

    room, sender = "!room:test", "@human:test"
    source = {"sender": sender, "type": "m.room.message", "origin_server_ts": 123,
              "event_id": "$original", "content": {"body": "保留 <name> & default", "msgtype": "m.text"}}
    row = record(room, "$original")
    row["input"] = {**source, "content": None}
    # The Controller uses Go JSON escaping for the stored digest.
    payload = r'{"body":"保留 \u003cname\u003e \u0026 default","msgtype":"m.text"}'
    row["retired_content_sha256"] = hashlib.sha256(payload.encode()).hexdigest()
    if change == "body":
        source["content"]["body"] = "other"
    elif change == "time":
        source["origin_server_ts"] += 1
    elif change == "sender":
        source["sender"] = "@other:test"
    elif change == "type":
        source["type"] = "m.sticker"
    elif change == "redacted":
        source["unsigned"] = {"redacted_because": {}}
    elif change == "missing":
        del row["retired_content_sha256"]
    rows = {matrix_event_key(room, "$original"): row}
    sync = runner(rows)
    sync.channel.history_limit = 10
    sync.channel.share_session_in_group = True
    sync.acl_denial = AsyncMock(return_value=change == "acl")
    sync.matrix.batch_enabled = batch
    sync.matrix.read_batch = Mock(return_value=rows)
    message = Mock(spec=RoomMessageText, source=source, sender=source["sender"],
                   event_id="$original", body=source["content"]["body"])
    sync.client.room_context = AsyncMock(return_value=Mock(spec=RoomContextResponse, room_id=room,
        event=SimpleNamespace(event_id="$new"), events_before=[message]))
    result = await sync.room_context(record(room, "$new"))
    if change == "none":
        assert json.loads(result.split("\n", 1)[1]) == [
            {"sender": sender, "event_id": "$original", "body": source["content"]["body"]}]
    else:
        assert result == ""
    assert row["input"]["content"] is None
