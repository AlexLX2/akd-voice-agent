import struct

from akd_voice.latency import LatencyMeter

LOUD = struct.pack("<h", 3000) * 160
QUIET = struct.pack("<h", 20) * 160


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_turn_latency_from_last_caller_voice():
    clock = Clock()
    m = LatencyMeter(clock)
    # greeting: nobody spoke yet, nothing measured
    assert m.agent_audio() is None
    clock.t = 3.0
    m.caller_audio(LOUD)
    clock.t = 3.5
    m.caller_audio(LOUD)          # caller stops at 3.5
    clock.t = 4.0
    m.caller_audio(QUIET)         # silence does not move the mark
    clock.t = 5.2
    assert round(m.agent_audio(), 3) == 1.7
    clock.t = 5.3
    assert m.agent_audio() is None  # same agent turn


def test_voice_while_agent_talks_is_not_a_turn():
    clock = Clock()
    m = LatencyMeter(clock)
    m.agent_audio()
    clock.t = 0.3
    m.caller_audio(LOUD)          # echo of the agent, agent still talking
    clock.t = 0.5
    m.agent_audio()
    clock.t = 2.0
    assert m.agent_audio() is None  # agent continues after a pause, caller said nothing new
    assert m.summary() is None


def test_summary():
    clock = Clock()
    m = LatencyMeter(clock)
    for start, reply in ((1.0, 2.0), (5.0, 7.5), (10.0, 11.2)):
        clock.t = start
        m.caller_audio(LOUD)
        clock.t = reply
        m.agent_audio()
    assert m.summary() == {"turns": 3, "median_ms": 1200, "max_ms": 2500}
