#!/usr/bin/env python3
"""The microphone's clock repair (anve_device/micclock.py), on made-up sound: no microphone,
no files, about a minute.

    python tools/micclock_test.py

A voice-like sound is put through a clock that is wrong by a known amount, the way the
iBall 360Meet X does it (256 samples dropped on a 16 ms grid), and given to the repair in
10 ms pieces. What comes out is compared with the sound that went in."""
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from anve_device.micclock import DROP, GRID, MARGIN, RATE, MicClock  # noqa: E402

passed = failed = 0


def check(name: str, ok: bool, more: str = ""):
    global passed, failed
    passed, failed = passed + bool(ok), failed + (not ok)
    print(f"  {'ok  ' if ok else 'FAIL'} {name}{': ' + more if more else ''}")


def voice(seconds: float, seed: int, level: float = 0.1, room: float = -52.0) -> np.ndarray:
    """Talk-like sound: a buzzing pitch through moving resonances, in words with gaps, in a humming room."""
    rng = np.random.default_rng(seed)
    n = int(seconds * RATE)
    t = np.arange(n) / RATE
    knots = np.arange(0, seconds + 0.2, 0.15)
    move = lambda lo, hi: np.interp(t, knots, rng.uniform(lo, hi, knots.size))  # noqa: E731
    phase = np.cumsum(move(150, 260)) / RATE
    buzz = np.zeros(n)
    f1, f2, f3 = move(300, 800), move(900, 2200), move(2400, 3200)
    pitch = np.gradient(phase) * RATE
    for h in range(1, 22):
        f = h * pitch
        gain = sum(g / (1 + ((f - c) / w) ** 2) for c, w, g in ((f1, 90, 1.0), (f2, 130, 0.5), (f3, 200, 0.25)))
        buzz += gain * np.sin(2 * np.pi * h * phase)
    words = np.interp(t, knots, (rng.random(knots.size) > 0.3) * rng.uniform(0.3, 1.0, knots.size))
    hum = np.cumsum(rng.standard_normal(n))
    hum -= np.convolve(hum, np.ones(2400) / 2400, "same")
    hum = 0.8 * hum / hum.std() + 0.2 * rng.standard_normal(n)
    return buzz / buzz.std() * level * words + hum * 10 ** (room / 20)


def sinc_read(x: np.ndarray, at: np.ndarray) -> np.ndarray:
    base = np.floor(at).astype(int)
    out = np.zeros(at.size)
    for k in range(-11, 13):
        d = at - (base + k)
        out += x[np.clip(base + k, 0, x.size - 1)] * np.sinc(d) * np.cos(np.pi * np.clip(d / 24, -0.5, 0.5)) ** 2
    return out


def faulty(world: np.ndarray, beat: float, place: int):
    """`world` as the faulty microphone delivers it, and the sample numbers where it dropped."""
    speed = 1 + DROP / (beat * GRID)
    x = sinc_read(world, np.arange(int(world.size * speed) - 64) / speed)
    out, drops, i, n, due, step = [x[:place]], [], place, place, beat * 0.6, 0
    while i + GRID + DROP < x.size:
        step += 1
        if step >= due:
            drops.append(n)
            i += DROP
            due += beat
        out.append(x[i:i + GRID])
        i, n = i + GRID, n + GRID
    return pcm(np.concatenate(out)), np.array(drops)


def pcm(x: np.ndarray) -> np.ndarray:
    return np.round(np.clip(x, -1, 1) * 32767).astype(np.int16)


def through(x: np.ndarray, piece: int = 480, **known):
    clock, out, learnt = MicClock(**known), [], None
    for i in range(0, x.size - piece + 1, piece):
        out.append(clock.feed(x[i:i + piece]))
        if clock.locked and learnt is None:
            learnt = (i + piece) / RATE
    return clock, np.concatenate(out) / 32768, learnt


def slips(out: np.ndarray, world: np.ndarray, start: float, end: float, near: float = 30.0) -> np.ndarray:
    """How late the output is against the world, in ms, half a second at a time. A voice looks much
    like itself one pitch period later, so the match is normalised, and looked for within `near` ms
    of the middle of a first look."""
    def look(centre, width):
        late = []
        for a in np.arange(start, end - 0.6, 0.5):
            i = int(a * RATE)
            m = out[i:i + RATE // 2]
            if m.std() < 0.02:
                continue
            lo = i - int((centre + width) * RATE / 1000)
            w = world[lo:i + RATE // 2 - int((centre - width) * RATE / 1000)]
            n = 1 << 16
            c = np.fft.irfft(np.fft.rfft(w, n) * np.conj(np.fft.rfft(m, n)), n)[:w.size - m.size + 1]
            s = np.concatenate([[0.0], np.cumsum(w * w)])
            c = c / np.sqrt(s[m.size:] - s[:-m.size])
            k = int(np.argmax(c[1:-1])) + 1
            bend = c[k - 1] - 2 * c[k] + c[k + 1]
            late.append((i - lo - k - 0.5 * (c[k - 1] - c[k + 1]) / bend) / RATE * 1000)
        return np.array(late)
    middle = float(np.median(look(8.0, near)))
    return look(middle, 2.0) if near < 40 else look(8.0, near)


def main() -> int:
    began = time.time()
    print("healthy microphones are left alone")
    for room in (-52.0, -36.0):
        x = pcm(voice(45, 1, room=room))
        clock, out, learnt = through(x)
        lag = DROP + MARGIN
        check(f"no fault found, room at {room:.0f} dBFS", learnt is None)
        check("the sound is the same, only later", np.abs(out[lag:] * 32768 - x[:out.size - lag]).max() < 1e-6,
              f"{lag / RATE * 1000:.1f} ms")
    clock, out, learnt = through(np.zeros(20 * RATE, np.int16))
    check("dead silence stays dead silence", learnt is None and not out.any())

    print("faulty microphones are learnt and repaired")
    for beat, place, seed in ((110.7, 160, 2), (109.7, 672, 3), (80.3, 5, 4)):
        world = voice(55, seed)
        x, drops = faulty(world, beat, place)
        clock, out, learnt = through(x)
        check(f"a drop every {beat * GRID / RATE:.2f} s is learnt", learnt is not None and abs(clock.period - beat) < 0.1,
              f"after {learnt} s, beat {clock.period and round(clock.period, 2)}")
        if learnt is None:
            continue
        put = np.array([a for a, _ in clock.log])
        due = drops[(drops > learnt * RATE + 2 * GRID) & (drops < x.size - 2 * GRID)]
        off = np.array([np.abs(put - d).min() for d in due])
        check("every drop after that is put back, at most one step off", (off <= GRID).all() and (off == 0).mean() >= 0.8,
              f"{int((off == 0).sum())} of {off.size} exact")
        before = slips(x / 32768, world, learnt + 1, 54, near=60.0)
        after = slips(out, world, learnt + 1, 54)
        check("true time is kept", np.ptp(after) < 0.06, f"wanders {np.ptp(after):.3f} ms, before the repair {np.ptp(before):.1f} ms")
        check("as much comes out as goes in, and it never runs short", out.size == x.size // 480 * 480 and clock.late == 0)

    print("what the box may do to it")
    world = voice(100, 5)
    x, drops = faulty(world, 110.7, 160)
    cut = 45 * RATE
    clock, out, learnt = through(np.concatenate([x[:cut], x[cut + 1111:]]))
    check("a piece of sound lost on the way: the new place is found", clock.place == (160 - 1111) % GRID, f"place {clock.place}")
    x, drops = faulty(voice(40, 6), 110.7, 300)
    _, _, cold = through(x)
    _, _, warm = through(x, period=110.4)
    check("a beat learnt before shortens the learning", warm is not None and (cold is None or warm <= cold), f"{warm} s, else {cold} s")
    small = MicClock(period=110.4)
    out = np.concatenate([small.feed(p) for p in np.array_split(x[:20 * RATE], 3331)])
    whole = np.concatenate([MicClock.feed(c, x[:20 * RATE]) for c in [MicClock(period=110.4)]])
    check("the size of the pieces does not matter for how much comes out", out.size == whole.size == 20 * RATE)

    print(f"{passed}/{passed + failed} passed in {time.time() - began:.0f} s")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
