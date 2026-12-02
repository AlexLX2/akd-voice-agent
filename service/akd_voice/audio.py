"""Audio between Asterisk (signed linear 16-bit, 8 kHz) and ElevenLabs (pcm_<rate> or ulaw_8000).

audioop left the standard library in Python 3.13, so G.711 mu-law is done here with numpy
and resampling with soxr (streaming, so chunk borders do not click).
"""
import random
import wave

import numpy as np
import soxr

ASTERISK_RATE = 8000

_BIAS = 0x84
_CLIP = 32635


def ulaw_decode(data):
    u = ~np.frombuffer(data, dtype=np.uint8)
    sign = u & 0x80
    exponent = (u >> 4) & 0x07
    mantissa = u & 0x0F
    magnitude = (((mantissa.astype(np.int32) << 3) + _BIAS) << exponent) - _BIAS
    pcm = np.where(sign != 0, -magnitude, magnitude).astype(np.int16)
    return pcm.tobytes()


def ulaw_encode(data):
    pcm = np.frombuffer(data, dtype=np.int16).astype(np.int32)
    sign = np.where(pcm < 0, 0x80, 0x00)
    magnitude = np.minimum(np.abs(pcm), _CLIP) + _BIAS
    exponent = np.floor(np.log2(np.maximum(magnitude, 1))).astype(np.int32) - 7
    exponent = np.clip(exponent, 0, 7)
    mantissa = (magnitude >> (exponent + 3)) & 0x0F
    encoded = ~(sign | (exponent << 4) | mantissa) & 0xFF
    return encoded.astype(np.uint8).tobytes()


def parse_format(name):
    """("pcm", 16000) / ("ulaw", 8000) from an ElevenLabs format name."""
    kind, _, rate = (name or "").partition("_")
    if kind not in ("pcm", "ulaw") or not rate.isdigit():
        raise ValueError(f"unsupported ElevenLabs audio format: {name!r}")
    if kind == "ulaw" and rate != "8000":
        raise ValueError(f"unsupported ElevenLabs audio format: {name!r}")
    return kind, int(rate)


class _Resampler:
    """Streaming resampler. Its filter delays the audio, and every millisecond counts in a call:
    upsampling the 8 kHz phone line needs no filtering ("QQ", ~0 ms); downsampling needs an
    anti-alias filter ("MQ", ~26 ms at 16 kHz). Best: set the agent to pcm_8000 both ways
    and nothing is resampled here."""

    def __init__(self, rate_in, rate_out):
        self.same = rate_in == rate_out
        quality = "QQ" if rate_out > rate_in else "MQ"
        self.stream = None if self.same else soxr.ResampleStream(rate_in, rate_out, 1, dtype="int16", quality=quality)

    def __call__(self, pcm):
        if self.same or not pcm:
            return pcm
        out = self.stream.resample_chunk(np.frombuffer(pcm, dtype=np.int16))
        return np.asarray(out, dtype=np.int16).tobytes()


class Converter:
    """One per call and direction pair, because resamplers keep state."""

    def __init__(self, input_format, output_format):
        self.in_kind, in_rate = parse_format(input_format)
        self.out_kind, out_rate = parse_format(output_format)
        self._up = _Resampler(ASTERISK_RATE, in_rate)
        self._down = _Resampler(out_rate, ASTERISK_RATE)
        self._carry = b""

    def to_agent(self, slin8k):
        """Asterisk audio -> what the agent expects."""
        if self.in_kind == "ulaw":
            return ulaw_encode(slin8k)
        return self._up(slin8k)

    def from_agent(self, data):
        """Agent audio -> Asterisk audio. PCM chunks may split a sample: keep the odd byte."""
        if self.out_kind == "ulaw":
            return ulaw_decode(data)
        data = self._carry + data
        if len(data) % 2:
            self._carry, data = data[-1:], data[:-1]
        else:
            self._carry = b""
        return self._down(data)


# ---------------------------------------------------------------- ambience
def load_ambience(path, gain):
    """Samples of an ambience loop (WAV, 8 kHz mono 16-bit), already scaled by gain, as int32."""
    with wave.open(path, "rb") as w:
        shape = (w.getframerate(), w.getnchannels(), w.getsampwidth())
        if shape != (ASTERISK_RATE, 1, 2):
            raise ValueError(f"{path}: need 8000 Hz mono 16-bit, got {shape[0]} Hz, "
                             f"{shape[1]} channel(s), {shape[2] * 8}-bit")
        samples = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    if len(samples) < ASTERISK_RATE:
        raise ValueError(f"{path}: shorter than one second")
    return (samples.astype(np.float32) * float(gain)).round().astype(np.int32)


class AmbienceLoop:
    """One per call: plays the loop from a random point, so parallel calls do not sound alike."""

    def __init__(self, samples, start=None):
        self.samples = samples
        self.pos = random.randrange(len(samples)) if start is None else start % len(samples)

    def frame(self, n):
        """Next n samples of the loop (int32)."""
        idx = (np.arange(n) + self.pos) % len(self.samples)
        self.pos = (self.pos + n) % len(self.samples)
        return self.samples[idx]

    def mix(self, voice, n):
        """Ambience alone (voice is None) or under the voice frame; 16-bit PCM bytes."""
        out = self.frame(n)
        if voice:
            out = out + np.frombuffer(voice, dtype=np.int16)
        return np.clip(out, -32768, 32767).astype(np.int16).tobytes()
