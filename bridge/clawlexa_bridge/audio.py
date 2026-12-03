"""Write a streamed PCM session from the device to a .wav file.

The device frames a recording as: an `audio_begin` control message (with the
PCM format), then raw binary PCM frames, then `audio_end`. AudioRecorder turns
that into a WAV on disk. Kept separate from the socket code so it's unit-testable.
"""
from __future__ import annotations

import os
import asyncio
import tempfile
import wave
from contextlib import asynccontextmanager


async def _finish_worker(task):
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
    return task.result()


async def complete_thread(func, *args):
    """Do not let cancellation delete a file still used by a worker thread."""
    task = asyncio.create_task(asyncio.to_thread(func, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await _finish_worker(task)
        finally:
            raise


@asynccontextmanager
async def synthesized_wav(tts, text):
    task = asyncio.create_task(asyncio.to_thread(tts.synthesize, text))
    path = None
    try:
        try:
            path = await asyncio.shield(task)
        except asyncio.CancelledError:
            try:
                path = await _finish_worker(task)
            finally:
                raise
        yield path
    finally:
        if path is not None:
            os.unlink(path)


class AudioRecorder:
    def __init__(self, outdir: str | None = None) -> None:
        self.outdir = outdir
        self._wav: wave.Wave_write | None = None
        self.path: str | None = None
        self._frames = 0

    def begin(self, rate: int, channels: int, bits: int) -> str:
        """Open a unique WAV; the caller owns retention or deletion."""
        self.end()  # finalize any session left open
        if self.outdir is not None:
            os.makedirs(self.outdir, exist_ok=True)
        fd, self.path = tempfile.mkstemp(dir=self.outdir, prefix="clawlexa_", suffix=".wav")
        os.close(fd)
        self._wav = wave.open(self.path, "wb")
        self._wav.setnchannels(channels)
        self._wav.setsampwidth(bits // 8)
        self._wav.setframerate(rate)
        self._frames = 0
        return self.path

    def write(self, pcm: bytes) -> None:
        if self._wav is not None:
            self._wav.writeframes(pcm)
            self._frames += len(pcm)

    def active(self) -> bool:
        return self._wav is not None

    def end(self) -> tuple[str | None, int]:
        """Close the WAV; returns (path, bytes_written) or (None, 0) if idle."""
        if self._wav is None:
            return None, 0
        self._wav.close()
        self._wav = None
        return self.path, self._frames
