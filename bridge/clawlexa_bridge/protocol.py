"""Wire protocol for the device <-> bridge WebSocket link (v1).

Control messages are JSON **text** frames, each an object with a "type" field.
Audio will travel as raw binary frames (Phase 2c). Keeping the encode/parse
logic here (pure, no I/O) makes it unit-testable without a socket or a device.
"""
from __future__ import annotations

import json
from typing import Any

PROTOCOL_VERSION = 1
CONTROL_BYTES = 512
BINARY_BYTES = 4096
TRANSCRIPT_BYTES = 4096


class MessageTooLarge(ValueError):
    pass


def encode_message(msg: dict) -> str:
    raw = json.dumps(msg, ensure_ascii=False)
    if len(raw.encode("utf-8")) > CONTROL_BYTES:
        raise MessageTooLarge("control message exceeds 512 bytes")
    return raw


def validate_audio(rate, channels, bits) -> None:
    if any(type(value) is not int for value in (rate, channels, bits)):
        raise ValueError("invalid audio format")
    if (rate, channels, bits) != (16000, 1, 16):
        raise ValueError("invalid audio format")


def welcome_message() -> str:
    """The bridge's reply to a device 'hello'."""
    return encode_message(
        {"type": "welcome", "bridge": "clawlexa-bridge", "v": PROTOCOL_VERSION}
    )


def play_begin_message(rate: int, channels: int, bits: int,
                       ms: int | None = None) -> str:
    """Tell the device a run of binary PCM frames (to play) is starting.

    `ms` is the clip's playback duration. The device uses it to mute its mic for
    the whole reply (half-duplex) — muting only until play_end's timing releases
    too early, because play_end arrives when the audio is queued, not when the
    speaker has finished playing it, so short replies would echo back.
    """
    msg = {"type": "play_begin", "rate": rate, "channels": channels, "bits": bits}
    validate_audio(rate, channels, bits)
    if ms is not None:
        if type(ms) is not int or not 0 <= ms <= 300000:
            raise ValueError("invalid playback duration")
        msg["ms"] = ms
    return encode_message(msg)


def play_end_message() -> str:
    return encode_message({"type": "play_end"})


def end_turn_message() -> str:
    """Tell the device the conversation is over — stop streaming and re-arm the
    wake word. A wake opens a *conversation* (possibly several turns); the bridge
    decides it has gone idle and sends this so the firmware doesn't need its own
    silence timers (SPEC §7, multi-turn conversation window)."""
    return encode_message({"type": "end_turn"})


def start_turn_message() -> str:
    """Tell the device to open a listening window *without* a wake word — start
    streaming as though the word had fired. This is the `listen()` tool of SPEC
    §5, used by ambient triggers like the presence greeting (§7a). The device
    queues it across the mute tail of a clip we just spoke, and the usual
    conversation window / `end_turn` path closes it again if nobody answers."""
    return encode_message({"type": "start_turn"})


# The device's ambient status indicator (SPEC §8). Agent-driven via set_state.
DISPLAY_STATES = ("idle", "listening", "thinking", "speaking", "error")


def set_state_message(state: str) -> str:
    """Tell the device which ambient status to show. Raises ValueError on an
    unknown state so a bad agent call fails loudly rather than silently."""
    if state not in DISPLAY_STATES:
        raise ValueError("unknown display state")
    return encode_message({"type": "set_state", "state": state})


def show_message(text: str) -> str:
    """Push a short line of text to the device's screen."""
    if not isinstance(text, str):
        raise ValueError("display text must be a string")
    return encode_message({"type": "show", "text": text})


def parse_message(raw: str) -> dict[str, Any]:
    """Parse a JSON control frame into a dict.

    Accept only device-to-bridge messages; additive metadata is ignored.
    """
    if not isinstance(raw, str):
        raise ValueError("control message must be text")
    if len(raw.encode("utf-8")) > CONTROL_BYTES:
        raise MessageTooLarge("control message exceeds 512 bytes")

    def unique_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def reject_constant(value):
        raise ValueError("invalid JSON constant")

    try:
        msg = json.loads(raw, object_pairs_hook=unique_pairs, parse_constant=reject_constant)
    except (ValueError, RecursionError) as exc:
        raise ValueError("invalid JSON control") from exc
    if not isinstance(msg, dict):
        raise ValueError("control message must be a JSON object")
    mtype = msg.get("type")
    if not isinstance(mtype, str) or mtype not in ("hello", "audio_begin", "audio_end"):
        raise ValueError("invalid control type")
    if mtype == "hello":
        if (not isinstance(msg.get("device"), str) or not msg["device"]
                or ("fw" in msg and not isinstance(msg["fw"], str))
                or type(msg.get("v", 1)) is not int or msg.get("v", 1) != 1
                or "token" in msg):
            raise ValueError("invalid legacy hello")
    elif mtype == "audio_begin":
        validate_audio(msg.get("rate"), msg.get("channels"), msg.get("bits"))
    return msg
