# clawlexa — Design Spec

> Living document. Update as decisions land. Each section marks **Decided** vs
> **Open** so we can tell at a glance what's still fluid.

## 1. Vision

Give Claude-powered agents a body: a small always-on device that listens for a
wake word, speaks back, and exposes a touch screen for ambient interaction.

clawlexa is **not** an agent itself. It is a peripheral that any agent can
plug into via MCP. MVP target: [iPinch](#mvp-target-ipinch). Designed so
ourclaw, spark, Claude Desktop, or future agents can drop in with no device-side
changes.

## 2. MVP target: iPinch

iPinch is the user's homebrew Claude Code wrapper:
- Runs on a laptop
- Slack is the primary chat surface
- Uses MCP servers for its tooling (architecturally similar to a lighter
  "openclaw")

clawlexa joins iPinch as another MCP server. When the user wakes the device and
speaks, iPinch receives the transcript as if it were a Slack message (or
through a dedicated voice channel — TBD); when iPinch wants to reply audibly,
it calls a `speak` tool.

## 3. Hardware

**Board:** Waveshare ESP32-S3-Touch-LCD-1.85C ([product page][waveshare])

- ESP32-S3R8 (dual-core Xtensa LX7, 8 MB PSRAM, 16 MB flash)
- 1.85" 360×360 round IPS LCD, capacitive touch
- Onboard MEMS microphone
- Onboard speaker driver + small speaker
- WiFi 2.4 GHz + Bluetooth 5 LE
- USB-C, LiPo battery support, RTC
- QMI8658 IMU (orientation / tap detection — bonus)

[waveshare]: https://www.waveshare.com/wiki/ESP32-S3-Touch-LCD-1.85C

Future hardware variants (different enclosures, larger speakers, multiple
mics) should be supported by keeping the firmware's audio + display layer
behind clean interfaces.

## 4. System architecture

```
┌──────────────┐   WiFi      ┌──────────────────┐   MCP    ┌────────────────┐
│  ESP32-S3    │ ─ WebSocket ─▶  Host bridge    │ ─ stdio ─▶  Agent (iPinch │
│  (firmware)  │ ◀── audio ── │  (Python/Rust)  │ ◀── tool ─│   / ourclaw …) │
└──────────────┘             └──────────────────┘  results  └────────────────┘
```

**Decided:**
- Bridge lives on the **same host** as the agent. iPinch runs on a laptop;
  clawlexa-bridge runs there too. No cloud component in v1.
- Bridge speaks MCP to the agent. Device speaks a private bidirectional
  protocol to the bridge.
- Device is responsible for wake-word detection so we don't stream audio
  continuously across the LAN.
- **Transport: WebSocket** (binary frames over TCP). Built-in framing,
  NAT-friendly, easy to debug; `esp_websocket_client` on firmware, `websockets`
  on the bridge. Control = JSON text frames; audio = raw binary frames.
- **Wire audio codec: 16 kHz mono 16-bit PCM** for v1 (no device encoder,
  matches the mic/speaker pipeline, ~256 kbps is fine on a LAN). Opus later.
- **Discovery: mDNS with a hardcoded fallback.** The bridge advertises a
  service (Bonjour/zeroconf) and the device discovers it by type at boot —
  so the bridge's LAN IP can change without reflashing.
  Legacy uses `_clawlexa._tcp`; protected discovery is separate (§4a).
  If discovery finds nothing (mDNS off, or `zeroconf` not installed on the host),
  the device falls back to the Kconfig `BRIDGE_HOST:BRIDGE_PORT`. WiFi creds stay
  in Kconfig for v1 (movable to NVS). Re-discovery happens on reboot (pairs with
  the error-crab tap-to-restart, §7). BT/SoftAP provisioning comes later.
- **Protected link: WSS with pinned bridge trust and a device token.**
  This replaces the trust-the-LAN policy. Discovery supplies an address, not
  identity. Existing firmware remains supported through an explicit insecure
  legacy configuration; protection requires new firmware. Implementation is
  pending the specification approval in §4a.

**Open:**
- When to graduate credential provisioning from Kconfig to NVS/BT.

## 4a. Link and voice-path hardening

**Status: proposed technical specification; approval required before code.**
The protected transport, loopback default, exact tool permissions, preserved
remote listening, resource bounds, audio cleanup and reconnect fixes are selected.
The revised concrete interfaces, limits and validation below require approval.

### Delivery and approval checkpoints

- **Series A: bridge-only fixes, then review.** Implement strict tool/context/
  memory policy, loopback/insecure-bind flags, Python protocol/audio validation,
  hello-before-attachment, connection/backlog limits and lifecycle/privacy fixes.
  Keep the current firmware's legacy hello and PCM exchange working. Do not
  change firmware, add WSS/token mode or change discovery in A, except suppressing
  loopback advertisements.
- **Series B: WSS and firmware.** After A is delivered and the user explicitly
  authorizes continuation, add bridge TLS/token authentication, protected
  discovery, firmware identity/parser/readiness changes and WiFi recovery.
  Do not begin B merely because its design appears in this spec.
- The rules below describe the completed A+B state. In A, apply bridge-side
  rules that need no TLS/token or new firmware. A's active slot is validated
  legacy hello, not an authenticated board; report that limitation explicitly.
- Deliver each series as separate local commits with its own ordered inline
  Git-format patches, tests and remaining operator steps on the same branch.
  Stop for the user's review between the series. Neither checkpoint authorizes
  deployment, private-script edits, production-credential generation or
  reflashing.
- This revised spec needs approval before A starts. A's later delivery must
  state which B protections are still absent, including microphone protection
  against a rogue mDNS responder and the firmware substring-parser fix.

### Behavior and migration

- Keep protocol v1: JSON control messages and binary 16 kHz mono 16-bit PCM.
  Do not change the generic MCP tool names or introduce deployment-specific tools.
- Both bridge entry points default to `127.0.0.1:8765`. Unprotected loopback
  mode serves local development or a separately administered legacy forwarder.
  It does not authenticate a device behind that forwarder.
- A non-loopback bind requires protected mode or `--allow-insecure-lan`.
  Treat hostnames as non-loopback for this check. Log an insecure-mode warning
  even on loopback; never advertise a loopback-only listener over mDNS.
- Protected mode requires `--tls-cert PATH`, `--tls-key PATH` and the
  `CLAWLEXA_DEVICE_TOKEN` environment variable together. Partial configuration,
  unreadable files and combination with `--allow-insecure-lan` fail at startup.
  Use Python's server TLS context with TLS 1.2 minimum.
- Use one independently generated 32-byte token per bridge/device pair,
  represented as 64 lowercase hexadecimal characters. Compare tokens in
  constant time. Do not accept tokens on the command line, in URLs or over
  plaintext `ws://`. Do not generate production secrets during this work.
- New firmware offers `CLAWLEXA_BRIDGE_TLS` (default off),
  `CLAWLEXA_BRIDGE_CA_FILE`, `CLAWLEXA_BRIDGE_SERVER_NAME`,
  `CLAWLEXA_DEVICE_TOKEN` and `CLAWLEXA_SNTP_SERVER`. TLS requires all four
  associated values. Embed the locally supplied trust-anchor PEM; never embed
  the bridge's private key. Keep local provisioning files gitignored.
- With TLS enabled, dial WSS and verify the configured trust anchor, certificate
  dates and configured server name. The name is independent of the discovered
  address, so mDNS may return an IP without changing the expected identity.
  Do not use system-wide CA trust, trust-on-first-use or skip-name verification.
- With a router, terminate TLS at each board's bridge, not at the router.
  Keep the router a raw TCP pipe with source-IP backend selection. The token is
  encrypted and cannot select a backend before bridge decryption. Do not replace
  source-IP routing, parse TLS in the router or introduce shared-room dispatch.
- Run legacy and protected router listeners on distinct configurable external
  ports, forwarding to separate plaintext and TLS loopback bridge processes.
  During migration keep a board on one path at a time. Each bridge validates
  its own board token; an accidental cross-room route must fail closed.
- Advertise protected listeners only as `_clawlexa-tls._tcp`, never under the
  legacy `_clawlexa._tcp` base type. Do not use a different instance name or a
  subtype still visible to the old base-type browse as the separation boundary.
  The private router advertises its external port; forwarded bridges retain
  `--no-mdns`.
- Protected firmware queries only the protected service type and ignores records
  whose port differs from `CLAWLEXA_BRIDGE_PORT`. Its configured-host fallback
  uses that same port and WSS verification. Failure never triggers a legacy
  service query, legacy port or plaintext connection. Spoofed secure records can
  deny service, but cannot establish trust.
- Configure a time source explicitly, normally a LAN SNTP server. Wait at most
  15 s per clock-readiness attempt, then retry with the network recovery loop;
  do not disable date checks when time is unavailable. There is no public NTP
  server default and no automatic plaintext fallback.
- Firmware TLS off retains the current plain-WS hello for existing deployments
  and emits an insecure-mode warning. A token or trust settings supplied in this
  mode are a configuration error. The default generic build needs no secret.
- Document two distinct operator paths: keep old boards on an isolated legacy
  listener/forwarder, or provision trust, time source and token, reflash when
  authorized, and enable WSS on that board's bridge. Use separate listeners for
  a staged migration. Never accept unauthenticated clients on a protected port.
  Wider-bind flags and firmware protection cannot be transparent changes.
- Before rollout, the operator records a target plaintext-listener removal date.
  Retire the legacy listener and its advertisement after all boards pass the
  protected checks. Do not enforce an automatic cutoff before authorized
  reflashing; a missed target requires an explicit operator decision. Old
  firmware remains vulnerable to a rogue legacy responder until migrated.

### Handshake, protocol and admission

- The first complete application message must be `hello`, within 5 s of WS
  establishment. Protected hello adds `v: 1` and `token` to the existing
  `type`, `device` and optional `fw` fields. Legacy hello may omit `v` and must
  omit token; omitted version means v1. Reject repeated hello or unsupported
  versions.
- After validating hello and, in protected mode, the token, reserve the active
  device slot and send the existing v1 welcome. Only then expose the device
  through the hub. Reject a second active device; it must not replace the first.
- Firmware distinguishes transport-connected from application-ready. It sends
  hello after TLS verification, then waits at most 5 s for a valid v1 welcome.
  Local wakes, remote wakes, display commands and playback cannot act before
  readiness. Legacy new firmware also waits for welcome.
- Bound both implementations' complete control messages to 512 UTF-8 bytes and
  binary messages to 4096 bytes. Configure the bridge's receive queue to four
  messages, disable compression, and reject any HTTP Origin header. The device
  protocol has no browser client. Reject oversized outgoing controls before
  sending; report the size limit to the local caller without echoing its text.
- Admit at most four application connections per bridge, including HTTP/hello
  handshakes. The TLS and HTTP handshake timeouts are each 5 s. Only one
  connection can own the active device slot. These are post-TLS application
  admission bounds, not protection against TLS-handshake or network floods.
- Parse complete JSON objects, not substrings. Reject duplicate keys, non-string
  types, invalid known fields and wrong-direction or unknown message types.
  Ignore unknown fields on a recognized message to permit additive v1 metadata.
  Reject trailing non-whitespace data. Do not execute truncated text.
- `audio_begin` requires integer rate/channels/bits equal to 16000/1/16;
  booleans are not integers here. Reject a nested begin. Binary data outside an
  open audio stream is discarded after hello, including frames already in flight
  after `end_turn`. `audio_end` is idempotent when the stream is already closed.
- Complete binary messages contain whole PCM16 samples. Transport fragments may
  split samples; reassemble/carry them without changing sample order. Reject
  incomplete samples at a complete-message boundary. Preserve the VAD's 20 s
  utterance cap and validate its constructor inputs independently.
- Firmware reassembles bounded text fragments before parsing. Dispatch only the
  exact decoded `type`; text in `show` can never trigger `start_turn` or playback.
  Validate display states, 16 kHz mono 16-bit playback and playback durations
  from 0 to 300000 ms. Clip displayed text to the existing display buffer without
  using clipped text as a control frame.
- Close invalid protocol/auth sessions with constant reasons and code 1008;
  use 1009 for oversized messages and 1013 for admission exhaustion.
  Do not reflect input, tokens, paths or exception details in peer-facing errors.
- On disconnect/error/close, clear readiness, stream, pending remote wake, mute,
  fragment and PCM-carry state, and discard queued speaker audio. Drop incomplete
  captured speech instead of submitting it during teardown. Clear the
  disconnected device's queued text.
  A late STT/TTS completion must not publish to or change a successor connection.

### Voice tools and retained data

- `--allow-tool NAME` grants one exact tool name. Default to no tools; built-ins
  require explicit names. Reject wildcard, server-prefix and scoped permission
  expressions in strict mode. Exact naming does not prove a tool is read-only.
- Use the SDK's built-in tool selection to expose only named built-ins, default
  permission mode, and an SDK-options `PreToolUse` hook that denies every unnamed
  call, including MCP tools. `allowed_tools` is auto-approval, not a security
  allowlist. `can_use_tool` alone is insufficient because auto-approved calls
  can bypass it. Install the guard in code, not in loaded settings files.
  Malformed input or validation errors return denial, never permission deferral.
- Set `setting_sources=[]`. Do not load project/user settings, plugins, their
  hooks or additional MCP configuration. Pass only explicitly selected MCP
  servers that own an exact granted `mcp__SERVER__TOOL` name. Match the configured
  server key, not an arbitrary string prefix; reject ambiguous/invalid grants.
  Connected servers may expose other tools, but the guard must deny those calls.
- Disable delegation in strict mode. Do not populate `agents` or load agent
  definitions. Reject grants for delegation tools, including `Task` and `Agent`,
  and deny their execution even if a request otherwise appears named.
- Add repeatable `--context-file PATH` for explicit persona/context text.
  Resolve relative paths from `--brain-cwd` (or the process directory if unset),
  read UTF-8 at startup and append contents to the system prompt in argument
  order. Unreadable/invalid files fail startup. Do not interpret imports or load
  adjacent settings, hooks, agents or MCP files. Automatic CLAUDE.md loading is
  disabled; the operator can name that file explicitly as text.
- Build one guarded options policy for warm-up, ordinary turns and memory saves.
  Keep context ordering stable across session restarts. Unsupported required SDK
  hook/options behavior is a startup error, not a reason to disable the guard.
- In strict mode, `Write` and `Edit` still require exact grants and may run only
  while the driver executes the serialized `end_session()` memory-save turn,
  including idle-save and shutdown. Deny them during warm-up and spoken replies.
  The model cannot enter this phase through a prompt or a tool. Restore the
  phase in a `finally` path on success, failure, timeout and cancellation.
- Their `file_path` must be a nonempty string, resolved relative to the canonical
  brain directory (`--brain-cwd`, or process directory if unset). Permit only
  descendants of its canonical `memory/` directory.
  Resolve existing symlinks and nonexisting-file parents; reject escapes through
  `..`, symlinks or sibling-prefix paths. The memory root itself must remain
  inside the canonical brain directory. Do not grant unscoped Write/Edit.
- Validate memory configuration before starting: `--memory-prompt` in strict
  mode requires explicit `Write` permission and a usable memory directory.
  `Edit` and reads need separate explicit grants when the prompt uses them.
  Log denied/failed memory saves as failures without content, rather than
  claiming persistence from a model's acknowledgement.
- Trusted administrative configuration, explicitly selected context, MCP
  executables and SDK/CLI remain outside this boundary. Path checks assume no
  hostile concurrent filesystem changes; they are not atomic OS sandboxing.
  An independently granted shell or write-capable MCP tool has its own powers.
  General prompt-injection prevention is out of scope.
- `--legacy-broad-tools` explicitly restores the current built-in grants,
  `acceptEdits`, project/user settings and existing MCP permission expressions.
  Warn at startup. Document the private-launcher migration without editing it.
  This compatibility mode does not provide the strict tool or memory boundary.
- Keep at most eight pending transcripts, each at most 4096 UTF-8 bytes. Discard
  an oversized transcript before marking a reply owed. On queue overflow drop
  the oldest, retain the newest, and log only the count. Preserve ordered
  coalescing of the retained backlog.
- Default to transient utterance WAVs. `--recordings-dir PATH` explicitly retains
  captures. Delete default capture files after STT on success, failure and
  cancellation; do not remove them while a worker thread still uses them.
- A synthesized WAV's caller owns deletion after playback or failure. The TTS
  implementation removes incomplete output if synthesis fails. `send_wav`
  never deletes an arbitrary caller-supplied input path.
- `--log-content` opts into transcripts, replies and display text in logs.
  Default logs contain state, sizes and allowlisted cost metrics, not raw
  control frames or arbitrary SDK result fields. Never log tokens or keys,
  including when content logging is enabled. Reject HA URLs with userinfo
  instead of logging credentials through their authority or exception text.
- Pass these options consistently through the voice driver, its private MCP
  subprocess, `run_mcp` and `serve`. Environment-based device authentication
  must reach the subprocess without being copied into argv or logs.

### Recovery, alternatives and boundaries

- WiFi recovery uses one scheduled retry, not a blocking event callback or a
  new task per disconnect. Back off at 1, 2, 4, 8, 16, then 30 s; keep retrying
  at 30 s and reset on a new IP. The bounded delay replaces permanent failure
  after six attempts. Keep peripherals alive during the initial 20 s wait.
- A first successful IP after that wait must still start the bridge link.
  Initialize the link/mic task once, recover later disconnections without
  duplicating tasks, and require a fresh handshake on every connection.
  Keep the existing WebSocket error recovery and wake-gate behavior.
- WSS plus a token avoids custom cryptography and protects audio and subsequent
  controls. A token over WS exposes a reusable credential. A signed-only
  handshake leaves plaintext audio and active relays unprotected. Mutual TLS
  adds device certificate provisioning without a required v1 benefit.
- Preserve remote listening after verified bridge identity in protected mode
  (§7a). Requiring a local wake for every listen would remove ambient greetings.
  Explicit legacy mode still trusts its peer and cannot protect old boards.
- Assumptions for approval: one board per bridge; trusted administrative host
  configuration and LAN time source; the concrete resource limits above suit
  short home voice turns. A network attacker can still deny discovery/time
  service. SNTP is not authenticated; time tampering can affect date checks,
  but cannot replace the pinned trust anchor or expected bridge name.
- Out of scope: live deployment, private drivers, production credential
  generation, reflashing, history rewriting, secure boot/flash encryption,
  certificate revocation infrastructure, and protection from a compromised
  authorized bridge or a person speaking near a board. Leave low-risk historical
  addresses/entity/tool names in history; genericize remaining current examples.
- Rejected alternatives: inherited project settings conflate persona with
  executable policy; explicit context files preserve persona without that
  inheritance. Delegation adds another permission surface and is disabled.
  All-turn memory writes are broader than the selected save-only workflow.
  Router TLS termination exposes plaintext inside the forwarding path; raw
  passthrough keeps endpoint verification at each bridge. A single combined
  implementation removes the selected bridge-first review checkpoint.
- Deliver separate local commits and ordered inline Git-format patches on one
  branch. Do not push or open a PR. The local spec revision requires approval;
  its existence does not authorize implementation.

### Implementation map and validation

- Bridge changes land in `bridge/clawlexa_bridge/` (protocol, server, hub,
  VAD, audio, TTS, HA, CLI and MCP) and `bridge/tools/voice_agent.py`; share
  configuration validation rather than duplicating it across entry points.
  At the pre-hardening baseline, `server.py:120` attaches before hello and
  `vad.py:40` trusts the received rate.
- Firmware changes land in `main/ws.c`, `wifi.c`, `main.c`, `mic_gate.c`,
  Kconfig and CMake wiring. Extract parser, readiness/reassembly and retry
  decisions into pure C modules. Use the same JSON parser in host tests and
  firmware, not a test-only parser. Keep the C board's pinout unchanged.
- **A:** Add bridge tests for legacy hello/PCM compatibility, missing/late hello,
  pre-hello side effects, active-slot takeover, malformed/duplicate JSON,
  zero/negative/huge audio rates, oversize messages, admission/backlog exhaustion,
  stale reconnect work, cleanup on success/error/cancellation and log-content
  opt-in. Exercise the current firmware's actual v1 message shape.
- **A:** With fake SDK/tool executors, deny unnamed `Bash`, `WebFetch`, delegation,
  wrong-prefix MCP calls and server-level grants. Confirm empty settings, no
  agents, filtered MCP servers and the same guard on warm/reply/memory/idle-save.
  Confirm `acceptEdits` is absent. Test explicitly granted Write/Edit across
  phases, traversal/symlink/sibling-prefix escapes, nonexistent-file parents and
  phase reset after errors/cancellation. Test context loading without inherited
  configuration and visible memory-save failure. No paid model calls.
- **A:** Fake SDK tests prove policy decisions/options, not external CLI
  enforcement. Add a local SDK-transport callback test that dispatches a
  `PreToolUse` request to the installed hook. Record tested SDK/CLI versions and
  inspect their hook/permission contract; report any enforcement gap rather than
  claiming a fake proves real tool execution is contained.
- **B:** Test real loopback WSS success, wrong token, untrusted/expired
  certificates, wrong expected name, missing/late hello and pre-auth side
  effects. Test downgrade refusal, Origin rejection and active-device takeover.
  Send WSS through a disposable loopback TCP pipe to prove passthrough without
  router TLS termination. Generate disposable certificates inside tests; do not
  contact a deployed host.
- **B:** Test distinct discovery types, protected-port filtering, no fallback
  to legacy service/WS and wrong-backend token rejection. Preserve direct
  protected-bridge use without a router and the explicit legacy path.
- **B:** Host C tests cover control-looking display text, fragmented/oversize
  controls, invalid playback fields, pre-welcome mic/control suppression,
  fresh-handshake recovery, cleared pending wakes and capped WiFi retry
  scheduling. Mocked IO tests check TLS verification wiring and late-IP startup.
- For **each series**, run bridge `.venv/bin/python -m pytest` from `bridge/`.
  For **B**, also run `cmake -B firmware/tests/host/build -S firmware/tests/host`,
  `cmake --build firmware/tests/host/build` and
  `ctest --test-dir firmware/tests/host/build --output-on-failure` from the root.
  Build both legacy and protected configurations with ESP-IDF v5.4 for ESP32-S3.
  Report toolchain blockers explicitly; a host pass is not a firmware build.
- Audit docs/config for generic values and both migration paths. On hardware,
  the operator must verify valid WSS wake/reply/remote-listen, no microphone output
  to an untrusted responder, and recovery after AP/time-source outages.
  These physical checks are rollout prerequisites, not claims this sandbox can
  establish. Do not flash or contact a board to complete this work.
- A's delivery includes the test results, exact local commits/patches, unresolved
  B risks and operator-only launcher migration instructions. B's delivery adds
  certificate/token/time provisioning, separate router listeners/advertisements,
  per-board migration checks and the checklist for recording the legacy
  retirement target before rollout.

## 5. MCP server surface

The bridge exposes a small set of MCP tools and notifications. Naming TBD;
sketch:

**Tools (agent → device):**
- `speak(text, voice?)` — synthesize and play on device
- `show(content)` — push a status / message / image to the LCD
- `set_state(idle|listening|thinking|speaking|error)` — drives the display's
  ambient indicator
- `listen(timeout_ms?)` — open a listening window without requiring wake word
  (push-to-talk style)
- `stop_speaking()` — interrupt current TTS playback

**Notifications (device → agent, via MCP server-initiated messages or a
polling tool):**
- `utterance_available(text, confidence, audio_ref?)` — wake word fired,
  user spoke, transcript ready
- `touch(event, x?, y?)` — tap / long-press / swipe
- `wake_detected()` — fired the moment the wake word triggers, before STT
  completes (so the agent can pre-empt)
- `device_status(battery, rssi, ...)` — periodic health

**Implemented (Phase 5, v1):**
- **Transport: stdio** (FastMCP) — how an agent normally adds an MCP server.
  `python -m clawlexa_bridge --mcp` runs the device WebSocket server + the MCP
  stdio server on one loop, sharing a `Hub` (utterance queue + speak()).
- **Tools: `wait_for_utterance(timeout_ms?)`** (blocks until the user speaks
  after the wake word; returns the transcript) and **`speak(text)`**. Pull-based
  `wait_for_utterance` resolves the server-push question below — the agent pulls
  rather than the server pushing. In MCP mode the device's transcript goes to the
  agent (no standalone echo); the agent replies via `speak`.
- **`show`/`set_state`** (Phase 6) — a short line of text and the ambient status
  indicator on the LCD.
- **`listen()`** (Phase 6c) — open a listening window without a wake word: the
  bridge sends a `start_turn` control frame and the device streams as though the
  word had fired. Used by the presence greeting (§7a), but deliberately generic.
- Deferred to later phases: `stop_speaking`, and the
  `touch`/`wake_detected`/`device_status` events. HTTP/SSE transport (for a persistent multi-agent bridge) is a later option.

**Open:**
- MCP doesn't have a great story for *server-pushed* notifications to all
  clients yet — sidestepped for v1 via the pull-based `wait_for_utterance`.
- Whether `utterance_available` should fire automatically or whether the agent
  must explicitly `arm()` after a wake event.

## 6. Voice pipeline

```
mic ─▶ ring buffer ─▶ wake-word model ─▶ (on trigger) ─▶ stream to bridge
                                                        │
                                                        ▼
                                              bridge: VAD ─▶ STT ─▶ MCP event
                                                                       │
                                                        ┌──────────────┘
                                                        ▼
                                              agent reply text
                                                        │
                                              bridge: TTS ─▶ stream to device
                                                        │
                                                        ▼
                                              device: I²S out ─▶ speaker
```

**Decided:**
- Wake word runs on-device. Audio leaves after a wake, a tap or a bridge-opened
  listening window (§7a), subject to link readiness (§4a).
- STT and TTS run on the bridge (CPU/GPU is free there; keeps firmware lean).
- Half-duplex for v1 (no barge-in while clawlexa is speaking). Full-duplex
  with echo cancellation is a stretch goal. A wake opens a **multi-turn
  conversation window** (see §7): the user can take several turns without
  repeating the wake word; the bridge ends the conversation on silence.
- Device audio I/O is **16 kHz / 16-bit mono PCM** over I²S. The 1.85C has **no
  I²C codec** (the Waveshare demo's ES8311/ES7210 config is KORVO-derived and
  does not match this board): playback is a **PCM5101A** I²S DAC → NS8002 amp;
  capture is an **ICS-43434** I²S MEMS mic on a separate I²S bus. No codec
  component needed — plain I²S TX/RX. See [hardware/PINOUT.md](./hardware/PINOUT.md).
- **STT: local `faster-whisper`** on the bridge (offline, no API keys, private;
  fast on Apple Silicon). **TTS: local `Piper`** (offline, no keys). Both sit
  behind a small interface so a cloud engine can drop in later; engine choice is
  configurable. v1 is all-local.
- **Endpointing: server-side VAD** on the bridge (energy-based for v1) — the
  device streams; the bridge segments utterances on silence.

**Open:**
- Whether to add cloud STT/TTS options (better TTS voices) behind the interface,
  and a config knob to pick the engine — deferred until the local path works.

## 7. Wake word

Goal: detect the device's name continuously without streaming audio, with low
enough CPU/power that it can run alongside the rest of the firmware.

Candidates:

| Option            | Pro                                                   | Con                                          |
|-------------------|-------------------------------------------------------|----------------------------------------------|
| **ESP-Skainet**   | First-party Espressif, ESP32-S3 optimized (HiFi MAC) | Custom wake words via Espressif's portal (turnaround ~weeks) |
| **microWakeWord** | Open source, train your own via Colab, used by ESPHome | Slightly higher latency, fewer pre-built models |
| **Porcupine**     | Excellent accuracy, easy training UI                 | Commercial license required beyond personal use |

**Decided (Phase 4):**
- **Engine: microWakeWord.** Open source (Apache-2.0), runs on the ESP32-S3 via
  TFLite-Micro, custom words trained yourself in a free Colab notebook (no
  account). It's what ESPHome / Home Assistant voice satellites use. *We
  originally tried Porcupine (Picovoice) for its instant custom keyword, but
  reversed it: Picovoice requires a B2B "valid company email" signup and a
  commercial license — incompatible with an open-source project.* ESP-SR/WakeNet
  was the other option but can't do a custom word without Espressif's slow portal.
- **Wake word: `clawlexa`** for the generic build (3 syllables, detection-
  friendly, on-brand). The model is a **committed `.tflite` asset** — it's ours,
  Apache-licensed, so we check it into the repo and cloners get a working wake
  word with no setup. A different word (e.g. iPinch → `hey pinchy`) is a **model
  swap**: retrain via the notebook, drop in the new `.tflite`, point a config knob
  at it. No per-clone manual step for the default word.
- **Bring-up plan.** De-risk the firmware integration first with a *pre-trained*
  community model (e.g. "okay nabu" / "hey jarvis"), prove the on-device pipeline
  end-to-end, then swap in the trained `clawlexa` model. The custom word is then
  just a file, not a blocker.
- **Gating architecture.** The wake detector flips a small device-side state
  machine LISTENING→STREAMING; the mic only streams after the word fires,
  and returns to LISTENING when the conversation ends. The transition logic is a
  pure, host-tested core (`wake_gate`); the detector and the IO (start/stop
  streaming) are the swappable edges.
- **Multiple wake phrases (Phase 4c).** One device, several ways to summon it —
  e.g. `hey pinchy`, `hey iPinch`, `iPinch`. microWakeWord is one model per
  phrase, so this is **N models OR-ed**: each phrase trained and tuned
  independently with its own cutoff, all fed the same feature stream, and the
  first to cross its threshold wins. The alternative — one model trained on every
  phrasing — costs one inference instead of N, but broadens the decision boundary
  and forfeits per-phrase tuning, which matters most when the phrases differ in
  length. ESPHome takes the N-model route too.
  The structure already suits it: `StreamModel` is a class and the firmware
  already runs **two** models (the wake word plus a VAD gate); arenas live in
  PSRAM (only ~1 KB of internal RAM each) and models are ~59 KB of flash against
  ~1.4 MB free. So neither RAM nor flash is the limit — **CPU is**. Each slice
  runs every model, so N is bounded by what fits in the 10 ms feature cadence
  alongside WiFi, LVGL and the audio path. That budget is currently unmeasured,
  which is why Phase 4c starts by measuring it rather than by adding models.
  Short phrases are the risk, not the cost: a bare two-syllable `iPinch` has no
  carrier and collides with ordinary speech ("pinch"), so it earns its slot only
  if the measured false-accept rate says it does — see §7's 3-syllable note.
- **Multi-turn conversation window (Phase 6b).** A wake opens a *conversation*,
  not a single turn: after the agent's reply plays, the mic keeps streaming for a
  follow-up window (~12 s) so the user can continue without repeating the
  wake word; silence past the window re-arms the wake detector (a spoken farewell
  ends it immediately — see below). **Conversation
  end is bridge-driven**, not device-driven — the bridge owns the VAD and sees
  the agent's activity, so it decides when the conversation is idle and sends an
  `end_turn` control frame; the device then stops streaming and returns to
  wake-gated LISTENING. This keeps the firmware dumb (no on-device silence
  timing) and makes the window logic Python/Layer-3-testable. The window
  **pauses while the agent is thinking or speaking** — a pending reply never
  times out into a re-arm (this also retires the old device-side 10 s no-reply
  timeout, which was too short for a cold-start first turn); a longer safety
  timeout covers an agent that never replies. The pure `wake_gate`
  (LISTENING↔STREAMING) is unchanged; only the trigger for TURN_END moves from
  device-side `play_end` to the bridge's `end_turn`. Utterances spoken while the
  agent is thinking already queue on the bridge (`Hub._utterances`); when the
  agent is ready it drains the whole queue and **coalesces** it into one turn, so
  "fire off two thoughts" works without a re-wake *and* a slow/erroring turn can't
  build a growing backlog where the agent keeps answering stale snippets. A
  transcript-level **noise gate** (`looks_like_noise`) drops STT hallucinations
  (one short word repeated, e.g. "yeah yeah yeah…") before they queue, and the VAD
  threshold is set above room-noise/echo. Barge-in (talking over the reply) still
  needs AEC — deferred to Phase 8.
- **Natural conversation end (goodbye).** Rather than always waiting out the
  silence window, the conversation ends the moment it's clearly over: the agent
  appends a `<end>` sentinel to its reply when it judges the chat done (stripped
  before TTS), and the host also matches farewell phrases in the user's transcript
  as a backstop. Either calls the `end_conversation` MCP tool →
  `Conversation.end_now()` → the watchdog sends `end_turn` immediately, so after a
  "bye" the device re-arms right after the farewell plays instead of sitting
  attentive for the full window.

## 7a. Ambient triggers — presence-driven greetings

Everything up to here starts with the *user*: a wake word or a tap. An **ambient
trigger** lets the room start the conversation instead. The first one: a presence
sensor in the study — walk in after a real absence and clawlexa greets you and
opens a listening window, so answering needs no wake word.

**Decided (Phase 6c):**

- **Source: Home Assistant, subscribed not polled.** The bridge opens HA's
  WebSocket API (`/api/websocket`) with a long-lived access token and subscribes
  to `state_changed` for one configured entity. Push, so the greeting lands as
  you walk in rather than up to a poll interval later, and the decision logic
  stays in this repo (Layer 3 testable) instead of being split into automation
  YAML on the HA side. A `PresenceSource` interface keeps HA swappable — an HTTP
  webhook from an HA automation, or a different home-automation system, drops in
  behind the same interface, and tests use a fake.
- **"After a while" is a policy, not a sensor reading.** `GreetingPolicy` is a
  pure state machine with an injectable clock: the room must have been **clear
  for ≥ 30 min** before an occupied edge counts as an *arrival*, and greetings are
  suppressed during **quiet hours (22:00–08:00)**, while a conversation is already
  open, and within a minimum gap of the last greeting (debounce for a flickering
  or double-firing sensor). Same shape as `Conversation` — no IO — so "stepped out
  for coffee, came back" is testable without a sensor or a device.
- **The greeting is canned; the conversation is not.** A short, rotating,
  time-of-day-aware line plays immediately from the bridge — no LLM, no cost, no
  cold-start pause between the door and the hello. Only if the user actually
  answers does the warm Claude session spin up and the normal voice loop take
  over. Walking past the study fifty times a day must not cost fifty primed
  sessions (see the voice-cost work in Phase 5b).
- **Bridge-opened listening window (`start_turn`).** A new control frame: the
  bridge tells the device to start streaming as though the wake word had fired.
  This implements the `listen()` tool deferred in §5; `wake_gate` is untouched
  (a remote wake raises the same `WAKE_EV_WAKE` as a local one), and the existing
  conversation window plus `end_turn` re-arms the wake word by itself when
  nobody answers the greeting.
  Protected firmware honors this only after bridge identity verification and a
  completed welcome handshake (§4a). No extra local wake/button is required.
  Explicit legacy firmware retains the unauthenticated behavior.
- **Where the pieces live.** The reusable, testable halves — the policy and the
  HA source — live in the bridge package (`presence.py`, `ha.py`); the wiring
  (what to say, when to hand off to the brain) lives in the voice driver
  (`tools/voice_agent.py`) with the rest of the agent-facing behavior. The MCP
  surface gains only the generic `listen()` — no presence-specific tool — so
  another agent isn't forced to adopt our greeting policy.

**Open:**
- Whether presence belongs on the MCP surface at all (e.g. a `wait_for_event`
  that yields presence edges as well as utterances) so a *second* agent can react
  to the room, or whether it stays a voice-driver concern. Deferred to Phase 7;
  v1 keeps the MCP surface at the generic `listen()`.
- Other ambient triggers (a calendar event, a doorbell, a long build finishing)
  reuse the same shape. None are in scope for v1.

## 8. Display & touch

Phase 1 ambition is minimal: a single status indicator (color + small icon +
optional caption) reflecting `idle | listening | thinking | speaking | error`.

Later: agent-pushed content (a generated image, a Slack message preview, a
calendar reminder), tap-to-confirm flows, swipe to dismiss.

**Decided:**
- Display state is driven by the agent via `set_state` / `show`, not inferred
  on-device. Keeps the firmware dumb.
- **UI framework: LVGL**, via the `esp_lvgl_port` managed component (LVGL 9).
  Hand-rolling anti-aliased arcs/text on a round panel isn't worth it, and the
  eventual status indicator (§8 "Later") wants a real widget toolkit. Panel
  driver is `esp_lcd_st77916` (QSPI); touch is `esp_lcd_touch_cst816s`.
- **Panel reset is gated by a PCA9554 IO expander** (not a direct GPIO) — the
  init path must pulse LCD reset through the expander before talking to the
  ST77916, and pass `reset_gpio_num = -1` to the panel driver. See
  [hardware/PINOUT.md](./hardware/PINOUT.md) for the confirmed C-variant pin
  map.

**Open:**
- How to represent "agent is thinking" visually on a round screen — a
  rotating arc seems obvious.

## 9. Firmware stack

**Decided:**
- **ESP-IDF + `idf.py`** (no PlatformIO wrapper). Espressif's first-party
  stack, used by their own examples and by `pytest-embedded`. Audio
  peripherals, LVGL port, and the wake-word libraries (ESP-Skainet,
  microWakeWord) all target IDF directly.
- Target **ESP-IDF v5.4+** (board needs S3R8 / QSPI display support).
- **Managed components** (via `idf_component.yml`) for everything we can —
  display driver, touch driver, LVGL port, audio codec — rather than vendoring
  Waveshare's demo wholesale. Vendored code rots.

**Open:**
- Whether to ever vendor pieces of the Waveshare factory demo for things the
  component registry doesn't cover yet.

## 10. Bridge stack

**Decided:**
- **Python** for v1 — `mcp` SDK exists, `websockets` for the device link, easy
  STT/TTS libs later, fast iteration. Lives in `bridge/`.
- Ships as a **one-shot runnable script/module** for v1 (`python -m clawlexa_bridge`
  or similar); a `pipx`-installable CLI can come later.

**Open:**
- Packaging polish (pipx/entry-point) and config file format — deferred until
  the bridge does more than echo the link.

## 10a. Testing strategy

Three layers, with explicit boundaries so each has a job to do and we don't
end up with one slow flaky suite.

**Layer 1 — host unit tests (firmware logic).** Pure C modules with no
ESP-IDF / hardware dependencies. Compiled with the host toolchain and Unity,
run as a normal binary. Fast (<1s), runs in CI on every push, no board
required. Lives in `firmware/tests/host/`.

**Layer 2 — on-device integration tests.** `pytest-embedded` drives a real
ESP32-S3 over USB-serial, asserts on log output and serial responses. Slow
(seconds), requires the board, run by humans pre-merge for now. Lives in
`firmware/tests/pytest/`. Self-hosted HiL CI is a stretch goal.

**Layer 3 — bridge unit tests.** Standard `pytest` for the host bridge, with
fakes for the device-side protocol. Lives in `bridge/tests/` (Phase 2+).

**Rules of the road:**
- Anything that can be tested at Layer 1 *must* be — i.e. protocol parsers,
  state machines, ring buffers, codec framing. Don't put non-IO logic inside
  IO modules.
- Layer 2 tests assert *observable* behavior (boot logs, serial responses),
  not internals.
- Every PR has at least one test added or modified, unless it's purely
  documentation. CI enforces no regressions; reviewers enforce the spirit.

## 11. Repo layout (intended)

```
clawlexa/
├── firmware/        # ESP-IDF project for the device
├── bridge/          # Host-side MCP server + device protocol
├── wakeword/        # Training notebooks + model artifacts
├── hardware/        # Pinouts, enclosure notes, BOM
├── docs/            # Diagrams, screenshots, decisions
├── SPEC.md
├── CLAUDE.md
└── README.md
```

Nothing in here yet — created as each phase starts.

## 12. Roadmap

- [ ] **Link and voice-path hardening** (§4a): protected WSS/token mode,
      explicit legacy migration, exact tool permissions, protocol/resource
      bounds, transient audio and reconnect recovery. Revised spec awaits
      approval. Deliver A bridge-only fixes, then user review before B WSS and
      firmware; neither delivery authorizes deployment or reflashing.
- [x] **Phase 0** — repo + spec
- [x] **Phase 1** — Hardware bring-up: display "hello" (LVGL/ST77916) + touch
      (CST816); play a WAV from flash through the speaker (PCM5101A DAC); capture
      mic (ICS-43434) to a WAV over USB serial via `firmware/tools/capture_mic.py`.
- [x] **Phase 2** — WiFi (station) + device↔bridge WebSocket transport. Mic
      streams to the bridge (saved as WAV); bridge streams PCM back to the
      speaker (verified via a mic→bridge→speaker echo loopback).
- [x] **Phase 3** — Bridge does STT and TTS round-trip (no agent yet — just a
      loop-back: "you said X"). **3a (STT)** faster-whisper; **3b (TTS talk-back)**
      Piper, both verified live (speak → device → STT → "You said: X" → device
      speaks it). **3c**: device streams the mic continuously (a FreeRTOS task,
      no boot-time timing race); the bridge endpoints utterances with energy VAD
      (`vad.py`); half-duplex — the device mutes its mic across the bridge's
      playback (`mic_gate`, host-tested). 3a/3b's racy once-per-boot trigger is
      retired.
- [~] **Phase 4** — Wake word on device. Audio only streams post-trigger.
      **Firmware DONE + verified** (microWakeWord via esp-tflite-micro): device
      listens locally, and only after the wake word fires does it stream the
      command to the bridge, get a spoken reply, and return to silent listening
      (`wake_detector` + `wake_gate` gating `mic_stream_task`). Bring-up word is
      `okay nabu`; remaining: train + swap in a custom `clawlexa` model (reusable
      trainer so iPinch can mint `okay iPinch`), and write the README docs.
- [~] **Phase 5** — MCP server wrapper around the bridge. Wire to iPinch.
      **Bridge MCP server done + verified live** (`--mcp`, stdio): `wait_for_utterance`
      + `speak` over a shared `Hub`. A demo MCP agent (`bridge/tools/mcp_demo.py`)
      drove the device end-to-end — wake → command → agent picks a reply → spoken
      back. Build-time integration tests cover the protocol path. Remaining: wire
      the real iPinch (swap `demo_reply` for its LLM); minor: wake word can bleed
      into the transcript.
- [x] **Phase 6** — Display states + basic touch. **Done + verified on device:**
      `set_state`/`show` MCP tools → LVGL per-state color + an ASCII crab face per
      mood (sleeping/attentive/pondering/happy/x-eyes), agent-driven. Touch fixed
      (CST816 EXIO0/1 reset) and wired: **tap-to-talk** (a tap opens a turn like
      the wake word) + tap-to-cancel, debounced. Optional follow-ups: bitmap crab
      icons (ASCII is the no-asset fallback); a mute gesture; and a small tap
      dead-zone right after a reply — taps are dropped during the half-duplex
      mute tail (~300 ms past playback); fix is to queue the tap (don't clear the
      flag while muted) so it fires when the mute clears.
- [ ] **Phase 4c** — Multiple wake phrases (§7). Sequenced so the unknown comes
      first: (a) **instrument** the wake path — per-model inference time and the
      share of the 10 ms slice budget consumed — so "how many models fit" is
      measured, not guessed, and a regression is visible; (b) **prove the trainer
      end-to-end** with a single custom phrase (`hey pinchy`) swapped in for
      `okay nabu` — no custom model has ever run on the device, and the training
      README warns it takes iteration, so doing that once beats doing it three
      times blind; (c) generalise the detector from one `#define`'d model to a
      **table** of {model, cutoff, window, name}, returning *which* phrase fired
      (useful later — the crab could answer differently to its formal name than
      its nickname); (d) add phrases while watching the measured load, and let
      the false-accept rate decide whether a bare `iPinch` earns its slot.
      Extract the sliding-window verdict (probabilities in, fired/not out) into a
      pure host-tested core while doing (c) — it is the one piece of this that
      does not need a board, and it is currently welded inside `StreamModel`.
      **(a) done 2026-09-09.** Measured baseline, two models: **30% of the 10 ms
      slice** — preprocessor 1168 us, `okay nabu` 1208 us, VAD 720 us, leaving
      ~6.9 ms headroom. An extra wake model costs ~1.2 ms/slice (~12%), so three
      phrases plus VAD lands near **54%** and roughly five more would saturate.
      Take the average as the budget, not the worst case: every model shares
      `stride=3`, so their invokes align and the busy slice is already ~7 ms
      typical (13 ms at the observed maxima). That overshoot is absorbed because
      the mic delivers 16 ms frames into a sample backlog — which is exactly why
      the target should be comfortable average headroom, not a filled budget.
- [~] **Phase 6b** — Conversation flow: a wake opens a multi-turn window so
      follow-ups need no re-wake. Conversation end is **bridge-driven** (the
      bridge sends `end_turn` after ~12 s of real silence, or immediately on a
      goodbye — `<end>` sentinel from the agent or a farewell phrase from the
      user; the window pauses while the agent is thinking/speaking). Think-time
      utterances already queue on the bridge. `wake_gate` is unchanged — only the
      TURN_END trigger moves from device `play_end` to the bridge `end_turn`.
      Barge-in deferred to Phase 8.
- [ ] **Phase 6c** — Ambient presence greeting (§7a): a Home Assistant presence
      sensor in the study starts the conversation. The bridge subscribes to HA's
      WebSocket API, a pure `GreetingPolicy` decides when an arrival is worth
      greeting (clear ≥30 min, quiet hours 22:00–08:00, debounced, never over a
      live conversation), and a canned time-of-day line plays before a
      bridge-opened listening window (`start_turn`, the `listen()` tool) lets the
      user answer with no wake word. The brain only wakes if they do.
- [~] **Phase 6d** — Tool-using voice turns: let the agent actually answer "where
      are we with X" from its vault. The voice prompt permits lookups; the
      selected hardening policy makes actual tool access exact and opt-in (§4a).
      Earlier, the brain promised to "go and look it up" and then ended the turn,
      leaving the device to fall asleep on a waiting user.
      Needs a **holding line + a `working` affordance** (a spoken "let me check"
      and a distinct crab, since a long pause is indistinguishable from a hang),
      the conversation window held open
      for the duration, and — the bulk of the work — the failure modes: the API
      timing out, the network dropping mid-look-up, a turn that simply runs
      forever, and the token budget running out part-way. Every one of those has
      to end in the crab *saying something* and returning to a sane state, never
      in silence. Cost matters too: tool turns are the expensive kind, and voice
      turns already bill well above their logged tokens (see §10 open item).
      **Done:** MCP servers reach the brain (`--mcp-config`), tools are named
      individually (`--allow-tool`, read-only to start — a misheard sentence must
      not act on the world), a holding line covers the silence (`--holding-after`),
      the two timeouts are ordered and pinned by a test, and `--max-budget-usd`
      caps a runaway turn. Verified live: "where are we with the robot body
      project" now answers from the vault, and "what's the temperature in the
      study" from Home Assistant, both in 8-10 s.
      **Remaining:** the other failure modes — API timeout, network drop
      mid-lookup, a turn that never returns — still need to end in speech rather
      than silence; a distinct `working` crab if the audible cue proves not
      enough; and write-capable tools once read-only has earned trust.
- [ ] **Phase 7** — Second-agent integration (ourclaw or Claude Desktop) to
      prove the MCP boundary is real.
- [ ] **Phase 8+** — Stretch: barge-in, on-screen content from agent, IMU
      gestures, battery-life tuning, custom enclosure.

## 13. Non-goals (v1)

- Multi-room / multi-device fleets.
- Speaker identification or voice biometrics.
- Doing the agent loop on-device — clawlexa is always a peripheral.
- Privacy-preserving STT/TTS by default — we'll document the trade-off and
  let users pick local models, but cloud is fine for MVP.

## 14. Open decisions, consolidated

A single list to make easy to triage; each links to its section above.

- [x] ~~Device↔bridge transport~~ → WebSocket (binary frames) (§4)
- [x] ~~Audio codec on wire~~ → 16 kHz mono PCM for v1; Opus later (§4)
- [x] ~~Device discovery / pairing~~ → mDNS with a Kconfig fallback locates the
      bridge, not its identity; separate legacy/protected types (§4a). WiFi
      creds still Kconfig; BT/SoftAP later (§4)
- [x] **Decided: protected link** → WSS with pinned bridge trust and a device
      token; explicit legacy mode, no protected-mode downgrade (§4a)
- [x] **Decided: bridge bind default** → loopback; explicit insecure-LAN override
      for unprotected wider binds (§4a)
- [x] **Decided: hardening scope** → strict parsing/audio validation, bounded
      messages/admission/backlog, transient audio with retention/content-log
      opt-ins, reconnect-state cleanup and bounded WiFi retry delay (§4a)
- [ ] MCP push-notifications mechanism (§5)
- [x] ~~STT engine default~~ → local `faster-whisper` (cloud later) (§6)
- [x] ~~TTS engine default~~ → local `Piper` (cloud later) (§6)
- [x] ~~Endpointing~~ → server-side VAD on the bridge (§6)
- [x] ~~Ambient trigger source~~ → Home Assistant WebSocket subscription, behind
      a `PresenceSource` interface (§7a)
- [x] ~~Greeting text~~ → canned, time-of-day; the brain wakes only if the user
      answers (§7a)
- [x] ~~Bridge-initiated listening~~ → `start_turn` control frame = the `listen()`
      tool; verified bridge identity in protected mode, no extra local wake;
      `wake_gate` unchanged (§7a)
- [ ] Presence on the MCP surface (a `wait_for_event`) vs voice-driver-only (§7a)
- [x] **Decided: voice tools** → exact named execution permissions by default,
      SDK-level deny guard, no inherited settings/delegation, selected MCP
      servers and explicit context files; legacy broad-tools opt-in (§4a).
- [x] **Decided: memory writes** → explicit Write/Edit grants, canonical memory
      directory only, driver-controlled memory-save phase only (§4a)
- [x] **Decided: protected routing/discovery** → each bridge terminates TLS;
      raw TCP router retains source-IP backend routing, with separate protected
      and legacy ports/service types (§4a)
- [x] **Decided: delivery order** → A bridge-only fixes, then review before
      B WSS and firmware; local commits/inline patches, no deployment (§4a)
- [x] **Decided: legacy retirement** → operator records target date before
      rollout; retire plaintext after all boards pass protected checks (§4a)
- [ ] Wake-word engine: microWakeWord vs ESP-Skainet (§7)
- [ ] Actual wake word phrase (§7) — and how many, once Phase 4c has measured
      what the CPU budget allows
- [x] ~~On-device UI framework~~ → LVGL via `esp_lvgl_port` (§8)
- [x] ~~Firmware framework~~ → ESP-IDF + `idf.py`, v5.4+ (§9)
- [x] ~~Bridge language~~ → Python, shipped as a one-shot script for v1 (§10)
