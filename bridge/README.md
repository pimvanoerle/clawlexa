# clawlexa-bridge

Host-side bridge between the clawlexa ESP32 device and an MCP agent. Runs on the
same laptop as the agent. The device dials in over WebSocket; the bridge does
speech-to-text and text-to-speech locally and exposes the voice loop to an agent
as MCP tools (`--mcp`). `tools/voice_agent.py` is a ready-made always-on driver
with a Claude brain. For wiring your own agent, start at
[docs/connect-your-agent.md](../docs/connect-your-agent.md).

## Setup

```bash
cd bridge
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## Run

```bash
.venv/bin/python -m clawlexa_bridge --port 8765
```

This defaults to **127.0.0.1**, with no mDNS advertisement. For an existing board
on an isolated LAN, explicitly opt into the unauthenticated plaintext listener:

```bash
.venv/bin/python -m clawlexa_bridge --host 0.0.0.0 --allow-insecure-lan
```

A wider listener advertises over mDNS (`_clawlexa._tcp`, via the OS's `dns-sd`
or `avahi-publish-service`) unless `--no-mdns` is set. The device finds it by
service type. As a fallback, set `idf.py menuconfig` →
**clawlexa** → `Bridge host` / `Bridge port` to the laptop's LAN IP; the device
uses it when discovery finds nothing.

## Test

```bash
.venv/bin/python -m pytest        # from bridge/
```

`tests/test_protocol.py` covers the pure message encode/parse; `test_server.py`
runs the real handshake over a loopback WebSocket (no device needed).

## Ambient presence greeting (Phase 6c)

The voice driver can greet you when you walk into a room, using a Home Assistant
presence sensor — no wake word needed to answer (SPEC §7a).

```bash
.venv/bin/python tools/voice_agent.py \
    --brain-cwd /path/to/your/agent-vault --claude-cli /path/to/claude \
    --context-file persona.md --allow-tool Read \
    --ha-url http://homeassistant.local:8123 \
    --ha-entity binary_sensor.office_presence
```

It needs a Home Assistant **long-lived access token** (Profile → Security →
Long-lived access tokens) in a file — `~/.config/ha-token` by default,
`--ha-token-file` to point elsewhere. The token is read at startup and never
logged. Omit `--ha-url`/`--ha-entity` and the device stays wake-word only.

Find the entity id in Home Assistant's Developer Tools → States. Use a token
file, not URL userinfo; userinfo is rejected. Prefer HTTPS for the HA link.

When the room goes from clear to occupied — and it has been clear for
`--away-minutes` (default 30), outside `--quiet-hours` (default `22-8`), with no
conversation already running — the device speaks a canned time-of-day greeting
and opens a listening window. **The greeting never wakes the Claude session**:
walking past the room costs nothing. Only if you answer does the brain start,
via the normal voice loop. If you don't, the usual follow-up window times out and
the wake word re-arms.

Tuning:

| Flag | Default | What it does |
|------|---------|--------------|
| `--away-minutes` | `30` | How long the room must have been empty to earn a greeting. Also the minimum gap between two greetings. |
| `--quiet-hours` | `22-8` | Local-hour window with no greetings. `0-0` disables quiet hours. |
| `--greeting` | built-in lines | `WHEN:TEXT` (WHEN = `morning`/`afternoon`/`evening`). Repeat for several lines; they rotate. A time of day you don't mention keeps its built-in line. Use it to give the device a persona without putting one in the repo. |

## Giving the brain tools (Phase 6d)

By default the voice brain has **no tools** and inherits no user/project
settings, hooks, plugins, agents or MCP configuration. Name each built-in or
MCP tool explicitly. `--mcp-config` supplies candidate servers; only servers
owning an exact granted tool are connected. Context files supply plain prompt
text in argument order, not executable settings or imports:

```bash
.venv/bin/python tools/voice_agent.py \
    --brain-cwd /path/to/your/agent-vault --claude-cli /path/to/claude \
    --mcp-config /path/to/your-agent/mcp-servers.json \
    --context-file persona.md --allow-tool Read \
    --allow-tool mcp__home-assistant__ha_get_state \
    --allow-tool mcp__gdocs__gdrive_search \
    --holding-after 4 --brain-timeout 240 --max-budget-usd 0.50
```

The SDK tool selection and fail-closed `PreToolUse` guard deny unnamed tools.
Wildcard, scoped-expression, server-wide and delegation (`Task`/`Agent`) grants
fail startup. Exact names do not prove that a tool is read-only: granting a shell
or write-capable MCP tool grants that tool's powers. Trusted context, configured
executables and the SDK/CLI are not sandboxed.

Automatic `CLAUDE.md` loading is disabled. Name it with `--context-file` to load
its text explicitly. For memory saving, grant `Write` (and `Edit`/`Read` only if
the save prompt uses them). Strict `Write`/`Edit` calls are permitted only during
the driver-controlled memory-save turn and only beneath canonical
`<brain-cwd>/memory/`. They cannot write during warm-up or spoken replies.
Traversal, symlink escapes and sibling-prefix paths are denied. This assumes
no hostile concurrent filesystem changes; it is not an OS sandbox.

| Flag | Default | What it does |
|------|---------|--------------|
| `--mcp-config` | none | Claude-style `{"mcpServers": {...}}` file. A bad path fails at startup rather than quietly producing a brain with no tools. |
| `--allow-tool` | none | One exact built-in or `mcp__SERVER__TOOL` name. Repeatable. |
| `--context-file` | none | UTF-8 text relative to brain cwd; repeatable, no import expansion. |
| `--legacy-broad-tools` | off | Unsafe compatibility: restores inherited settings, broad built-ins and unrestricted memory writes. |
| `--holding-after` | `4` | Speak a holding line once a turn takes this long, so a slow lookup isn't dead air. `0` disables. |
| `--max-budget-usd` | none | Stop a turn once it has cost this much — a seatbelt for a turn that loops. |

### Two things that bite

**Timeout ordering.** `--brain-timeout` must stay *below* the bridge's
`DEFAULT_REPLY_TIMEOUT_S` (`clawlexa_bridge/conversation.py`, 300s). They live in
different processes: if the bridge's safety net fires first it re-arms the wake
word before the agent can speak its error, and you get a crab that fell asleep
mid-lookup. Raise them together.

**The model must know your names for things.** Spoken room names rarely match
entity ids — ours differ, and without being told the brain searched its notes,
found nothing, and confidently reported the sensor didn't exist. Note that it
failed *confidently* rather than erroring, which is the hard part to spot. A line
in the warm prompt mapping spoken names to entity ids fixes it; that mapping is
deployment-specific, so keep it in your launcher rather than here.

## Several devices

One bridge drives **one** device: a validated v1 hello reserves its slot.
A second device cannot take over the active link. This is admission control,
not authentication: an attacker can occupy the empty slot. For several rooms,
run one bridge (or `voice_agent.py`) per
device, each on its own port with `--no-mdns`, and put something in front that
sends each device to its own bridge.

The catch is discovery. Every device runs the same firmware, and it dials the
*first* `_clawlexa._tcp` answer it gets, so if two bridges both advertise, a
device can end up on the wrong one. Only one thing should advertise. A simple
setup that works: a small TCP forwarder on `:8765` that advertises the service
and routes each connection to `127.0.0.1:<room port>` by the device's source IP,
with DHCP reservations for the devices. Bind the room bridges to `127.0.0.1` so
nothing can reach them except through the forwarder.

## Series A security boundary and migration

Series A changes Python only. No device has been contacted or reflashed.
The old firmware's hello and 16 kHz mono PCM16 exchange remain supported.
There is **no TLS, token authentication or rogue-responder microphone
protection yet**. Remote listen still trusts the legacy peer.

| Finding | Severity before hardening | Smallest good fix and current disposition |
|---------|---------------------------|------------------------------------------|
| Plain WS, unauthenticated mDNS endpoint and remote mic command | High on a reachable hostile LAN | Bridge-terminated pinned WSS plus per-device token; pending B. Source-IP routing is not authentication. |
| Default all-interface bind | High where the host is reachable | Loopback default; non-loopback requires `--allow-insecure-lan`. |
| Broad voice tools, inherited executable settings and unscoped writes | High for model/tool misuse | Exact tools, isolated context/settings, no delegation, guarded save-only memory paths. |
| Pre-hello attachment and active-device takeover | High for reachable clients | Five-second hello deadline, one validated active slot, reject takeover. Still no identity check in A. |
| Loose JSON/audio parsing and resource pressure | Medium; zero-rate VAD can hang | Strict bounded Python parsing, fixed audio format, four admitted connections/queued messages, eight transcripts. Firmware substring dispatch remains B. |
| Disconnect races and retained temporary audio/content logs | Medium | Cancel stale work, discard incomplete capture/backlog, delete transient capture/TTS output, opt-in content logs. |
| WiFi stops retrying and late first IP misses startup | Medium availability | Bounded retry scheduling and late-IP startup; pending B. |
| Historical host/entity metadata | Low disclosure; no confirmed production secret found in inspected history | Generic current examples; leave history intact. Rotate any independently confirmed exposed secret. |

The baseline already had a 1 MiB message limit, queue of 32 and 20-second VAD
cap; it was not wholly unbounded. A lowers messages to 512 UTF-8 bytes for
controls and 4096 for binary PCM, with four queued messages, compression off
and no browser Origin. HTTP and hello each get five seconds. Four application
slots include incomplete HTTP/hello handshakes and retained STT cleanup.
These limits do not prevent TCP/network floods. A complete PCM message must
contain whole samples; WebSocket fragments may split samples.
Each transcript is limited to 4096 UTF-8 bytes. Overflow drops the oldest of
eight pending transcripts and retains the newest. Disconnect clears that backlog.
Playback accepts only complete 16 kHz mono PCM16 WAVs up to 300 seconds.

Operator-only launcher migration, **before a separately authorized rollout**:

1. Inspect the private launcher's bind and router topology. Keep each backend
   on `127.0.0.1` with `--no-mdns` when an isolated raw TCP forwarder advertises
   for it. For direct old-board access only, add an explicit LAN bind and
   `--allow-insecure-lan`. Neither route authenticates an old board.
2. Replace implicit persona loading with ordered `--context-file` arguments.
   Add exact built-in/MCP tool names; replace server-wide grants. Review the
   selected tools' actual powers. Do not grant delegation.
3. Check memory prompts. Add explicit `Write` and any separately needed
   `Edit`/`Read`. Direct writes beneath `memory/` under canonical brain cwd.
   Check startup failures and denied/failed save logs rather than treating a
   model acknowledgement as proof of persistence.
4. Use `--legacy-broad-tools` only as an explicit temporary compatibility
   choice; it forfeits strict tool/context/memory isolation. It does not restore
   the old network bind by itself.
5. Captures are deleted after STT, including failure/cancellation, only after
   their worker stops. TTS WAVs are deleted after playback/failure. Use
   `--recordings-dir PATH` to retain captures or `--log-content` to log
   transcripts, replies and display text. Both are off by default; recording
   retention needs an operator cleanup policy. Existing old recordings/logs are
   not removed. These flags reach the private MCP bridge subprocess too.
6. Install the voice extra with `pip install '.[voice]'` in the bridge venv.
   A was tested with SDK 0.2.189 and its bundled CLI version source 2.1.332,
   websockets 13.1 and MCP 1.30.0. SDK tests check generated strict CLI options,
   real hook registration/callback dispatch and unsupported-hook rejection.
   No paid model or external CLI tool execution was exercised; these tests do
   not prove containment by an arbitrary external CLI. The SDK and CLI remain
   trusted, and unsupported required hook negotiation must fail closed.
7. Stop for series A review. After explicit B authorization, prepare separate
   legacy/protected external ports and discovery types, each bridge's trust/
   token and the device's configured time source. TLS must terminate at each
   bridge; preserve raw TCP source-IP routing. Record a target plaintext removal
   date before rollout, and retire legacy only after every board passes
   protected checks. A cannot run the future TLS flags yet.

No private launcher or router was changed. No service restart, deployment,
credential generation, history rewrite or hardware security claim is part of A.

## Troubleshooting

**The presence greeting never fires; the log repeats `Home Assistant link to
... failed ([Errno 65] No route to host)` — but the same command works fine
from a terminal.** macOS 15 (Sequoia) added a **Local Network** privacy control,
and a `launchd` background agent can't show the permission prompt, so it is
silently denied. The symptom is confusing because it is *outbound* only: the
device's inbound WebSocket keeps working, so the crab still answers the wake
word — only Home Assistant is unreachable. Running the very same virtualenv
Python interactively (over SSH, say) succeeds, because that process has a
different responsible app.

**First confirm it really is this**, because Errno 65 reads like a routing
problem. The tell is one process doing both: the agent reaches the internet
happily (`httpx ... huggingface.co "HTTP/1.1 200 OK"` while loading STT models)
and *only* LAN addresses fail. An IPv4 literal failing exactly like the mDNS
hostname is the second tell.

Fix, and **the order matters**:

1. **Make sure the Python binary is code-signed.** This is the step that traps
   people. A `uv`-managed (or pyenv-built) CPython is often *not signed at all*
   — `codesign -dvvv .venv/bin/python` says `code object is not signed at all`.
   TCC cannot identify an unsigned binary, so it can neither prompt for it nor
   remember a grant: the request is denied in silence, no dialog appears, and no
   entry is ever added to the Local Network list. Granting the *other* "Python"
   already in that list does nothing, because it's a different binary. Sign it
   ad-hoc — the dylib as well as the executable:

   ```bash
   PYROOT=$(dirname $(dirname $(readlink -f .venv/bin/python)))
   codesign -s - --force --timestamp=none "$PYROOT/lib/"libpython*.dylib
   codesign -s - --force --timestamp=none "$PYROOT/bin/python3.12"
   codesign -dvvv "$PYROOT/bin/python3.12"   # now shows an Identifier + CDHash
   ```

2. **Restart the job**, then **approve the dialog**. Once the binary has a stable
   identity macOS can finally raise the prompt — it may appear on the machine's
   own screen rather than where you're working, so go and look at it:
   `launchctl kickstart -k gui/$(id -u)/<your job label>`

3. A successful start logs
   `clawlexa.presence: Home Assistant: watching <entity> on <host>`.

Running the same command in a terminal works throughout, which is a misleading
comfort: a foreground process inherits its *terminal's* local-network grant, so
success there says nothing about the launchd job.

Errno 65 here is a permissions symptom, not a routing one — don't go hunting
for a bad IP or an IPv6 problem. A quick way to tell them apart: if an IPv4
literal *and* the mDNS hostname both fail under `launchd` but both succeed in a
terminal, it's this.

**Device connects but the link fails (bridge logs `400 Bad Request`; device logs
`Error read response for Upgrade header`).** If loopback tests pass but the real
device can't complete the handshake, suspect the **macOS Application Firewall**
on the bridge host. It can let the TCP handshake through (the kernel even ACKs
the device's request) yet block the *Python process* from receiving the data, so
`recv()` raises `OSError: [Errno 57] Socket is not connected` and the server 400s
— a very misleading symptom that looks like a protocol bug but isn't.

The firewall is per-binary. Two gotchas: (1) a venv on the python.org framework
Python is a *different* binary from `/usr/bin/python3`; (2) the framework's real
interpreter is the **`Python.app`** executable inside it — allowing
`bin/python3.12` is **not** enough. Allow the right one, then **restart the
bridge** (the firewall decides per process launch):

```bash
PYAPP="$SROOT/Resources/Python.app/Contents/MacOS/Python"   # $SROOT = sys.base_prefix
# e.g. /Library/Frameworks/Python.framework/Versions/3.12/Resources/Python.app/Contents/MacOS/Python
sudo /usr/libexec/ApplicationFirewall/socketfilterfw --add "$PYAPP"
sudo /usr/libexec/ApplicationFirewall/socketfilterfw --unblockapp "$PYAPP"
# then restart: python -m clawlexa_bridge ...
```

(or run the bridge from an already-allowed interpreter). Loopback always works
because it bypasses the firewall — so this only bites the real device.
