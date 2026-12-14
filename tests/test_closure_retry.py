import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

path = Path(__file__).resolve().parents[1] / "adapters/teamharness/plugin.py"
spec = importlib.util.spec_from_file_location("closure_plugin", path)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)


def test_current_turn_creation_hint():
    sources = [{"eventId": "$a", "inputId": "one", "userId": "@human:test"}]
    hint = plugin._creation_hint(sources)
    assert "Omit inputId and relatedInputIds" in hint and "one" not in hint
    sources.append({"eventId": "$b", "inputId": "two"})
    hint = plugin._creation_hint(sources)
    assert "one" in hint and "two" in hint and "@human:test" not in hint


@pytest.mark.asyncio
@pytest.mark.parametrize("closure,answer,settled,retry", [
    (True, " NO_REPLY\n", False, True), (True, "", False, True),
    (True, "NO_REPLY", True, False), (False, "NO_REPLY", False, False),
    (True, "report", False, False), (True, "tool_call", False, False),
])
async def test_silent_closure_retries_the_exact_delivery(monkeypatch, closure, answer, settled, retry):
    from agentscope.message import Msg, TextBlock, ToolCallBlock

    hooks = {}
    phase = SimpleNamespace(notify=AsyncMock(), retryable_error=lambda _: False)
    monkeypatch.setattr(plugin, "_phase_module", lambda: phase)
    plugin._register_coordination_hook(SimpleNamespace(register_runtime_hook=lambda hook: hooks.setdefault(hook.name, hook)))

    async def reasoning():
        block = (ToolCallBlock(id="id", name="task", input="{}") if answer == "tool_call"
                 else TextBlock(text=answer))
        yield Msg(name="Leader", role="assistant", content=[block])

    state = {"id": "a" * 32, "native_id": "$original", "closure": closure}
    ctx = SimpleNamespace(extras={"phase_retry_token": plugin._phase_retry.set(state)})
    middleware = plugin._sanitizer_factory(ctx, None)
    async for _ in middleware.on_reasoning(SimpleNamespace(), {}, reasoning):
        pass
    if settled:
        from agentscope.tool import ToolResponse
        ctx.extras["completion_task_token"] = plugin._completion_task.set("main")
        receipt = {"task": {"id": "main", "status": "completed", "completionId": "done"},
                   "notification": {"status": "queued", "recipient": "manager", "eventId": "final"}}
        middleware._inject_task_receipt(ToolResponse(state="success", content=[TextBlock(text=json.dumps(receipt))]),
                                        "task", {"action": "complete", "taskId": "main", "report": "done"})
        assert state["settled"]
    await hooks["teamharness_coordination_exit"].run(ctx)
    await asyncio.gather(*plugin._phase_jobs)
    if retry:
        phase.notify.assert_awaited_once_with("a" * 32, "$original", "retry")
    else:
        phase.notify.assert_not_awaited()
