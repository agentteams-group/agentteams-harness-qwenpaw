"""Exact Matrix acknowledgements at the durable session-input boundary."""
from __future__ import annotations

import ast
import asyncio
import hashlib
import inspect
import json
import logging
import os
from pathlib import Path
import subprocess
import time
from types import SimpleNamespace
from urllib.parse import quote

from agentscope.middleware import MiddlewareBase

logger = logging.getLogger(__name__)
RECEIPT_TYPE = "com.agentteams.session_receipt"
PENDING_KEY = "agentteams_session_receipts"


def _browser_driver_error() -> str | None:
    from playwright._impl._driver import compute_driver_executable
    from playwright.sync_api import Error

    try:
        node, _ = compute_driver_executable()
        subprocess.run([node, "--version"], capture_output=True, text=True, check=True, timeout=3)
    except subprocess.CalledProcessError as error:
        return (error.stderr.strip() or str(error))[:240]
    except (Error, OSError, subprocess.TimeoutExpired) as error:
        return str(error)[:240]
    return None


async def native_browser_registration(agent, call) -> bool:
    if call.name != "browser":
        return False
    from agentscope.tool import FunctionTool
    from qwenpaw.agents.tools.browser import browser
    from qwenpaw.governance.tool_adapter import _policy_tool_call

    toolkit = getattr(agent, "toolkit", None)
    tool = await toolkit.get_tool(call.name) if toolkit else None
    return (isinstance(tool, FunctionTool) and type(tool).call is FunctionTool.call
            and type(tool).__call__ in {FunctionTool.__call__, _policy_tool_call} and tool._func is browser)


async def browser_preflight_error(agent, call, *, registered=None) -> str | None:
    if registered is None:
        registered = await native_browser_registration(agent, call)
    if not registered:
        return None
    from qwenpaw.agents.tools.browser import browser

    arguments = json.loads(call.input) if isinstance(call.input, str) else call.input
    if not isinstance(arguments, dict):
        return "浏览器脚本尚未执行。请将 code 作为字符串参数传入。"
    try:
        inspect.signature(browser).bind(**arguments)
    except TypeError as error:
        return f"浏览器脚本尚未执行。请修正参数：{error}。"
    code = arguments["code"]
    if not isinstance(code, str):
        return "浏览器脚本尚未执行。请将 code 作为字符串参数传入。"
    try:
        tree = ast.parse(code)
    except SyntaxError as error:
        return f"浏览器脚本尚未执行。请修正 Python 语法：{error.msg}。"
    unavailable = {"browser_sdk", "qwenpaw.agents.skills.browser", "qwenpaw.agents.skills.browser_sdk"}
    if any((isinstance(node, ast.ImportFrom) and not node.level and node.module in unavailable) or
           (isinstance(node, ast.Import) and any(alias.name in unavailable for alias in node.names))
           for node in ast.walk(tree)):
        return "浏览器脚本尚未执行。请删除 Browser SDK 的 import 语句，直接使用 await Browser.connect()。"
    detail = await asyncio.to_thread(_browser_driver_error)
    if detail:
        return f"内置浏览器驱动无法启动，浏览器脚本尚未执行。{detail}。请改用已配置的浏览器 MCP。"
    return None


class SessionReceipts:
    """Deliver idempotent receipts; recover pending reads from saved sessions."""

    def __init__(self, channel, session_dir: Path):
        self.channel = channel
        self.session_dir = session_dir
        self.pending = {}
        self.handoff_sessions = set()
        self.flush_lock = asyncio.Lock()
        self.wakeup = asyncio.Event()
        self.task = None
        self.interrupted = {}
        self.ready = False
        self._manager_outbox = None
        if os.getenv("AGENTTEAMS_AGENT_ROLE") == "manager":
            from agentteams_receipts import Receipts

            self._manager_outbox = Receipts(os.getenv("AGENTTEAMS_WORKER_HOME") or Path.home())

    async def start(self):
        if self._manager_outbox:
            pending = await asyncio.to_thread(self._manager_outbox.pending_direct, self.channel._user_id)
            self.interrupted = {(room, event): sender for room, event, sender in pending}
        for path in self.session_dir.rglob("*.json"):
            try:
                data = json.loads(await asyncio.to_thread(path.read_text))
                middle = data.get("agent", {}).get("state", {}).get("middle_context", {})
                outgoing = middle.get("teamharness.outgoing")
                if outgoing:
                    self.handoff_sessions.add((outgoing["room"], outgoing["session"]))
                pending = middle.get(PENDING_KEY, [])
                for entry in pending:
                    await self.submit(entry["room_id"], [entry["event_id"]])
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                logger.warning("Could not recover session receipts from %s", path.name)
        self.task = asyncio.create_task(self._run())

    async def stop(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass

    async def submit(self, room_id, event_ids, pending=None, status="read"):
        for event_id in dict.fromkeys(event_ids):
            if not event_id:
                continue
            key = (room_id, event_id, status)
            self.pending.setdefault(key, [])
            if pending is not None and all(ref is not pending for ref in self.pending[key]):
                self.pending[key].append(pending)
        self.wakeup.set()

    async def complete(self, room_id, event_id, *, trace_context=None):
        if self._manager_outbox:
            await asyncio.to_thread(self._manager_outbox.enqueue, room_id, event_id, "completed", trace_context=trace_context)
            self.wakeup.set()

    async def was_completed(self, room_id, event_id):
        return bool(self._manager_outbox and await asyncio.to_thread(
            self._manager_outbox.was_completed, room_id, event_id))

    async def flush(self):
        async with self.flush_lock:
            await self._flush()
            for room, session in list(self.handoff_sessions):
                try:
                    if await self.flush_handoff(room, session):
                        self.handoff_sessions.discard((room, session))
                except Exception:
                    logger.warning("Native task handoff persistence deferred for %s", session, exc_info=True)
            if self._manager_outbox and self.channel._client:
                from agentteams_receipts import matrix_request

                request = matrix_request(self.channel.homeserver, self.channel._client.access_token)
                await asyncio.to_thread(self._manager_outbox.flush, request)

    async def confirmed_handoffs(self, outgoing):
        import sys
        common = Path(os.getenv("AGENTTEAMS_PLUGIN_DIR", "/opt/agentteams/plugins/teamharness")) / "mcp/common"
        if str(common) not in sys.path:
            sys.path.insert(0, str(common))
        import task_native
        return await asyncio.to_thread(task_native.dispatched_receipts, outgoing, self.channel.matrix_user_id,
                                       task_native.controller_json)

    async def flush_handoff(self, room, session):
        from agentscope.message import Msg, TextBlock
        from agentscope.state import AgentState

        store = self.channel._workspace.session
        scope = {"user_id": room, "channel": self.channel.channel}
        doc = await store.get_session_state_dict(session, allow_not_exist=False, **scope)
        raw = doc["agent"]["state"]
        pending = raw.get("middle_context", {}).get("teamharness.outgoing")
        if not pending:
            return True
        if (pending["room"], pending["session"]) != (room, session):
            raise ValueError("Outgoing task receipt belongs to another native session")
        outgoing = pending["result"]
        confirmed = await self.confirmed_handoffs(outgoing)
        if not confirmed:
            return False
        state = AgentState.model_validate(raw)
        sent = set()
        for receipt in confirmed:
            sent.add(json.loads(receipt["receiptId"])[1])
            state.context.append(Msg(name="Task", role="system", content=[TextBlock(text=receipt["fact"])]))
        remaining = dict(outgoing)
        remaining["assignments"] = [row for row in outgoing["assignments"] if row["eventId"] not in sent]
        if (remaining.get("notification") or {}).get("eventId") in sent:
            remaining.pop("notification")
        done = not (remaining["assignments"] or remaining.get("notification"))
        if done:
            del state.middle_context["teamharness.outgoing"]
        else:
            state.middle_context["teamharness.outgoing"] = {**pending, "result": remaining}
        await store.update_session_state(session, "agent.state", state.model_dump(mode="json"), **scope)
        return done

    async def _flush(self):
        for key in list(self.pending):
            room_id, event_id, status = key
            txn = hashlib.sha256(json.dumps(key).encode()).hexdigest()
            url = f"{self.channel.homeserver}/_matrix/client/v3/rooms/{quote(room_id, safe='')}/send/{RECEIPT_TYPE}/{txn}"
            try:
                response = await self.channel._http_client.put(
                    url,
                    headers={"Authorization": f"Bearer {self.channel._client.access_token}"},
                    json={"version": 1, "status": status, "m.relates_to": {"rel_type": RECEIPT_TYPE, "event_id": event_id}},
                    timeout=5,
                )
                response.raise_for_status()
            except Exception:
                logger.debug("Session receipt delivery deferred for %s", event_id, exc_info=True)
                continue
            for pending in self.pending.pop(key):
                entry = {"room_id": room_id, "event_id": event_id}
                if entry in pending:
                    pending.remove(entry)

    async def resume_direct(self):
        from nio import RoomMessageText, RoomMessageImage, RoomMessageAudio, RoomMessageVideo, RoomMessageFile

        channel = self.channel
        client = channel._client
        for key, sender in list(self.interrupted.items()):
            room, source = key
            try:
                if room not in client.rooms:
                    continue
                members = await client.joined_members(room)
                if not hasattr(members, "members"):
                    continue
                response = await client.room_get_event(room, source)
                event = getattr(response, "event", None)
                if event is None:
                    continue
                if ({u.user_id for u in members.members} != {channel._user_id, sender}
                        or event.event_id != source or event.sender != sender
                        or not isinstance(event, (RoomMessageText, RoomMessageImage, RoomMessageAudio,
                                                  RoomMessageVideo, RoomMessageFile))):
                    await asyncio.to_thread(self._manager_outbox.finish_direct, channel._user_id, room, source)
                    self.interrupted.pop(key)
                    continue
                # Admit through the normal room policy and session. The durable
                # entry remains until this turn terminates or delivers its reply.
                self.interrupted.pop(key)
                handler = channel._on_room_event if isinstance(event, RoomMessageText) else channel._on_room_media_event
                await handler(client.rooms[room], event)
            except Exception:
                self.interrupted[key] = sender
                logger.warning("Manager direct input recovery deferred", exc_info=True)

    async def _run(self):
        while True:
            self.wakeup.clear()
            if self.ready and self.interrupted:
                await self.resume_direct()
            await self.flush()
            try:
                await asyncio.wait_for(self.wakeup.wait(), timeout=10)
            except asyncio.TimeoutError:
                pass


def session_receipt_middleware(ctx, _agent_config):
    if getattr(ctx.request, "channel", "") != "agentteams_matrix":
        return None
    middleware = SessionReceiptMiddleware(ctx)
    ctx.extras["agentteams_checkpoint_inputs"] = middleware.checkpoint_inputs
    return middleware


class SessionReceiptMiddleware(MiddlewareBase):
    def __init__(self, ctx):
        self.ctx = ctx

    async def _message_turn(self):
        identity = (getattr(self.ctx.request, "channel_meta", None) or {}).get("message_execution")
        if not identity:
            return None
        from task_recovery import RecoveryConflict
        channel = await self.ctx.workspace.channel_manager.get_channel("agentteams_matrix")
        messages = channel._task_execution.messages
        turn = messages.turns.get(identity["event_key"])
        if not turn or turn["identity"] != identity:
            raise RecoveryConflict("Native Matrix message was replaced before model or tool admission")
        if turn.get("group_stopping"):
            raise asyncio.CancelledError
        return messages.matrix, turn

    async def on_compress_context(self, agent, input_kwargs, next_handler):
        from qwenpaw.agents.middlewares import MemoryMiddleware
        from agentteams_matrix.channel import _is_assistant_turn, _run_id

        meta = getattr(self.ctx.request, "channel_meta", None) or {}
        room = meta.get("room_id")
        if not room or not meta.get("event_id") or meta.get("leader_intake") or _is_assistant_turn(meta):
            return await next_handler(**input_kwargs)
        # QwenPaw invokes this hook before every reasoning step, including
        # below-threshold checks. Only report a native eviction/fold or error.
        before = MemoryMiddleware._compression_state(agent)
        started = int(time.time() * 1000)
        failed = True
        try:
            await next_handler(**input_kwargs)
            failed = False
        finally:
            try:
                if failed or MemoryMiddleware._did_compress_context(agent, before):
                    channel = await self.ctx.workspace.channel_manager.get_channel("agentteams_matrix")
                    if channel.show_tool_calls:
                        run = meta.get("org.agentteams.run_id") or _run_id(room, meta["event_id"], meta.get("task_execution"))
                        progress = channel._progress_for_run(room, run)
                        await progress.publish({
                            "type": "tool_call", "tool_call_id": f"context-{started}",
                            "tool_name": "context_compaction", "arguments": {},
                            "status": "failed" if failed else "succeeded",
                            "started_at": started, "finished_at": int(time.time() * 1000),
                        }, segment=progress.segment)
            except Exception:
                logger.warning("Matrix context progress delivery failed", exc_info=True)

    async def on_reasoning(self, agent, input_kwargs, next_handler):
        identity = (getattr(self.ctx.request, "channel_meta", {}) or {}).get("task_execution")
        if identity:
            channel = await self.ctx.workspace.channel_manager.get_channel("agentteams_matrix")
            await channel._task_execution.assignments.before_reasoning(self.ctx, agent)
            if getattr(channel, "_group_runs", None):
                from .group_controls import before_reasoning
                await before_reasoning(channel, identity, self.ctx, agent)
        managed = await self._message_turn()
        if managed:
            matrix, turn = managed
            await asyncio.to_thread(matrix.message_current, turn["identity"])
            channel = await self.ctx.workspace.channel_manager.get_channel("agentteams_matrix")
            if getattr(channel, "_group_runs", None):
                from .group_controls import before_reasoning
                await before_reasoning(channel, turn["identity"], self.ctx, agent)
            pending = turn.get("direct_supplements")
            if pending:
                from .group_controls import persist_supplement
                from runtime_control import retire_native_supplement
                for key, control in list(pending.items()):
                    receipts = agent.state.middle_context.setdefault(PENDING_KEY, [])
                    entry = {"room_id": turn["room"], "event_id": control["event_id"]}
                    if entry not in receipts:
                        receipts.append(entry)
                    try:
                        await persist_supplement(channel, self.ctx, agent, matrix, turn["room"], control)
                    except Exception:
                        if entry in receipts:
                            receipts.remove(entry)
                        raise
                    await asyncio.to_thread(retire_native_supplement, matrix, key)
                    await channel._session_receipts.submit(turn["room"], [control["event_id"]], receipts)
                    pending.pop(key)
        async for item in next_handler(**input_kwargs):
            yield item

    async def on_acting(self, agent, input_kwargs, next_handler):
        admission = self.ctx.extras.get('agentteams_canonical_admit')
        if admission:
            await admission(agent)
        managed = await self._message_turn()
        if not managed:
            identity = (getattr(self.ctx.request, 'channel_meta', None) or {}).get('task_execution')
            if identity:
                channel = await self.ctx.workspace.channel_manager.get_channel('agentteams_matrix')
                execution = channel._task_execution
                await asyncio.to_thread(execution.verify, identity)
                turn = self.ctx.extras.setdefault('agentteams_task_tool_turn',
                    {'identity': identity, 'lock': asyncio.Lock()})
                managed = execution.recovery, turn
        if managed:
            call = input_kwargs["tool_call"]
            if call.name == "run_tool_batch":
                from agentscope.message import TextBlock
                from agentscope.tool import ToolResponse

                # Toolkit subcalls in this SDK bypass Agent acting middleware.
                # Decline before opening a journal entry or invoking any child.
                yield ToolResponse(state="error", content=[TextBlock(
                    text="Batch execution is unavailable for this managed turn. Call each required tool directly.")])
                return
            native_browser = await native_browser_registration(agent, call)
            if error := await browser_preflight_error(agent, call, registered=native_browser):
                from agentscope.message import TextBlock
                from agentscope.tool import ToolResponse
                yield ToolResponse(state="error", content=[TextBlock(text=error)])
                return
            from agentteams_matrix.message_execution import guarded_tool, read_only_registration, canonical_registration, driver_registration, native_shell_registration
            server_path = self.ctx.extras.get('agentteams_task_server_path')
            registration = await canonical_registration(agent, call, server_path) if server_path else None
            read_only = await read_only_registration(agent, call)
            stream = guarded_tool(*managed, call, next_handler, input_kwargs,
                                  registration=registration, read_only=read_only,
                                  driver_name=await driver_registration(agent, call),
                                  native_shell=await native_shell_registration(agent, call),
                                  native_browser=native_browser)
        else:
            stream = next_handler(**input_kwargs)
        async for item in stream:
            yield item

    async def on_model_call(self, agent, input_kwargs, next_handler):
        admission = self.ctx.extras.get('agentteams_canonical_admit')
        if admission:
            await admission(agent)
        managed = await self._message_turn()
        identity = (getattr(self.ctx.request, 'channel_meta', None) or {}).get('task_execution')
        if managed or identity:
            from task_operation import admit

        if managed:
            matrix, turn = managed
            snapshot = await asyncio.to_thread(matrix.message_current, turn['identity'])
            admit(snapshot['execution'].get('checkpoint'))
        elif identity:
            channel = await self.ctx.workspace.channel_manager.get_channel('agentteams_matrix')
            task = await asyncio.to_thread(channel._task_execution.recovery.tools_current, identity)
            admit(task['execution'].get('checkpoint'))
        if (managed or identity) and input_kwargs.get('tools'):
            input_kwargs = {**input_kwargs, 'tools': [
                schema for schema in input_kwargs['tools']
                if (schema.get('function') or {}).get('name') != 'run_tool_batch']}
        return await next_handler(**input_kwargs)

    async def on_reply(self, agent, input_kwargs, next_handler):
        checkpointed = False
        managed = await self._message_turn()
        turn = managed[1] if managed and "group_reply_task" in managed[1] else None
        native = next_handler(**input_kwargs)
        while True:
            if turn is not None:
                turn["group_reply_task"] = asyncio.current_task()
            try:
                event = await anext(native)
            except StopAsyncIteration:
                return
            finally:
                if turn is not None:
                    turn["group_reply_task"] = None
            # AgentScope emits this only after validating and appending inputs,
            # before compression, reasoning, tools, or the final reply.
            if getattr(event, "type", None) == "REPLY_START" and not checkpointed:
                checkpointed = True
                await self._checkpoint(agent)
            yield event

    async def checkpoint_inputs(self, agent, sources):
        meta = getattr(self.ctx.request, "channel_meta", {}) or {}
        if not sources or any(source["roomId"] != meta.get("room_id") for source in sources):
            raise ValueError("Verified Human inputs must belong to the current Matrix room")
        meta["session_source_event_ids"] = list(dict.fromkeys([
            *(meta.get("session_source_event_ids") or []), *(source["eventId"] for source in sources)]))
        if not await self._checkpoint(agent, strict=True):
            raise RuntimeError("Native Human input checkpoint support is unavailable")

    async def _checkpoint(self, agent, *, strict=False):
        ctx = self.ctx
        meta = getattr(ctx.request, "channel_meta", {}) or {}
        room_id = meta.get("room_id")
        event_ids = meta.get("session_source_event_ids") or []
        if not room_id or not event_ids or not ctx.workspace:
            return
        channel = await ctx.workspace.channel_manager.get_channel("agentteams_matrix")
        delivery = getattr(channel, "_session_receipts", None)
        required = meta.get("shared_input_keys") or []
        execution = getattr(channel, "_task_execution", None)
        if required and execution is None:
            raise RuntimeError("Managed Matrix input persistence adapter is unavailable")
        if delivery is None and not required:
            return
        pending = agent.state.middle_context.setdefault(PENDING_KEY, [])
        added = []
        for event_id in dict.fromkeys(event_ids):
            entry = {"room_id": room_id, "event_id": event_id}
            if entry not in pending:
                pending.append(entry)
                added.append(entry)
        snapshot = agent.state_dict()
        snapshot["mode_state"] = ctx.mode_state
        proxy = SimpleNamespace(state_dict=lambda: snapshot)
        try:
            await ctx.workspace.session.save_session_state(
                session_id=ctx.session_id,
                user_id=getattr(ctx.request, "user_id", "") or ctx.session_id,
                channel="agentteams_matrix",
                agent=proxy,
            )
            if required and execution is not None:
                await execution.commit_inputs(ctx.session_id,
                    getattr(ctx.request, "user_id", "") or ctx.session_id, room_id, event_ids, required)
        except Exception:
            # A later turn-end save must not publish a read whose checkpoint
            # failed. Required managed inputs also stop before native inference.
            for entry in added:
                pending.remove(entry)
            logger.warning("Session input checkpoint failed; read receipt omitted", exc_info=True)
            if strict or required and execution is not None:
                raise  # A verified new input must not enter inference unrecorded.
            return
        if delivery is not None:
            await delivery.submit(room_id, event_ids, pending)
        return True
