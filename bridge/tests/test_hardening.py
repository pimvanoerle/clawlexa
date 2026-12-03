import asyncio
import functools
import json
import logging
import os
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
import websockets

from clawlexa_bridge import server
from clawlexa_bridge.audio import synthesized_wav
from clawlexa_bridge.config import validate_bind
from clawlexa_bridge.conversation import Conversation
from clawlexa_bridge.hub import Hub
from clawlexa_bridge.protocol import MessageTooLarge, parse_message, show_message
from clawlexa_bridge.stt import FakeSTT
from clawlexa_bridge.tts import FakeTTS, PiperTTS
from clawlexa_bridge.vad import Endpointer
from test_server import fast_ep, send_pcm, voiced

HELLO = '{"type":"hello","device":"clawlexa","fw":"v1"}'
BEGIN = '{"type":"audio_begin","rate":16000,"channels":1,"bits":16}'


@asynccontextmanager
async def bridge(**kwargs):
    slots = server.ConnectionSlots()
    handler = functools.partial(server.handle_connection, **kwargs)
    async with websockets.serve(
            handler, "127.0.0.1", 0, max_size=4096, max_queue=4, compression=None,
            origins=[None], open_timeout=5, close_timeout=0.1,
            create_protocol=functools.partial(server.LinkProtocol, slots=slots)) as srv:
        yield f"ws://127.0.0.1:{srv.sockets[0].getsockname()[1]}", slots


async def ready(ws):
    await ws.send(HELLO)
    assert json.loads(await ws.recv())["type"] == "welcome"


async def until(predicate):
    for _ in range(200):
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition did not become true")


@pytest.mark.parametrize("raw", [
    '{"type":"hello","type":"audio_end","device":"x"}',
    '{"type":7}', '{"type":"show","text":"start_turn"}',
    '{"type":"hello","device":false}', '{"type":"hello","device":"x","v":true}',
    '{"type":"hello","device":"x","token":"not-accepted-on-plaintext"}',
    '{"type":"audio_begin","rate":0,"channels":1,"bits":16}',
    '{"type":"audio_begin","rate":16000,"channels":true,"bits":16}',
    '{"type":"audio_end","future":NaN}', '{"type":"audio_end"} trailing',
])
def test_rejects_invalid_or_wrong_direction_controls(raw):
    with pytest.raises(ValueError):
        parse_message(raw)


def test_additive_legacy_metadata_and_outgoing_utf8_limit():
    assert parse_message(HELLO[:-1] + ',"future":{"key":1}}')["fw"] == "v1"
    assert len(show_message("é" * 200).encode("utf-8")) <= 512
    with pytest.raises(MessageTooLarge, match="512"):
        show_message("é" * 256)


@pytest.mark.parametrize("kwargs", [
    {"rate": 0}, {"rate": -1}, {"rate": 10**12}, {"rate": True},
    {"frame_ms": 0}, {"threshold": float("nan")}, {"max_utterance_ms": 20001},
])
def test_vad_constructor_rejects_unsafe_inputs(kwargs):
    with pytest.raises(ValueError):
        Endpointer(**kwargs)


@pytest.mark.parametrize("first", [b"\0\0", BEGIN])
def test_prehello_audio_has_no_side_effects(first):
    async def run():
        hub = Hub(FakeTTS(), None)
        stt = FakeSTT("never")
        async with bridge(hub=hub, stt=stt) as (url, _):
            async with websockets.connect(url) as ws:
                assert not hub.device_connected
                await ws.send(first)
                await ws.wait_closed()
                assert ws.close_code == 1008 and not hub.device_connected
        assert stt.calls == []
    asyncio.run(run())


def test_hello_deadline_closes_an_idle_client():
    async def run():
        async with bridge() as (url, _):
            async with websockets.connect(url) as ws:
                await asyncio.wait_for(ws.wait_closed(), 6)
                assert ws.close_code == 1008
    asyncio.run(run())


@pytest.mark.parametrize("messages,code", [
    ([HELLO], 1008), ([BEGIN, BEGIN], 1008),
    ([BEGIN, b"\x00"], 1008), ([" " * 513], 1009), ([b"\0" * 4098], 1009),
])
def test_invalid_ready_session_closes_with_constant_reason(messages, code):
    async def run():
        async with bridge() as (url, _):
            async with websockets.connect(url) as ws:
                await ready(ws)
                for message in messages:
                    await ws.send(message)
                await ws.wait_closed()
                assert ws.close_code == code
                assert ws.close_reason in ("", "invalid protocol", "message limit",
                                           "message too big")
    asyncio.run(run())


def test_second_device_cannot_replace_active_slot():
    async def run():
        hub = Hub(FakeTTS(), None)
        async with bridge(hub=hub) as (url, slots):
            async with websockets.connect(url) as first, websockets.connect(url) as second:
                await ready(first)
                owner = slots.active
                await second.send(HELLO)
                await second.wait_closed()
                assert second.close_code == 1008
                assert hub.owns(owner) and slots.active is owner
                await hub.listen()
                assert json.loads(await first.recv())["type"] == "start_turn"
    asyncio.run(run())


def test_admission_counts_unfinished_http_and_releases_failed_handshakes():
    async def run():
        async with bridge() as (url, slots):
            port = int(url.rsplit(":", 1)[1])
            sockets = [await asyncio.open_connection("127.0.0.1", port) for _ in range(4)]
            try:
                await until(lambda: len(slots.connections) == 4)
                async with websockets.connect(url) as extra:
                    await extra.wait_closed()
                    assert extra.close_code == 1013
                sockets[0][1].close()
                await sockets[0][1].wait_closed()
                await until(lambda: len(slots.connections) == 3)
                async with websockets.connect(url) as ws:
                    await ready(ws)
            finally:
                for _, writer in sockets:
                    writer.close()
                    await writer.wait_closed()
    asyncio.run(run())


def test_browser_origin_is_rejected_at_http_handshake():
    async def run():
        async with bridge() as (url, _):
            with pytest.raises(websockets.InvalidStatusCode) as exc:
                async with websockets.connect(url, origin="http://browser.invalid"):
                    pass
            assert exc.value.status_code == 403
    asyncio.run(run())


def test_fragmented_pcm_reassembles_samples_and_closed_stream_discards_audio():
    import struct
    import wave
    pcm = struct.pack("<1280h", *range(1000, 2280))
    captured = []
    class STT(FakeSTT):
        def transcribe(self, path):
            with wave.open(path, "rb") as wav:
                captured.append(wav.readframes(wav.getnframes()))
            return super().transcribe(path)
    async def run():
        stt = STT("fragmented")
        hub = Hub(FakeTTS(), None)
        async with bridge(stt=stt, hub=hub, endpointer_factory=fast_ep) as (url, _):
            async with websockets.connect(url) as ws:
                await ready(ws)
                await ws.send('{"type":"audio_end"}')
                await ws.send(BEGIN)
                await ws.send([pcm[:3], pcm[3:]])
                await ws.send('{"type":"audio_end"}')
                assert await hub.next_utterance(1) == "fragmented"
                await ws.send(b"\0\0")
                await ws.send('{"type":"audio_end"}')
        assert len(stt.calls) == 1
    asyncio.run(run())
    assert captured == [pcm]


def test_disconnect_drops_incomplete_capture_without_transcribing():
    async def run():
        stt = FakeSTT("never")
        async with bridge(stt=stt, endpointer_factory=fast_ep) as (url, _):
            async with websockets.connect(url) as ws:
                await ready(ws)
                await ws.send(BEGIN)
                await send_pcm(ws, voiced(4))
            await asyncio.sleep(0.02)
        assert stt.calls == []
    asyncio.run(run())


def test_late_stt_cannot_publish_to_successor_and_keeps_file_until_worker_stops():
    started, release = threading.Event(), threading.Event()
    paths = []
    class STT:
        def transcribe(self, path):
            paths.append(path)
            started.set()
            assert release.wait(3)
            assert os.path.exists(path)
            return "old device text"
    async def run():
        hub = Hub(FakeTTS(), None)
        async with bridge(stt=STT(), hub=hub, endpointer_factory=fast_ep) as (url, slots):
            first = await websockets.connect(url)
            await ready(first)
            await first.send(BEGIN)
            await send_pcm(first, voiced(4))
            await first.send('{"type":"audio_end"}')
            await until(started.is_set)
            await first.close()
            await until(lambda: not hub.device_connected)
            assert os.path.exists(paths[0]) and len(slots.connections) == 1
            try:
                async with websockets.connect(url) as second:
                    await ready(second)
                    successor = slots.active
                    release.set()
                    await until(lambda: not os.path.exists(paths[0]))
                    assert hub.owns(successor)
                    with pytest.raises(asyncio.TimeoutError):
                        await hub.next_utterance(0.02)
            finally:
                release.set()
    asyncio.run(run())


def test_backlog_keeps_newest_eight_and_detach_clears_it():
    async def run():
        hub = Hub(FakeTTS(), None)
        ws = object()
        hub.attach(ws)
        assert not await hub.submit_utterance("é" * 2049, ws)
        for i in range(10):
            await hub.submit_utterance(str(i), ws)
        assert await hub.next_utterance(0.1) == "2 3 4 5 6 7 8 9"
        await hub.submit_utterance("stale", ws)
        hub.detach(ws)
        assert not await hub.submit_utterance("late", ws)
        with pytest.raises(asyncio.TimeoutError):
            await hub.next_utterance(0.01)
    asyncio.run(run())


@pytest.mark.parametrize("failure", [False, True])
def test_default_capture_removed_after_stt_success_or_failure(failure):
    paths = []
    class STT:
        def transcribe(self, path):
            paths.append(path)
            assert os.path.exists(path)
            if failure:
                raise RuntimeError("private error text")
            return "hello"
    async def run():
        ws = SimpleNamespace(closed=False)
        if failure:
            with pytest.raises(RuntimeError):
                await server._handle_utterance(ws, voiced(4), 16000, STT(), None)
        else:
            await server._handle_utterance(ws, voiced(4), 16000, STT(), None)
    asyncio.run(run())
    assert paths and not os.path.exists(paths[0])


def test_cancelled_synthesis_deletes_result_after_thread_finishes():
    started, release = threading.Event(), threading.Event()
    paths = []
    class TTS(FakeTTS):
        def synthesize(self, text):
            started.set()
            assert release.wait(3)
            path = super().synthesize(text)
            paths.append(path)
            return path
    async def run():
        async def synthesize():
            async with synthesized_wav(TTS(), "hello"):
                pytest.fail("cancelled synthesis must not play")
        task = asyncio.create_task(synthesize())
        await until(started.is_set)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(run())
    assert paths and not os.path.exists(paths[0])


def test_late_tts_cannot_change_successor_and_removes_its_wav():
    started, release = threading.Event(), threading.Event()
    paths, sent = [], []
    class TTS(FakeTTS):
        def synthesize(self, text):
            started.set()
            assert release.wait(3)
            path = super().synthesize(text)
            paths.append(path)
            return path
    async def send(ws, path):
        sent.append(ws)
    async def run():
        hub = Hub(TTS(), send)
        old, new = object(), object()
        hub.attach(old, Conversation())
        task = asyncio.create_task(hub.speak("old reply"))
        await until(started.is_set)
        hub.detach(old)
        conv = Conversation()
        hub.attach(new, conv)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert hub.owns(new) and not conv.open
    asyncio.run(run())
    assert not sent and not os.path.exists(paths[0])


def test_playback_failure_removes_synthesized_but_not_caller_owned_wav():
    paths = []
    async def fail(ws, path):
        paths.append(path)
        raise RuntimeError("playback failed")
    async def run():
        hub = Hub(FakeTTS(), fail)
        hub.attach(object())
        with pytest.raises(RuntimeError):
            await hub.speak("hello")
        assert not os.path.exists(paths[0])
        wav = FakeTTS().synthesize("caller owned")
        try:
            class WS:
                async def send(self, frame):
                    raise RuntimeError("send failed")
            with pytest.raises(RuntimeError):
                await server.send_wav(WS(), wav)
            assert os.path.exists(wav)
        finally:
            os.unlink(wav)
    asyncio.run(run())


@pytest.mark.parametrize("log_content", [False, True])
def test_transcript_and_display_logs_are_opt_in(caplog, log_content):
    async def run():
        class WS:
            closed = False
            async def send(self, frame):
                pass
        ws = WS()
        hub = Hub(FakeTTS(), None, log_content=log_content)
        hub.attach(ws)
        await server._handle_utterance(ws, voiced(4), 16000,
                                       FakeSTT("private utterance"), None, hub,
                                       log_content=log_content)
        await hub.show("private display")
    with caplog.at_level(logging.INFO):
        asyncio.run(run())
    assert ("private utterance" in caplog.text) is log_content
    assert ("private display" in caplog.text) is log_content


def test_failed_piper_synthesis_removes_partial_wav(tmp_path, monkeypatch):
    import tempfile
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    class Voice:
        def synthesize_wav(self, text, wf):
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            raise RuntimeError("failed")
    tts = PiperTTS.__new__(PiperTTS)
    tts._voice = Voice()
    with pytest.raises(RuntimeError):
        tts.synthesize("hello")
    assert list(tmp_path.iterdir()) == []


def test_explicit_plaintext_bind_and_loopback_warning(caplog):
    with caplog.at_level(logging.WARNING):
        assert validate_bind("127.0.0.1") and validate_bind("::1")
        assert not validate_bind("0.0.0.0", True)
        for host in ("0.0.0.0", "::", "localhost"):
            with pytest.raises(ValueError, match="allow-insecure-lan"):
                validate_bind(host)
    assert "no peer authentication" in caplog.text


def test_production_serve_wires_limits_privacy_and_suppresses_loopback_mdns(monkeypatch):
    captured = {}
    entered = asyncio.Event()
    @asynccontextmanager
    async def serve(handler, host, port, **kwargs):
        captured.update(kwargs, handler=handler, host=host)
        entered.set()
        yield
    def advertise(port):
        pytest.fail("loopback listener must not advertise")
    monkeypatch.setattr(server.websockets, "serve", serve)
    monkeypatch.setattr(server, "advertise", advertise)
    async def run():
        task = asyncio.create_task(server.serve(
            "127.0.0.1", 0, stt=FakeSTT(), tts=FakeTTS(),
            recordings_dir="retained", log_content=True))
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(run())
    assert {k: captured[k] for k in (
        "max_size", "max_queue", "compression", "origins", "open_timeout", "close_timeout"
    )} == dict(max_size=4096, max_queue=4, compression=None, origins=[None],
              open_timeout=5, close_timeout=5)
    assert captured["create_protocol"].func is server.LinkProtocol
    assert captured["handler"].keywords["recordings_dir"] == "retained"
    assert captured["handler"].keywords["log_content"] is True


@pytest.mark.parametrize("kind", ["format", "duration", "truncated"])
def test_invalid_playback_has_no_wire_side_effects(tmp_path, kind):
    import struct
    import wave
    path = tmp_path / "invalid.wav"
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(8000 if kind == "format" else 16000)
        wav.writeframes(b"\0\0")
    if kind != "format":
        data = bytearray(path.read_bytes())
        size = 16000 * 301 * 2 if kind == "duration" else 4
        struct.pack_into("<I", data, 40, size)
        path.write_bytes(data)
    class WS:
        async def send(self, message):
            pytest.fail("invalid WAV must fail before play_begin")
    with pytest.raises(ValueError):
        asyncio.run(server.send_wav(WS(), str(path)))
    assert path.exists()


@pytest.mark.parametrize("driver", ["voice", "demo"])
def test_drivers_forward_safety_options_to_private_bridge(monkeypatch, driver):
    from tools import voice_agent, mcp_demo
    captured = []
    class Stop(Exception):
        pass
    @asynccontextmanager
    async def stdio(params):
        captured.append(params)
        raise Stop()
        yield
    if driver == "voice":
        import mcp.client.stdio
        monkeypatch.setattr(mcp.client.stdio, "stdio_client", stdio)
        call = voice_agent._serve(None, "0.0.0.0", 9876, 10,
                                  allow_insecure_lan=True, mdns=False,
                                  recordings_dir="captures", log_content=True)
    else:
        monkeypatch.setattr(mcp_demo, "stdio_client", stdio)
        call = mcp_demo.main(host="0.0.0.0", port=9876, allow_insecure_lan=True,
                             mdns=False, recordings_dir="captures", log_content=True)
    with pytest.raises(Stop):
        asyncio.run(call)
    assert captured[0].args == [
        "-m", "clawlexa_bridge", "--mcp", "--host", "0.0.0.0", "--port", "9876",
        *(["--no-mdns", "--allow-insecure-lan"] if driver == "voice"
          else ["--allow-insecure-lan", "--no-mdns"]),
        "--recordings-dir", "captures", "--log-content",
    ]
    assert captured[0].cwd == voice_agent._BRIDGE_DIR
