"""The bridge between the device link and the MCP agent (Phase 5).

The WebSocket side feeds transcribed utterances in (`submit_utterance`) and the
MCP side pulls them out (`next_utterance`) and pushes speech back (`speak`).
Keeping this state in one small, IO-free-ish object makes the agent loop
unit-testable with fakes — no MCP transport, no real device.
"""
from __future__ import annotations

import asyncio
import logging
import wave
from typing import Awaitable, Callable

from .protocol import TRANSCRIPT_BYTES, set_state_message, show_message, start_turn_message
from .audio import synthesized_wav
from .tts import TTS

log = logging.getLogger("clawlexa.bridge")


class Hub:
    def __init__(self, tts: TTS, send_wav: Callable[[object, str], Awaitable[None]],
                 log_content: bool = False) -> None:
        self._log_content = log_content
        self._tts = tts
        self._send_wav = send_wav        # async (ws, wav_path) -> None
        self._ws = None                  # the active device connection, if any
        self._conv = None                # the connection's Conversation, if any
        self._utterances: asyncio.Queue[str] = asyncio.Queue(maxsize=8)
        self._play_lock = asyncio.Lock()
        self._speakers = set()

    # --- device link side ----------------------------------------------------
    def attach(self, ws, conversation=None) -> None:
        if self._ws is not None and self._ws is not ws:
            raise RuntimeError("device slot occupied")
        self._ws = ws
        self._conv = conversation

    def detach(self, ws) -> None:
        if self._ws is ws:
            self._ws = None
            self._conv = None
            for task in self._speakers:
                task.cancel()
            while not self._utterances.empty():
                self._utterances.get_nowait()

    def owns(self, ws) -> bool:
        return self._ws is ws

    @property
    def device_connected(self) -> bool:
        return self._ws is not None

    async def submit_utterance(self, text: str, ws=None) -> bool:
        """A transcript the device captured — hand it to the waiting agent."""
        if len(text.encode("utf-8")) > TRANSCRIPT_BYTES or (ws is not None and not self.owns(ws)):
            return False
        if self._utterances.full():
            self._utterances.get_nowait()
            log.warning("transcript backlog: dropped 1 oldest entry")
        self._utterances.put_nowait(text)
        return True

    # --- MCP agent side ------------------------------------------------------
    async def next_utterance(self, timeout: float | None = None) -> str:
        """Block until the user speaks, then drain any utterances that piled up
        while the agent was busy and coalesce them into one — so the agent answers
        what was *just* said rather than working through a growing backlog of stale
        snippets (SPEC §7). Raises asyncio.TimeoutError if `timeout` (seconds)
        elapses before the first utterance."""
        if timeout is not None:
            first = await asyncio.wait_for(self._utterances.get(), timeout)
        else:
            first = await self._utterances.get()
        parts = [first]
        while True:  # sweep up everything else already waiting
            try:
                parts.append(self._utterances.get_nowait())
            except asyncio.QueueEmpty:
                break
        if len(parts) > 1:
            log.info("coalesced %d backlogged utterances", len(parts))
        return " ".join(p.strip() for p in parts if p.strip())

    async def speak(self, text: str, more: bool = False) -> None:
        """Synthesize `text`, play it on the device, and return once it has
        ~finished playing — so the agent stays 'speaking' for the whole clip and
        doesn't re-listen over its own voice (half-duplex).

        `more=True` means "this isn't the answer, I'm still working" — a holding
        line while a tool call runs. Without it the conversation treats any
        speech as the finished reply and starts the follow-up silence timer, so
        a slow turn re-armed the wake word *mid-lookup* and the real answer
        played to a crab that had already gone to sleep.
        """
        ws = self._require_ws()
        conv = self._conv
        task = asyncio.current_task()
        self._speakers.add(task)
        try:
            async with self._play_lock:
                if not self.owns(ws):
                    raise RuntimeError("device disconnected")
                async with synthesized_wav(self._tts, text) as wav:
                    if not self.owns(ws):
                        raise RuntimeError("device disconnected")
                    if conv is not None:
                        conv.reply_started()
                    try:
                        await self._send_wav(ws, wav)
                        with wave.open(wav, "rb") as w:
                            play_s = w.getnframes() / w.getframerate()
                        await asyncio.sleep(play_s)
                    finally:
                        if self.owns(ws) and conv is not None:
                            conv.reply_finished(has_more=more or not self._utterances.empty())
        finally:
            self._speakers.discard(task)
        log.info("spoke (%d characters)", len(text))
        if self._log_content:
            log.info("spoken text: %r", text)

    async def end_conversation(self) -> None:
        """The agent signalled the conversation is over (a goodbye) — end it now so
        the device re-arms its wake word instead of waiting out the follow-up
        window. The server's watchdog sends the actual end_turn on its next tick."""
        if self._conv is not None:
            self._conv.end_now()
        log.info("end_conversation requested by agent")

    async def listen(self) -> None:
        """Open a listening window on the device without a wake word (SPEC §7a).
        The device starts streaming; its `audio_begin` opens the conversation on
        this side, so nothing else is needed here. If nobody speaks, the normal
        follow-up window times out and the device re-arms its wake word."""
        await self._require_ws().send(start_turn_message())
        log.info("listen: opened a window on the device (start_turn)")

    async def set_state(self, state: str) -> None:
        """Set the device's ambient status indicator (SPEC §8)."""
        await self._require_ws().send(set_state_message(state))  # raises ValueError on bad state
        log.info("set_state: %s", state)

    async def show(self, text: str) -> None:
        """Push a short line of text to the device's screen."""
        await self._require_ws().send(show_message(text))
        log.info("show (%d characters)", len(text))
        if self._log_content:
            log.info("display text: %r", text)

    def _require_ws(self):
        if self._ws is None:
            raise RuntimeError("no device connected")
        return self._ws
