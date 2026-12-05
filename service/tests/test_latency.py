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


def _tone(rms):
    return struct.pack("<h", rms) * 160


def test_noisy_line_is_not_speech():
    """A GSM line hisses above the fixed threshold: the end of speech is found above the line's noise."""
    clock = Clock()
    m = LatencyMeter(clock)
    noise, voice = _tone(600), _tone(6000)
    for i in range(150):                 # 3 s of hiss before the caller speaks
        clock.t = i * 0.02
        m.caller_audio(noise)
    for i in range(50):                  # 1 s of speech, until 4.0
        clock.t = 3.0 + i * 0.02
        m.caller_audio(voice)
    for i in range(25):                  # hiss again while the agent prepares the answer
        clock.t = 4.0 + i * 0.02
        m.caller_audio(noise)
    clock.t = 4.5
    assert round(m.agent_audio(), 2) == 0.52, "from the end of speech, not from the last hiss frame"


def test_quiet_line_keeps_the_fixed_threshold():
    m = LatencyMeter(Clock())
    m.caller_audio(QUIET)
    assert m.threshold() == 330
