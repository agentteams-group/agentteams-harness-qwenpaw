"""Leader DMs admit L1 and Team-scoped humans from the scoped Human registry."""

from adapter_fixture import HARNESS

import asyncio
import importlib.util
import urllib.error
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

SOURCE = HARNESS / "adapters/teamharness/plugin.py"


def load_plugin(name="leader_dm_plugin"):
    spec = importlib.util.spec_from_file_location(name, SOURCE)
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    return plugin


def leader_team(**overrides):
    team = {"name": "own-team", "teamName": "Own Team", "admin": None, "humanMembers": []}
    team.update(overrides)
    return team


def registry_human(name, user_id, *, level=2, teams=()):
    return {"name": name, "matrixUserID": user_id, "permissionLevel": level,
            "accessibleTeams": list(teams)}


def forbidden():
    return urllib.error.HTTPError(
        "http://controller/api/v1/humans", 403, "Forbidden", {}, None)


# --- scoped Human id resolution -------------------------------------------------

@pytest.mark.parametrize("accessible", [["other-team"], []])
def test_leader_dm_admits_level1_human_outside_team_scope(monkeypatch, accessible):
    plugin = load_plugin("leader_dm_l1_plugin")
    humans = [registry_human("root", "@root:test", level=1, teams=accessible)]
    monkeypatch.setattr(plugin, "_controller_json", lambda path: {"humans": humans})
    assert "@root:test" in plugin._leader_dm_human_ids(leader_team(), "@leader:test")


@pytest.mark.parametrize("accessible", ["own-team", "Own Team"])
def test_leader_dm_admits_team_scoped_human_by_resource_or_display_name(monkeypatch, accessible):
    plugin = load_plugin("leader_dm_scope_plugin")
    humans = [registry_human("alice", "@alice:test", level=2, teams=[accessible])]
    monkeypatch.setattr(plugin, "_controller_json", lambda path: {"humans": humans})
    assert plugin._leader_dm_human_ids(leader_team(), "@leader:test") == {"@alice:test"}


@pytest.mark.parametrize("level,accessible", [(2, []), (3, ["other-team"]), (2, ["other-team"])])
def test_leader_dm_rejects_human_scoped_only_to_another_team(monkeypatch, level, accessible):
    plugin = load_plugin("leader_dm_other_team_plugin")
    humans = [registry_human("bob", "@bob:test", level=level, teams=accessible)]
    monkeypatch.setattr(plugin, "_controller_json", lambda path: {"humans": humans})
    assert plugin._leader_dm_human_ids(leader_team(), "@leader:test") == set()


def test_leader_dm_admits_declared_admin_and_human_members_without_registry(monkeypatch):
    plugin = load_plugin("leader_dm_roster_plugin")
    team = leader_team(admin={"name": "root"}, humanMembers=[
        {"name": "alice", "matrixUserId": "@alice:elsewhere"},
        {"name": "carol", "matrixUserID": "@carol:test"},
        {"name": "bob", "role": "coordinator"}])

    def read(path):
        raise forbidden()

    monkeypatch.setattr(plugin, "_controller_json", read)
    assert plugin._leader_dm_human_ids(team, "@leader:test") == {
        "@root:test", "@alice:elsewhere", "@carol:test", "@bob:test"}


# --- registry failure falls back to the Team-declared roster --------------------

@pytest.mark.parametrize("error", [
    forbidden(),
    OSError("registry unreachable"),
    TimeoutError("registry timed out"),
    ValueError("malformed registry payload"),
])
def test_leader_dm_falls_back_to_declared_roster_when_registry_unavailable(monkeypatch, error):
    plugin = load_plugin("leader_dm_fallback_plugin")
    team = leader_team(admin={"name": "root", "matrixUserID": "@root:test"},
                       humanMembers=[{"name": "alice", "matrixUserId": "@alice:test"}])

    def read(path):
        if path == "teams/own-team":
            return team
        raise error

    monkeypatch.setattr(plugin, "_controller_json", read)
    ids = plugin._leader_dm_human_ids(team, "@leader:test")
    assert ids == {"@root:test", "@alice:test"}
    assert "@l1:test" not in ids


# --- real request-setup entry: admitted Leader DMs reach the model ---------------

def run_leader_dm(monkeypatch, sender, *, team, humans=None, registry_error=None):
    plugin = load_plugin("leader_dm_intake_plugin")
    monkeypatch.setenv("AGENTTEAMS_AGENT_ROLE", "leader")
    monkeypatch.setenv("AGENTTEAMS_TEAM_NAME", "own-team")
    monkeypatch.delenv("TEAMHARNESS_RUNTIME_CONFIG", raising=False)
    monkeypatch.delenv("AGENTTEAMS_CONTROLLER_URL", raising=False)

    def read(path):
        if path == "teams/own-team":
            return team
        if path == "humans":
            if registry_error is not None:
                raise registry_error
            return {"humans": humans or []}
        raise AssertionError("unexpected Controller read: " + path)

    monkeypatch.setattr(plugin, "_controller_json", read)
    monkeypatch.setattr(plugin, "_prepare_delivery_context", AsyncMock())
    monkeypatch.setattr(plugin, "_prepare_manager_roster", AsyncMock())
    monkeypatch.setattr(plugin, "_load_phase_skill", lambda *args: None)

    names = ["read_file", "teamharness__task", "teamharness__taskflow",
             "teamharness__projectflow", "teamharness__filesync"]

    async def schemas():
        return [{"function": {"name": name}} for name in names]

    async def remove(name):
        names.remove(name)

    toolkit = SimpleNamespace(get_tool_schemas=schemas, remove_tool=remove)
    injected = []
    meta = {"event_id": "$request", "sender_id": sender, "room_id": "!dm:test",
            "agent_matrix_user_id": "@leader:test"}
    ctx = SimpleNamespace(
        request=SimpleNamespace(channel_meta=meta),
        agent=SimpleNamespace(toolkit=toolkit,
                              react_config=SimpleNamespace(max_iters=100)),
        extras={},
        inject_context=lambda text, **kwargs: injected.append(text),
    )

    async def run():
        try:
            result = await plugin._manager_report_context(ctx)
            return result, plugin._requester_route.get()
        finally:
            for key, variable in [
                ("creation_sources_token", plugin._creation_sources),
                ("source_event_token", plugin._source_event),
                ("requester_route_token", plugin._requester_route),
                ("native_actor_token", plugin._native_actor),
                ("handled_refresh_input_token", plugin._handled_refresh_input),
            ]:
                token = ctx.extras.pop(key, None)
                if token is not None:
                    variable.reset(token)

    result, route = asyncio.run(run())
    return plugin, ctx, names, injected, result, route


@pytest.mark.parametrize("sender,humans,admitted", [
    ("@root:test", [registry_human("root", "@root:test", level=1, teams=["elsewhere"])], True),
    ("@alice:test", [registry_human("alice", "@alice:test", level=2, teams=["own-team"])], True),
    ("@alice:test", [registry_human("alice", "@alice:test", level=2, teams=["Own Team"])], True),
    ("@bob:test", [registry_human("bob", "@bob:test", level=2, teams=["other-team"])], False),
    ("@bob:test", [], False),
])
def test_leader_dm_request_setup_admits_scoped_humans_before_the_model(
        monkeypatch, sender, humans, admitted):
    _, ctx, names, injected, result, route = run_leader_dm(
        monkeypatch, sender, team=leader_team(), humans=humans)
    # True is the short-circuit that skips the model; an admitted Leader DM
    # returns False and keeps the normal leader turn/toolkit.
    assert result is (not admitted)
    if admitted:
        assert route == {"channel": "matrix", "target_session": "!dm:test",
                         "target_user": sender}
        # Human DM admission does not trigger the Agent-update short circuit
        # or the acceptance tool restrictions; the model sees the normal
        # Leader surface minus the removed legacy coordination tools.
        assert names == ["read_file", "teamharness__task"]
        assert any("Management tools" not in text and "Agent update" not in text
                   for text in injected)
    else:
        assert route is None
        assert names == ["read_file", "teamharness__task", "teamharness__taskflow",
                         "teamharness__projectflow", "teamharness__filesync"]


@pytest.mark.parametrize("error", [forbidden(), OSError("registry unreachable")])
def test_leader_dm_request_setup_falls_back_to_team_roster_on_registry_failure(
        monkeypatch, error):
    team = leader_team(admin={"name": "root", "matrixUserID": "@root:test"},
                       humanMembers=[{"name": "alice", "matrixUserId": "@alice:test"}])
    # Declared admin and humanMembers stay admitted without the registry.
    for sender in ("@root:test", "@alice:test"):
        _, _, names, _, result, route = run_leader_dm(
            monkeypatch, sender, team=team, registry_error=error)
        assert result is False
        assert route["target_user"] == sender
        assert names == ["read_file", "teamharness__task"]
    # An L1 human that only the scoped registry could authorize is not
    # admitted when that read fails: the turn is still skipped safely.
    _, _, names, _, result, route = run_leader_dm(
        monkeypatch, "@l1:test", team=team, registry_error=error)
    assert result is True
    assert route is None
    assert names == ["read_file", "teamharness__task", "teamharness__taskflow",
                     "teamharness__projectflow", "teamharness__filesync"]
