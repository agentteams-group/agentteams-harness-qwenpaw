"""The public intake contract must reach the native model, not just a registry."""

from adapter_fixture import HARNESS, core_source

import asyncio
import importlib.util
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch


def available():
    try:
        return bool(importlib.util.find_spec("agentscope.agent"))
    except (ValueError, ModuleNotFoundError):
        return False


@unittest.skipUnless(available(), "native SDK required")
class NativeIntakePromptTest(unittest.TestCase):
    def build_agent(self, directory, role, files):
        from agentscope.agent import Agent
        from agentscope.formatter import OpenAIChatFormatter
        from agentscope.message import TextBlock
        from agentscope.model import ChatModelBase, ChatResponse
        from pydantic import BaseModel
        from qwenpaw.config.config import AgentProfileConfig
        from qwenpaw.runtime.builder import AgentBuilder
        from qwenpaw.runtime.prompt_contributors import build_default_prompt_manager

        spec = importlib.util.spec_from_file_location("native_intake_prompt", HARNESS / "adapters/teamharness/plugin.py")
        plugin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(plugin)

        class Parameters(BaseModel): pass
        class Model(ChatModelBase):
            def __init__(self):
                super().__init__(None, "intake-test", Parameters(), stream=False)
                self.formatter = OpenAIChatFormatter()
                self.seen = []
            async def __call__(self, *args, **kwargs):
                self.seen.append(json.dumps([args, kwargs], default=str))
                return ChatResponse(content=[TextBlock(text="Understood")], is_last=True)

        ctx = SimpleNamespace(workspace_dir=Path(directory), agent_id="fixture", extras={},
            workspace=SimpleNamespace(plugins=SimpleNamespace(prompt_manager=build_default_prompt_manager())))
        builder = AgentBuilder()
        builder._build_env_context = lambda *_: ""
        builder._get_driver_prompt_hints = lambda *_: []
        host_prompt = builder.build_prompt(ctx, AgentProfileConfig(id="fixture", name=role, system_prompt_files=files))
        model = Model()
        agent = Agent(role, host_prompt, model,
            middlewares=[plugin._sanitizer_factory(None, None)])
        return agent, model, host_prompt

    def test_shared_intake_contract_reaches_actual_model_with_sdk_prompt_builder(self):
        from agentscope.message import Msg, TextBlock

        root = core_source()
        async def run(directory):
            manager_prompt = root / "plugins/teamharness/prompts/manager/AGENTS.md"
            Path(directory, "MANAGER.md").write_text(manager_prompt.read_text(encoding="utf-8"), encoding="utf-8")
            agent, model, _ = self.build_agent(directory, "Manager", ["MANAGER.md"])
            await agent.reply(Msg(name="Human", role="user", content=[TextBlock(text="Please answer normally.")]))
            await agent.reply(Msg(name="Human", role="user", content=[TextBlock(text="Another ordinary question.")]))
            self.assertEqual(len(model.seen), 2)
            for request in model.seen:
                self.assertEqual(request.count("Each distinct input that independently requests work needs its own creation"), 1)
                self.assertIn("relatedInputIds", request)
                self.assertIn("Use the common Task create action for managed Team work", request)
                self.assertIn("management tools for AgentTeams administration", request)
                self.assertIn("registered Teams can take it. Resolve an unavailable roster first.", request)
                self.assertIn("match the requested outcome against the", request)
                self.assertIn("The Leader chooses the plan and assignees.", request)
                self.assertNotIn("Delegate using", request)
                self.assertNotIn("GOAL AND ACCEPTANCE", request)

        with TemporaryDirectory() as directory, patch.dict(os.environ, {
            "AGENTTEAMS_AGENT_ROLE": "manager", "AGENTTEAMS_CONTROLLER_URL": "http://controller:8090",
        }):
            asyncio.run(run(directory))

    def test_legacy_role_files_supply_one_policy_pair_to_the_model(self):
        from agentscope.message import Msg, TextBlock
        from qwenpaw_worker.prompt_policies import (
            PRIVATE_CLEANUP_PROMPT_POLICY,
            SESSION_FILE_PROMPT_POLICY,
        )

        async def run(directory):
            pair = SESSION_FILE_PROMPT_POLICY + "\n\n" + PRIVATE_CLEANUP_PROMPT_POLICY
            files = {"AGENTS.md": "Agent preferences.\n\n" + pair,
                     "SOUL.md": "Personal preferences.\n\n" + pair, "TEAMS.md": "Registered roster."}
            for name, content in files.items():
                Path(directory, name).write_text(content, encoding="utf-8")
            agent, model, host = self.build_agent(directory, "Worker", list(files))
            self.assertEqual(host.count(pair), 2)
            await agent.reply(Msg(name="Human", role="user", content=[TextBlock(text="Hello")]))
            self.assertEqual(len(model.seen), 1)
            for text in ("Agent preferences.", "Personal preferences.", "Registered roster.",
                         SESSION_FILE_PROMPT_POLICY.splitlines()[0], PRIVATE_CLEANUP_PROMPT_POLICY.splitlines()[0]):
                self.assertEqual(model.seen[0].count(text), 1, text)
            for name, content in files.items():
                self.assertEqual(Path(directory, name).read_text(encoding="utf-8"), content)

        with TemporaryDirectory() as directory, patch.dict(os.environ, {"AGENTTEAMS_AGENT_ROLE": "worker"}):
            asyncio.run(run(directory))

    def test_native_model_call_records_metadata_and_forwards_inputs_unchanged(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        try:
            from opentelemetry.sdk.trace import TracerProvider
        except ImportError:
            self.skipTest("optional tracing SDK required")
        root = core_source()
        spec = importlib.util.spec_from_file_location("native_intake_metadata", HARNESS / "adapters/teamharness/plugin.py")
        plugin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(plugin)

        async def run():
            contract = plugin._team_prompt(None)
            hidden = "synthetic private content must not be exported"
            source = {"inputId": "input-synthetic", "eventId": "$synthetic"}
            messages = [SimpleNamespace(role="system", content=[{"text": contract}]),
                        SimpleNamespace(role="user", content=[{"text": "[Message $synthetic]\ninput-synthetic\n" + hidden}])]
            arguments = {"messages": messages, "tools": [], "tool_choice": "auto"}
            result = object()
            forward = AsyncMock(return_value=result)
            middleware = plugin._sanitizer_factory(None, None)
            provider = TracerProvider()
            token = plugin._creation_sources.set([source])
            try:
                with provider.get_tracer("intake-test").start_as_current_span("native-turn") as span:
                    self.assertIs(await middleware.on_model_call(None, arguments, forward), result)
                    encoded = span.attributes["agentteams.task.intake_checks"]
                    check = json.loads(encoded)[0]
                    self.assertTrue(check["currentSystemContractPresent"])
                    self.assertEqual(check["systemMessages"], 1)
                    self.assertEqual(check["providedInputs"], check["userSourceMarkers"])
                    self.assertEqual(check["providedInputs"], check["visibleInputReferences"])
                    self.assertNotIn(hidden, encoded)
                    self.assertNotIn("$synthetic", encoded)
                    self.assertEqual(list(span.attributes["agentteams.input.event_ids"]), ["$synthetic"])
                    # A registered input without its actual model marker/ref
                    # must not be claimed as admitted by this model call.
                    extra = plugin._creation_sources.set([source, {"inputId": "input-absent", "eventId": "$absent"}])
                    try:
                        await middleware.on_model_call(None, arguments, forward)
                        self.assertEqual(list(span.attributes["agentteams.input.event_ids"]), ["$synthetic"])
                    finally:
                        plugin._creation_sources.reset(extra)
                self.assertEqual(forward.await_count, 2)
                forward.assert_awaited_with(**arguments)
            finally:
                plugin._creation_sources.reset(token)
                provider.shutdown()

        with patch.dict(os.environ, {"AGENTTEAMS_AGENT_ROLE": "manager", "AGENTTEAMS_CONTROLLER_URL": "http://controller:8090", "AGENTTEAMS_OTEL_ENABLED": "true"}):
            asyncio.run(run())
