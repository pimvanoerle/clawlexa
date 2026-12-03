"""Host-configured tool policy for the voice driver's SDK session."""
from __future__ import annotations

import logging
import os
import re
from pathlib import Path

log = logging.getLogger("clawlexa.voice")

LEGACY_BUILTINS = (
    "WebFetch", "WebSearch", "Read", "Write", "Edit", "MultiEdit",
    "Bash", "Glob", "Grep", "Task", "TodoRead", "TodoWrite",
    "NotebookRead", "NotebookEdit",
)
DELEGATION = {"Task", "Agent"}


class VoicePolicy:
    def __init__(self, cwd=None, grants=(), servers=None, context_files=(),
                 memory_prompt=None, legacy=False):
        self.legacy = legacy
        self.cwd = Path(cwd or Path.cwd()).expanduser().resolve()
        self.memory_root = self.cwd / "memory"
        self.saving = False
        self.save_denied = False
        self.grants = tuple(dict.fromkeys(grants or ()))
        self.servers = dict(servers or {})
        if not legacy:
            selected = {}
            for name in self.grants:
                if not isinstance(name, str) or name in DELEGATION:
                    raise ValueError("invalid or delegated tool grant")
                if name.startswith("mcp__"):
                    owners = [key for key in self.servers
                              if re.fullmatch(r"[A-Za-z0-9_-]+", key)
                              and name.startswith(f"mcp__{key}__")
                              and re.fullmatch(r"[A-Za-z0-9_-]+",
                                               name[len(key) + 7:])]
                    if len(owners) != 1:
                        raise ValueError("MCP grants require one exact configured server and tool")
                    selected[owners[0]] = self.servers[owners[0]]
                elif not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name):
                    raise ValueError("tool grants must be exact names")
            self.servers = selected
            if memory_prompt:
                if "Write" not in self.grants:
                    raise ValueError("--memory-prompt requires explicit Write permission")
                self.memory_root.mkdir(exist_ok=True)
                self._memory_path(self.memory_root / ".validation")
                if not self.memory_root.is_dir() or not os.access(self.memory_root, os.W_OK | os.X_OK):
                    raise ValueError("memory directory is unavailable")
        self.context = []
        for name in context_files:
            path = Path(name).expanduser()
            if not path.is_absolute():
                path = self.cwd / path
            self.context.append(path.read_text(encoding="utf-8"))

    def _memory_path(self, path):
        root = self.memory_root.resolve()
        if root == self.cwd or not root.is_relative_to(self.cwd):
            raise ValueError("memory root escapes brain directory")
        target = Path(path)
        if not target.is_absolute():
            target = self.cwd / target
        target = target.resolve()
        if target == root or not target.is_relative_to(root):
            raise ValueError("memory path escapes memory directory")
        return target

    async def guard(self, data, tool_use_id=None, context=None):
        allowed = False
        try:
            if (isinstance(data, dict) and data.get("hook_event_name") == "PreToolUse"
                    and isinstance(data.get("tool_input"), dict)):
                name = data.get("tool_name")
                allowed = isinstance(name, str) and name in self.grants and name not in DELEGATION
                if allowed and name in {"Write", "Edit"}:
                    allowed = self.saving
                    path = data["tool_input"].get("file_path")
                    if not isinstance(path, str) or not path.strip():
                        allowed = False
                    elif allowed:
                        self._memory_path(path)
        except (ValueError, OSError, RuntimeError, TypeError):
            allowed = False
        if not allowed:
            if self.saving:
                self.save_denied = True
            log.warning("tool call denied by voice policy")
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow" if allowed else "deny",
            "permissionDecisionReason": "voice tool policy",
        }}

    def options(self):
        if self.legacy:
            return dict(permission_mode="acceptEdits", setting_sources=["project", "user"],
                        mcp_servers=self.servers,
                        allowed_tools=list(LEGACY_BUILTINS) + list(self.grants))
        from claude_agent_sdk import HookMatcher

        try:
            matcher = HookMatcher(hooks=[self.guard], on_failure="block")
        except TypeError as exc:
            raise ValueError("SDK must support fail-closed PreToolUse hooks") from exc
        return dict(permission_mode="default", setting_sources=[], agents={},
                    tools=[name for name in self.grants if not name.startswith("mcp__")],
                    allowed_tools=list(self.grants), mcp_servers=self.servers,
                    strict_mcp_config=True, plugins=[], skills=[],
                    hooks={"PreToolUse": [matcher]})
