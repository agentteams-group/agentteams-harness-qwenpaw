"""QwenPaw 2 public plugin API contract tests for TeamHarness."""

from adapter_fixture import HARNESS, core_source


import asyncio
import importlib.util
from pathlib import Path
import sys
import types

import pytest


ROOT = core_source()
PLUGIN_PATH = HARNESS / "adapters/teamharness/plugin.py"


def load_plugin():
    spec = importlib.util.spec_from_file_location(
        "teamharness_qwenpaw_plugin_test",
        PLUGIN_PATH,
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_leader_delegation_links_the_current_room_input(monkeypatch):
    module = load_plugin()
    monkeypatch.setitem(sys.modules, "agentscope.middleware", types.SimpleNamespace(MiddlewareBase=object))
    meta = {"leader_intake": True, "room_id": "!team:test", "event_id": "$source"}
    ctx = types.SimpleNamespace(request=types.SimpleNamespace(channel_meta=meta), extras={})
    middleware = module._sanitizer_factory(ctx, None)

    async def send(room):
        call = types.SimpleNamespace(name="teamharness__message", input={"target": "room:" + room})

        async def handler(**kwargs):
            yield types.SimpleNamespace(state="success", content=[], arguments=kwargs["tool_call"].input)

        return [item.arguments async for item in middleware.on_acting(None, {"tool_call": call}, handler)][0]

    assert asyncio.run(send("!team:test"))["replyToEventId"] == "$source"
    assert "replyToEventId" not in asyncio.run(send("!other:test"))
    meta["leader_intake"] = False
    assert "replyToEventId" not in asyncio.run(send("!team:test"))


class FakeApi:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def call(*args, **kwargs):
            self.calls.append((name, args, kwargs))

        return call


def test_register_uses_qwenpaw_2_public_extension_points(monkeypatch):
    module = load_plugin()
    class Router:
        def get(self, _path):
            return lambda function: function

        def post(self, _path):
            return lambda function: function

    monkeypatch.setitem(
        sys.modules,
        "fastapi",
        types.SimpleNamespace(APIRouter=Router),
    )
    monkeypatch.setattr(
        module,
        "_register_trace_hooks",
        lambda api: api.calls.append(("trace", (), {})),
    )
    monkeypatch.setattr(module, "_register_coordination_hook",
                        lambda api: api.calls.append(("coordination", (), {})))
    api = FakeApi()
    module.plugin.register(api)
    names = [call[0] for call in api.calls]
    assert names == [
        "register_skill_provider",
        "register_middleware",
        "trace",
        "coordination",
        "register_http_router",
    ]


def test_sanitizer_redacts_tool_output(monkeypatch):
    module = load_plugin()
    monkeypatch.setenv("AGENTTEAMS_OUTPUT_SANITIZE_KEYWORDS", "secret-value")
    value = {"content": [{"text": "token=secret-value"}]}
    module._sanitize(value)
    assert value["content"][0]["text"] == "token=[REDACTED]"


def test_sanitizer_accepts_qwenpaw_2_middleware_keywords(monkeypatch):
    module = load_plugin()
    middleware_module = types.ModuleType("agentscope.middleware")
    middleware_module.MiddlewareBase = object
    agentscope_module = types.ModuleType("agentscope")
    agentscope_module.middleware = middleware_module
    monkeypatch.setitem(sys.modules, "agentscope", agentscope_module)
    monkeypatch.setitem(sys.modules, "agentscope.middleware", middleware_module)
    middleware = module._sanitizer_factory(None, None)

    async def next_handler(**_kwargs):
        yield {"text": "ok"}

    async def collect():
        return [
            item
            async for item in middleware.on_acting(
                agent=object(),
                input_kwargs={"tool_call": object()},
                next_handler=next_handler,
            )
        ]

    assert asyncio.run(collect()) == [{"text": "ok"}]


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize("state", ["success", "error"])
def test_native_task_run_binding_stays_out_of_model_history(monkeypatch, as_json, state):
    import json

    module = load_plugin()
    monkeypatch.setitem(sys.modules, "agentscope.middleware", types.SimpleNamespace(MiddlewareBase=object))
    ctx = types.SimpleNamespace(
        extras={}, request=types.SimpleNamespace(channel_meta={"org.agentteams.run_id": "trusted-run"}),
    )
    middleware = module._sanitizer_factory(ctx, None)
    public_args = {"action": "plan", "taskId": "task-1", "overview": "Plan"}
    incoming = {**public_args, "_nativeRunId": "model-run", "_nativeSource": {"eventId": "$model"}}
    call = types.SimpleNamespace(
        name="teamharness__task", input=json.dumps(incoming) if as_json else incoming,
    )

    def decode(value):
        return json.loads(value) if as_json else value

    async def execute(tool_call):
        assert decode(tool_call.input) == {**public_args, "_nativeRunId": "trusted-run"}
        assert decode(call.input) == public_args
        yield types.SimpleNamespace(state=state, content=[{"type": "text", "text": '{"ok":false}'}])

    async def run():
        async for _ in middleware.on_acting(None, {"tool_call": call}, execute):
            assert decode(call.input) == public_args

    asyncio.run(run())
    assert decode(call.input) == public_args


@pytest.mark.parametrize("name", ["teamharness__taskflow", "mcp__teamharness__taskflow"])
def test_cached_retired_tool_never_executes(monkeypatch, name):
    module = load_plugin()
    monkeypatch.setitem(sys.modules, "agentscope.middleware", types.SimpleNamespace(MiddlewareBase=object))
    monkeypatch.setitem(sys.modules, "agentscope.tool", types.SimpleNamespace(ToolResponse=types.SimpleNamespace))
    middleware = module._sanitizer_factory(None, None)
    async def run():
        call = types.SimpleNamespace(name=name, input={})
        return [r async for r in middleware.on_acting(None, {"tool_call": call}, pytest.fail)]
    [result] = asyncio.run(run())
    assert result.state == "error"
    assert not middleware._finished_phase_receipt



def test_api_approval_projection_tracks_the_real_resolution(monkeypatch):
    module = load_plugin()
    async def run():
        future = asyncio.get_running_loop().create_future()
        pending = types.SimpleNamespace(request_id="r1", session_id="coordination-task:t:d", future=future,
            tool_name="Bash", extra={"tool_call": {"input": {"command": "echo probe"}}},
            severity="HIGH", result_summary="Review the command", created_at=1, timeout_seconds=300)
        async def get_pending(agent_id):
            assert agent_id == "default"
            return [pending] if not future.done() else []
        service = types.SimpleNamespace(get_all_pending_by_agent=get_pending)
        monkeypatch.setitem(sys.modules, "qwenpaw.app.approvals", types.SimpleNamespace(get_approval_service=lambda: service))
        first = await module._coordination_approvals()
        assert first[0]["status"] == "pending" and first[0]["expires_at"] == 301000
        future.set_result("approved")
        await asyncio.sleep(0)
        assert (await module._coordination_approvals())[0]["status"] == "approved"
    asyncio.run(run())


@pytest.mark.parametrize("command,executed", [
    ('wc -l report.md && rm -rf "$TMPDIR/check"', False),
    ('CLEAN=$(mktemp -d); python test.py; rm -rf "$CLEAN"', False),
    ('rm -rf "$TMPDIR/check"', True),
    ("export QWENPAW_SESSION_ID='matrix:!room:test' && rm -rf \"$TMPDIR/check\"", True),
    ('rm -rf /shared/other-task', True),
    ('python test.py', True),
])
def test_private_cleanup_preflight_never_executes_ambiguous_scripts(monkeypatch, command, executed):
    module = load_plugin()
    monkeypatch.setitem(sys.modules, "agentscope.middleware", types.SimpleNamespace(MiddlewareBase=object))
    monkeypatch.setitem(sys.modules, "agentscope.tool", types.SimpleNamespace(ToolResponse=lambda **kwargs: kwargs))
    calls = []
    async def handler(**kwargs):
        calls.append(kwargs)
        yield {"state": "success"}
    async def run():
        middleware = module._sanitizer_factory(None, None)
        return [event async for event in middleware.on_acting(None, {"tool_call": types.SimpleNamespace(name="execute_shell_command", input={"command": command})}, handler)]
    result = asyncio.run(run())
    assert bool(calls) is executed
    if not executed:
        assert result[0]["state"] == "error"
        assert "No command was executed" in result[0]["content"][0]["text"]


def test_compound_scratch_cleanup_is_rejected_before_requesting_approval(monkeypatch):
    module = load_plugin()
    monkeypatch.setitem(sys.modules, "agentscope.middleware", types.SimpleNamespace(MiddlewareBase=object))
    monkeypatch.setitem(sys.modules, "agentscope.permission", types.SimpleNamespace(
        PermissionBehavior=types.SimpleNamespace(DENY="deny"), PermissionDecision=lambda **kw: kw))
    async def approval(**kwargs):
        raise AssertionError("unnecessary approval was requested")
    async def run():
        middleware = module._sanitizer_factory(None, None)
        return await middleware.on_check_permission(None, {
            "tool_call": types.SimpleNamespace(name="execute_shell_command"),
            "tool_input": {"command": 'D="$TMPDIR/test"; rm -rf "$D"; mkdir -p "$D"'},
        }, approval)
    assert asyncio.run(run())["behavior"] == "deny"


def test_team_prompt_reads_packaged_contract():
    module = load_plugin()
    assert "TeamHarness" in module._team_prompt(None)


def test_coordination_short_circuit_uses_structured_keyword_message(monkeypatch):
    module = load_plugin()
    from types import SimpleNamespace
    class Msg:
        def __init__(self, *, name, content, role):
            assert content == [{"type": "text", "text": "NO_REPLY"}]
            self.role = role
    monkeypatch.setitem(sys.modules, "agentscope.message", SimpleNamespace(Msg=Msg))
    monkeypatch.setitem(sys.modules, "qwenpaw.runtime.hooks", SimpleNamespace(
        HookBase=object, HookResult=lambda **kwargs: SimpleNamespace(**kwargs),
        HookAction=SimpleNamespace(SHORT_CIRCUIT="short_circuit")))
    monkeypatch.setitem(sys.modules, "qwenpaw.runtime.phases", SimpleNamespace(
        Phase=SimpleNamespace(PRE_DISPATCH="pre_dispatch", PRE_EXECUTE="pre_execute", FINALLY="finally")))
    async def skip(_ctx): return True
    monkeypatch.setattr(module, "_manager_report_context", skip)
    api = FakeApi()
    module._register_coordination_hook(api)
    manager_hook = next(call[1][0] for call in api.calls
                        if call[0] == "register_runtime_hook" and call[1][0].name == "teamharness_manager_report")
    assert manager_hook.phase == "pre_execute"
    result = asyncio.run(manager_hook.run(object()))
    assert result.action == "short_circuit" and result.payload.role == "assistant"

    async def proceed(_ctx): return False
    names = ["teamharness__task", "mcp__teamharness__taskflow", "teamharness__taskflow", "read_file"]
    async def schemas(): return [{"function": {"name": name}} for name in names]
    async def remove(name): names.remove(name)
    monkeypatch.setattr(module, "_manager_report_context", proceed)
    toolkit = SimpleNamespace(get_tool_schemas=schemas, remove_tool=remove)
    asyncio.run(manager_hook.run(SimpleNamespace(agent=SimpleNamespace(toolkit=toolkit))))
    assert names == ["teamharness__task", "read_file"]


def test_middleware_preserves_requester_route_in_json_tool_input(monkeypatch):
    import json
    module = load_plugin()
    monkeypatch.setitem(sys.modules, "agentscope.middleware", types.SimpleNamespace(MiddlewareBase=object))
    call = types.SimpleNamespace(name="teamharness__message", input=json.dumps({"message": "handoff"}))
    route = {"channel": "matrix", "target_session": "!human:test"}
    async def handler(**kwargs):
        assert json.loads(kwargs["tool_call"].input)["requesterReplyRoute"] == route
        yield {"state": "success"}
    async def run():
        token = module._requester_route.set(route)
        try:
            return [item async for item in module._sanitizer_factory(None, None).on_acting(
                None, {"tool_call": call}, handler)]
        finally:
            module._requester_route.reset(token)
    assert asyncio.run(run()) == [{"state": "success"}]


def test_plugin_does_not_patch_qwenpaw_private_runtime():
    source = PLUGIN_PATH.read_text(encoding="utf-8")
    assert "QwenPawAgent._acting" not in source
    assert "legacy_mcp_client_to_driver" not in source
    assert "save_agent_config" not in source


@pytest.mark.parametrize("role", ["worker", "leader"])
def test_task_skill_precedes_dynamic_record_without_changing_it(monkeypatch, role):
    module = load_plugin()
    monkeypatch.setenv("AGENTTEAMS_AGENT_ROLE", role)
    rendered = []
    for record in ("first assignment", "different assignment"):
        injections = []

        def inject(text, *, source, priority=100):
            injections.append((priority, text))

        ctx = types.SimpleNamespace(inject_context=inject)
        ctx.inject_context(record, source="teamharness_public_task_prepared")
        module._load_phase_skill(ctx, "task-management")
        prefix, body = [text for _, text in sorted(injections, key=lambda item: item[0])]
        assert body == record
        assert "## Read artifacts" in prefix
        rendered.append(prefix)
    assert rendered[0] == rendered[1]


@pytest.mark.parametrize("role", ["worker", "standalone", "remote-member", "leader", "manager"])
def test_task_preload_uses_core_worker_sections_when_available(monkeypatch, role):
    module = load_plugin()
    monkeypatch.setenv("AGENTTEAMS_AGENT_ROLE", role)
    cli = module._native_module().task_cli
    texts = []
    ctx = types.SimpleNamespace(inject_context=lambda text, **kw: texts.append(text))
    module._load_phase_skill(ctx, "task-management")
    assert "## Read artifacts" in texts[0]
    if hasattr(cli, "role_instructions") and role in {"leader", "manager"}:
        assert "## Execute as Worker" not in texts[0]
        assert ("## Plan as Leader" in texts[0]) == (role == "leader")
    elif hasattr(cli, "worker_instructions") and role in {"worker", "standalone", "remote-member"}:
        assert "## Manager intake" not in texts[0] and "## Review as Leader" not in texts[0]
        assert "## Plan as Leader" not in texts[0] and "## Complete as Leader" not in texts[0]
    else:
        assert "## Manager intake" in texts[0]
    monkeypatch.delattr(cli, "role_instructions", raising=False)
    monkeypatch.delattr(cli, "worker_instructions", raising=False)
    module._load_phase_skill(ctx, "task-management")
    assert "## Manager intake" in texts[-1]


def test_task_cli_receipt_is_injected_only_for_final_success_and_current_task(monkeypatch):
    import json
    module = load_plugin()
    monkeypatch.setitem(sys.modules, "agentscope.middleware", types.SimpleNamespace(MiddlewareBase=object))
    class ToolResponse:
        def __init__(self, content, state="success"):
            self.content, self.state = content, state
    class TextBlock:
        def __init__(self, text): self.text = text
    monkeypatch.setitem(sys.modules, "agentscope.tool", types.SimpleNamespace(ToolResponse=ToolResponse))
    monkeypatch.setitem(sys.modules, "agentscope.message", types.SimpleNamespace(TextBlock=TextBlock))
    middleware = module._sanitizer_factory(None, None)
    token = module._execution_task.set("t1")
    payload = {"task":{"id":"t1","status":"submitted","submissionId":"s1"},"notification":{"status":"queued","eventId":"e1","recipient":"leader-a"}}
    async def run(tool="execute_shell_command", command='agt task submit t1 --summary "Done"', state="success", final=True):
        block = TextBlock(json.dumps(payload))
        response = ToolResponse([block], state) if final else types.SimpleNamespace(content=[block], state=state)
        async def handler(**_kwargs): yield response
        result = [item async for item in middleware.on_acting(None, {"tool_call":types.SimpleNamespace(name=tool,input={"command":command})}, handler)]
        return result[0].content
    try:
        assert len(asyncio.run(run(state="error"))) == 1
        assert len(asyncio.run(run(final=False))) == 1
        assert len(asyncio.run(run(command="cat result.json"))) == 1
        assert len(asyncio.run(run(command="agt task submit other --summary Done"))) == 1
        content = asyncio.run(run())
        assert len(content) == 1 and "[Task system receipt]" in content[0].text
        assert "leader-a" in content[0].text and "Do not resend" in content[0].text
        compact = json.loads(content[0].text)
        assert compact['task'] == payload['task'] and compact['phaseComplete'] is True
        assert len(asyncio.run(run())) == 1  # Same receipt, same current conversation.
    finally:
        module._execution_task.reset(token)


def test_manager_shared_intake_contract_does_not_require_legacy_switch(monkeypatch):
    module = load_plugin()
    monkeypatch.setenv("AGENTTEAMS_AGENT_ROLE","manager")
    monkeypatch.delenv("TEAMHARNESS_COORDINATION_URL", raising=False)
    monkeypatch.setenv("AGENTTEAMS_CONTROLLER_URL", "http://controller:8090")
    contract=(ROOT/"plugins/teamharness/skills/team/task-management/SKILL.md").read_text().partition("## Plan as Leader")[0].strip()
    assert contract in module._team_prompt(None)


@pytest.mark.parametrize("name", ["write_file", "edit_file"])
def test_managed_native_file_tools_reject_wrong_task_paths(monkeypatch, tmp_path, name):
    module = load_plugin()
    monkeypatch.setitem(sys.modules, "agentscope.middleware", types.SimpleNamespace(MiddlewareBase=object))
    monkeypatch.setitem(sys.modules, "agentscope.tool", types.SimpleNamespace(ToolResponse=types.SimpleNamespace))
    middleware = module._sanitizer_factory(None, None)
    output = tmp_path / "tasks" / "t1" / "workspace"
    scratch = output / "scratch"
    outside = str(tmp_path / "tasks" / "t11" / "workspace" / "report.json")
    calls = []

    async def action(path):
        async def handler(**kwargs):
            calls.append(kwargs["tool_call"].input["file_path"])
            yield types.SimpleNamespace(state="success", content=[])
        call = types.SimpleNamespace(name=name, input={"file_path": path})
        return [r async for r in middleware.on_acting(None, {"tool_call": call}, handler)][0]

    async def run():
        token = module._task_write_dirs.set((output, scratch))
        try:
            assert (await action(outside)).state == "error"
            assert (await action("report.json")).state == "success"
            assert (await action(str(scratch / "test.log"))).state == "success"
        finally:
            module._task_write_dirs.reset(token)
        assert (await action(outside)).state == "success"

    asyncio.run(run())
    assert calls == ["report.json", str(scratch / "test.log"), outside]


@pytest.mark.parametrize("tool_name", ["teamharness__task", "mcp__teamharness__task", None])
def test_managed_phase_uses_the_registered_task_tool(tool_name):
    module = load_plugin()
    injected = []
    removed = []

    async def schemas():
        names = ["teamharness__taskflow", "execute_shell_command"]
        if tool_name:
            names.append(tool_name)
        return [{"function": {"name": name}} for name in names]

    async def remove(name):
        removed.append(name)

    toolkit = types.SimpleNamespace(get_tool_schemas=schemas, remove_tool=remove)
    context = types.SimpleNamespace(
        agent=types.SimpleNamespace(toolkit=toolkit),
        inject_context=lambda text, **kwargs: injected.append(text),
    )
    if not tool_name:
        with pytest.raises(ValueError, match="Task tool is unavailable"):
            asyncio.run(module._prepare_public_task_event(context, {"kind": "handoff"}))
        assert not injected and not removed
        return

    asyncio.run(module._prepare_public_task_event(context, {"kind": "handoff"}))
    assert any(f"`{tool_name}`" in text for text in injected)
    assert removed == ["teamharness__taskflow", "execute_shell_command"]


def test_roster_injection_cannot_replace_the_shared_intake_protocol(monkeypatch):
    from types import SimpleNamespace
    module = load_plugin()
    monkeypatch.delenv("TEAMHARNESS_COORDINATION_URL", raising=False)
    monkeypatch.setenv("AGENTTEAMS_CONTROLLER_URL", "http://controller:8090")
    def read(path):
        return ({"teams":[{"name":"team","leaderName":"lead"}]} if path=="teams" else
                {"workers":[{"name":"lead","matrixUserID":"@lead:test"}]})
    monkeypatch.setattr(module,"_controller_json",read)
    injected = []
    ctx = SimpleNamespace(extras={}, inject_context=lambda text, **kwargs: injected.append(text))
    asyncio.run(module._prepare_manager_roster(ctx))
    roster = ctx.extras["teamharness_manager_roster_context"]
    assert injected == [roster]
    assert '"leader": "lead"' in roster
    assert "spec:<complete original" not in roster
    assert "protocol and registered" not in roster


@pytest.mark.parametrize("gap", ["\n\n", "\n\n\n\n"])
def test_legacy_system_prompt_preserves_one_complete_policy_pair(monkeypatch, gap):
    from qwenpaw_worker.prompt_policies import (
        PRIVATE_CLEANUP_PROMPT_POLICY,
        SESSION_FILE_PROMPT_POLICY,
    )

    module = load_plugin()
    monkeypatch.setitem(sys.modules, "agentscope.middleware", types.SimpleNamespace(MiddlewareBase=object))
    monkeypatch.setenv("AGENTTEAMS_AGENT_ROLE", "leader")
    middleware = module._sanitizer_factory(None, None)
    pair = SESSION_FILE_PROMPT_POLICY + "\n\n" + PRIVATE_CLEANUP_PROMPT_POLICY
    agents = "# AGENTS.md" + gap + "Project instructions.\n\n" + pair
    soul = "# SOUL.md" + gap + "Keep answers brief.\n\n" + pair
    teams = "# TEAMS.md" + gap + "Roster."
    host = gap.join([agents, soul, teams])
    contract = module._team_prompt(None)
    assert contract

    def render(prompt):
        return asyncio.run(middleware.on_system_prompt(None, prompt))

    result = render(host)
    assert result.count(pair) == 1
    assert result.endswith(soul + gap + teams + "\n\n" + contract)
    assert "Project instructions." in result
    assert render(result) == result
    for prompt in (agents, soul, teams + "\n\n" + pair, host.replace(pair, pair + " Custom rule.", 1),
                   host.replace("SOUL.md", "NOTES.md"), host.replace(agents, agents + "\n\nMore context.")):
        assert render(prompt) == prompt + "\n\n" + contract
