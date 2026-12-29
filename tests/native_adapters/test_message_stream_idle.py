"""Exercise the native Matrix iterator without a running QwenPaw installation."""
import asyncio
from importlib.util import module_from_spec, spec_from_file_location
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from adapter_fixture import HARNESS, core_source


def test_message_stream_idle(monkeypatch):
    monkeypatch.syspath_prepend(str(core_source() / "shared/lib"))
    spec = spec_from_file_location("idle_test", HARNESS / "adapters/matrix/agentteams_matrix/message_execution.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("QWENPAW_STREAM_ITEM_TIMEOUT_S", "0.05")

    async def exercise():
        tracker = SimpleNamespace()
        channel = SimpleNamespace(_workspace=SimpleNamespace(task_tracker=tracker))
        messages = module.MessageExecution(channel, Mock())
        turn = {"identity": {"event_key": "event"}, "lock": asyncio.Lock()}
        messages.turns["event"] = turn
        closed = asyncio.Event()

        async def stalled():
            try:
                yield "partial"
                await asyncio.Event().wait()
            finally:
                closed.set()

        stream = messages.stream(turn, stalled())
        assert await anext(stream) == "partial"
        with pytest.raises(TimeoutError, match="idle"):
            await asyncio.wait_for(anext(stream), 1)
        assert closed.is_set()
        assert "event" not in messages.turns
        messages.matrix.message_cancel.assert_not_called()

        async def active():
            async with turn["lock"]:
                await asyncio.sleep(0.12)
            yield "tool result"
            yield "done"

        messages.turns["event"] = turn
        assert [item async for item in messages.stream(turn, active())] == ["tool result", "done"]
        assert not messages.turns

    asyncio.run(exercise())
