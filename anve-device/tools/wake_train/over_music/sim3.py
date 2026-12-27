"""A pretend box that plays a song while people speak near it, heard through the box's own listener (cutin.Listener):
what comes out is exactly what the recogniser is given over music. Voices, songs, rooms and noises are all made up.

    python sim.py train 0 160      streams 0 to 159, one minute each, into train_0.npz
    python sim.py val 9000 9030    voices and songs the training never has"""
import ctypes
import glob
import os
import sys
import time
import wave

os.environ["OPENBLAS_NUM_THREADS"] = "1"
import numpy as np  # noqa: E402
from concurrent.futures import ProcessPoolExecutor  # noqa: E402
from scipy.signal import butter, fftconvolve, lfilter, resample_poly, sosfilt  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
SPEAKER = os.path.join(HERE, "..", "..", "..")
sys.path.insert(0, SPEAKER)
from anve_device.cutin import Listener, Net, Sentence  # noqa: E402
from anve_device.follow import PRE, STEP  # noqa: E402
import gen3 as G3  # noqa: E402

F, SECONDS = 8000, 60
VOICES_KEPT = {"Kore", "Puck", "Leda", "Iapetus", "Gacrux"}       # only in the check
SONGS_KEPT = {"m02", "m06", "m09"}
NET = os.path.join(SPEAKER, "anve_device", "cutin.npz")


def read(p):
    with wave.open(p) as w:
        x = np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float64) / 32768
        ch, rate = w.getnchannels(), w.getframerate()
    x = x.reshape(-1, ch).mean(1)
    g = int(np.gcd(rate, F))
    return resample_poly(x, F // g, rate // g)


def spoken(p):
    x = read(p)
    e = np.convolve(x * x, np.ones(160) / 160, "same")
    on = np.flatnonzero(e > e.max() * 2e-3)
    return x[max(0, on[0] - 80):on[-1] + 80]


class Front8:
    """The listener's own front end, for sound that is at 8 kHz already."""
    SOS = butter(2, 200, "high", fs=F, output="sos")

    def __init__(self):
        self.z, self.last = np.zeros((1, 2)), 0.0

    def feed(self, x):
        y, self.z = sosfilt(self.SOS, x, zi=self.z)
        out = y - PRE * np.concatenate([[self.last], y[:-1]])
        self.last = y[-1]
        return out


def room(rng):
    """How the loudspeaker sounds at the microphone: the direct sound, a few walls, a tail."""
    t = np.arange(2400) / F * 1000 - 12
    h, k = np.zeros(2400), 96
    h[k:k + 40] = rng.standard_normal(40) * np.exp(-np.arange(40) / rng.uniform(3, 10))
    h /= np.sqrt(np.sum(h * h)) + 1e-9
    for _ in range(rng.integers(3, 10)):
        i = k + int(rng.uniform(1, 25) * 8)
        h[i:i + 12] += rng.standard_normal(12) * rng.uniform(.03, .25)
    tail = rng.standard_normal(2400) * 10 ** (-3 * np.maximum(t, 0) / 1000 / rng.uniform(.2, .8)) * (t > 2)
    h += tail * 10 ** (rng.uniform(-14, -5) / 20) / np.sqrt(np.sum(tail ** 2))
    return h / np.sqrt(np.sum(h * h))


def sung(x, rng):
    """A spoken line as a tune: slower, in steps, with a tremble."""
    n = int(len(x) * rng.uniform(1.15, 1.6))
    tune = np.repeat(rng.integers(-4, 6, n // 1600 + 1), 1600)[:n]
    rate = 2.0 ** (tune / 12) * (1 + .02 * np.sin(2 * np.pi * rng.uniform(4.5, 6.5) * np.arange(n) / F)) * len(x) / n
    return np.interp(np.cumsum(rate) % (len(x) - 1), np.arange(len(x)), x)


def knock(rng):
    n = int(rng.uniform(.03, .4) * F)
    z = rng.standard_normal(n)
    if rng.random() < .5:
        return z * np.exp(-np.arange(n) / rng.uniform(20, 300))
    lo = rng.uniform(200, 2000)
    return sosfilt(butter(2, [lo, min(3900, lo * rng.uniform(1.5, 4))], "band", fs=F, output="sos"), z) * np.hanning(n)


BARE = {7, 8, 9, 10, 11, 12, 16, 17} - {11}                   # stop_*: the orders without her name
QUIT = {"stop": {4: 1, 7: 0, 9: 1, 10: 1, 11: 1, 14: 1, 16: 1, 17: 0, 20: 1}, "call": {5: -1, 6: -1, 20: -1, 24: 1}}


def meaning(path):
    """(her name: 2 at the beginning, 1 later, 0 nowhere; an order to stop the music, said as such: 1, 0, or -1 when it can't be said)"""
    kind, line = os.path.basename(path).split("_")[:2]
    line = int(line)
    if kind == "stop":
        return (0 if line in BARE else 2), QUIT["stop"].get(line, -1)
    if kind == "call":
        return 2, QUIT["call"].get(line, 0)
    if kind == "order":
        return 2, 0
    if kind == "late":
        return 1, G3.LATE[line][1]
    if kind == "quit":
        return 0, 1
    return 0, -1 if kind == "say" else 0


rms = lambda x: np.sqrt(np.mean(np.sort(x * x)[-max(1, len(x) // 2):])) + 1e-9


def one(a):
    seed, kept = a
    rng = np.random.default_rng(seed)
    who = lambda p: os.path.basename(p)[:-4].split("_")[-1]
    mine = [p for p in sorted(glob.glob(os.path.join(HERE, "tts", "*.wav"))) if (who(p) in VOICES_KEPT) == kept or "sing_" in p]
    calls, orders, stops, lates, quits, talk, others, singers = ([p for p in mine if os.path.basename(p).startswith(k + "_")] for k in
                                                                ("call", "order", "stop", "late", "quit", "talk", "room", "sing"))
    if not kept:                                        # more made-up speech without her name, from the work on interruptions
        others += others + sorted(glob.glob(os.path.join(HERE, "tts", "say_*.wav")))
    songs = [p for p in sorted(glob.glob(os.path.join(HERE, "songs", "*.wav"))) if (os.path.basename(p)[:3] in SONGS_KEPT) == kept]
    n = SECONDS * F
    # the song, with somebody singing in most of them
    x, i = np.zeros(n), 0
    while i < n:
        m = read(str(rng.choice(songs)))
        s = int(rng.integers(0, max(1, len(m) - 14 * F)))
        m = m[s:s + int(rng.uniform(12, 30) * F)][:n - i]
        x[i:i + len(m)] += m / (np.std(m) + 1e-9)
        i += len(m) + int(rng.uniform(0, .8) * F)
    if rng.random() < .75:
        i = int(rng.uniform(0, 3) * F)
        while i < n - 2 * F:
            v = sung(spoken(str(rng.choice(singers))), rng)[:n - i]
            x[i:i + len(v)] += v / rms(v) * 10 ** (rng.uniform(-3, 6) / 20)
            i += len(v) + int(rng.uniform(.1, 3) * F)
    x *= .1 / np.std(x)
    # from the loudspeaker to the microphone: two clocks that wander, a loudspeaker that bends, a room that changes
    t, d, sg, v1, v2 = [0], [rng.uniform(-3, 3)], rng.choice([-1, 1]), *rng.uniform(1.2e-4, 6e-4, 2)
    while t[-1] < n:
        step = rng.uniform(1.5, 7) * F
        d.append(np.clip(d[-1] + sg * (v1 if sg > 0 else v2) * step, -9, 9))
        t.append(t[-1] + step)
        sg = -sg
    late = rng.uniform(.06, .13) * F                    # the real box: 106 to 109 ms
    px = np.interp(np.arange(n) - late - np.interp(np.arange(n), t, d), np.arange(n), x, left=0.0)
    level = rng.uniform(-24, -9)                        # dBFS at the microphone; the real box: -19 to -11
    q = px * 10 ** ((level + 20) / 20) * 3
    px = px * (1 + rng.uniform(-.1, .1) * q + rng.uniform(-.15, .15) * q * q)
    echo = fftconvolve(px, room(rng))[96:96 + n]
    echo /= np.std(echo)
    for _ in range(2):
        bw = rng.uniform(2, 20)
        k = int(n / F * bw) + 2
        z = fftconvolve(px * np.interp(np.arange(n) / F * bw, np.arange(k), rng.standard_normal(k)), room(rng))[96:96 + n]
        echo += z / np.std(z) * 10 ** ((rng.uniform(-26, -16) - 3) / 20)
    echo *= 10 ** (level / 20)
    # the people
    p, items, i = np.zeros(n), [], int(rng.uniform(9, 12) * F)
    while i < n - 4 * F:
        path = str(rng.choice((calls, orders, stops, lates, quits, talk, others)[int(rng.choice(7, p=(.1, .06, .1, .2, .18, .2, .16)))]))
        call, quit_ = meaning(path)
        s = spoken(path)
        r = int(rng.uniform(.86, 1.16) * 100)
        s = resample_poly(s, 100, r) if r != 100 else s
        s = lfilter([1, rng.uniform(-.5, .3)], [1], s)
        rt = rng.uniform(150, 1200)
        h = rng.standard_normal(2000) * np.exp(-np.arange(2000) / rt) * rng.uniform(.02, .15)
        h[0] = 1
        loud = rng.uniform(-32, -14)
        long = len(s)
        s = fftconvolve(s, h)[:long + 800]
        s = (s / rms(s) * 10 ** (loud / 20))[:n - i]
        p[i:i + len(s)] += s
        items.append((i // STEP, (i + long) // STEP, call, who(path), loud - level, os.path.basename(path).rsplit("_", 1)[0], quit_))
        i += len(s) + int(rng.uniform(1.3, 4) * F)
    for _ in range(rng.poisson(n / F / 15)):
        z = knock(rng)
        i = int(rng.uniform(0, n - len(z) - 1))
        p[i:i + len(z)] += z * 10 ** (rng.uniform(-42, -22) / 20) / rms(z)
    pink = np.cumsum(rng.standard_normal(n))
    pink -= np.convolve(pink, np.ones(400) / 400, "same")
    mic = echo + p + pink / np.std(pink) * 10 ** (rng.uniform(-56, -42) / 20)
    top = rng.uniform(.8, .95)                          # the microphone's own limit
    b = np.abs(mic) > top
    mic[b] = np.sign(mic[b]) * (top + (1 - top) * np.tanh((np.abs(mic[b]) - top) / (1 - top)))
    # ... and the box's own listener
    e = Listener(Net(NET), None, None, clock=False)
    e.sent, e.mic = Front8(), Front8()
    ends, sentence, out, heard = n // STEP, None, [], set()
    plan = {}                                           # besides what the listener hands over: a look and the whole of each
    for j, (on, off, *_rest) in enumerate(items):
        since = on + int(rng.integers(-6, 9))
        for k, whole in ((on + int(rng.choice([45, 58, 70])), False), (min(off + int(rng.integers(8, 20)), since + 170), True)):
            if k - since >= 35:
                plan.setdefault(k, []).append((since, whole, j))
    for k in rng.integers(500, ends - 10, 5):           # the song by itself
        if not any(on - 20 < k and k - 160 < off + 20 for on, off, *_r in items):
            plan.setdefault(int(k), []).append((int(k) - int(rng.integers(45, 160)), True, -1))

    def give(since, whole, j, how):
        """The last 3 s of a whole sentence, and what is in it."""
        if not whole:
            return
        w = np.frombuffer(e.words(since), "<i2")[-48000:]
        if len(w) < 11200:
            return
        name, order = 0, 0
        if j >= 0:
            on, off, call, _who, _db, _n, order = items[j]
            if since > on + 14 or e.k < off - 2:
                return                                      # not all of it is there: neither one nor the other
            name = -1 if call == 2 and e.k - on > 148 else int(call > 0)
        out.append((w, name, how, order, j, items[j][4] if j >= 0 else 99.0, items[j][5] if j >= 0 else "song"))

    for k in range(1, ends):
        a_, b_ = (k - 1) * STEP, k * STEP
        said = e.feed(mic[a_:b_] * 32767, np.clip(x[a_:b_], -1, 1) * 32767)
        if said == "stop":
            sentence = sentence or Sentence(e.since)
        whole = sentence.feed(e.k, e.p) if sentence else None
        if whole is not None:
            lap = [min(off, e.k) - max(on, sentence.since) for on, off, *_r in items]
            j = int(np.argmax(lap)) if lap and max(lap) > 8 else -1
            if j >= 0:
                heard.add(j)
            give(sentence.since, whole, j, "box")
            sentence = None if whole else sentence
        for since, w, j in plan.get(k, ()):
            give(since, w, j, "plan")
    took = float(np.median(e.took[-1500:])) if e.took else float("nan")
    return out, [(it[2], it[3], it[4], it[5], j in heard) for j, it in enumerate(items)], level, took


if __name__ == "__main__":
    if os.name == "nt":                                 # the owner's PC stays quick
        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x4000)
    kind, a, b = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
    t0 = time.time()
    with ProcessPoolExecutor(int(sys.argv[4]) if len(sys.argv) > 4 else 8) as ex:
        R = list(ex.map(one, [(s, kind == "val") for s in range(a, b)]))
    P = [q for r in R for q in r[0]]
    np.savez(os.path.join(HERE, f"late_{kind}_{a}.npz"), pcm=np.concatenate([q[0] for q in P]), cut=np.cumsum([0] + [len(q[0]) for q in P]),
             name=np.array([q[1] for q in P]), box=np.array([q[2] == "box" for q in P]), quit=np.array([q[3] for q in P]),
             item=np.array([f"{a}:{i}:{q[4]}" for i, r in enumerate(R) for q in r[0]]), above=np.array([q[5] for q in P]), line=np.array([q[6] for q in P]))
    n = np.array([q[1] for q in P]); o = np.array([q[3] for q in P])
    print(f"{kind}: {b - a} minutes, {len(P)} whole sentences: her name in {np.sum(n == 1)}, not in {np.sum(n == 0)}; stop the music in {np.sum(o == 1)}, not in {np.sum(o == 0)}; {time.time() - t0:.0f} s", flush=True)
