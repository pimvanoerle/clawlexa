import asyncio
import dataclasses
import json

import pytest

from clawlexa_bridge.voice_policy import VoicePolicy
from tools.voice_agent import ClaudeSessionBrain
from test_voice_agent import AssistantMessage, FakeClient, TextBlock


def decision(policy, name, args=None):
    result = asyncio.run(policy.guard(dict(hook_event_name="PreToolUse",
                                          tool_name=name, tool_input=args or {})))
    return result["hookSpecificOutput"]["permissionDecision"]


def test_exact_grants_filter_servers_and_deny_sibling_tools():
    policy = VoicePolicy(grants=["Read", "mcp__ha__state"],
                         servers={"ha": {"command": "ha"}, "unused": {"command": "other"}})
    opts = policy.options()
    assert opts["tools"] == ["Read"]
    assert opts["mcp_servers"] == {"ha": {"command": "ha"}}
    assert opts["agents"] == {} and opts["plugins"] == []
    assert decision(policy, "Read") == decision(policy, "mcp__ha__state") == "allow"
    for name in ("Bash", "WebFetch", "Task", "Agent", "mcp__ha__write", "mcp__hax__state"):
        assert decision(policy, name) == "deny"
    assert asyncio.run(policy.guard(None))["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("grant", ["Task", "Agent", "*", "Bash(*)", "mcp__ha", "mcp__ha__*"])
def test_non_exact_or_delegated_grants_fail_startup(grant):
    with pytest.raises(ValueError):
        VoicePolicy(grants=[grant], servers={"ha": {}})


def test_ambiguous_mcp_server_names_fail_startup():
    with pytest.raises(ValueError):
        VoicePolicy(grants=["mcp__ha__sub__read"], servers={"ha": {}, "ha__sub": {}})


def test_memory_writes_require_save_phase_and_canonical_descendant(tmp_path):
    policy = VoicePolicy(cwd=tmp_path, grants=["Write", "Edit"], memory_prompt="save")
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "memory" / "escape").symlink_to(outside, target_is_directory=True)
    for tool in ("Write", "Edit"):
        assert decision(policy, tool, {"file_path": "memory/new/note.md"}) == "deny"
        policy.saving = True
        assert decision(policy, tool, {"file_path": "memory/new/note.md"}) == "allow"
        for path in ("memory/../note.md", "memory-other/note.md", "memory/escape/note.md", ""):
            assert decision(policy, tool, {"file_path": path}) == "deny"
        policy.saving = False
    assert policy.save_denied


def test_memory_configuration_fails_without_write_or_with_external_root(tmp_path):
    with pytest.raises(ValueError, match="Write"):
        VoicePolicy(cwd=tmp_path, memory_prompt="save")
    outside = tmp_path / "outside"
    outside.mkdir()
    brain = tmp_path / "brain"
    brain.mkdir()
    (brain / "memory").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="escapes"):
        VoicePolicy(cwd=brain, grants=["Write"], memory_prompt="save")


def test_context_is_explicit_ordered_text_without_imports(tmp_path):
    (tmp_path / "persona").write_text("first\n@other", encoding="utf-8")
    (tmp_path / "other").write_text("not imported", encoding="utf-8")
    (tmp_path / "CLAUDE.md").write_text("not automatic", encoding="utf-8")
    brain = ClaudeSessionBrain(cwd=str(tmp_path), system_prompt="base",
                               context_files=["persona", str(tmp_path / "other")])
    assert brain._client_options()["system_prompt"]["append"] == "base\n\nfirst\n@other\n\nnot imported"
    with pytest.raises(OSError):
        VoicePolicy(cwd=tmp_path, context_files=["missing"])
    (tmp_path / "invalid").write_bytes(b"\xff")
    with pytest.raises(UnicodeError):
        VoicePolicy(cwd=tmp_path, context_files=["invalid"])


@pytest.mark.parametrize("cancel", [False, True])
def test_memory_phase_is_driver_controlled_and_reset_on_failure(tmp_path, caplog, cancel):
    phases = []
    class Client(FakeClient):
        async def query(self, prompt, session_id="default"):
            phases.append(brain._policy.saving)
            if brain._policy.saving:
                if cancel:
                    raise asyncio.CancelledError()
                brain._policy.save_denied = True
            await super().query(prompt, session_id)
    client = Client([[AssistantMessage([TextBlock("ready")])],
                     [AssistantMessage([TextBlock("hi")])],
                     [AssistantMessage([TextBlock("saved")])]])
    brain = ClaudeSessionBrain(cwd=str(tmp_path), allowed_tools=["Write"],
                               memory_prompt="save", client_factory=lambda: client)
    async def run():
        await brain.warm()
        await brain.reply("save now")
        try:
            await brain.end_session()
        except asyncio.CancelledError:
            assert cancel
        assert not brain._policy.saving
    asyncio.run(run())
    assert phases == [False, False, True]
    assert client.disconnected == 1
    if not cancel:
        assert "memory save failed" in caplog.text


@pytest.mark.parametrize("log_content", [False, True])
def test_voice_reply_content_logging_requires_opt_in(caplog, log_content):
    import logging
    from test_voice_agent import FakeBrain, FakeVoiceIO
    from tools.voice_agent import run_voice_loop
    with caplog.at_level(logging.INFO):
        asyncio.run(run_voice_loop(FakeVoiceIO(["private question"]),
                                    FakeBrain(lambda text: "private answer"),
                                    max_turns=1, log_content=log_content))
    assert ("private question" in caplog.text) is log_content
    assert ("private answer" in caplog.text) is log_content


def test_memory_tool_error_is_logged_without_its_content(tmp_path, caplog):
    from claude_agent_sdk import ToolResultBlock, UserMessage
    client = FakeClient([
        [AssistantMessage([TextBlock("ready")])],
        [AssistantMessage([TextBlock("reply")])],
        [UserMessage(content=[ToolResultBlock(tool_use_id="save", is_error=True,
                                             content="private failure detail")])],
    ])
    brain = ClaudeSessionBrain(cwd=str(tmp_path), allowed_tools=["Write"],
                               memory_prompt="save", client_factory=lambda: client)
    async def run():
        await brain.warm()
        await brain.reply("hello")
        await brain.end_session()
    asyncio.run(run())
    assert "memory save failed" in caplog.text
    assert "private failure detail" not in caplog.text
    assert not brain._policy.saving and client.disconnected == 1


def test_installed_sdk_registers_and_dispatches_fail_closed_hook():
    from claude_agent_sdk import ClaudeAgentOptions
    from claude_agent_sdk._internal.query import Query
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
    from unittest.mock import AsyncMock
    options = ClaudeAgentOptions(**ClaudeSessionBrain()._client_options())
    transport = SubprocessCLITransport("", options)
    transport._cli_path = "/explicit/claude"
    argv = transport._build_command()
    assert argv[argv.index("--tools") + 1] == ""
    assert "--setting-sources=" in argv
    assert "--strict-mcp-config" in argv
    class Transport:
        async def write(self, line):
            self.response = json.loads(line)
    async def run():
        matcher = VoicePolicy().options()["hooks"]["PreToolUse"][0]
        transport = Transport()
        query = Query(transport, True, hooks={"PreToolUse": [dataclasses.asdict(matcher)]})
        query._send_control_request = AsyncMock(return_value={"hook_on_failure_supported": True})
        await query.initialize()
        registration = query._send_control_request.call_args.args[0]["hooks"]["PreToolUse"][0]
        assert registration["onFailure"] == "block"
        await query._handle_control_request({
            "request_id": "test", "request": {
                "subtype": "hook_callback", "callback_id": registration["hookCallbackIds"][0],
                "input": {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {}},
            }})
        output = transport.response["response"]["response"]["hookSpecificOutput"]
        assert output["permissionDecision"] == "deny"
        query._send_control_request = AsyncMock(return_value={})
        with pytest.raises(Exception, match="does not honor"):
            await query.initialize()
    asyncio.run(run())
