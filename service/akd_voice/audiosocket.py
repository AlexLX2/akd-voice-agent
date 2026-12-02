"""Asterisk AudioSocket protocol.

Every message: 1 byte kind, 2 bytes payload length (big endian), payload.
Asterisk opens one TCP connection per call, sends the call UUID first, then
signed linear 16-bit, 8 kHz, mono audio in 20 ms frames (320 bytes). Audio we
send back must be paced in real time: Asterisk plays frames as they arrive.
"""
import asyncio
import struct
import uuid

KIND_HANGUP = 0x00
KIND_UUID = 0x01
KIND_DTMF = 0x03
KIND_AUDIO = 0x10
KIND_ERROR = 0xFF

SAMPLE_RATE = 8000
FRAME_MS = 20
FRAME_BYTES = SAMPLE_RATE * FRAME_MS // 1000 * 2  # 320

_HEADER = struct.Struct(">BH")


class ProtocolError(Exception):
    pass


def pack(kind, payload=b""):
    if len(payload) > 0xFFFF:
        raise ProtocolError("payload too long")
    return _HEADER.pack(kind, len(payload)) + payload


async def read_message(reader):
    """(kind, payload), or None when Asterisk closed the connection."""
    try:
        header = await reader.readexactly(_HEADER.size)
        kind, length = _HEADER.unpack(header)
        payload = await reader.readexactly(length) if length else b""
    except (asyncio.IncompleteReadError, ConnectionError):
        return None
    return kind, payload


def parse_uuid(payload):
    if len(payload) != 16:
        raise ProtocolError(f"UUID payload of {len(payload)} bytes")
    return str(uuid.UUID(bytes=payload))


class Pacer:
    """Sends buffered audio to Asterisk one 20 ms frame at a time, in real time."""

    def __init__(self, writer, ambience=None):
        self.writer = writer
        # AmbienceLoop: with it a frame goes out every tick, the agent's voice mixed over the loop
        self.ambience = ambience
        self.buffer = bytearray()
        self._task = None
        self._closed = False
        self.drained = asyncio.Event()
        self.drained.set()

    def start(self):
        self._task = asyncio.create_task(self._run(), name="audiosocket-pacer")

    def feed(self, pcm):
        if pcm and not self._closed:
            self.buffer.extend(pcm)
            self.drained.clear()

    def clear(self):
        """Barge-in: drop what the agent has not said yet."""
        self.buffer.clear()
        self.drained.set()

    async def _run(self):
        loop = asyncio.get_running_loop()
        interval = FRAME_MS / 1000
        next_at = loop.time()
        short_ticks = 0
        while not self._closed:
            # a short tail is sent (padded with silence) only once no more audio came for 2 ticks,
            # so chunk borders inside a phrase do not get silence inserted
            short = 0 < len(self.buffer) < FRAME_BYTES
            short_ticks = short_ticks + 1 if short else 0
            voice = None
            if len(self.buffer) >= FRAME_BYTES or short_ticks > 2:
                short_ticks = 0
                voice = bytes(self.buffer[:FRAME_BYTES])
                del self.buffer[:FRAME_BYTES]
                if len(voice) < FRAME_BYTES:
                    voice += b"\x00" * (FRAME_BYTES - len(voice))
            frame = self.ambience.mix(voice, FRAME_BYTES // 2) if self.ambience else voice
            if frame is not None:
                try:
                    self.writer.write(pack(KIND_AUDIO, frame))
                except (ConnectionError, RuntimeError):
                    return
            if voice is not None and not self.buffer:
                self.drained.set()
            next_at += interval
            delay = next_at - loop.time()
            if delay < -0.2:  # fell behind (busy loop, pause): restart the clock
                next_at = loop.time()
                delay = 0
            await asyncio.sleep(max(delay, 0))

    async def wait_drained(self, timeout):
        try:
            await asyncio.wait_for(self.drained.wait(), timeout)
        except asyncio.TimeoutError:
            pass

    async def close(self):
        self._closed = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
