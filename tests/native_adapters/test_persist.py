"""Exercise the QwenPaw preparation hook with a controlled Task tool."""
import asyncio
import importlib.util
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from adapter_fixture import HARNESS, core_source


@pytest.fixture
def plugin(monkeypatch):
    monkeypatch.setenv("AGENTTEAMS_OTEL_ENABLED", "false")
    spec = importlib.util.spec_from_file_location("persist_plugin", HARNESS / "adapters/teamharness/plugin.py")
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    plugin.ASSET_DIR = core_source() / "plugins/teamharness"
    return plugin


def test_persist_needs_current_admin_input_and_matching_task_room(plugin):
    request = SimpleNamespace(channel_meta={"room_id": "!room:test"})
    with patch.object(plugin, "_controller_json", return_value={"taskId": "main"}) as lookup:
        assert not asyncio.run(plugin._persist_room_allowed(request, "main"))
        lookup.assert_not_called()
        token = plugin._creation_sources.set([{"roomId": "!room:test"}])
        try:
            assert asyncio.run(plugin._persist_room_allowed(request, "main"))
            assert not asyncio.run(plugin._persist_room_allowed(request, "other"))
            request.channel_meta["teamharness_coordination"] = {"kind": "task_persist"}
            assert not asyncio.run(plugin._persist_room_allowed(request, "main"))
        finally:
            plugin._creation_sources.reset(token)


def test_persist_prepares_existing_main_and_rejects_superseded_watch(plugin):
    toolkit = SimpleNamespace(get_tool_schemas=AsyncMock(return_value=[
        {"function": {"name": name}} for name in ("teamharness__task", "github__read")]),
        remove_tool=AsyncMock())
    ctx = SimpleNamespace(agent=SimpleNamespace(toolkit=toolkit), extras={}, inject_context=Mock())
    event = {"kind": "task_persist", "main_task_id": "main", "delivery_id": "wake"}
    task = {"kind": "main", "id": "main", "status": "in_progress", "persist": {"delivery": "wake", "generation": "current", "goal": "等待验收"}}
    # Mock only the Controller lookup. Exercise the real role-specific Skill.
    with patch.object(plugin._native_module().task_cli, "run", return_value={"task": task}) as read, \
            patch.dict("os.environ", AGENTTEAMS_AGENT_ROLE="leader"):
        asyncio.run(plugin._prepare_public_task_event(ctx, event))
        read.assert_called_once_with({"action": "get", "taskId": "main"})
        assert any("## Plan as Leader" in call.args[0] for call in ctx.inject_context.call_args_list)
        assert ctx.extras["persistTurn"] == {"taskId": "main", "generation": "current"}
        toolkit.remove_tool.assert_not_called()
        assert "existing Task" in ctx.inject_context.call_args_list[0].args[0]
        task.pop("persist")
        with pytest.raises(ValueError, match="superseded"):
            asyncio.run(plugin._prepare_public_task_event(ctx, event))
