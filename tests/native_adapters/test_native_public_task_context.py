"""Native SDK preparation using common public Task operations, never model calls."""

from adapter_fixture import HARNESS, core_source

import asyncio
import hashlib
import importlib.util
import json
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch


def available():
    try:
        return bool(importlib.util.find_spec("agentscope.agent") and importlib.util.find_spec("qwenpaw.runtime"))
    except (ValueError, ModuleNotFoundError):
        return False


@unittest.skipUnless(available(), "native SDK required")
class NativePublicContextTest(unittest.TestCase):
    def test_public_begin_review_and_closure_prepare_without_model_or_legacy_tools(self):
        from agentscope.agent import Agent
        from agentscope.model import ChatModelBase
        from agentscope.tool import Toolkit, FunctionTool, MCPTool
        import mcp.types
        from agentscope.formatter import OpenAIChatFormatter
        from agentscope.permission import PermissionBehavior, PermissionDecision
        from agentscope.skill import Skill
        from agentscope.message import ToolCallBlock
        from pydantic import BaseModel

        root = core_source()
        spec = importlib.util.spec_from_file_location("public_context_plugin", HARNESS / "adapters/teamharness/plugin.py")
        plugin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(plugin)
        plugin.ASSET_DIR = root / "plugins/teamharness"

        class Parameters(BaseModel): pass

        class Model(ChatModelBase):
            def __init__(self):
                super().__init__(None, "protocol-test", Parameters(), stream=False)
                self.formatter = OpenAIChatFormatter()
            async def __call__(self, *args, **kwargs):
                raise AssertionError("fixed preparation entered the model")

        async def run(kind):
            calls, texts = [], []
            event = {"id": "event-1", "kind": kind, "task_id": "t1" if kind != "main_task_ready" else "", "main_task_id": "main", "delivery_id": "d1", "submission_id": "s1"}
            task = {"id": "t1", "mainTaskId": "main", "status": "in_progress", "assignedTo": "canonical-cr", "assignmentId": "d1"}
            result = {"task": task, "taskDirectory": "/shared/tasks/t1", "outputDirectory": "/shared/tasks/t1/workspace", "scratchDirectory": "/shared/tasks/t1/workspace/scratch"}
            if kind == "task_submitted":
                task.update(status="submitted", submissionId="s1", candidate={"id": "s1", "artifacts": [], "reportFile": {"artifactId": "report-s1"}})
            if kind == "main_task_ready":
                result = {"task": {"id": "main", "kind": "main", "status": "in_progress", "nodes": [{"taskId": "t1", "status": "completed"}], "acceptedResults": [{"id": "t1", "kind": "execution", "mainTaskId": "main", "status": "completed", "submissionId": "s1", "candidate": {"id": "s1"}, "review": {"id": "r1", "submissionId": "s1", "accepted": True, "status": "completed"}}]}}
            cli = plugin._native_module().task_cli
            preview = kind == "main_task_ready" and hasattr(plugin._task_context_module(), "with_ready_evidence")
            if preview:
                version = hashlib.sha256(b"final draft").hexdigest()
                result["task"]["acceptedResults"][0]["candidate"]["artifacts"] = [
                    dict(name="release.txt", kind="output", artifactId="delivered", size=11, version=version, sha256=version)]
            class Session:
                async def call_tool(self, name, arguments, **kwargs):
                    calls.append((arguments["action"], arguments["taskId"]))
                    page = {"task": {"id": "main", "kind": "main", "status": "in_progress",
                                     "nodeCount": 1, "nodes": result["task"].get("nodes", [])}}
                    payload = page if kind == "main_task_ready" else result
                    return mcp.types.CallToolResult(content=[mcp.types.TextContent(type="text", text=json.dumps(payload))])
            async def forbidden():
                raise AssertionError("legacy or Shell tool invoked")
            domain_rule = "Keep independent review and testing separate; only the developer publishes."
            toolkit = Toolkit(skills_or_loaders=[Skill(name="domain-delivery", description="Domain delivery workflow",
                                                      dir="/fixture/skills/domain-delivery", markdown=domain_rule, updated_at=0)])
            decision = PermissionDecision(behavior=PermissionBehavior.ALLOW, message="Isolated fixed preparation fixture")
            await toolkit.add_tool(MCPTool("teamharness", mcp.types.Tool(name="task", description="Common Task preparation", inputSchema={"type":"object","required":["action","taskId"],"properties":{"action":{"type":"string"},"taskId":{"type":"string"}}}), session=Session()))
            for name in ("teamharness__taskflow", "teamharness__projectflow", "teamharness__filesync", "execute_shell_command", "run_tool_batch", "workerflow__worker_agentflow", "read_file"):
                await toolkit.add_tool(FunctionTool(forbidden, name=name, permission=decision))
            agent = Agent("Worker", "Use public Tasks", Model(), toolkit=toolkit, middlewares=[plugin._sanitizer_factory(None, None)])
            receipt = {**event, "protocol": "task/v1", "actor": "@leader:test", "recipient": "@recipient:test", "room_id": "!task:test", "control": {"channel_meta": {"teamharness_main_tasks": [{"taskId": "main"}]}}}
            meta = {"event_id": "$current", "teamharness_coordination": event, "teamharness_matrix_coordination": True, "sender_id": receipt["actor"], "agent_matrix_user_id": receipt["recipient"], "room_id": receipt["room_id"]}
            ctx = SimpleNamespace(request=SimpleNamespace(channel_meta=meta), agent=agent, extras={}, inject_context=lambda text, **kw: texts.append(text))
            try:
                with patch.dict(os.environ, {"AGENTTEAMS_AGENT_ROLE": "worker" if kind == "task_assigned" else "leader"}), patch.object(plugin, "_controller_json", return_value=receipt) as backend, patch.object(plugin._phase_module(), "notify", new=AsyncMock(return_value={"active": True, "pending_task_ids": ["main"]})) as lifecycle:
                    with patch.object(cli, "run", return_value=result) as read, patch.object(
                    cli, "preview_text", create=True, return_value=dict(taskId="t1", name="release.txt",
                        text="final draft", version=version if preview else "", truncated=False)) as view:
                        self.assertFalse(await plugin._manager_report_context(ctx))
                    if kind == "main_task_ready":
                        read.assert_called_once_with({"action": "get", "taskId": "main"})
                    else:
                        read.assert_not_called()
                if preview:
                    view.assert_called_once_with(dict(action="files_read", taskId="t1", name="release.txt",
                                                      artifactId="delivered", version=version, limit=11))
                    self.assertTrue(any("final draft" in text for text in texts))
                    from agentscope.tool import ToolResponse
                    from agentscope.message import TextBlock
                    middleware = plugin._sanitizer_factory(None, None)
                    phase = plugin._phase_retry.get()
                    self.assertEqual(phase["readyContext"]["id"], "main")
                    response = ToolResponse(state="success", content=[TextBlock(text=json.dumps(
                        dict(reworkId="repair", reworkedTaskId="t1")))])
                    middleware._inject_task_receipt(response, "task", dict(action="rework", taskId="t1", submissionId="old"))
                    self.assertFalse(phase.get("settled"))
                    middleware._inject_task_receipt(response, "task", dict(action="rework", taskId="t1", submissionId="s1"))
                    self.assertTrue(phase["settled"])
                    self.assertIn("Rework is saved", middleware._finished_phase_receipt)
                else:
                    view.assert_not_called()
                self.assertEqual(backend.call_count, 1)
                if kind == "task_assigned": lifecycle.assert_not_awaited()
                else: lifecycle.assert_awaited_once_with("event-1", "$current", "begin")
                self.assertEqual(calls, [] if kind in {"handoff", "main_task_ready"} else [("begin", "t1")] if kind == "task_assigned" else [("get", "t1")])
                names = {tool["function"]["name"] for tool in await toolkit.get_tool_schemas()}
                self.assertIn("mcp__teamharness__task", names)
                self.assertIn("Skill", names)
                self.assertNotIn("teamharness__taskflow", names)
                self.assertEqual("execute_shell_command" in names, kind == "task_assigned")
                for name in ("run_tool_batch", "workerflow__worker_agentflow", "read_file"):
                    self.assertEqual(name in names, kind == "task_assigned")
                if kind == "task_assigned":
                    self.assertTrue(any("## Execute as Worker" in text and "## Read artifacts" in text for text in texts))
                    if hasattr(plugin._native_module().task_cli, "worker_instructions"):
                        self.assertFalse(any("## Manager intake" in text or "## Review as Leader" in text for text in texts))
                else:
                    self.assertTrue(any("# Task Collaboration" in text for text in texts))
                if kind == "task_assigned": self.assertEqual(plugin._ack_scope.get()[2], "canonical-cr")
                elif kind == "task_submitted":
                    self.assertEqual(plugin._review_task.get(), ("t1", "s1"))
                    from agentscope.tool import ToolResponse
                    from agentscope.message import TextBlock
                    middleware = plugin._sanitizer_factory(None, None)
                    for replaced in ("other", "t1"):
                        result = dict(reworkId="r2", reworkedTaskId="source", task=dict(nodes=[dict(reworkOf=replaced)]))
                        item = ToolResponse(state="success", content=[TextBlock(text=json.dumps(result))])
                        middleware._inject_task_receipt(item, "task", dict(action="rework", taskId="source", submissionId="src"))
                        self.assertEqual(bool(getattr(middleware, "_finished_phase_receipt", "")), replaced == "t1")
                elif kind == "main_task_ready": self.assertEqual(plugin._completion_task.get(), "main")
                else:
                    self.assertEqual(plugin._planning_tasks.get(), frozenset({"main"}))
                    self.assertTrue(any("overview" in text and "验收标准" in text for text in texts))
                    self.assertTrue(any("domain Skills" in text and "Skill" in text for text in texts))
                    viewed = [item async for item in toolkit.call_tool(
                        ToolCallBlock(id="domain-rule", name="Skill", input=json.dumps({"skill": "domain-delivery"})), agent.state)]
                    self.assertTrue(any(domain_rule in getattr(block, "text", "")
                                        for item in viewed for block in item.content))
            finally:
                plugin._reset_public_task_io(ctx)
                for key, var in (("execution_task_token", plugin._execution_task), ("ack_scope_token", plugin._ack_scope), ("review_task_token", plugin._review_task), ("completion_task_token", plugin._completion_task), ("source_event_token", plugin._source_event), ("planning_tasks_token", plugin._planning_tasks), ("phase_retry_token", plugin._phase_retry)):
                    if key in ctx.extras: var.reset(ctx.extras[key])
        for kind in ("handoff", "task_assigned", "task_submitted", "main_task_ready"):
            asyncio.run(run(kind))

    def test_native_file_and_shell_defaults_are_task_scoped_and_restore_on_failure(self):
        from qwenpaw.config import context
        from qwenpaw.agents.tools.file_io import write_file
        from qwenpaw.agents.tools.shell import execute_shell_command

        root = core_source()
        spec = importlib.util.spec_from_file_location("public_io_plugin", HARNESS / "adapters/teamharness/plugin.py")
        plugin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(plugin)
        plugin.ASSET_DIR = root / "plugins/teamharness"

        async def run():
            with tempfile.TemporaryDirectory(prefix="own-task-io-fixture-") as temporary:
                base = Path(temporary)
                profile = base / "agent-profile"
                profile.mkdir()
                token = context.current_workspace_dir.set(profile)
                global_cwd = Path.cwd()
                async def begin(ctx, action, identity):
                    self.assertEqual(action, "begin")
                    task_root = base / "shared/tasks" / identity
                    output = task_root / "workspace"
                    output.mkdir(parents=True, exist_ok=True)
                    (task_root / "inputs").mkdir(exist_ok=True)
                    return {"task": {"id": identity, "mainTaskId": "main", "status": "in_progress", "assignedTo": "dev", "assignmentId": "d1"},
                            "taskDirectory": str(task_root), "outputDirectory": str(output), "scratchDirectory": str(output / ".scratch")}
                async def execute(identity, fail=False):
                    ctx = SimpleNamespace(extras={}, inject_context=lambda *args, **kwargs: None,
                                          agent=SimpleNamespace(toolkit=SimpleNamespace(get_tool_schemas=AsyncMock(
                                              return_value=[{"function": {"name": "teamharness__task"}}]))))
                    try:
                        await plugin._prepare_public_task_event(ctx, {"kind": "task_assigned", "task_id": identity, "main_task_id": "main", "delivery_id": "d1"})
                        output = base / "shared/tasks" / identity / "workspace"
                        self.assertEqual(context.get_current_workspace_dir(), profile)
                        self.assertEqual(context.get_tool_base_dir(), output.resolve())
                        self.assertEqual(context.get_all_project_dir_paths()[0], output.resolve())
                        await asyncio.sleep(0.01)
                        await write_file("result.py", identity)
                        self.assertEqual((output / "result.py").read_text(), identity)
                        middleware = plugin._sanitizer_factory(None, None)
                        current = {"task_id": identity, "status": "in_progress", "assigned_to": "dev", "notifyTxn": "d1"}
                        with patch.object(plugin, "_controller_json", return_value=current):
                            self.assertTrue(await middleware._allow_task_output_change("rm result.py", None))
                            self.assertFalse(await middleware._allow_task_output_change("rm /tmp/foreign.csv", None))
                        result = await execute_shell_command("pwd")
                        self.assertTrue(any(str(output.resolve()) in getattr(block, "text", "") for block in result.content))
                        if fail:
                            raise RuntimeError("own synthetic interruption")
                    finally:
                        plugin._reset_public_task_io(ctx)
                        for key, variable in [("ack_scope_token", plugin._ack_scope), ("execution_task_token", plugin._execution_task)]:
                            if key in ctx.extras:
                                variable.reset(ctx.extras[key])
                try:
                    with patch.object(plugin, "_prepare_task_context", side_effect=begin):
                        await asyncio.gather(execute("t1"), execute("t2"))
                        with self.assertRaisesRegex(RuntimeError, "own synthetic interruption"):
                            await execute("t1", fail=True)
                    self.assertEqual(context.get_tool_base_dir(), profile)
                    self.assertFalse((profile / "result.py").exists())
                    self.assertEqual(Path.cwd(), global_cwd)
                finally:
                    context.current_workspace_dir.reset(token)
        asyncio.run(run())


if __name__ == "__main__": unittest.main()
