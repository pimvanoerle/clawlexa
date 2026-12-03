# Connect your agent to clawlexa

This is the send-this-to-the-other-laptop guide: get the bridge running on the
machine where your agent lives, and wire your agent to clawlexa
over **MCP**. The device talks to the bridge over WiFi; your agent talks to the
bridge over MCP. You don't need the firmware toolchain here — just Python and the
device already flashed and on your network.

```
clawlexa device ──WiFi/WebSocket──> bridge (this laptop) ──MCP (stdio)──> your agent
```

## 1. Prerequisites

- The **clawlexa device**, flashed and powered, on the **same LAN/WiFi** as this
  laptop. It finds the bridge over mDNS (`_clawlexa._tcp`), so there's normally
  nothing to point at this machine. If your network blocks multicast, set the
  firmware's fallback `Bridge host` to this laptop's LAN IP (`idf.py menuconfig`
  → clawlexa → Bridge host).
- **Python 3.10+** on this laptop.
- ~1 GB free for the local STT/TTS models (downloaded on first run).

## 2. Get the code + set up the bridge

```bash
git clone <clawlexa repo url> clawlexa
cd clawlexa/bridge
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt        # websockets, faster-whisper, piper-tts, mcp
```

First run downloads the faster-whisper model and the Piper voice (a few hundred
MB), then they're cached.

## 3. Network gotcha (macOS): allow the bridge through the firewall

If the device can't complete the WebSocket handshake (bridge logs a `400`, device
logs an Upgrade-header error) but the loopback tests pass, it's almost always the
**macOS Application Firewall** blocking the bridge's Python from receiving LAN
connections. Allow the **framework Python binary** (not `bin/python3`):

```
System Settings → Network → Firewall → Options →
  allow  /Library/Frameworks/Python.framework/Versions/<X.Y>/Resources/Python.app/Contents/MacOS/Python
```

then restart the bridge. (Loopback + `nc` work even when this is blocking, which
is what makes it sneaky.)

## 4. Run the bridge as an MCP server

```bash
.venv/bin/python -m clawlexa_bridge --mcp
```

This serves a local forwarder/test client on **127.0.0.1:8765** and exposes MCP tools over
stdio. Logs go to stderr; stdout is the MCP protocol stream. (Drop `--mcp` to run
the standalone "You said: X" echo loop for a quick smoke test without an agent.)

For a direct existing-board connection on an isolated LAN, explicitly add
`--host 0.0.0.0 --allow-insecure-lan` to this command and the config's `args`.
That enables unauthenticated plaintext WS and legacy mDNS; loopback is never
advertised. Behind an isolated TCP router, keep loopback and `--no-mdns`.
Source-IP forwarding is not device authentication. WSS/token mode and protected
firmware are pending series B; series A cannot protect the microphone from a
rogue discovery responder. See the
[migration checklist and findings](../bridge/README.md#series-a-security-boundary-and-migration).

Normally you don't run this by hand — your agent spawns it (next step).

## 5. Wire your agent

clawlexa exposes these MCP tools:

| Tool | What it does |
|------|--------------|
| `wait_for_utterance(timeout_ms?)` | Blocks until the user speaks to the device (after the on-device wake word fires) and returns the transcript. Returns `""` on timeout. |
| `speak(text, more?)` | Speaks `text` aloud on the device (TTS). `more=true` marks a holding line ("let me check…") so the conversation stays open while you keep working. |
| `listen()` | Opens a listening window without the wake word, e.g. after you asked the user something unprompted. |
| `end_conversation()` | Ends the conversation now (the user said goodbye) and re-arms the wake word, rather than waiting for the silence timeout. |
| `set_state(state)` | Sets the device's ambient mood/indicator: `idle` \| `listening` \| `thinking` \| `speaking` \| `error`. |
| `show(text)` | Shows a short line of text on the device screen. |

Add the bridge as an MCP server in your agent's config (Claude Code / Claude
Desktop style — adapt for your agent):

```json
{
  "mcpServers": {
    "clawlexa": {
      "command": "/abs/path/to/clawlexa/bridge/.venv/bin/python",
      "args": ["-m", "clawlexa_bridge", "--mcp"],
      "cwd": "/abs/path/to/clawlexa/bridge"
    }
  }
}
```

Then your agent loop is just:

```python
text = await mcp.call_tool("wait_for_utterance")    # waits for the user to speak
reply = my_agent.respond(text)                       # your LLM / logic
await mcp.call_tool("speak", {"text": reply})
```

A complete, runnable reference is **[`bridge/tools/mcp_demo.py`](../bridge/tools/mcp_demo.py)** —
it spawns the bridge and runs exactly this loop with a toy responder. Swap its
`demo_reply()` for your agent's brain and you're done.

> **Don't add clawlexa to a chat agent's shared MCP config.** `wait_for_utterance`
> *blocks*, so if it's just another server on your Slack/chat agent the model can
> call it and hang the conversation. Voice wants its **own** driver process (below).

## 5b. Production shape: the standalone voice driver

For a real always-on agent, use **[`bridge/tools/voice_agent.py`](../bridge/tools/voice_agent.py)**
instead of the demo. It spawns the bridge as its *private* MCP server (so voice
stays isolated from your other surfaces), owns the loop, drives the mood crab
(`set_state`), and routes each utterance through a **brain** — by default a *warm*
[Claude Agent SDK](https://pypi.org/project/claude-agent-sdk/) session run in a
directory you choose. Persona/context now requires explicitly named text files:

```bash
.venv/bin/pip install '.[voice]'
.venv/bin/python tools/voice_agent.py \
  --brain-cwd /path/to/your/agent-vault \
  --context-file persona.md --context-file CLAUDE.md \
  --allow-tool Read --allow-tool Write --allow-tool Edit \
  --claude-cli /path/to/claude \
  --idle-timeout 1800 \
  --memory-prompt "The voice chat paused. Save a short note to memory/{date}_voice_session.md and append a line to memory/channel_voice.md. Reply: ok"
```

This example uses a local forwarder. Add the explicit insecure-LAN flags above
for direct old-board access. The brain has no tools unless named, inherits
no user/project settings, hooks or MCP servers, and cannot delegate. Text files
are read in order without imports. `Write` and `Edit` run only in the serialized
memory-save phase and only below canonical `<brain-cwd>/memory/`; they are denied
during warm-up and spoken replies. Read and MCP grants remain independent.
`--legacy-broad-tools` deliberately restores the unsafe inherited/broad policy;
it is not equivalent to strict mode.

**Memory + speed — so the crab remembers, and follow-ups feel instant:**
- *Within a conversation:* the brain keeps **one warm Claude session** across turns,
  so it remembers earlier turns and only the first turn pays cold-start latency —
  later turns are ~1s instead of ~5s.
- *Across conversations:* after `--idle-timeout` seconds of silence the warm session
  is closed; if a `--memory-prompt` is set, one final turn first asks the brain to
  persist a session note — mirroring how a chat agent saves memory. `{date}` expands
  to `YYYY_MM_DD`. Omit `--memory-prompt` to disable. (`--idle-timeout 1800` keeps the
  session warm ~30 min after the last word; `<=0` keeps it open forever.)

The brain just needs its model auth in the environment (e.g. `ANTHROPIC_API_KEY`),
and the SDK's compatible Claude Code CLI. The tested SDK is **0.2.189**
(bundled CLI version source **2.1.332**); strict mode requires fail-closed
hook negotiation, not merely CLI >= 2.0. An unsupported required hook is an
error, not permission to disable the guard. If another agent pins an older CLI,
use a compatible separate CLI without changing that agent. Local SDK callback/
option tests do not prove enforcement by an arbitrary external CLI.

### Run it on boot (macOS LaunchAgent)

Wrap the invocation in a small launcher script (it can `export` the auth/PATH and
`cd` to the bridge), then drop a `~/Library/LaunchAgents/<your.label>.plist`:

```xml
<plist version="1.0"><dict>
  <key>Label</key><string>com.example.clawlexa-voice</string>
  <key>ProgramArguments</key>
  <array><string>/bin/sh</string><string>/path/to/run-voice-agent.sh</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>/path/to/logs/voice-agent.log</string>
  <key>StandardErrorPath</key><string>/path/to/logs/voice-agent.log</string>
</dict></plist>
```

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.clawlexa-voice.plist
```

It then auto-starts at login and restarts on crash. (`launchctl bootout
gui/$(id -u)/<label>` to stop it.)

## 6. Sanity check (no agent needed)

From `bridge/`, with the device on:

```bash
.venv/bin/python tools/mcp_demo.py --host 0.0.0.0 --allow-insecure-lan
```

Say your wake word ("okay nabu" on the default build), then a sentence. You should
see character counts on stderr and hear the reply from the device. If that
works, your own agent will too — it's the same two tool calls.
Add `--log-content` only when transcript/reply logging is wanted. Use
`--recordings-dir PATH` only when capture retention is wanted; captures are
otherwise deleted after STT and synthesized WAVs after playback/failure.

## Notes

- **Wake word:** the default build wakes on **"okay nabu"**. To use a custom word
  (`clawlexa`, `okay iPinch`, …) train and swap a model — see
  [`training/README.md`](../training/README.md).
- **One device per bridge.** For several rooms, run one bridge per device behind
  a single advertiser. See "Several devices" in [`bridge/README.md`](../bridge/README.md).
- **Legacy link, no authentication or encryption yet.** Isolate it; loopback,
  mDNS and source-IP routing do not establish device or bridge identity.
