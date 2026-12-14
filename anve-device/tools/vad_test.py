#!/usr/bin/env python3
"""The speech detector's state, tested without a microphone:   python tools/vad_test.py

`anve_device.wake.SileroVAD` keeps the Silero model's state between frames. Left alone,
that state drifts on steady room noise and the detector goes dull: measured on 14 Dec
2026, a "Hey ANVE" that scored 0.93 fresh scored 0.55 after five quiet minutes, too
little for the segmenter, so the phrase was never decoded. The class now clears the
state after a quiet second and settles it on the last half second.

The first part runs anywhere: the model is replaced by a stand-in whose state drifts on
quiet and dulls its answer to speech, as the real one was measured to. The second part
needs the real model (faster-whisper, as on the speaker) and is skipped without it.

Frame labels:  S speech   m a murmur (scores 0.35, a hint of speech)
               f a faint sound (scores 0.25, under the hint)   . the room's quiet
"""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from anve_device.wake import SileroVAD  # noqa: E402

LEVEL = {"S": 0.3, "m": 0.02, "f": 0.005, ".": 0.0005}       # the stand-in tells them apart by level
ok = total = 0


def check(name, cond, detail=""):
    global ok, total
    total += 1
    ok += bool(cond)
    print(("  ok   " if cond else "  FAIL ") + name + (f"   [{detail}]" if detail and not cond else ""))


class Drifting:
    """In the Silero session's place. Its state is one number, how far it has drifted:
    every quiet window pushes it on by one, and speech scores 0.95 fresh and less the
    further it has drifted (0.17 after a quiet minute that nothing cleared)."""

    def __init__(self):
        self.calls = 0

    def run(self, _names, feed):
        self.calls += 1
        level = float(np.abs(feed["input"][0, SileroVAD.CONTEXT:]).mean())
        c = feed["c"]
        if level >= 0.1:
            p = 0.95 / (1.0 + float(c[0, 0, 0]) / 400.0)
        elif level >= 0.01:
            p = 0.35
        elif level >= 0.002:
            p = 0.25
        else:
            p, c = 0.0, c + 1.0
        return np.array([[p]], dtype=np.float32), feed["h"], c.astype(np.float32)


class Counted(SileroVAD):
    """The class under test on the stand-in, counting how often it clears its state."""

    def __init__(self, clearing: bool = True):
        self.session, self.clears = Drifting(), 0
        if not clearing:
            self.QUIET_WINDOWS = 10 ** 9             # as it was until 14 Dec 2026
        self.reset()

    def _clear(self):
        self.clears += 1
        super()._clear()

    @property
    def drift(self) -> float:
        return float(self.c[0, 0, 0])


def pcm(label: str, samples: int = 640) -> bytes:
    return np.full(samples, int(LEVEL[label] * 32768), dtype=np.int16).tobytes()


def run(vad, text: str) -> list:
    """'S*25 .*10' through 40 ms frames (25 frames = 1 s); the score after each frame."""
    out = []
    for part in text.split():
        label, _, n = part.partition("*")
        out += [vad.feed(pcm(label)) for _ in range(int(n or 1))]
    return out


WINDOW = SileroVAD.WINDOW
MINUTE = "." + f"*{25 * 60}"

print("the stand-in drifts, and a detector that is never cleared goes dull on it")
fresh = run(Counted(), "S*25")
check("a fresh detector hears the phrase", min(fresh) >= 0.9, f"{min(fresh):.2f}")
old = Counted(clearing=False)
run(old, MINUTE)
dull = run(old, "S*25")
check("never cleared: after one quiet minute the phrase scores under 0.5 (the fault)",
      max(dull) < 0.5 and old.clears == 1, f"{max(dull):.2f}, cleared {old.clears - 1} times")

print("cleared after each quiet second, it hears the phrase as a fresh one does")
for minutes in (1, 5, 20):
    v = Counted()
    worst = 0.0
    for _ in range(minutes):
        run(v, MINUTE)
        worst = max(worst, v.drift)
    got = run(v, "S*25")
    check(f"after {minutes} quiet minutes: every frame of the phrase is speech",
          sum(p >= 0.5 for p in got) == sum(p >= 0.5 for p in fresh) and min(got) >= 0.8, f"lowest {min(got):.2f}")
    check("... and the state never drifted further than a quiet second and its settling",
          worst <= SileroVAD.QUIET_WINDOWS + SileroVAD.SETTLE_WINDOWS, f"{worst:.0f}")

print("when it clears, and what it settles on")
v = Counted()
for _ in range(SileroVAD.QUIET_WINDOWS - 1):
    v.feed(pcm(".", WINDOW))
check("one window short of a quiet second: not cleared yet",
      v.clears == 1 and v.drift == SileroVAD.QUIET_WINDOWS - 1, f"cleared {v.clears - 1} times, drift {v.drift:.0f}")
v.feed(pcm(".", WINDOW))
check("the window that completes it: cleared, then settled on the last half second",
      v.clears == 2 and v.drift == SileroVAD.SETTLE_WINDOWS and v.quiet_n == 0
      and v.session.calls == SileroVAD.QUIET_WINDOWS + SileroVAD.SETTLE_WINDOWS,
      f"cleared {v.clears - 1} times, drift {v.drift:.0f}, {v.session.calls} windows scored")
got = run(v, "S*5")
check("a phrase that starts in the very next window is heard", min(got) >= 0.9, f"{min(got):.2f}")

print("speech, and a hint of it, are never cut by a clearing")
v = Counted()
run(v, "S*125")
check("five seconds of speech: the state is left alone", v.clears == 1)
run(v, "m*125")
check("five seconds of a murmur (a hint, 0.3 or more): left alone too", v.clears == 1)
run(v, "f*125")
check("a faint sound under the hint counts as quiet: cleared about once a second",
      4 <= v.clears - 1 <= 5, f"{v.clears - 1} times in 5 s")
v = Counted()
run(v, "S*25 .*30")
again = run(v, "S*25")
check("a quiet second between two phrases clears it, and the second is heard from its first frame",
      v.clears == 2 and again[0] >= 0.9, f"cleared {v.clears - 1} times, first frame {again[0]:.2f}")
v = Counted()
run(v, "S*10 .*20 S*10 .*20 S*10")
check("pauses shorter than a second inside talk clear nothing", v.clears == 1)

print("what feed() answers")
v = Counted()
run(v, "S*4")
check("a piece too short to complete a window: the last score again", v.feed(pcm("S", 100)) >= 0.9)
v = Counted()
v.feed(pcm("S", 384))
two = v.feed(pcm("S", 128) + pcm(".", 512))          # completes a speech window, then a quiet one
check("a frame that completes two windows: the higher of the two scores", two >= 0.9 and v.prob == two, f"{two:.2f}")
run(v, ".*3")
v.reset()
check("reset() forgets everything",
      v.pending.size == 0 and v.quiet_n == 0 and len(v.recent) == 0 and v.prob == 0.0 and v.drift == 0.0)

print("the real model (needs faster-whisper, as on the speaker)")
try:
    real = [SileroVAD(), SileroVAD()]
except Exception as e:                                       # noqa: BLE001  (not installed here)
    print(f"  skipped: {type(e).__name__}")
else:
    real[1].QUIET_WINDOWS = 10 ** 9                          # never cleared, for comparison
    rng = np.random.default_rng(7)
    top = [0.0, 0.0]
    for _ in range(25 * 60):                                 # a minute of steady noise at -57 dBFS
        f = np.clip(rng.normal(0.0, 43.0, 640), -32768, 32767).astype(np.int16).tobytes()
        top = [max(t, d.feed(f)) for t, d in zip(top, real)]
    cleared, never = (float(np.linalg.norm(d.c)) for d in real)
    # measured on the Pi, 14 Dec 2026: 30 against 123 after one minute, 29 against 166 after five
    check("a minute of steady noise: the cleared state stays put, the uncleared one has drifted",
          cleared <= 60 and never >= 2 * cleared, f"cleared {cleared:.0f}, never cleared {never:.0f}")
    check("... and the noise is still not taken for speech, nor for a hint of it", top[0] < 0.15, f"{top[0]:.2f}")

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
