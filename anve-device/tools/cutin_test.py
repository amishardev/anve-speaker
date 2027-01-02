#!/usr/bin/env python3
"""Speaking over ANVE (follow.py, cutin.py, and what main.py does with it), tested without a microphone, a
speaker or a network:   python tools/cutin_test.py

A room is made up: her voice (the recorded lines in cutin_lines/) goes through a speaker whose clock zigzags and
through a room that rings on, and somebody else's line is laid over it."""
import asyncio
import base64
import os
import sys
import time
import types
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
from anve_device import cutin as C  # noqa: E402
from anve_device.follow import Follow, Front, STEP  # noqa: E402

ok = total = 0


def check(name, cond, detail=""):
    global ok, total
    total += 1
    ok += bool(cond)
    print(("  ok   " if cond else "  FAIL ") + name + (f"   [{detail}]" if detail else ""))


def lines() -> list[np.ndarray]:
    """Four recorded lines at 48 kHz, full scale 1, the longest first. They are this test's own (tools/cutin_lines): what is
    asked below was measured with them, and when her announcements were recorded anew (1 Jan 2027) seven checks failed."""
    out = []
    for p in sorted((HERE / "tools" / "cutin_lines").glob("*.pcm"), key=lambda p: -p.stat().st_size):
        x = np.frombuffer(p.read_bytes(), "<i2").astype(float) / 32768
        t = np.arange(len(x) * 2) / 2
        out.append(np.interp(t, np.arange(len(x)), x))
    return out


def room(seed=0, n=12000):
    """300 ms of a room at 48 kHz: the direct sound, some walls, a tail that dies away."""
    g = np.random.default_rng(seed)
    t = np.arange(n) / 48
    h = g.standard_normal(n) * 10 ** (-3 * t / 450) * 0.012 * (t > 2)
    h[:60] += np.hanning(60) * 0.5
    for _ in range(6):
        i = int(g.uniform(2, 20) * 48)
        h[i:i + 40] += np.hanning(40) * g.uniform(-0.12, 0.12)
    return h


def played(x, h, skip_at=None, skip_ms=20.0):
    """What the microphone hears of `x`: 90 ms late, the speaker's clock 300 ppm slow, then 400 ppm fast, ..."""
    n = len(x)
    knots = np.arange(0, n + 4 * 48000, 4 * 48000)
    late = np.cumsum([0] + [(4 * 48000) * (4e-4 if i % 2 else -3e-4) for i in range(len(knots) - 1)])
    d = 90 * 48 + np.interp(np.arange(n), knots, late)
    if skip_at:
        d[int(skip_at * 48000):] += skip_ms * 48
    y = np.interp(np.arange(n) - d, np.arange(n), x, 0, 0)
    m = 1 << int(np.ceil(np.log2(n + len(h))))
    y = np.fft.irfft(np.fft.rfft(y, m) * np.fft.rfft(h, m), m)[:n]
    return y * 10 ** (-15 / 20) / np.std(y[np.abs(y) > 0.1 * np.abs(y).max()])      # as loud as on the owner's box at 70 %


def faulty(y, ppm=2900.0, over=100.0):
    """What the microphone of the owner's box makes of the sound `y`: its clock runs 0.3 % too fast, and it loses 256
    samples whenever it has 256 too many, always at one place of its own grid of 768. Also: where it lost them (s)."""
    e = ppm * 1e-6
    x = np.interp(np.arange(int(len(y) * (1 + e)) - 2) / (1 + e), np.arange(len(y)), y)
    keep, at, lost = np.ones(len(x), bool), 311, []
    while at + 1024 < len(x):
        over += e * 768
        if over >= 256:
            keep[at:at + 256] = False
            lost.append((at - 256 * len(lost)) / 48000)
            over, at = over - 256, at + 256
        at += 768
    return x[keep], lost


def follow_alone(x, y, known=None):
    f, a, b = Follow(known), Front(), Front()
    before, after, none = [], [], np.zeros(STEP, bool)
    for i in range(0, len(x) - 959, 960):
        u, v = a.feed(x[i:i + 960]), b.feed(y[i:i + 960])
        left, _, _ = f.step(u, v, none)
        before.append(np.mean(v * v))
        after.append(np.mean(left * left))
    return f, np.array(before), np.array(after)


def gone(before, after, a, b):
    s = slice(int(a * 50), int(b * 50))
    return 10 * np.log10(before[s].sum() / (after[s].sum() + 1e-12))


def test_follow(x, h):
    print("taking her voice out")
    noise = np.random.default_rng(1).standard_normal(len(x)) * 10 ** (-62 / 20)
    y = played(x, h) + noise
    f, before, after = follow_alone(x, y)
    g1, g2 = gone(before, after, 6, 10), gone(before, after, 14, 20)
    check("her voice is found and goes down by 14 dB or more while the speaker's clock zigzags", min(g1, g2) > 14, f"{g1:.0f} and {g2:.0f} dB")
    check("the delay is right", abs(f.when[-1] / 8 + 12 - 90) < 6, f"{f.when[-1] / 8 + 12:.0f} ms")
    r = f.room()
    f, before, after = follow_alone(x, y, r)
    g = gone(before, after, 1.5, 3)
    check("with the room of the last talk it works within 1.5 s", g > 10 and f.log and f.log[0][1] == "the room of before", f"{g:.0f} dB")
    from anve_device.playback import EARCONS, tone
    chord = np.repeat(np.frombuffer(tone(EARCONS["start"], each=0.11, ring=0.55, gain=0.2), "<i2").astype(float) / 32768, 2)
    z = np.concatenate([np.zeros(24000), chord, np.zeros(48000), x[:8 * 48000]])
    f, before, after = follow_alone(z, played(z, h) + np.random.default_rng(1).standard_normal(len(z)) * 10 ** (-62 / 20), r)
    begins = (24000 + len(chord) + 48000) / 48000
    check("the sound the speaker starts with isn't taken for her: she is looked for once she speaks, and found where she is",
          f.log and f.log[0][1] == "the room of before" and f.log[0][0] > begins and abs(f.log[0][2] + 12 - 90) < 6, str([(q[1], round(q[0], 1), round(q[2])) for q in f.log]))
    f, before, after = follow_alone(x, played(x, h, skip_at=9.0) + noise)
    g = gone(before, after, 12, 18)
    check("a skip of the speaker (20 ms) is noticed and followed", g > 12 and any(q[1] == "skipped" for q in f.log), f"{g:.0f} dB, {[(q[1], round(q[0], 1)) for q in f.log]}")
    f, before, after = follow_alone(x, noise)
    check("a speaker that is off changes nothing", abs(gone(before, after, 5, 20)) < 1.0)


def test_peaks(x, h, other):
    print("the peaks the microphone cuts off")
    from anve_device.peaks import COMES, SHOULD
    y = played(x, h)
    y *= 2.2 / np.percentile(np.abs(y), 99.8)                 # as loud as on the owner's box at 95 %: twice what it can take
    noise = np.random.default_rng(3).standard_normal(len(x)) * 10 ** (-52 / 20)

    def heard(z):
        return np.sign(z) * np.interp(np.abs(z), SHOULD, COMES) + noise
    net = str(Path(C.__file__).with_name("cutin.npz"))

    def listen(mic, peaks):
        kind = type("L", (C.Listener,), {"PEAKS": peaks})
        e, got = kind(C.Net(net), clock=False, soft=True), []
        for i in range(0, len(x) - 959, 960):
            if e.feed(mic[i:i + 960] * 32767, x[i:i + 960] * 32767) == "stop":
                got.append(round(i / 48000, 2))
        return float(np.median(e.took[-500:])), got, e
    before, _, _ = listen(heard(y), False)
    after, alone, e = listen(heard(y), True)
    check("put back, much more of her voice can be taken away", after > before + 4, f"{before:.1f} dB without, {after:.1f} with")
    check("...and she is never stopped by herself", alone == [], str(alone))
    at = 14.0
    o = other[:int(2.5 * 48000)] * 0.1 / np.std(other[np.abs(other) > 0.01])         # a person at -20 dBFS, she far above
    z = y.copy()
    z[int(at * 48000):int(at * 48000) + len(o)] += o
    _, got, _ = listen(heard(z), True)
    check("a person is heard over her all the same", any(at < t < at + 1.5 for t in got) and not any(t < at for t in got), str(got))
    # what the microphone can take is left alone
    soft = y * 0.25
    _, _, e = listen(np.clip(soft, -1, 1) + noise, True)
    check("a voice it can take is left as it is", e.peaks.lost == 0.0)


def test_first():
    print("the sound programs go first")
    from anve_device import first as F
    had, which = sys.modules.get("resource"), F.shutil.which
    fake = types.ModuleType("resource")
    fake.RLIMIT_RTPRIO, fake.RLIM_INFINITY = 14, -1
    try:
        sys.modules["resource"] = fake
        for what, limit, tool, wanted in (("the service allows it: with priority", (95, 95), "/usr/bin/chrt", ["chrt", "-f", "40", "pw-play", "-"]),
                                          ("it is not allowed: as any other program", (0, 0), "/usr/bin/chrt", ["pw-play", "-"]),
                                          ("the tool for it is missing: as any other program", (95, 95), None, ["pw-play", "-"])):
            fake.getrlimit, F.shutil.which = (lambda _n, got=limit: got), (lambda _n, got=tool: got)
            check(what, F.first("pw-play", "-") == wanted, str(F.first("pw-play", "-")))
    finally:
        F.shutil.which = which
        sys.modules.pop("resource", None)
        if had:
            sys.modules["resource"] = had


def test_judge():
    print("from a suspicion to certainty")

    def say(ps, moved=False):
        j, out = C.Judge(), []
        for k, p in enumerate(ps):
            w = j.feed(p, lambda: moved)
            if w:
                out.append((w, k))
        return out
    person = say([0.1] * 10 + [0.97] * 60)
    check("somebody speaks: lower, then stop within 0.4 s", [w for w, _ in person][:2] == ["lower", "stop"] and person[1][1] - 10 <= 20, str(person[:2]))
    check("a short sound: lower, then back, never stop", [w for w, _ in say([0.1] * 10 + [0.97] * 5 + [0.1] * 80)] == ["lower", "back"])
    check("one loud moment does nothing", say([0.1] * 10 + [0.99] * 2 + [0.1] * 50) == [])
    check("her own echo after a skip: no stop", all(w != "stop" for w, _ in say([0.97] * 60, moved=True)))
    again = say([0.7] * 4 + [0.1] * 30 + [0.7] * 20)
    check("after a false one it is harder to convince for a moment", [w for w, _ in again] == ["lower", "back"], str(again))


def test_listener(x, h, other):
    print("the whole listener")
    if not Path(C.__file__).with_name("cutin.npz").exists():
        check("the network is there (anve_device/cutin.npz)", False)
        return
    net = str(Path(C.__file__).with_name("cutin.npz"))
    y = played(x, h) + np.random.default_rng(2).standard_normal(len(x)) * 10 ** (-62 / 20)

    def words(mic):
        e, out, t = C.Listener(C.Net(net)), [], 0.0
        for i in range(0, len(x) - 959, 960):
            s = time.perf_counter()
            w = e.feed(mic[i:i + 960] * 32767, x[i:i + 960] * 32767)
            t += time.perf_counter() - s
            if w:
                out.append((w, round(i / 48000, 2)))
        return out, t / (len(x) / 48000)
    alone, cost = words(y)
    check("while she speaks alone she is never stopped", all(w != "stop" for w, _ in alone), f"{alone}, {cost * 100:.0f} % of one core")
    at, z = 13.0, y.copy()
    o = other[:int(2.5 * 48000)] * 0.08 / np.std(other[np.abs(other) > 0.01])        # a person at -22 dBFS
    z[int(at * 48000):int(at * 48000) + len(o)] += o
    over, _ = words(z)
    # a microphone that keeps time, but whose sound has small gaps (the virtual speaker): left alone, it works
    gaps, g = z.copy(), np.random.default_rng(5)
    for i in np.cumsum(g.integers(20000, 90000, 60)):
        gaps[i:i + 256] = 0
    e, got = C.Listener(C.Net(net), clock=False), []
    for i in range(0, len(x) - 959, 960):
        w = e.feed(gaps[i:i + 960] * 32767, x[i:i + 960] * 32767)
        if w:
            got.append((w, round(i / 48000, 2)))
    check("a healthy microphone with small gaps is left alone: still heard over her", np.median(e.took) > 12
          and any(w == "stop" and at < t < at + 1.2 for w, t in got) and not any(w == "stop" and t < at for w, t in got),
          f"{np.median(e.took):.0f} dB, {got[:6]}")
    # The microphone of the owner's box, from being switched on: the room is known, but not the moment of the next loss,
    # and half the losses cannot be heard. Until 23 Dec 2026 the pieces were then put back at wrong moments for good:
    # interrupting worked for some minutes, and then only now and then.
    e = C.Listener(C.Net(net), clock=False)
    for i in range(0, 12 * 48000, 960):
        e.feed(y[i:i + 960] * 32767, x[i:i + 960] * 32767)
    known = e.follow.room()
    for name, times, told in (("", 1.0, True), (", and the volume is changed", 1.8, True),
                              (", and somebody turns the speaker's knob", 0.5, False)):
        bad = played(x, h)
        bad[8 * 48000:] *= times
        bad += np.random.default_rng(8).standard_normal(len(bad)) * 10 ** (-62 / 20)
        there = 17.0
        bad[int(there * 48000):int(there * 48000) + len(o)] += o
        bad, lost = faulty(np.clip(bad, -1, 1))
        e, got = C.Listener(C.Net(net), 256 / 0.0030 / 768, known, True), []
        for i in range(0, min(len(bad), len(x)) - 959, 960):
            if told and times != 1.0 and i == 8 * 48000:
                e.louder(times)
            if e.feed(bad[i:i + 960] * 32767, x[i:i + 960] * 32767) == "stop":
                got.append(round(i / 48000, 2))
        put = [(k - e.clock.due_was) % e.clock.period for k in [(q * 48000 - e.clock.place) / 768 for q in lost[-3:]]]
        check(f"a microphone that loses a piece every 1.8 s, put back at a guess{name}: the beat is put right, and a person is heard",
              e.clock.set_right > 0 and any(there < t < there + 1.2 for t in got) and not [t for t in got if t < there]
              and np.median(e.took[-400:]) > 10 and not e.clock.late,
              f"{np.median(e.took[-400:]):.0f} dB, put right {e.clock.set_right} times, off by {np.round(np.minimum(put, e.clock.period - np.array(put)), 1)} steps, {got[:4]}")
    # The room is not the one it remembers, not even nearly: it starts from the beginning. (Until 23 Dec 2026, 15:00, it
    # ended with an error instead, after a second and a half of her voice, again and again.)
    g = np.random.default_rng(12)
    hall = g.standard_normal(12000) * 10 ** (-3 * np.arange(12000) / 48 / 200) * 0.03
    m = np.fft.irfft(np.fft.rfft(np.roll(x, 60 * 48), 1 << 21) * np.fft.rfft(hall, 1 << 21), 1 << 21)[:len(x)]
    m = m * 10 ** (-20 / 20) / np.std(m[np.abs(m) > 0.1 * np.abs(m).max()]) + g.standard_normal(len(x)) * 10 ** (-55 / 20)
    m[int(at * 48000) + 6 * 48000:int(at * 48000) + 6 * 48000 + len(o)] += o * 1.5
    e, got = C.Listener(C.Net(net), 256 / 0.0030 / 768, known, True), []
    e.clock = C.NoFault()
    for i in range(0, len(x) - 959, 960):
        w = e.feed(m[i:i + 960] * 32767, x[i:i + 960] * 32767)
        if w == "stop":
            got.append(round(i / 48000, 2))
    check("a room it does not recognise at all: it is learnt from the beginning, and a person is heard", e.follow.found is True
          and any(at + 6 < t < at + 7.2 for t in got), f"{np.median(e.took[-200:]):.0f} dB, {[(q[1], round(q[0], 1)) for q in e.follow.log]}, {got[:4]}")
    # nothing of her can be taken away, whatever the reason: then her voice is left alone. On 23 Dec 2026, at 55 % volume,
    # she turned herself down 26 times in 11 answers: it sounded like a broken speaker.
    g = np.random.default_rng(11)
    knots = np.arange(0, len(x) + 2400, 2400)
    sway = np.interp(np.arange(len(x)), knots, g.uniform(-240, 240, len(knots)))          # her sound comes and goes by 5 ms
    lost_cause = np.interp(np.arange(len(x)) + sway, np.arange(len(x)), y)
    e, got = C.Listener(C.Net(net), clock=False), []
    for i in range(0, len(x) - 959, 960):
        w = e.feed(lost_cause[i:i + 960] * 32767, x[i:i + 960] * 32767)
        if w == "stop":
            got.append((w, round(i / 48000, 2)))
    check("nothing of her can be taken away: her voice is left alone", np.median(e.took) < 4 and not got,
          f"{np.median(e.took):.0f} dB, {got[:5]}")
    # she is too loud for the microphone, and its own limiter turns her down and up again all the time
    m = z * 10 ** (10 / 20)
    much = np.sqrt(np.convolve(m * m, np.ones(240) / 240, "same") + 1e-12)
    turned = np.minimum(1, 0.25 / much)[::240]
    for i in range(1, len(turned)):
        turned[i] = min(turned[i], turned[i - 1] + 0.004)
    m = np.clip(m * np.interp(np.arange(len(m)), np.arange(len(turned)) * 240, turned) * 2.5, -1, 1)
    e, got = C.Listener(C.Net(net), clock=False), []
    for i in range(0, len(x) - 959, 960):
        w = e.feed(m[i:i + 960] * 32767, x[i:i + 960] * 32767)
        if w == "stop":
            got.append(round(i / 48000, 2))
    check("she is too loud for the microphone: she isn't stopped by herself, and a person is heard", np.median(e.took) > 9
          and any(at < t < at + 1.2 for t in got) and not [t for t in got if t < at], f"{np.median(e.took):.0f} dB, {got[:4]}")
    # the box is moved while she speaks: another room, and 8 dB louder at the microphone
    moved, there = y.copy(), 21.0
    moved[5 * 48000:] = (played(x, room(9)) * 2.5 + np.random.default_rng(4).standard_normal(len(x)) * 10 ** (-62 / 20))[5 * 48000:]
    moved[int(there * 48000):int(there * 48000) + len(o)] += o * 2.5
    e, got = C.Listener(C.Net(net), clock=False), []
    for i in range(0, len(x) - 959, 960):
        w = e.feed(moved[i:i + 960] * 32767, x[i:i + 960] * 32767)
        if w == "stop":
            got.append(round(i / 48000, 2))
    check("the box is moved while she speaks: the new room is learnt, and a person is heard over her again",
          any(there < t < there + 1.2 for t in got) and not [t for t in got if 9 < t < there],
          f"{np.median(e.took[-300:]):.0f} dB, {[(q[1], round(q[0], 1)) for q in e.follow.log]}, {got}")
    # the speaker's sound slips by a few ms: after a silence (15 of 85 answers on the owner's box, 22 Dec 2026) or while
    # she speaks. Until it is found, all that is left is she herself.
    sent = np.concatenate([x[:11 * 48000], np.zeros(4 * 48000), x[11 * 48000:21 * 48000]])
    for name, slip, nearer, when in (("after a silence her voice arrives later", 7.0, 0, 13),
                                     ("after a silence her voice arrives earlier", -6.0, 0, 13),
                                     ("her voice slips in the middle of a sentence", -5.3, 0, 10.6),
                                     ("the same on a short way to the microphone (16 ms)", 16.0, 74, 8.9)):
        m = np.append(played(sent, h, when, slip)[nearer * 48:], np.zeros(nearer * 48))
        m += np.random.default_rng(7).standard_normal(len(m)) * 10 ** (-62 / 20)
        m[int(11.8 * 48000):int(11.8 * 48000) + len(o)] += o             # somebody asks something in the silence...
        there = 19.0
        m[int(there * 48000):int(there * 48000) + len(o)] += o           # ...and speaks over the answer
        e, got = C.Listener(C.Net(net), clock=False), []
        for i in range(0, len(sent) - 959, 960):
            if e.feed(m[i:i + 960] * 32767, sent[i:i + 960] * 32767) == "stop":
                got.append((round(i / 48000, 2), round((e.k - e.since) * 0.02, 2)))
        check(f"{name}: she is not taken for a person, and a person is heard",
              any(there < t < there + 1.2 and ago < 1.2 for t, ago in got) and not [t for t, _ in got if t < there],
              f"{got[:4]}, {[(q[1], round(q[0], 1)) for q in e.follow.log]}")
    # somebody goes on speaking while she begins to answer: nothing shows yet that her voice is taken away, and still
    begins = 15 + np.flatnonzero(np.abs(sent[15 * 48000:]) > 0.01)[0] / 48000
    loud = other[np.argmax(np.abs(other) > 0.02):][:int(2.5 * 48000)] / np.std(other[np.abs(other) > 0.01])
    for name, slip, nearer, level in (("", 0.0, 0, -22), (", and louder than she is", 0.0, 0, -14),
                                      (", and her voice slips", 5.0, 0, -22), (", on a short way", 5.0, 74, -22)):
        m = np.append(played(sent, h, 13, slip)[nearer * 48:], np.zeros(nearer * 48))
        m += np.random.default_rng(7).standard_normal(len(m)) * 10 ** (-62 / 20)
        i = int((begins - 1.0) * 48000)
        m[i:i + len(loud)] += loud * 10 ** (level / 20)
        e, got = C.Listener(C.Net(net), clock=False), []
        for i in range(0, 18 * 48000, 960):
            if e.feed(m[i:i + 960] * 32767, sent[i:i + 960] * 32767) == "stop":
                got.append(round(i / 48000 - begins, 2))
        check(f"somebody is already speaking when she begins{name}: she stops within 1.1 s", bool(got) and 0 < got[0] < 1.1, f"{got[:3]}")
    # she speaks so softly that the room's noise hides her: little can be taken away, and little is left of her
    noisy = np.random.default_rng(6).standard_normal(len(x) + 5 * 48000) * 10 ** (-42 / 20)
    m, s = noisy.copy(), np.concatenate([np.zeros(5 * 48000), x])
    m[5 * 48000:] += (z - y) + y * 10 ** (-24 / 20)
    e, got = C.Listener(C.Net(net), clock=False), []
    for i in range(0, len(s) - 959, 960):
        w = e.feed(m[i:i + 960] * 32767, s[i:i + 960] * 32767)
        if w == "stop":
            got.append(round(i / 48000 - 5, 2))
    check("she speaks softly in a noisy room: a person is still heard over her", any(at < t < at + 1.2 for t in got)
          and not [t for t in got if t < at], f"{np.median(e.took):.0f} dB, {got}")
    # somebody asks (-22 dBFS), she answers; then a voice across the room, or the same person again
    ask = np.zeros(5 * 48000)
    ask[48000:48000 + len(o)] = o
    ask += np.random.default_rng(3).standard_normal(len(ask)) * 10 ** (-62 / 20)
    for name, gain, wanted in (("the person who asked speaks over her: she stops", 1.0, True),
                               ("a voice across the room (20 dB softer) does not stop her", 0.1, False)):
        z = y.copy()
        z[int(at * 48000):int(at * 48000) + len(o)] += o * gain
        e, got = C.Listener(C.Net(net)), []
        m, s = np.concatenate([ask, z]), np.concatenate([np.zeros(len(ask)), x])
        for q in range(0, len(m) - 959, 960):
            w = e.feed(m[q:q + 960] * 32767, s[q:q + 960] * 32767)
            if w:
                got.append((w, round((q - len(ask)) / 48000, 2)))
        check(name, any(w == "stop" and at < t < at + 1.2 for w, t in got) == wanted, f"asked at {e.asked:.0f} dB, {got}")
    e = C.Listener(C.Net(net))
    e.since, e.k = 0, 60
    e.clean = [np.sin(np.arange(i * STEP, (i + 1) * STEP) * 0.5) * 0.01 for i in range(125)]
    w = np.frombuffer(e.words(), "<i2")
    check("the words come at 16 kHz and at a speaking level", w.size == 75 * 320 and 2000 < np.abs(w[4000:-4000]).max() < 12000, f"{w.size}, {np.abs(w).max()}")
    hit = [t for w, t in over if w == "stop" and at < t < at + 1.2]
    check("somebody speaks over her: she stops within 1.2 s", bool(hit), str(over))


async def test_speaker_side():
    print("what the speaker does with it")
    try:
        from anve_device.main import Device
        from anve_device.playback import Playback
    except ImportError as e:
        print(f"  (left out here: {e})")
        return
    did = []
    p = Playback("nowhere")

    async def client_send(m):
        did.append(("send", m["type"]))
        return True
    d = types.SimpleNamespace(playback=p, reply_until=time.monotonic() + 9, srv={"cloud": 1, "s": "speaking"}, muted=False, ptt=False,
                              recording=False, meeting=None, _media_loud=lambda: False, stats={"cut_ins": 0}, index=160000, cut=None, voiced=100, doubt=0.0, kept_back=[],
                              mistakes=[], deaf_until=0.0, left=None, unsure={}, answers=1, company_until=0.0, room_talk=[], talking=True, cutin=None,
                              send_from=None, streaming=False, wake_t=0.0, segmenter=types.SimpleNamespace(reset=lambda: None), look=lambda: None, screen=None,
                              client=types.SimpleNamespace(send=client_send, take_back=lambda: b"\x05\x00" * 2400))
    sent = []
    d.trail = types.SimpleNamespace(on=False, note=lambda *a, **k: None, clip=lambda *a, **k: None)
    d.her_text, d.heard_by, d.cfg = "", {}, {"audio": {"speaker_volume": 0.5}}

    async def send_audio(f):
        sent.append(f)
        return True
    d.client.send_audio, d._spoken = send_audio, lambda words: words[:2] == b"\x07\x00"
    d.voice_db, d.too_loud = 0.0, False
    for name in ("_may_cut_in", "on_cut_in", "_cut_in", "_carry_on", "_late", "_soft"):
        setattr(d, name, getattr(Device, name).__get__(d))
    answer = (np.arange(24000 * 4) % 3000).astype("<i2").tobytes()
    p.play(answer)
    await d.on_cut_in({"do": "lower"})
    await d.on_cut_in({"do": "somebody"})
    check("somebody seems to speak: she talks on, as loud as before, and nothing is sent", p.active and did == [] and d.doubt, str(did))
    await d.on_cut_in({"do": "back"})
    check("...and it was nothing", p.active and did == [] and not d.doubt)
    carry = Device._carry_on
    d._carry_on = lambda cut: carry(d, cut, 0.3, 0.05)
    await d.on_cut_in({"do": "stop", "ago": 0.5})
    check("stop: silence, the talk goes on, and the words from their beginning are sent",
          not p.active and ("send", "wake") in did and d.send_from == 160000 - int(0.8 * 16000) and d.streaming, str(did))
    await asyncio.sleep(0.5)
    check("nobody was heard: she goes on with her answer, with what came meanwhile", p.active and p._queued >= len(answer) - 100, str(p._queued))
    check("one mistake: she can be interrupted again at once", d._may_cut_in())
    await d.on_cut_in({"do": "stop", "ago": 0.5})
    await asyncio.sleep(0.5)
    check("a second one in the same answer: she speaks on, and is not stopped for some seconds",
          p.active and not d._may_cut_in() and d.deaf_until > time.monotonic() + 5)
    d.deaf_until, d.mistakes = 0.0, []
    p.flush()
    p.play(answer)
    d.reply_until = time.monotonic() + 9
    await d.on_cut_in({"do": "stop", "ago": 0.5})
    d.cut = None                                              # the person's words arrived (transcript.in)
    await asyncio.sleep(0.5)
    check("somebody was heard: the old answer stays gone", not p.active)
    p.play(answer)
    d.reply_until = time.monotonic() + 9
    await d.on_cut_in({"do": "stop", "ago": 0.5})
    await asyncio.sleep(0.15)
    d.voiced += 6                                             # the box hears speech; ANVE's words are not there yet
    await asyncio.sleep(0.4)
    check("somebody is still talking and ANVE hasn't understood it yet: the old answer stays gone", not p.active)
    p.play(answer)
    d.reply_until = time.monotonic() + 9
    sent.clear()
    await d.on_cut_in({"do": "stop", "ago": 0.5, "words": base64.b64encode(b"\x07\x00" * 6400).decode()})
    check("the person's words from the listener go to ANVE, whole and first", len(sent) == 10 and d.send_from is None, str(len(sent)))
    await asyncio.sleep(0.5)
    check("something short was said (\"ruko\"): she stays silent", not p.active)
    p.play(answer)
    d.reply_until, d.streaming = time.monotonic() + 9, False
    await d.on_cut_in({"do": "lower"})
    p.flush()                                                 # her answer ends while the listener is still in doubt
    d.reply_until, d.streaming, d.kept_back = 0.0, True, [(b"\x01\x00" * 640, True, False)]
    sent.clear()
    did.clear()
    await d.on_cut_in({"do": "stop", "ago": 0.4, "words": base64.b64encode(b"\x07\x00" * 6400).decode()})
    check("somebody began as she ended: their words go to ANVE from the first one, once",
          len(sent) == 10 and ("send", "wake") not in did and not d.doubt and not d.kept_back, f"{len(sent)}, {did}")
    await d.on_cut_in({"do": "lower"})
    await d.on_cut_in({"do": "stop", "ago": 0.7, "words": base64.b64encode(b"\x07\x00" * 9600).decode()})
    check("...and only once, however long the listener goes on naming them", len(sent) == 10 and not d.doubt, str(len(sent)))
    d.reply_until, d.streaming = time.monotonic() - 0.1, True
    await d.on_cut_in({"do": "lower"})
    check("somebody begins right after her last word: the microphone waits for the listener", bool(d.doubt))
    await d.on_cut_in({"do": "back"})
    check("...and goes on when it was nothing", not d.doubt)
    p.play(answer)
    d.reply_until, d._media_loud = time.monotonic() + 9, lambda: True
    await d.on_cut_in({"do": "stop", "ago": 0.5})
    check("music at full volume: nothing stops her", p.active)
    d._media_loud = lambda: False                             # turned down under the talk, as after every "Hey ANVE"
    await d.on_cut_in({"do": "stop", "ago": 0.5})
    check("music turned down under the talk: she can be interrupted", not p.active)
    p.play(answer)
    d.reply_until, d.muted = time.monotonic() + 9, True
    did.clear()
    await d.on_cut_in({"do": "stop", "ago": 0.5})
    check("with the microphone muted nothing stops her", p.active and ("send", "wake") not in did)

    print("her voice, never louder than the microphone can take")
    import tempfile
    os.environ["ANVE_STATE_DIR"] = tempfile.mkdtemp()
    for name in ("_kept_level", "_soft", "_her_level", "_song_limit", "_kept_limit"):
        setattr(d, name, getattr(Device, name).__get__(d))
    for name in ("LEVEL_FILE", "TOP", "LOUD", "FINE", "AIM", "SOFTEST", "LIMIT_FILE", "SONG_AT", "LEAST", "MOST"):
        setattr(d, name, getattr(Device, name))
    d.voice_db, d.too_loud, d.song_t, d.nears = d._kept_level(), False, 0.0, []
    usual_media, d.media = getattr(d, "media", None), None
    loud, fine, quiet = {"do": "level", "db": -10.0, "top": 0.05, "s": 9.0}, {"do": "level", "db": -18.0, "top": 0.002}, {"do": "level", "db": -25.0, "top": 0.0}
    tone_ = (np.ones(100) * 10000).astype("<i2").tobytes()
    check("nothing is known yet: her voice is as the volume says", d.voice_db == 0.0 and d._soft(tone_) == tone_)
    await d.on_cut_in(loud)
    check("one loud answer (somebody may have shouted over her): nothing changes", d.voice_db == 0.0)
    await d.on_cut_in(loud)
    check("twice at the microphone's limit: she comes down by what is too much, at most 6 dB at a time", d.voice_db == -6.0, str(d.voice_db))
    heard = np.frombuffer(d._soft(tone_), "<i2")
    check("...and that is what is played", abs(int(heard[0]) - 5012) <= 2 and heard.size == 100, str(heard[0]))
    await d.on_cut_in(fine)
    await d.on_cut_in(fine)
    check("no longer at the limit: she stays there", d.voice_db == -6.0)
    await d.on_cut_in({"do": "level", "db": -13.0, "top": 0.0})
    await d.on_cut_in({"do": "level", "db": -13.0, "top": 0.0})
    check("still arriving too loud: a little more", d.voice_db == -10.0, str(d.voice_db))
    for _ in range(9):
        await d.on_cut_in(loud)
    check("she is never turned down by more than 15 dB", d.voice_db == -15.0)
    check("it is kept across a restart", d._kept_level() == -15.0)
    await d.on_cut_in(quiet)
    await d.on_cut_in(quiet)
    check("room again (the volume was turned down): she comes back, half a decibel an answer", d.voice_db == -14.0, str(d.voice_db))
    await d.on_cut_in({"do": "level"})
    check("a line without numbers changes nothing", d.voice_db == -14.0)
    d.song_t = time.monotonic() - 3
    for _ in range(3):
        await d.on_cut_in({**loud, "s": 40.0})
    check("a loud song says nothing about her voice", d.voice_db == -14.0 and not d.nears, str(d.voice_db))

    print("songs, as loud as the place allows")
    set_to, told_again = [], []
    d.media = types.SimpleNamespace(music_max=0.30, playing=False, ducked=False, set_speaker=set_to.append)
    d.body, d.cfg = types.SimpleNamespace(report=lambda: told_again.append(1)), {**getattr(d, "cfg", {}), "audio": {"speaker_volume": 0.85}}
    d.song_t, d.voice_db, d.nears = 0.0, -15.0, []
    office = {"do": "level", "db": -9.0, "top": 0.18, "s": 4.0}
    await d.on_cut_in(office)
    check("one answer is not enough to go by", d.media.music_max == 0.30 and not set_to)
    await d.on_cut_in(office)
    check("beside the loudspeaker, as in the office: about 30 %", 0.27 < d.media.music_max < 0.31, d.media.music_max)
    for _ in range(4):
        await d.on_cut_in({"do": "level", "db": -21.0, "top": 0.0, "s": 4.0})
    check("the microphone a metre away: songs may be half as much again", 0.45 < d.media.music_max < 0.56, d.media.music_max)
    check("... at once, and she is told what she may say", set_to[-1] == 0.85 and len(told_again) == len(set_to) and told_again)
    check("... and it is kept across a restart", d._kept_limit(0.3) == d.media.music_max)
    for _ in range(5):
        await d.on_cut_in({"do": "level", "db": -2.0, "top": 0.6, "s": 4.0})
    check("right beside it: about a fifth, and never less", 0.20 <= d.media.music_max < 0.23, d.media.music_max)
    d.media.music_max = 0.0
    await d.on_cut_in(office)
    check("no limit wanted: none is set", d.media.music_max == 0.0)
    d.media, d.voice_db = usual_media, 0.0

    print("...with ANVE Box: nothing of her sentence is lost (D314)")
    told, kept = [], [b"\x05\x00" * 2400]

    async def cloud_send(m):
        told.append(m)
        if m["type"] == "wake":
            kept.clear()                                      # what comes after this is kept apart (boxvoice._open)
        return True

    def take_back():
        rest, kept[:] = b"".join(kept), []
        return rest
    numbers = iter(range(1, 99))
    asked = []
    d.client = types.SimpleNamespace(send=cloud_send, send_audio=send_audio, take_back=take_back, cuts=True,
                                     hold=lambda: next(numbers), another=lambda: next(numbers))
    d.cutin = types.SimpleNamespace(ask=asked.append)
    for name in ("_pause", "_decide", "_spoke", "_go_on", "_or_nobody", "_take_up", "_resume", "_somebody_else", "_they_meant_her", "_in_company"):
        setattr(d, name, getattr(Device, name).__get__(d))
    for name in ("COMPANY_S", "LISTENS_S", "WORDS_S", "NO_WORDS_S", "WHOLE_S"):
        setattr(d, name, getattr(Device, name))
    d.LISTENS_S, d.WORDS_S, d.NO_WORDS_S, d.WHOLE_S = 0.4, 0.6, 0.3, 0.25      # everything a little quicker than in a room
    decide = Device._decide
    d._decide = lambda cut: decide(d, cut, 0.05)              # her echo is gone after 0.05 s
    on_json, on_audio = Device.on_json.__get__(d), Device.on_audio.__get__(d)
    d.app, d.offers, d.media, d.holding, d.held, d.drop_reply_until = None, types.SimpleNamespace(person_starts=lambda: False, anve_said=lambda t: None), None, False, [], 0.0
    d.heard, d.anve_asked, d.has_spoken = "", False, True
    d.pool = None
    read = {"wake": False, "stop": "", "text": "rahul chalo", "ms": 1}
    d.spotter = types.SimpleNamespace(over_her=lambda words: dict(read))
    speech = base64.b64encode(b"\x07\x00" * 6400).decode()     # 0.4 s with speech in it, as `_spoken` here sees it
    noise = base64.b64encode(b"\x01\x00" * 6400).decode()

    def again(**more):
        p.flush()
        p.play(answer)
        d.reply_until, d.streaming, d.send_from, d.cut, d.left, d.unsure = time.monotonic() + 9, False, None, None, None, {}
        d.mistakes, d.deaf_until, d.srv, d.muted, d.company_until = [], 0.0, {"cloud": 1, "s": "speaking"}, False, 0.0
        told.clear(), sent.clear(), asked.clear()
        kept[:] = [b"\x05\x00" * 2400]
        for k, v in more.items():
            setattr(d, k, v)

    def says(m):
        return [x for x in told if all(x.get(k) == v for k, v in m.items())]
    again()
    at = d.index
    await d.on_cut_in({"do": "stop", "ago": 0.6, "words": speech, "hers": speech, "why": "speech"})
    number = d.left["id"]
    check("the listener is certain: she is silent, the cloud is told, and their words go to ANVE whole, then all the room has heard since",
          not p.active and d.cut is None and len(sent) == 10 and d.send_from == at and d.streaming
          and told == [{"type": "wake", "word": "", "score": 1.0, "cut": number, "told": False}], str(told))
    check("...and she cannot be \"interrupted\" again while she is silent", not d._may_cut_in())
    check("...but the rest of her answer is kept, with what had come of it meanwhile", len(d.left["rest"]) >= len(answer) - 100 + 4800)
    await on_json({"type": "transcript.in", "text": "ruko"})
    await asyncio.sleep(0.8)
    check("their words come: that answer is done with", d.left is None and not p.active and not says({"nobody": True}))
    again()
    await d.on_cut_in({"do": "stop", "ago": 0.6, "words": speech, "hers": speech, "why": "speech"})
    await on_audio(b"\x09\x00" * 2400)
    check("she answers before their words are written: the old answer is done with too", d.left is None and p._queued == 4800, str(p._queued))
    again()
    await d.on_cut_in({"do": "stop", "ago": 0.6, "words": speech, "hers": speech, "why": "the same voice (0.41 after 0.8 s)"})
    number = d.left["id"]
    await asyncio.sleep(0.3)
    d.voiced += 3                                             # they still speak
    await asyncio.sleep(0.45)
    check("while they speak nobody is given up", not says({"nobody": True}) and d.left is not None)
    await asyncio.sleep(0.45)
    check("no words, no answer, and silence: the cloud is told that nobody wanted anything", says({"nobody": True}) == [{"type": "cut", "id": number, "nobody": True}], str(told))
    kept[:] = [b"\x06\x00" * 1200]                            # the last of her voice, on its way when she was stopped
    await on_json({"type": "cut", "id": number + 1, "real": False})
    check("an answer about another moment changes nothing", d.left is not None and not p.active)
    await on_json({"type": "cut", "id": number, "real": False})
    check("...and she goes on with the rest of her sentence, from where she was stopped",
          d.left is None and p.active and p._queued >= len(answer) - 100 + 4800 + 2400, str(p._queued))
    check("...and nothing says that other people are in the room", asked == [])
    again()
    for _ in range(3):
        d.reply_until = time.monotonic() + 9
        await d.on_cut_in({"do": "stop", "ago": 0.6, "words": speech, "hers": speech, "why": "speech"})
        await on_json({"type": "cut", "id": d.left["id"], "real": False})
        await on_json({"type": "transcript.in", "text": "achha"})
    check("\"achha\" three times: she goes on each time, and can still be stopped", p.active and d._may_cut_in() and d.mistakes == [])
    again()
    await d.on_cut_in({"do": "stop", "ago": 0.6, "words": speech, "hers": speech, "why": "speech"})
    await on_json({"type": "cut", "id": d.left["id"], "real": False})
    check("the cloud finds that the words were for somebody else: she goes on at once", d.left is None and p.active)
    again()
    d.srv["s"] = "listening"                                  # the live AI has finished, she still speaks for some seconds
    await d.on_cut_in({"do": "stop", "ago": 0.6, "words": speech, "hers": speech, "why": "speech"})
    await asyncio.sleep(0.45)
    check("the whole answer was here already: the speaker ends the sentence by itself", d.left is None and p.active and p._queued >= len(answer) - 100
          and not says({"nobody": True}) and told[-1].get("resumed") is not None, str(told[-1]))
    again()
    await d.on_cut_in({"do": "stop", "ago": 0.6, "words": noise, "hers": noise, "why": "she had finished"})
    await asyncio.sleep(0.15)
    check("nobody knows yet whether it was speech: she waits, and nothing of the room goes out", d.cut and not p.active and sent == [] and told == [])
    await asyncio.sleep(0.5)
    check("...and it wasn't: she goes on, nothing is lost, and the live AI never heard of it",
          p.active and p._queued >= len(answer) - 100 + 4800 and [m.get("resumed") is not None for m in told] == [True] and sent == [], str(told))
    again()
    await d.on_cut_in({"do": "stop", "ago": 0.6, "words": noise, "hers": noise, "why": "no talk is on"})
    await asyncio.sleep(0.2)
    d.voiced += 6
    await asyncio.sleep(0.1)
    check("they go on speaking, now that she is silent: it was a person after all", d.left is not None and len(sent) == 10 and says({"type": "wake"}) != [], str(told))
    again()
    await d.on_cut_in({"do": "stop", "ago": 0.6, "words": noise, "hers": noise, "why": "she had finished"})
    d.srv = {"cloud": 0, "s": "idle"}                         # the talk ends in the pause
    await asyncio.sleep(0.6)
    check("the talk ended in the pause: nothing more is played or said", d.cut is None and not p.active and told == [])
    again()
    for _ in range(2):
        d.reply_until = time.monotonic() + 9
        await d.on_cut_in({"do": "stop", "ago": 0.6, "words": noise, "hers": noise, "why": ""})
        await asyncio.sleep(0.6)
    check("twice for nothing in one answer: she talks on, and is not stopped for some seconds",
          p.active and not d._may_cut_in() and d.deaf_until > time.monotonic() + 5)
    again()
    await d.on_cut_in({"do": "stop", "ago": 0.6, "words": speech, "hers": speech, "why": "speech"})
    d.left["at"] -= 20
    await asyncio.sleep(0.1)
    check("a room that talks on and on: that sentence is given up", d.left is None and not says({"nobody": True}))

    print("...and who may stop her")
    again()
    await d.on_cut_in({"do": "other", "ago": 1.5, "words": speech, "hers": speech, "why": "another voice (0.05)"})
    await asyncio.sleep(0.1)
    question = says({"type": "cut", "unsure": True})
    check("another voice: she talks on, and the cloud is asked meanwhile", p.active and d.cut is None and len(question) == 1 and question[0]["words"] == speech, str(told)[:90])
    await on_json({"type": "cut", "id": question[0]["id"], "real": False})
    check("...it wasn't for her: nothing happens", p.active and d.left is None)
    again()
    await d.on_cut_in({"do": "other", "ago": 1.5, "words": speech, "hers": speech, "why": "another voice (0.05)"})
    await asyncio.sleep(0.1)
    d.index += 9999
    await on_json({"type": "cut", "id": says({"unsure": True})[0]["id"], "real": True})
    check("...it was for her after all: she stops, and hears it from its first word to now",
          not p.active and len(sent) == 10 and d.send_from == d.index - 9999 and says({"type": "wake"}) != [])
    again()
    await d.on_cut_in({"do": "other", "ago": 1.5, "words": speech, "hers": speech, "why": "another voice (0.05)"})
    await asyncio.sleep(0.1)
    d.answers += 1
    await on_json({"type": "cut", "id": says({"unsure": True})[0]["id"], "real": True})
    check("...but she is in another answer by then: it is left alone", p.active and d.left is None)
    for word in ({"stop": "ruko"}, {"wake": True}):
        again()
        kept_read = dict(read)
        read.update(word)
        await d.on_cut_in({"do": "other", "ago": 1.5, "words": speech, "hers": speech, "why": "another voice (0.05)"})
        await asyncio.sleep(0.1)
        check(f"another voice says {'\"ruko\"' if 'stop' in word else 'her name'}: she stops", not p.active and says({"type": "wake"}) != [] and not says({"unsure": True}))
        read.clear()
        read.update(kept_read)
    again()
    await on_json({"type": "others"})
    check("the cloud says that words were for somebody else: the listener looks closer", asked == [{"company": True}] and d.company_until > time.monotonic() + 500)

    print("...with an ANVE Box that reads first what was said (D315)")
    for name in ("_ask", "_until_known", "_was_said"):
        setattr(d, name, getattr(Device, name).__get__(d))
    d.NEAR, d.QUIET_S, d.KNOWN_S, d.alike, d.wary_until = Device.NEAR, 0.1, 0.6, None, 0.0

    async def pause(n, near, words):
        told.append({"type": "cut", "id": n, "paused": True, "near": near})
        kept.clear()
        for i in range(0, len(words) - 1279, 1280):
            await send_audio(words[i:i + 1280])
    d.client.pauses, d.client.pause = True, pause
    stop = {"do": "stop", "ago": 0.6, "words": speech, "hers": speech}
    again()
    at = d.index
    await d.on_cut_in({**stop, "why": "speech"})
    number = d.left["id"]
    check("she is paused, and only the cloud hears of it, with their words from the first one",
          not p.active and len(sent) == 10 and d.send_from == at and d.streaming and told == [{"type": "cut", "id": number, "paused": True, "near": True}], str(told))
    await asyncio.sleep(0.2)
    check("they are silent: it is told so, and that nothing was said since", told[-1] == {"type": "cut", "id": number, "quiet": True, "more": False}, str(told))
    d.voiced += 5
    await asyncio.sleep(0.06)
    check("...and that they go on", told[-1] == {"type": "cut", "id": number, "quiet": False}, str(told))
    await asyncio.sleep(0.2)
    check("...and are silent again, with more to read", told[-1] == {"type": "cut", "id": number, "quiet": True, "more": True}, str(told))
    await on_json({"type": "transcript.in", "text": "of before"})
    kept[:] = [b"\x06\x00" * 1200]
    await on_json({"type": "cut", "id": number, "real": False, "why": "nobody"})
    check("nothing was said: she goes on from where she was, with all that came meanwhile",
          d.left is None and p.active and p._queued >= len(answer) - 100 + 4800 + 2400 and len(d.mistakes) == 1, str(p._queued))
    check("...and the listener is told that who spoke in the pause isn't the one she is talking with", {"passing": True} in asked, str(asked))
    n = len(told)
    await asyncio.sleep(0.2)
    check("...and nothing more is said about it", len(told) == n)
    d.reply_until = time.monotonic() + 9
    await d.on_cut_in({**stop, "why": "speech"})
    await on_json({"type": "cut", "id": d.left["id"], "real": False, "why": "agreed"})
    check("\"achha\" is no mistake of the listener's", p.active and len(d.mistakes) == 1 and d.wary_until < time.monotonic())
    again()
    await d.on_cut_in({**stop, "why": "speech"})
    await on_json({"type": "cut", "id": d.left["id"], "real": True})
    await asyncio.sleep(0.3)
    check("words for her: this answer is done with", d.left is None and not p.active and not says({"real": True}) and not says({"quiet": True}))
    again()
    await d.on_cut_in({**stop, "why": "speech"})
    await asyncio.sleep(0.9)
    check("no answer from the cloud, and silence: she goes on by herself", d.left is None and p.active and told[-1].get("resumed") is not None, str(told))
    again()
    await d.on_cut_in({**stop, "why": "speech"})
    for _ in range(22):
        d.voiced += 1
        await asyncio.sleep(0.04)
    check("no answer, and they are still speaking: the live AI is to hear them", d.left is None and not p.active and says({"real": True}) != [], str(told))
    kept[:] = [b"\x06\x00" * 1200]
    await on_json({"type": "cut", "id": d.given_up["id"], "real": False, "why": "nobody"})
    check("...and when the cloud's word comes late, that nobody had wanted anything, she still goes on with her sentence",
          p.active and d.given_up is None and p._queued >= len(answer) - 100 + 2400, str(p._queued))
    for late, how in ((lambda: on_json({"type": "transcript.in", "text": "ruko"}), "their words came"), (lambda: on_audio(b"\x09\x00" * 2400), "she answers already")):
        again()
        await d.on_cut_in({**stop, "why": "speech"})
        number = d.left["id"]
        for _ in range(22):
            d.voiced += 1
            await asyncio.sleep(0.04)
        if how != "their words came":
            d.answers += 1
        await late()
        n = p._queued
        await on_json({"type": "cut", "id": number, "real": False, "why": "nobody"})
        check(f"...but not when {how} in the meantime", p._queued <= n and not says({"resumed": 0}), f"{n} {p._queued}")
    again()
    await d.on_cut_in({**stop, "why": "", "words": noise})
    await on_json({"type": "transcript.in", "text": "...ka mausam batao"})
    check("the end of their question comes in writing while she listens whether anybody spoke: her sentence isn't thrown away", d.cut is not None)
    d.cut["at"] -= 60
    d._undecided = Device._undecided.__get__(d)
    d.UNDECIDED_S = Device.UNDECIDED_S
    await d._undecided()
    check("nothing was ever decided about a pause: she goes on by herself", d.cut is None and p.active)
    again()
    d.company_until = time.monotonic() + 99
    await d.on_cut_in({**stop, "why": "the same voice (0.35 after 0.5 s)", "like": 0.35})
    check("in company, a voice that is only a little like the one she is talking with: that is said too", told[0]["near"] is False)
    again()
    d.company_until = time.monotonic() + 99
    await d.on_cut_in({**stop, "why": "the same voice (0.61 after 0.8 s)", "like": 0.61})
    check("...and a voice that is surely it", told[0]["near"] is True)
    for word in ({"do": "ask", "why": "whose voice isn't clear yet"}, {"do": "stop", "why": "probably the same voice (0.24)"}, {"do": "other", "why": "another voice (0.05)"}):
        again()
        await d.on_cut_in({**stop, **word, "like": 0.24})
        await asyncio.sleep(0.05)
        check(f"{word['why']}: she talks on while it is read", p.active and d.left is None and len(told) == 1 and told[0]["unsure"] is True and told[0]["like"] == 0.24, str(told)[:90])
    d.index += 777
    await on_json({"type": "cut", "id": told[0]["id"], "real": True})
    await asyncio.sleep(0.3)
    check("...they were for her: she stops, and the live AI hears them without being asked again",
          not p.active and d.left is None and len(sent) == 10 and [m.get("paused") or m.get("real") for m in told if "unsure" not in m] == [True, True], str(told)[-200:])
    again()
    for _ in range(2):
        d.reply_until = time.monotonic() + 9
        await d.on_cut_in({**stop, "why": "speech"})
        await on_json({"type": "cut", "id": d.left["id"], "real": False, "why": "nobody"})
    d.reply_until, n = time.monotonic() + 9, len(told)
    await d.on_cut_in({**stop, "why": "speech"})
    await asyncio.sleep(0.05)
    check("twice for nothing: she isn't deaf, but talks on while what is said is read", p.active and d.left is None and d._may_cut_in() and told[n]["unsure"] is True, str(told[n:])[:90])
    again()
    d.wary_until, d.client.pauses = 0.0, False
    await d.on_cut_in({**stop, "do": "ask", "why": "whose voice isn't clear yet"})
    await asyncio.sleep(0.05)
    check("a cloud that can't read it is not asked so early", told == [])
    p.flush()


def test_who():
    print("may this one stop her?")
    from anve_device.whose import Suspicion

    class Aside:
        def do(self, what, must=False):
            what()

    class Whose:
        net, people, says = 1, [1], 0.0

        def like(self, x):
            return self.says

        def forget(self):
            self.people = []

        def asked(self, x):
            return 0.0

    class Speech:
        most = 0.9

        def of(self, x):
            return self.most

    asks = []

    def told(company, alike, speech, length, on=True, ends=None, reads=False):
        """What comes of somebody who speaks for `length` steps: (word, after how many steps)."""
        sure = C.Sure(Whose(), Speech(), Aside())
        sure.talk(on)
        sure.company, sure.speech.most, sure.reads = company, speech, reads
        ears = types.SimpleNamespace(since=100, k=117, p=0.99, speaking=True, words=lambda since: b"\0\0" * 16000)
        word = sure.feed("stop", ears)
        asks.clear()
        while (word is None or word[0] == "ask") and ears.k < 400:
            if word:
                asks.append(ears.k - 100)
            ears.k += 1
            ears.p = 0.99 if ears.k < 100 + length else 0.0
            ears.speaking = ends is None or ears.k < ends
            sure.whose.says = alike(ears.k - 100) if callable(alike) else alike
            word = sure.feed(None, ears)
        return (word[0], ears.k - 100) if word else None
    check("alone with her: speech is enough, after half a second", told(False, 0.0, 0.9, 60) == ("stop", 25), str(told(False, 0.0, 0.9, 60)))
    check("...also a word as short as \"ruko\"", told(False, 0.0, 0.4, 20) == ("stop", 25), str(told(False, 0.0, 0.4, 20)))
    check("a noise is no speech: she talks on", told(False, 0.0, 0.1, 60)[0] == "back")
    check("in company: the voice she is talking with stops her", told(True, 0.45, 0.9, 60) == ("stop", 25))
    taken = []
    sure = C.Sure(Whose(), Speech(), Aside())
    sure.talk(True)
    sure._asked = taken.append
    sure.asked(["a request"])
    sure.passing = time.monotonic() + 1.0
    sure.asked(None)
    sure.asked(["what somebody said beside her"])
    sure.asked(["the next request"])
    check("who only spoke beside her, and she went on, is none of the voices she is talking with", taken == [["a request"], ["the next request"]], str(taken))
    check("...which may take a second to be known", told(True, lambda k: 0.1 if k < 50 else 0.35, 0.9, 90) == ("stop", 55), str(told(True, lambda k: 0.1 if k < 50 else 0.35, 0.9, 90)))
    check("another voice doesn't", told(True, 0.05, 0.9, 60)[0] == "other")
    check("...and while it isn't clear, it may be read (ANVE Box, D315)", asks and all(1.0 > at / 50 >= 0.5 or at in (55, 72) for at in asks), str(asks))
    check("a voice only just like hers whom she talks with stops her", told(True, 0.35, 0.9, 60) == ("stop", 25))
    check("...but not when the cloud reads what isn't clear: she talks on", told(True, 0.31, 0.9, 60, reads=True)[0] == "stop" and told(True, 0.31, 0.9, 60, reads=True)[1] > 50
          and told(True, 0.45, 0.9, 60, reads=True) == ("stop", 25), str(told(True, 0.31, 0.9, 60, reads=True)))
    check("a voice that isn't quite clear counts once they have finished", told(True, 0.25, 0.9, 40) == ("stop", 55), str(told(True, 0.25, 0.9, 40)))
    check("a noise in company is nothing either", told(True, 0.05, 0.1, 40)[0] == "back")
    check("her answer ends meanwhile: nothing is left to protect", told(True, 0.05, 0.9, 60, ends=140) == ("stop", 40), str(told(True, 0.05, 0.9, 60, ends=140)))
    check("no talk is on: the speaker decides", told(True, 0.05, 0.9, 60, on=False) == ("stop", 17))
    s = Suspicion(0)
    check("the last look is the whole sentence, after 2.3 s at most", [k for k in range(200) if s.looks is not None and s.feed(k, 1.0) is True][:1] == [115])


def test_switched_off():
    """Her microphone is switched off with its own button, for an hour and more."""
    print("\nThe microphone is switched off")
    hers = np.zeros((960, 2), "<i2")
    hers[:, 1] = 500                            # she plays music meanwhile: that isn't the microphone's sound
    off, on = hers.tobytes(), (hers + np.array([3, 0], "<i2")).tobytes()

    def waits(pieces, linked=lambda: True):
        left, now, looks = list(pieces), [0.0], []

        def read():
            now[0] += 0.2
            return left.pop(0) if left else b""

        def look():
            looks.append(now[0])
            return linked()

        return C.until_heard(read, look, lambda: now[0]), len(left), looks

    came, left, looks = waits([off] * 900 + [on] + [off] * 5)
    check("it waits three minutes for the first sound, and stops waiting with it", came and left == 5, f"{left} left")
    check("...and looks every 15 s whether the microphone is still there", 10 <= len(looks) <= 12, str(len(looks)))
    cut = off[:-1], off[-1:] + off[:-2], off[-2:] + off      # a pipe cuts where it likes
    check("sound that she plays herself isn't the microphone's, wherever the pieces are cut", waits(cut * 20)[0] is False)
    check("her first sound is found behind such a cut, too", waits((*cut, off[:-3], off[-3:] + on))[0])
    came, left, _ = waits([off] * 900, linked=lambda: False)
    check("the microphone was taken away: begin anew", not came and left > 800, f"{left} left")
    check("the recorder has ended: begin anew", waits([off] * 3)[0] is False)
    listed = f"{C.NAME}:input_FL\n  |<- mic.one:capture_MONO\n{C.NAME}:input_FR\n  |<- speaker:monitor_FL\nother:input_FL\n  |<- mic.two:capture_MONO\n"
    run, C.subprocess.run = C.subprocess.run, lambda *a, **k: types.SimpleNamespace(stdout=listed)
    try:
        check("which microphone reaches it", C._linked("mic.one") and not C._linked("mic.two") and not C._linked("speaker"))
    finally:
        C.subprocess.run = run


def main():
    all_lines = lines()
    voice = np.concatenate([np.concatenate([q, np.zeros(14000)]) for q in all_lines[1:]] * 6)[:24 * 48000]
    voice = voice / np.std(voice[np.abs(voice) > 0.01]) * 0.12
    other = all_lines[0]
    h = room()
    test_first()
    test_switched_off()
    test_judge()
    test_peaks(voice, h, np.interp(np.arange(0, len(other), 0.82), np.arange(len(other)), other))
    test_follow(voice, h)
    test_listener(voice, h, np.interp(np.arange(0, len(other), 0.82), np.arange(len(other)), other))
    test_who()
    asyncio.run(test_speaker_side())
    print(f"{ok} of {total} passed")
    return 0 if ok == total else 1


if __name__ == "__main__":
    sys.exit(main())
