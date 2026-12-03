#!/usr/bin/env python3
"""Demo MCP client for the clawlexa bridge — the agent loop, in miniature.

Spawns the bridge as an MCP server (`python -m clawlexa_bridge --mcp`) over
stdio, then loops: wait for the user to speak (after the on-device wake word
fires) and speak a reply back. It's both a live end-to-end demo (with a device
connected) and the reference for wiring a real agent like iPinch — swap the
canned "You said: X" reply for your agent's response.

Run from the bridge/ directory (needs the device powered + on WiFi, and nothing
else already bound to the bridge's WS port):

    .venv/bin/python tools/mcp_demo.py

Everything prints to stderr — stdout belongs to the MCP stdio protocol.
"""
from __future__ import annotations

import asyncio
import argparse
import os
import sys

_BRIDGE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BRIDGE_DIR not in sys.path:
    sys.path.insert(0, _BRIDGE_DIR)
from clawlexa_bridge.config import add_safety_arguments, validate_bind

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def _text(result) -> str:
    return result.content[0].text if result.content else ""


def demo_reply(text: str) -> str:
    """The 'agent'. A real agent (iPinch) replaces this with its LLM — the point
    is that the *agent*, not the bridge, decides what to say. A few toy intents
    here so the reply is audibly agent-chosen, not a mechanical echo."""
    t = text.lower().strip(" .!?")
    if t in ("hi", "hello", "hey") or t.startswith(("hello", "hi ")):
        return "Hey there! I'm the demo agent, talking to you over MCP."
    if "weather" in t:
        return "I can't check the weather yet, but the whole MCP loop is working."
    if "your name" in t or "who are you" in t:
        return "I'm clawlexa — your words reached an agent through MCP and back."
    if "thank" in t:
        return "You're welcome!"
    return f"The agent heard you say: {text}"


async def main(log_content: bool = False, host: str = "127.0.0.1", port: int = 8765,
               allow_insecure_lan: bool = False, mdns: bool = True,
               recordings_dir: str | None = None) -> None:
    # Spawn the bridge as our MCP server. This same StdioServerParameters block
    # is what a real agent (iPinch) would put in its MCP server config.
    validate_bind(host, allow_insecure_lan)
    args = ["-m", "clawlexa_bridge", "--mcp", "--host", host, "--port", str(port)]
    if allow_insecure_lan:
        args.append("--allow-insecure-lan")
    if not mdns:
        args.append("--no-mdns")
    if recordings_dir is not None:
        args.extend(["--recordings-dir", recordings_dir])
    if log_content:
        args.append("--log-content")
    params = StdioServerParameters(command=sys.executable, args=args, cwd=_BRIDGE_DIR)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            print(f"[demo] connected; tools: {[t.name for t in tools.tools]}", file=sys.stderr)
            print("[demo] say your wake word then talk; Ctrl-C to quit", file=sys.stderr)
            while True:
                # Rest in idle between turns — we're just waiting for the wake
                # word here (the actual command capture is bridge-side and brief).
                await session.call_tool("set_state", {"state": "idle"})
                text = _text(await session.call_tool("wait_for_utterance", {}))
                if not text:
                    continue
                print(f"[demo] heard ({len(text)} characters)", file=sys.stderr)
                if log_content:
                    print(f"[demo] transcript: {text!r}", file=sys.stderr)
                await session.call_tool("set_state", {"state": "thinking"})
                reply = demo_reply(text)  # a real agent's LLM goes here
                print(f"[demo] reply ({len(reply)} characters)", file=sys.stderr)
                if log_content:
                    print(f"[demo] reply text: {reply!r}", file=sys.stderr)
                await session.call_tool("set_state", {"state": "speaking"})
                await session.call_tool("speak", {"text": reply})
                # loops back to idle


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-mdns", dest="mdns", action="store_false")
    add_safety_arguments(parser)
    args = parser.parse_args()
    try:
        asyncio.run(main(**vars(args)))
    except KeyboardInterrupt:
        pass
