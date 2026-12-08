import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch

from adapter_fixture import HARNESS


class NativeWorkspacePromptTest(TestCase):
    def test_native_session_uses_the_current_prompt_and_preserves_builtin_context(self):
        from agentscope.agent import Agent
        from agentscope.credential import OpenAICredential
        from agentscope.message import Msg, TextBlock
        from agentscope.middleware import TracingMiddleware
        from agentscope.model import OpenAIChatModel
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        self.addCleanup(provider.shutdown)

        spec = importlib.util.spec_from_file_location("native_workspace_plugin", HARNESS / "adapters/teamharness/plugin.py")
        plugin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(plugin)
        owner = self

        class Endpoint(BaseHTTPRequestHandler):
            requests = []
            content = ""

            def log_message(self, *_):
                pass

            def send_json(self, values):
                result = json.dumps(values).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(result)))
                self.end_headers()
                self.wfile.write(result)

            def do_GET(self):
                owner.assertEqual(self.path, "/api/v1/workers/fixture/prompt")
                owner.assertEqual(self.headers["Authorization"], "Bearer fixture-controller-token")
                self.send_json({"content": type(self).content, "etag": '"fixture"'})

            def do_POST(self):
                type(self).requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_json({"id": "fixture", "object": "chat.completion", "created": 1, "model": "fixture",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})

        with TemporaryDirectory() as temp, ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
            Thread(target=server.serve_forever, daemon=True).start()
            endpoint = f"http://127.0.0.1:{server.server_port}"
            runtime = Path(temp) / "runtime.yaml"
            runtime.write_text("member: {name: fixture, role: worker}\n"
                               "desired: {promptSource: workspace-v1, inlineConfig: {agents: stale-inline-fixture}}\n")

            async def run():
                model = OpenAIChatModel(OpenAICredential(api_key="fixture-model", base_url=endpoint + "/v1"),
                                        "fixture", stream=False)
                agent = Agent("Worker", "Builtin workspace context", model,
                              middlewares=[TracingMiddleware(), plugin._sanitizer_factory(None, None)])
                session = agent.state.session_id
                for revision in ("first-private-revision", "second-private-revision", ""):
                    Endpoint.content = revision
                    await agent.reply(Msg(name="Human", role="user", content=[TextBlock(text="Reply normally.")]))
                    request = json.dumps(Endpoint.requests[-1], ensure_ascii=False)
                    self.assertEqual(request.count("Builtin workspace context"), 1)
                    self.assertEqual(request.count("-private-revision"), int(bool(revision)))
                    if revision:
                        self.assertIn(revision, request)
                    self.assertNotIn("stale-inline-fixture", request)
                    self.assertNotIn("-private-revision", agent.state.model_dump_json())
                    self.assertEqual(agent.state.session_id, session)
                self.assertEqual(len(Endpoint.requests), 3)

            try:
                with patch("opentelemetry.trace.get_tracer_provider", return_value=provider), \
                        patch.dict(os.environ, {"TEAMHARNESS_RUNTIME_CONFIG": str(runtime),
                                            "AGENTTEAMS_AGENT_ROLE": "worker",
                                            "AGENTTEAMS_CONTROLLER_URL": endpoint,
                                            "AGENTTEAMS_WORKER_CR_NAME": "fixture",
                                            "AGENTTEAMS_AUTH_TOKEN": "fixture-controller-token"}):
                    asyncio.run(run())
            finally:
                server.shutdown()
        spans = [span for span in exporter.get_finished_spans() if span.attributes.get("gen_ai.operation.name") == "chat"]
        self.assertEqual(len(spans), 3)
        for span in spans:
            self.assertNotIn("-private-revision", str(span.attributes))
