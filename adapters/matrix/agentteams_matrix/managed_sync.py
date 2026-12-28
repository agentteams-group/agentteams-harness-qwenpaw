"""QwenPaw's matrix-nio binding for the standard Worker Matrix consumer."""
import asyncio
import hashlib
import json
import logging
import os
from urllib.parse import urlencode

from nio import (Event, JoinResponse, MegolmEvent, RoomEncryptedAudio, RoomEncryptedFile, RoomEncryptedImage,
                 RoomEncryptedVideo, RoomContextResponse, RoomMessageAudio, RoomMessageFile, RoomMessageImage,
                 RoomMessageNotice, RoomMessageText, RoomMessageVideo, RoomMessagesResponse, SyncResponse)

from task_coordination import requires_room_history
from runtime_control import GROUP_CONTROL_EVENT
from task_recovery import MetadataConflict, RecoveryConflict
from worker_matrix_history import backfill_round, history_blocking, history_incomplete
from worker_matrix_raw import _retired_content as verified_retired_content
from worker_matrix_state import display_only_progress, matrix_event_key

log = logging.getLogger(__name__)


class ManagedNioSync:
    def __init__(self, channel, execution):
        self.channel = channel
        self.execution = execution
        self.client = channel._client
        self.matrix = execution.matrix
        self.lock = execution.lock
        self.messages = getattr(execution, "messages", None)
        self.ready = False
        self.dispatch_wakeup = asyncio.Event()
        self.inbox_scanned = False
        self.tasks_scanned = False
        # Typed events await their batch/page commit and any prior room gap.
        self.waiting = {}
        # Immutable history rows are read when rebuilding context, not on every dispatch.
        self.context_keys = set()
        self.assignments = getattr(execution, "assignments", None)
        self.pending_invites = {}
        self.invites_discovered = False
        self.invite_discovery_after = 0
        self.prompt_inputs = None
        from qwenpaw_worker.prompt_origin import SIGNER_ENV
        if os.getenv(SIGNER_ENV):
            from agentteams_prompt_origin import PromptInputs
            self.prompt_inputs = PromptInputs()

    def observe_prompt_inputs(self, consumer, response):
        if self.prompt_inputs is None:
            return
        import yaml
        from pathlib import Path
        runtime = yaml.safe_load(Path(os.environ["TEAMHARNESS_RUNTIME_CONFIG"]).read_text())
        room = (runtime.get("team") or {}).get("teamRoomId")
        if runtime["member"].get("role") != "team_leader" or not room:
            return
        joined = response.rooms.join.get(room)
        timeline = {"limited": joined.timeline.limited, "events": [
            {**event.source, "event_id": event.event_id} for event in joined.timeline.events
            if isinstance(event, RoomMessageText)]} if joined else {}
        payload = {"next_batch": response.next_batch, "rooms": {"join": {room: {"timeline": timeline}}}}
        self.prompt_inputs.observe(consumer["token"], payload, room)

    def task_scan_complete(self):
        if not self.tasks_scanned:
            self.tasks_scanned = True
            if self.inbox_scanned:
                from worker_handoff import recovery_scanned
                recovery_scanned()

    def handler(self, event):
        if isinstance(event, RoomMessageText):
            return self.channel._on_room_event
        internal = getattr(event, "source", {}).get("type") == "org.agentteams.coordination"
        if isinstance(event, RoomMessageNotice) or internal:
            control = (getattr(event, "source", {}) or {}).get("content", {}).get("org.agentteams.coordination")
            meta = control.get("channel_meta", {}) if isinstance(control, dict) else {}
            assignment = meta.get("teamharness_coordination", {}) if isinstance(meta, dict) else {}
            kind = assignment.get("kind") if isinstance(assignment, dict) else None
            if kind in ("assistant_digest", "handoff") or (internal and kind in ("task_submitted", "main_task_ready", "task_persist")):
                return self.channel._on_room_event
        if isinstance(event, (RoomEncryptedImage, RoomEncryptedAudio, RoomEncryptedVideo, RoomEncryptedFile)):
            return self.channel._on_room_encrypted_media_event
        if isinstance(event, (RoomMessageImage, RoomMessageAudio, RoomMessageVideo, RoomMessageFile)):
            return self.channel._on_room_media_event
        if isinstance(event, MegolmEvent) or getattr(event, "source", {}).get("type") == "m.room.encrypted":
            raise RecoveryConflict("Matrix timeline still contains an undecrypted event")
        return None

    async def prepare(self, room, event, intent, *, task_id=None, leader_intake=False, cached=None):
        source = {"sender": event.sender, "type": event.source["type"],
                  "origin_server_ts": event.server_timestamp, "content": event.source["content"]}
        options = {"leader_intake": True} if leader_intake else {}
        if cached:
            options["cached"] = cached
        return await asyncio.to_thread(self.matrix.prepare_input, room, event.event_id, source, intent, task_id=task_id, **options)

    async def acl_denial(self, room, sender, body):
        channel = self.channel
        if not channel.access_control_enabled:
            return None
        is_dm = await channel._is_dm_room(room, sender, self.client.rooms[room])
        if not (channel.access_control_dm if is_dm else channel.access_control_group):
            return None
        if channel._get_acl_store().is_whitelisted(channel.channel, sender):
            return None
        return {"sender_id": sender, "acl_sender_id": sender,
                "meta": {"room_id": room, "is_group": not is_dm},
                "content_parts": [{"type": "text", "text": body}]}

    async def inputs(self, room, events, until=None, *, denials=None):
        async def prepare(room, event, intent, *, task_id=None, leader_intake=False):
            # Task notifications have their own Controller authorization.
            # The SDK's normal ACL gate has side effects (pending request and
            # deny notice), so defer those until after committing a live batch.
            if intent != "task_notification":
                blocked = await self.acl_denial(room, event.sender, event.source["content"].get("body", ""))
                if blocked:
                    if denials is not None and intent != "context":
                        denials.append(blocked)
                    return None
            options = {"leader_intake": True} if leader_intake else {}
            return await self.prepare(room, event, intent, task_id=task_id, cached=cached, **options)

        result = []
        events = [event for event in events if getattr(event, "event_id", None) == until
                  or not display_only_progress(getattr(event, "source", {}) or {})]
        cached = {}
        if getattr(self.matrix, "batch_enabled", False) is True:
            keys = [matrix_event_key(room, e.event_id) for e in events if getattr(e, "event_id", None) and self.handler(e)]
            cached = await asyncio.to_thread(self.matrix.read_batch, keys)
        for event in events:
            raw = getattr(event, "source", {}) or {}
            if raw.get("type") == GROUP_CONTROL_EVENT:
                prepare_group = getattr(self.matrix, "prepare_group_input", None)
                item = await asyncio.to_thread(prepare_group, room, self.client.user_id, raw) if prepare_group else None
                if item:
                    result.append(item)
                if event.event_id == until:
                    break
                continue
            handler = self.handler(event)
            if not handler:
                continue
            key = matrix_event_key(room, event.event_id)
            previous = cached[key] if key in cached else await asyncio.to_thread(self.matrix.input, key)
            if previous:
                # Verify the decoded source against immutable stored bytes, even
                # if new membership or assignment would classify it differently.
                item = await self.prepare(room, event, previous["intent"], cached=cached)
            else:
                item = await handler(self.client.rooms[room], event, prepare=prepare)
                if item:
                    self.waiting[key] = (room, event)
            if item:
                result.append(item)
            if until and event.event_id == until:
                break
        return result

    async def fetch_page(self, room, token, limit=50):
        response = await self.client.room_messages(
            room, start=token, limit=limit, message_filter={"not_types": ["com.agentteams.session_receipt"]})
        if not isinstance(response, RoomMessagesResponse):
            raise RecoveryConflict("Matrix history request failed: " + type(response).__name__)
        if response.room_id != room or response.start != token:
            raise RecoveryConflict("Matrix history returned a different pagination boundary")
        return response.chunk, response.end

    async def room_context(self, record):
        limit = self.channel.history_limit
        if not limit:
            return ""
        room, event_id = record["room_id"], record["event_id"]
        response = await self.client.room_context(room, event_id, limit=limit)
        if (not isinstance(response, RoomContextResponse) or response.room_id != room
                or getattr(response.event, "event_id", None) != event_id):
            raise RecoveryConflict("Could not establish the source event's room history")
        history = []
        candidates = []
        keys = []
        for event in response.events_before:
            if not isinstance(event, RoomMessageText) or display_only_progress(event.source):
                continue
            key = matrix_event_key(room, event.event_id)
            keys.append(key)
            parent_key = None
            if event.sender == self.client.user_id:
                parent = event.source["content"].get("m.relates_to", {}).get("m.in_reply_to", {}).get("event_id")
                if parent:
                    parent_key = matrix_event_key(room, parent)
                    keys.append(parent_key)
            candidates.append((event, key, parent_key))
        cached = {}
        if getattr(self.matrix, "batch_enabled", False) is True:
            cached = await asyncio.to_thread(self.matrix.read_batch, keys)
        for event, key, parent_key in reversed(candidates):
            saved = cached[key] if key in cached else await asyncio.to_thread(self.matrix.input, key)
            if saved and saved["intent"] in {"message", "context"}:
                original = saved["input"]
                content = original.get("content")
                # Delivery can retire the body while keeping the immutable event
                # digest. Verify the Matrix copy without repopulating the ledger.
                if digest := saved.get("retired_content_sha256"):
                    content = verified_retired_content(event.source, original, digest)
                if (content is None or content != event.source["content"]
                        or original["sender"] != event.sender or content.get("body") != event.body):
                    continue
                sender = event.sender
            elif parent_key:
                # Only include a reply matching the durable delivery receipt.
                prior = cached[parent_key] if parent_key in cached else await asyncio.to_thread(self.matrix.input, parent_key)
                if not prior:
                    continue
                cp = (prior.get("execution") or {}).get("checkpoint") or {}
                if (cp.get("reply_event") != event.event_id or
                        (cp.get("result") or {}).get("sha256") != hashlib.sha256(event.body.encode()).hexdigest()):
                    continue
                sender = prior["input"]["sender"]
            else:
                continue
            if await self.acl_denial(room, sender, ""):
                continue
            if self.channel.share_session_in_group or sender == record["input"]["sender"]:
                history.append({"sender": event.sender, "event_id": event.event_id, "body": event.body})
        return "Earlier messages in this room:\n" + json.dumps(history, ensure_ascii=False) if history else ""

    async def dispatch_message(self, key, room, record, waiting, *, history_degraded=False):
        # The typed event is optional. A replacement reconstructs
        # the accepted input from durable decoded bytes.
        promoted = record.get("promoted_for")
        if promoted:
            from worker_matrix_state import dispatch_input
            record = dispatch_input(record)
            waiting = None
        event = waiting[1] if waiting else Event.parse_event({
            **record["input"], "room_id": room, "event_id": record["event_id"]})
        handler = self.handler(event)
        if handler and not await self.acl_denial(room, event.sender, event.source["content"].get("body", "")):
            async with self.messages.admission_lock:
                if any(key in turn.get("direct_supplements", ()) for turn in self.messages.turns.values()):
                    return  # The active native turn owns this pending source.
                if ((record.get("execution") or {}).get("checkpoint") or {}).get("delivery") == "pending":
                    # Ask the Controller to confirm delivery-only recovery. Never steer
                    # or re-enter inference on behalf of an already saved answer.
                    await self.messages.admit_delivery(key)
                    return
                from leader_room_input import is_leader_intake
                leader_intake = is_leader_intake(record)
                if not leader_intake and not promoted and await self.execution.supplement(room, event, key):
                    if self.prompt_inputs:
                        from qwenpaw_worker.prompt_origin import revoke
                        revoke(room)
                    return
                control = record["input"]["content"].get("com.agentteams.control")
                steering = (hasattr(self.channel, "_handle_direct_control")
                            and isinstance(control, dict) and control.get("action") == "steer")
                if steering or not any(turn["room"] == room for turn in self.messages.turns.values()):
                    turn = await self.messages.admit(key)
                    if turn:
                        if leader_intake:
                            turn["leader_intake"] = True
                        if self.prompt_inputs and steering:
                            from qwenpaw_worker.prompt_origin import revoke
                            revoke(room)
                        if self.prompt_inputs and not steering and isinstance(event, RoomMessageText):
                            source = self.prompt_inputs.take({"event_id": event.event_id, "room_id": room,
                                                             "sender": event.sender, "body": event.body})
                            if source:
                                from qwenpaw_worker.prompt_origin import offer
                                turn["prompt_origin_permit"] = offer(room, source, event.sender)
                        if (turn["rebuild"] and not history_degraded
                                and await asyncio.to_thread(requires_room_history, record, self.client.user_id)):
                            turn["history"] = await self.room_context(record)
                        await handler(self.client.rooms[room], event, input_key=key, turn=turn)

    async def dispatch(self, snapshot):
        deferred_rooms = set()
        if self.assignments:
            self.assignments.notified.intersection_update(snapshot["state"]["pending"])
        keys = snapshot["state"]["pending"]
        self.context_keys.intersection_update(keys)
        keys = [key for key in keys if key not in self.context_keys or key in self.waiting]
        cached = await asyncio.to_thread(self.matrix.read_batch, keys) if keys and self.messages and snapshot.get("input_batch") is True else {}
        for key in keys:
            waiting = self.waiting.get(key)
            room = waiting[0] if waiting else None
            record = None
            try:
                if self.messages:
                    record = cached[key] if key in cached else await asyncio.to_thread(self.matrix.input, key)
                    if not record:
                        raise RecoveryConflict("Shared pending input is unavailable")
                    if record["intent"] == "context" and not waiting:
                        self.context_keys.add(key)
                        continue
                    room = record["room_id"]
                if room in deferred_rooms:
                    continue
                await self.dispatch_input(snapshot, key, record, waiting)
            except Exception as error:
                # An unavailable row/room (including authority lookup and Task
                # receipt errors) must not abort dispatch for other rooms.
                # An already saved delivery is independent of later inference.
                # Otherwise preserve ordering until this room has degraded.
                if record and record.get("intent") == "message":
                    await asyncio.to_thread(self.matrix.message_recovery_failed, key)
                checkpoint = ((record or {}).get("execution") or {}).get("checkpoint") or {}
                if (room is not None and checkpoint.get("delivery") != "pending"
                        and not history_incomplete(snapshot, room)):
                    deferred_rooms.add(room)
                log.warning("Matrix work pending for %s in %s: %s", key, room, type(error).__name__)

    async def dispatch_input(self, snapshot, key, record, waiting):
        if record:
            room = record["room_id"]
            if room not in self.client.rooms:
                return
            if record["intent"] == "task_notification":
                if key in self.assignments.notified:
                    return
                commit = record.get("native_commit") or {}
                if commit and commit["start"] == snapshot["state"]["active_start"]:
                    await self.assignments.acknowledge(room, record["event_id"])
                    self.waiting.pop(key, None)
                    return
                if (history_blocking(snapshot, room, record)
                        and await asyncio.to_thread(requires_room_history, record, self.client.user_id)):
                    return
                event = waiting[1] if waiting else Event.parse_event({
                    **record["input"], "room_id": room, "event_id": record["event_id"]})
                await self.channel._on_room_event(self.client.rooms[room], event, input_key=key)
                return
            if record["intent"] == "message":
                if (history_blocking(snapshot, room, record)
                        and await asyncio.to_thread(requires_room_history, record, self.client.user_id)):
                    return
                # An optional room_context fetch must not recreate a released history gate.
                await self.dispatch_message(key, room, record, waiting,
                                            history_degraded=history_incomplete(snapshot, room))
                self.waiting.pop(key, None)
                return
            if record["intent"] == "control" and not waiting:
                source = record["input"]
                control = source["content"].get("com.agentteams.control")
                run = getattr(self.channel, "_direct_runs", {}).get(room)
                if (run and not run[2].done() and isinstance(control, dict) and control.get("action") == "stop"
                        and control.get("agent_id") == self.client.user_id
                        and control.get("run_id") == run[0] and source["sender"] == run[1]):
                    event = Event.parse_event({**source, "room_id": room, "event_id": record["event_id"]})
                    waiting = room, event
        if not waiting:
            return
        room, event = waiting
        if (history_blocking(snapshot, room, record)
                and (record is None or await asyncio.to_thread(requires_room_history, record, self.client.user_id))):
            return
        handler = self.handler(event)
        if handler:
            await handler(self.client.rooms[room], event, input_key=key)
        self.waiting.pop(key, None)

    def observe_invites(self, rooms):
        for room in rooms:
            if room.startswith("!"):
                self.pending_invites.setdefault(room, (0, 0))

    async def discover_invites(self, consumer):
        # A process can die after committing an invitation's sync cursor. A
        # filtered, no-since discovery recovers outstanding invitations
        # without adopting that request's next_batch or dispatching its history.
        loop = asyncio.get_running_loop()
        if not consumer["token"] or self.invites_discovered or loop.time() < self.invite_discovery_after:
            return
        self.invite_discovery_after = loop.time() + 30
        filt = {"presence": {"limit": 0}, "account_data": {"limit": 0},
                "room": {"timeline": {"limit": 0}, "state": {"limit": 0},
                         "account_data": {"limit": 0}, "ephemeral": {"limit": 0}}}
        path = "/_matrix/client/v3/sync?" + urlencode({"timeout": 0, "filter": json.dumps(filt)})
        try:
            response = await self.client.send("GET", path, headers={
                "Authorization": "Bearer " + self.client.access_token}, timeout=5)
            async with response:
                response.raise_for_status()
                body = await response.json()
            rooms = body.get("rooms", {}).get("invite", {})
            if not isinstance(rooms, dict):
                raise ValueError("Matrix invite discovery returned invalid rooms")
            self.observe_invites(rooms)
            self.invites_discovered = True
        except Exception as error:
            log.warning("Matrix invite discovery pending: %s", type(error).__name__)

    async def retry_invites(self):
        loop = asyncio.get_running_loop()

        async def join(room, attempts):
            try:
                response = await asyncio.wait_for(self.client.join(room), timeout=5)
                if not isinstance(response, JoinResponse) or response.room_id != room:
                    raise RecoveryConflict("Matrix join not confirmed: " + type(response).__name__)
                self.pending_invites.pop(room, None)
            except Exception as error:
                delay = min(60, 5 * 2 ** min(attempts, 4))
                self.pending_invites[room] = (loop.time() + delay, attempts + 1)
                log.warning("Matrix invitation pending in %s: %s", room, type(error).__name__)

        due = [(room, attempts) for room, (deadline, attempts) in sorted(
            self.pending_invites.items(), key=lambda entry: entry[1][0]) if deadline <= loop.time()]
        await asyncio.gather(*(join(room, attempts) for room, attempts in due[:4]))

    async def poll(self):
        snapshot = await asyncio.to_thread(self.matrix.load)
        consumer = self.matrix.consumer(snapshot, account=self.client.user_id, device=self.client.device_id or "",
                                        format="matrix-nio/sync-v3")
        # nio falls back to either private field when 'since' is empty and
        # suppresses decoding a response whose token equals its in-memory token.
        # A new SDK still needs full room state when the server has no new
        # events and returns exactly the already durable token.
        self.client.next_batch = consumer["token"] if self.ready else ""
        self.client.loaded_sync_token = ""
        response = await self.client.sync(since=consumer["token"] or None, full_state=not self.ready,
                                          timeout=self.channel.sync_timeout_ms if self.ready else 0)
        if not isinstance(response, SyncResponse):
            if getattr(response, "status_code", None) in {"M_UNKNOWN_TOKEN", "M_MISSING_TOKEN"}:
                self.client.access_token = self.channel.access_token = ""
                return False
            raise RecoveryConflict("Matrix sync failed: " + type(response).__name__)
        # Invitations belong to authenticated membership, not the durable
        # message dispatch result. Observe and retry before preparing a batch.
        await self.discover_invites(consumer)
        self.observe_invites(response.rooms.invite)
        for room in (*response.rooms.join, *getattr(response.rooms, "leave", {})):
            self.pending_invites.pop(room, None)
        await self.retry_invites()
        await self.channel._e2ee_maintenance()
        denials = []
        if response.next_batch != consumer["token"]:
            timelines = []
            for room, joined in response.rooms.join.items():
                timeline = joined.timeline
                timelines.append({"room_id": room, "inputs": await self.inputs(room, timeline.events, denials=denials),
                                  "limited": timeline.limited, "prev_batch": timeline.prev_batch})
            async with self.lock:
                for attempt in range(3):
                    snapshot = await asyncio.to_thread(self.matrix.load)
                    try:
                        await asyncio.to_thread(self.matrix.sync, snapshot, consumer, response.next_batch, timelines)
                        break
                    except MetadataConflict:
                        # A history commit can advance the ETag without changing the live cursor.
                        if attempt == 2:
                            raise
                self.observe_prompt_inputs(consumer, response)
        elif snapshot["state"].get("group_controls"):
            await asyncio.to_thread(self.matrix.recover_group_controls, snapshot)
        self.ready = True
        self.dispatch_wakeup.set()
        for payload in denials:
            await self.channel._access_control_gate(payload)
        return True

    async def dispatch_loop(self):
        while True:
            await self.dispatch_wakeup.wait()
            self.dispatch_wakeup.clear()
            try:
                # The event is only a wake-up; recover ordered work from the durable inbox.
                async with self.lock:
                    snapshot = await asyncio.to_thread(self.matrix.load)
                if any(room.get("gaps") for room in snapshot["state"]["rooms"].values()):
                    failures = await backfill_round(self.matrix, self.fetch_page, self.inputs)
                    for room, error in failures.items():
                        log.warning("Matrix history pending in %s: %s", room, type(error).__name__)
                    async with self.lock:
                        snapshot = await asyncio.to_thread(self.matrix.load)
                await self.dispatch(snapshot)
                if not self.inbox_scanned:
                    self.channel._mark_channel_ready()
                    self.inbox_scanned = True
                    if self.tasks_scanned:
                        from worker_handoff import recovery_scanned
                        recovery_scanned()
            except Exception:
                log.exception("Worker Matrix dispatch failed; retrying on the next inbox notification")

    async def run(self):
        registered = False
        dispatcher = asyncio.create_task(self.dispatch_loop())
        try:
            while True:
                try:
                    if not registered:
                        async with self.lock:
                            await asyncio.to_thread(self.matrix.start)
                        registered = True
                    if not await self.poll():
                        return
                except Exception:
                    log.exception("Worker Matrix sync failed; retrying from the shared cursor")
                    await asyncio.sleep(5)
        finally:
            dispatcher.cancel()
            await asyncio.gather(dispatcher, return_exceptions=True)
