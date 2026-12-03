"""WebSocket server the clawlexa device connects to.

Phase 2b: accept the device, handle the hello -> welcome handshake, and log
frames. Binary (audio) frames are logged as a placeholder until Phase 2c.
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import os
import re
import wave
from collections import Counter

import websockets

from .audio import AudioRecorder, complete_thread, synthesized_wav
from .conversation import Conversation
from .config import validate_bind
from .discovery import advertise
from .protocol import (BINARY_BYTES, TRANSCRIPT_BYTES, MessageTooLarge,
                       end_turn_message, parse_message, play_begin_message,
                       play_end_message, welcome_message, validate_audio)
from .stt import STT, WhisperSTT
from .tts import TTS, PiperTTS
from .vad import Endpointer

log = logging.getLogger("clawlexa.bridge")

# Bytes of PCM per binary frame sent to the device (512 samples @ 16-bit).
PLAY_CHUNK_BYTES = 1024


class ConnectionSlots:
    def __init__(self):
        self.connections = set()
        self.active = None

    def claim(self, ws):
        if self.active is not None:
            return False
        self.active = ws
        return True

    def release(self, ws):
        if self.active is ws:
            self.active = None


class LinkProtocol(websockets.WebSocketServerProtocol):
    def __init__(self, *args, slots, **kwargs):
        super().__init__(*args, **kwargs)
        self.slots = slots
        self.admitted = False
        self.handler_started = False

    def connection_made(self, transport):
        self.admitted = len(self.slots.connections) < 4
        if self.admitted:
            self.slots.connections.add(self)
        super().connection_made(transport)

    def connection_lost(self, exc):
        if not self.handler_started:
            self.slots.connections.discard(self)
        self.slots.release(self)
        super().connection_lost(exc)


def reply_text(transcript: str) -> str:
    """The phrase the bridge speaks back for a given transcript (3b loopback)."""
    return f"You said: {transcript}"


def looks_like_noise(text: str) -> bool:
    """True for transcripts that are almost certainly STT hallucination on
    silence/echo rather than real speech — chiefly the "yeah yeah yeah…" style
    where one short word dominates the whole utterance. Conservative: genuine
    speech isn't mostly a single repeated token, and short utterances (which might
    be a real "bye" or "yes") are always let through."""
    words = re.findall(r"[a-z']+", text.lower())
    if len(words) < 4:
        return False  # too short to judge as repetition
    _, count = Counter(words).most_common(1)[0]
    return count / len(words) >= 0.5


async def send_wav(ws, path: str) -> None:
    """Stream a WAV to the device to play: play_begin -> binary PCM -> play_end."""
    with wave.open(path, "rb") as w:
        rate, channels, bits = w.getframerate(), w.getnchannels(), w.getsampwidth() * 8
        validate_audio(rate, channels, bits)
        nframes = w.getnframes()
        if nframes > rate * 300:
            raise ValueError("playback exceeds 300 seconds")
        data = w.readframes(nframes)
        if len(data) != nframes * channels * (bits // 8):
            raise ValueError("incomplete playback data")
    ms = round(nframes * 1000 / rate)  # so the device can mute for the full reply
    await ws.send(play_begin_message(rate, channels, bits, ms=ms))
    for i in range(0, len(data), PLAY_CHUNK_BYTES):
        await ws.send(data[i:i + PLAY_CHUNK_BYTES])
    await ws.send(play_end_message())
    log.info("sent %d bytes of PCM (%d ms) to device for playback", len(data), ms)


async def _handle_utterance(ws, pcm: bytes, rate: int,
                            stt: STT | None, tts: TTS | None, hub=None,
                            conv: Conversation | None = None,
                            recordings_dir: str | None = None,
                            log_content: bool = False) -> bool:
    """Save one VAD-segmented utterance, transcribe it, and dispatch it.

    With a `hub` (MCP mode), the transcript goes to the agent, which replies via
    the `speak` tool — returns False (no immediate reply). Standalone, it echoes
    "You said: X" and returns True so the caller can apply half-duplex backoff.
    STT/TTS are blocking — kept off the event loop with to_thread. `conv` (if set)
    is told a reply is now owed so the conversation window holds open (SPEC §7).
    """
    rec = AudioRecorder(recordings_dir)
    try:
        rec.begin(rate, 1, 16)
        rec.write(pcm)
        path, nbytes = rec.end()
        log.info("utterance (%d bytes)", nbytes)
        if not (path and stt is not None):
            return False
        text = await complete_thread(stt.transcribe, path)
        if not text.strip() or looks_like_noise(text):
            return False
        if len(text.encode("utf-8")) > TRANSCRIPT_BYTES or ws.closed:
            return False
        if log_content:
            log.info("transcript: %r", text)
        if hub is not None:
            if await hub.submit_utterance(text, ws) and conv is not None:
                conv.utterance_submitted()
            return False
        if conv is not None:
            conv.utterance_submitted()
        if tts is not None:
            async with synthesized_wav(tts, reply_text(text)) as wav:
                if ws.closed:
                    return False
                if conv is not None:
                    conv.reply_started()
                try:
                    await send_wav(ws, wav)
                finally:
                    if conv is not None:
                        conv.reply_finished()
            return True
        return False
    finally:
        rec.end()
        if rec.path and recordings_dir is None:
            os.unlink(rec.path)


async def handle_connection(ws: websockets.WebSocketServerProtocol,
                            stt: STT | None = None,
                            tts: TTS | None = None,
                            endpointer_factory=None,
                            hub=None,
                            conversation_factory=None,
                            watchdog_tick_s: float = 0.25,
                            recordings_dir: str | None = None,
                            log_content: bool = False) -> None:
    ws.handler_started = True
    peer = ws.remote_address
    log.info("device connected from %s", peer)
    make_ep = endpointer_factory or (lambda rate: Endpointer(rate=rate))
    make_conv = conversation_factory or (lambda: Conversation())
    conv = make_conv()  # bridge-driven multi-turn window (SPEC §7)
    ep: Endpointer | None = None  # set between audio_begin and audio_end
    rate = 16000
    slots = getattr(ws, "slots", None)
    tasks = []

    async def utterance(pcm):
        return await _handle_utterance(ws, pcm, rate, stt, tts, hub, conv,
                                       recordings_dir, log_content)

    async def watchdog() -> None:
        """When the conversation goes idle, tell the device to stop streaming and
        re-arm its wake word. Runs alongside the recv loop; the only thing that
        ends a conversation now that the firmware no longer times itself out."""
        nonlocal ep
        try:
            while True:
                await asyncio.sleep(watchdog_tick_s)
                if conv.should_end():
                    await ws.send(end_turn_message())
                    conv.closed()
                    ep = None  # ignore any frames until the next audio_begin
                    log.info("conversation over -> end_turn (re-arm wake)")
        except (asyncio.CancelledError, websockets.ConnectionClosed):
            pass

    async def receive():
        nonlocal ep
        async for message in ws:
            # Binary frames are PCM from the device's continuous mic stream;
            # the VAD endpointer slices them into utterances.
            if isinstance(message, (bytes, bytearray)):
                if len(message) > BINARY_BYTES:
                    raise MessageTooLarge("binary message too large")
                if len(message) % 2:
                    raise ValueError("incomplete PCM sample")
                if ep is None:
                    continue  # stray audio before audio_begin (or after end_turn)
                for utt in ep.feed(message):
                    spoke = await utterance(utt)
                    if spoke:
                        # Half-duplex: we just played a reply. Reset the
                        # endpointer so any of our own audio the mic caught
                        # doesn't get treated as a new utterance.
                        ep = make_ep(rate)
                        break
                # Mid-sentence speech keeps the follow-up window from re-arming.
                if ep is not None and ep.in_speech:
                    conv.voice_activity()
                continue
            msg = parse_message(message)
            mtype = msg.get("type")
            if mtype == "hello":
                raise ValueError("repeated hello")
            elif mtype == "audio_begin":
                if ep is not None:
                    raise ValueError("nested audio stream")
                ep = make_ep(rate)
                conv.opened()  # wake fired: a conversation is now live
                log.info("stream open (%dHz) — VAD endpointing", rate)
            elif mtype == "audio_end":
                if ep is not None:
                    utt = ep.flush()
                    if utt:
                        await utterance(utt)
                    ep = None
                conv.closed()
                log.info("stream closed")
    try:
        if not getattr(ws, "admitted", True):
            await ws.close(1013, "connection limit")
            return
        if ws.request_headers.get_all("Origin"):
            raise ValueError("browser origin not permitted")
        first = await asyncio.wait_for(ws.recv(), 5.0)
        if parse_message(first)["type"] != "hello":
            raise ValueError("hello required")
        if slots is not None and not slots.claim(ws):
            raise ValueError("device slot occupied")
        if hub is not None and hub.device_connected:
            raise ValueError("device slot occupied")
        await ws.send(welcome_message())
        if hub is not None:
            hub.attach(ws, conv)
        tasks = [asyncio.create_task(receive()), asyncio.create_task(watchdog()),
                 asyncio.create_task(ws.wait_closed())]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except MessageTooLarge:
        await ws.close(1009, "message limit")
    except (ValueError, asyncio.TimeoutError):
        await ws.close(1008, "invalid protocol")
    except websockets.ConnectionClosed:
        pass
    except Exception as exc:
        log.warning("device processing failed (%s)", type(exc).__name__)
        await ws.close(1011, "processing failed")
    finally:
        if hub is not None:
            hub.detach(ws)
        if slots is not None:
            slots.release(ws)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if slots is not None:
            slots.connections.discard(ws)
        ep = None
        conv.closed()
        log.info("device disconnected from %s", peer)


async def serve(host: str, port: int, stt: STT | None = None,
                tts: TTS | None = None, vad_threshold: float | None = None,
                vad_end_silence_ms: int | None = None, hub=None,
                mdns: bool = True, allow_insecure_lan: bool = False,
                recordings_dir: str | None = None,
                log_content: bool = False) -> None:
    loopback = validate_bind(host, allow_insecure_lan)
    if stt is None:
        log.info("loading STT model (faster-whisper)...")
        stt = WhisperSTT()
    if tts is None:
        log.info("loading TTS voice (piper)...")
        tts = PiperTTS()
    # Build endpointers with any tuned VAD knobs (None -> Endpointer defaults).
    ep_kwargs = {}
    if vad_threshold is not None:
        ep_kwargs["threshold"] = vad_threshold
    if vad_end_silence_ms is not None:
        ep_kwargs["end_silence_ms"] = vad_end_silence_ms
    handler = functools.partial(handle_connection, stt=stt, tts=tts, hub=hub,
                                recordings_dir=recordings_dir, log_content=log_content,
                                endpointer_factory=lambda rate: Endpointer(rate=rate, **ep_kwargs))
    log.info("clawlexa-bridge listening on ws://%s:%d", host, port)
    # Advertise over mDNS so the device can find us by service type, not a fixed
    # IP (best-effort; the device falls back to its Kconfig BRIDGE_HOST). Off when
    # something else answers for us — e.g. a router fronting several bridges, one
    # per device, where a second advertisement would let a device pick the wrong one.
    if loopback:
        mdns = False
    if not mdns:
        log.info("mDNS: advertising disabled")
    slots = ConnectionSlots()
    with advertise(port) if mdns else contextlib.nullcontext():
        async with websockets.serve(
                handler, host, port, max_size=BINARY_BYTES, max_queue=4,
                compression=None, origins=[None], open_timeout=5, close_timeout=5,
                create_protocol=functools.partial(LinkProtocol, slots=slots)):
            await asyncio.Future()  # run until cancelled
