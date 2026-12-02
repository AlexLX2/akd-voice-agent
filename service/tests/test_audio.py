import asyncio
import math
import struct
import wave

import numpy as np
import pytest

from akd_voice import audiosocket as asock
from akd_voice.audio import AmbienceLoop, Converter, load_ambience, parse_format, ulaw_decode, ulaw_encode


def _tone(rate, seconds=0.2, freq=440, amp=8000):
    n = int(rate * seconds)
    return struct.pack(f"<{n}h", *(int(amp * math.sin(2 * math.pi * freq * i / rate)) for i in range(n)))


def test_ulaw_known_values():
    assert ulaw_encode(struct.pack("<h", 0)) == b"\xff"
    assert ulaw_decode(b"\xff") == struct.pack("<h", 0)
    assert ulaw_encode(struct.pack("<h", 32767)) == b"\x80"
    assert ulaw_encode(struct.pack("<h", -32768)) == b"\x00"


def test_ulaw_roundtrip_error_small():
    pcm = np.frombuffer(_tone(8000), dtype=np.int16)
    back = np.frombuffer(ulaw_decode(ulaw_encode(pcm.tobytes())), dtype=np.int16)
    assert len(back) == len(pcm)
    # G.711 quantisation: relative error a few percent on a loud tone
    assert np.max(np.abs(back.astype(int) - pcm.astype(int))) < 600


def test_parse_format():
    assert parse_format("pcm_16000") == ("pcm", 16000)
    assert parse_format("ulaw_8000") == ("ulaw", 8000)
    for bad in ("mp3_44100", "ulaw_16000", "pcm", ""):
        with pytest.raises(ValueError):
            parse_format(bad)


def test_converter_resamples_both_ways():
    conv = Converter("pcm_16000", "pcm_24000")
    up = b"".join(conv.to_agent(_tone(8000, 0.02)) for _ in range(50))  # 1 s in 20 ms frames
    assert abs(len(up) // 2 - 16000) < 16, "upsampling adds no delay"
    down = b"".join(conv.from_agent(_tone(24000, 0.02)) for _ in range(50))
    assert 8000 - len(down) // 2 < 8000 * 0.020, "downsampling delay under 20 ms at 24 kHz"


def test_default_formats_pass_through():
    conv = Converter("pcm_8000", "pcm_8000")
    frame = _tone(8000, 0.02)
    assert conv.to_agent(frame) == frame and conv.from_agent(frame) == frame


def test_converter_keeps_odd_byte():
    conv = Converter("pcm_8000", "pcm_8000")
    data = _tone(8000, 0.01)
    out = conv.from_agent(data[:7]) + conv.from_agent(data[7:])
    assert out == data


def test_converter_ulaw():
    conv = Converter("ulaw_8000", "ulaw_8000")
    frame = _tone(8000, 0.02)
    assert len(conv.to_agent(frame)) == len(frame) // 2
    assert len(conv.from_agent(b"\xff" * 160)) == 320


async def test_audiosocket_messages_roundtrip():
    reader = asyncio.StreamReader()
    reader.feed_data(asock.pack(asock.KIND_UUID, bytes(range(16))) + asock.pack(asock.KIND_AUDIO, b"\x01\x02"))
    reader.feed_eof()
    kind, payload = await asock.read_message(reader)
    assert kind == asock.KIND_UUID and asock.parse_uuid(payload) == "00010203-0405-0607-0809-0a0b0c0d0e0f"
    assert await asock.read_message(reader) == (asock.KIND_AUDIO, b"\x01\x02")
    assert await asock.read_message(reader) is None


class _Writer:
    def __init__(self):
        self.frames = []

    def write(self, data):
        self.frames.append(data)


async def test_pacer_real_time_and_barge_in():
    writer = _Writer()
    pacer = asock.Pacer(writer)
    pacer.start()
    pacer.feed(b"\x01\x00" * 8000 * 1)  # 1 s of audio
    await asyncio.sleep(0.5)
    sent = len(writer.frames)
    assert 20 <= sent <= 30, sent  # ~25 frames of 20 ms in 0.5 s, not all at once
    pacer.clear()
    await asyncio.sleep(0.1)
    assert len(writer.frames) - sent <= 1
    pacer.feed(b"\x01" * 100)  # short tail is padded and sent after a short wait
    await asyncio.sleep(0.15)
    last = writer.frames[-1]
    assert last[0] == asock.KIND_AUDIO and len(last) == 3 + asock.FRAME_BYTES
    await pacer.close()


def _wav(path, rate=8000, channels=1, seconds=2.0, value=1000):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack("<h", value) * int(rate * seconds) * channels)
    return str(path)


def test_ambience_load_and_mix(tmp_path):
    samples = load_ambience(_wav(tmp_path / "a.wav"), gain=0.5)
    assert len(samples) == 16000 and samples[0] == 500
    loop = AmbienceLoop(samples, start=15990)
    alone = np.frombuffer(loop.mix(None, 160), dtype=np.int16)
    assert len(alone) == 160 and (alone == 500).all()  # wraps around the end of the loop
    voice = struct.pack("<h", 32700) * 160
    mixed = np.frombuffer(loop.mix(voice, 160), dtype=np.int16)
    assert (mixed == 32767).all()  # clipped, not wrapped
    with pytest.raises(ValueError):
        load_ambience(_wav(tmp_path / "b.wav", rate=16000), gain=0.5)
    with pytest.raises(ValueError):
        load_ambience(_wav(tmp_path / "c.wav", channels=2), gain=0.5)


async def test_pacer_sends_ambience_in_pauses(tmp_path):
    writer = _Writer()
    pacer = asock.Pacer(writer, AmbienceLoop(load_ambience(_wav(tmp_path / "a.wav"), gain=0.1)))
    pacer.start()
    await asyncio.sleep(0.3)  # nothing fed: the caller still hears the room
    assert 12 <= len(writer.frames) <= 18, len(writer.frames)
    assert all(len(frame) == 3 + asock.FRAME_BYTES for frame in writer.frames)
    pacer.feed(b"\x00\x00" * 160)
    await pacer.wait_drained(timeout=1)
    assert pacer.drained.is_set()
    await pacer.close()
