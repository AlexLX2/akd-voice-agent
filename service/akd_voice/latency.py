"""Response latency as the service sees it: the caller stops talking -> the agent's first audio.

Measured between the AudioSocket and the ElevenLabs socket, so it covers turn detection, the LLM,
TTS and the network to ElevenLabs. The legs Moldcell <-> Asterisk come on top and are not seen here.
"""
import statistics
import time

import numpy as np

# RMS of a 16-bit frame above which the caller counts as speaking (about -40 dBFS)
VOICE_RMS = 330
# the agent counts as silent again after this long without audio from it
AGENT_GAP = 0.7


class LatencyMeter:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.last_voice = None      # when the caller was last heard
        self.last_agent = None      # when the last audio from the agent arrived
        self.samples = []           # seconds per measured turn

    def caller_audio(self, pcm):
        """Every frame from Asterisk (signed linear 16-bit)."""
        samples = np.frombuffer(pcm, dtype=np.int16)
        if samples.size and float(np.sqrt(np.mean(samples.astype(np.float64) ** 2))) >= VOICE_RMS:
            self.last_voice = self.clock()

    def agent_audio(self):
        """Every audio chunk from the agent. Returns the latency of a new agent turn, else None."""
        now = self.clock()
        previous = self.last_agent
        new_turn = previous is None or now - previous > AGENT_GAP
        self.last_agent = now
        # a turn the caller started: they spoke after the agent last fell silent
        # (voice heard while the agent was still talking is echo or barge-in, not this turn)
        if new_turn and self.last_voice is not None and (previous is None or self.last_voice > previous):
            latency = now - self.last_voice
            self.last_voice = None
            self.samples.append(latency)
            return latency
        return None

    def summary(self):
        if not self.samples:
            return None
        ms = sorted(round(s * 1000) for s in self.samples)
        return {"turns": len(ms), "median_ms": round(statistics.median(ms)), "max_ms": ms[-1]}
