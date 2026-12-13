import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "adapters/matrix/agentteams_matrix"))
import group_controls
from group_matrix import GroupRun


@pytest.mark.parametrize("write_attempted", [False, True])
def test_group_completion_requeues_only_supplements_not_attempted(monkeypatch, write_attempted):
    async def check():
        control = {"key": "supplement", "action": "steer", "event_id": "$B"}
        group = Mock(scope={"room": "!team:test"})
        group.poll.return_value = [control]
        monkeypatch.setattr(GroupRun, "start", Mock(return_value=group))
        persist = AsyncMock(side_effect=OSError("session write failed"))
        monkeypatch.setattr(group_controls, "persist_supplement", persist)
        identity = {"event_key": "A"}
        messages = SimpleNamespace(turns={"A": {}}, matrix=Mock())
        channel = SimpleNamespace(_group_runs={}, _task_execution=SimpleNamespace(messages=messages))
        payload = {"meta": {"room_id": "!team:test", "sender_id": "@human:test", "message_execution": identity}}

        async def native():
            while not channel._group_runs["A"][1]:
                await asyncio.sleep(0)
            if write_attempted:
                with pytest.raises(OSError, match="session write failed"):
                    await group_controls.before_reasoning(channel, identity, None, None)
            yield "original result"

        async def finish():
            return [result async for result in group_controls.stream(channel, payload, native(), "A")]

        assert await asyncio.wait_for(finish(), 3) == ["original result"]
        group.settle.assert_called_once_with(control, "rejected", "run_ended" if write_attempted else "run_ending")
        group.close.assert_called_once_with("completed")

    asyncio.run(check())


@pytest.mark.parametrize("path", [None, "/cache/photo.png"])
def test_group_media_precedes_native_steer_and_receipt(monkeypatch, path):
    async def check():
        control = {"action": "steer", "event_id": "$photo", "key": "media", "body": "inspect this",
                   "kind": "image", "mxc_url": "mxc://server/photo", "filename": "photo.png"}
        group = Mock(scope={"room": "!room:test"})
        channel = SimpleNamespace(_group_runs={"A": (group, [control])},
                                  _download_mxc=AsyncMock(return_value=path))
        persist = AsyncMock()
        monkeypatch.setattr(group_controls, "persist_supplement", persist)
        await group_controls.before_reasoning(channel, {"event_key": "A"}, None, None)
        if path:
            assert path in persist.await_args.args[-1]["body"]
            assert "inspect this" in persist.await_args.args[-1]["body"]
            group.settle.assert_called_once_with(control, "accepted")
        else:
            persist.assert_not_awaited()
            assert "native_attempted" not in control
            group.settle.assert_called_once_with(control, "rejected", "run_ending")

    asyncio.run(check())
