"""People laid over the hour as the microphone would have heard them (where she is at its limit, nothing of them comes through), then through the box's own
listener.   python mix.py teach|check|exam|alone SEED OUT.npz 000 001 ...
teach, check: made-up voices, for the listener to learn from and to be checked with; exam: the real interruptions of the talk log, never learnt from."""
import glob, os, pickle, sys, time, wave
for k in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS"): os.environ[k] = "1"
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import numpy as np
from scipy.signal import butter, fftconvolve, lfilter, resample_poly, sosfilt
HERE = Path(__file__).resolve().parent; SPEAKER = HERE.parent / "anve-speaker" / "anve-device"; sys.path.insert(0, str(SPEAKER)); D = "D:/Anve-Box/local-secrets/talk-log/hour/"; L = "D:/Anve-Box/local-secrets/talk-log/"; R = 48000
SAY = sorted(glob.glob(str(HERE.parent / "cutin" / "tts" / "say_*.wav"))); VOICES = sorted({f.split("_")[-1] for f in SAY}); KEPT = set(VOICES[::5])
LOOKS, KEEP = os.environ.get("LOOKS"), os.environ.get("KEEP")
def rd(f):
    with wave.open(f, "rb") as w: return resample_poly(np.frombuffer(w.readframes(w.getnframes()), np.int16) / 32768, 2, 1)
def active(z, lo=-30):
    n = len(z) // 960; p = (z[:n * 960].reshape(n, 960) ** 2).mean(1); s = np.convolve(p, np.ones(3) / 3, "same"); return s > s.max() * 10 ** (lo / 10) if s.max() > 0 else s > 1
def loud(s): return np.sqrt(np.mean(s[np.abs(s) > np.abs(s).max() * .05] ** 2)) + 1e-9
def in_room(s, rng):
    s = lfilter([1, rng.uniform(-.6, .4)], [1], s); n = int(rng.uniform(.06, .35) * R); h = rng.standard_normal(n) * np.exp(-np.arange(n) / rng.uniform(.015, .1) / R) * rng.uniform(.002, .03); h[0] = 1
    for _ in range(rng.integers(0, 5)): h[int(rng.uniform(.0007, .02) * R)] += rng.uniform(-.5, .5)
    return fftconvolve(s, h)[:len(s) + int(.12 * R)]
def noise(rng):
    """a sound of the room that is nobody speaking"""
    k = rng.integers(7); L_ = int(rng.uniform(.03, .5) * R); n = rng.standard_normal(L_); t = np.arange(L_) / R
    if k == 0: return n * np.exp(-t / rng.uniform(.002, .04))                                                             # a knock, a click
    if k == 1: f = rng.uniform(200, 2500); return np.sin(2 * np.pi * f * t) * np.exp(-t / rng.uniform(.008, .11)) + .2 * n * np.exp(-t / .005)
    if k == 2: lo = rng.uniform(200, 2500); return sosfilt(butter(2, [lo, min(9000, lo * rng.uniform(1.5, 4))], "band", fs=R, output="sos"), n) * np.hanning(L_)
    if k == 3:                                                                                                            # typing
        z = np.zeros(int(1.2 * R))
        for i in np.sort(rng.integers(0, len(z) - 481, rng.integers(3, 10))): z[i:i + 480] += rng.standard_normal(480) * np.exp(-np.arange(480) / 72) * rng.uniform(.4, 1)
        return z
    n = rng.standard_normal(int(rng.uniform(1.5, 12) * R)); t = np.arange(len(n)) / R; edge = np.clip(np.minimum(t, t[-1] - t) / rng.uniform(.05, .8), 0, 1)
    if k == 4: lo = rng.uniform(100, 3000); z = sosfilt(butter(2, [lo, min(12000, lo * rng.uniform(1.3, 6))], "band", fs=R, output="sos"), n)      # water, frying, a fan
    elif k == 5: f = rng.uniform(60, 600); z = sum(np.sin(2 * np.pi * f * h * t * (1 + .002 * np.sin(2 * np.pi * rng.uniform(.2, 3) * t)) + rng.uniform(0, 6)) / h ** rng.uniform(.3, 1.5) for h in range(1, 12)) + .3 * n   # a motor
    else: f = rng.uniform(900, 3500); z = np.sin(2 * np.pi * np.cumsum(f * (1 + .02 * np.sin(2 * np.pi * rng.uniform(1, 9) * t))) / R) + .1 * n        # a whistle
    return z * edge * (1 + rng.uniform(0, .6) * np.sin(2 * np.pi * rng.uniform(.5, 12) * t))
def one(job):
    import ctypes
    from anve_device import cutin, peaks
    ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x4000)
    mode, name, a, b, seed, net = job; a0 = a; rng = np.random.default_rng(seed); z = np.load(f"{D}true_{name}.npz", mmap_mode="r"); a, b = int(a * 50) * 960, int(b * 50) * 960
    z = np.load(f"{D}true_{name}.npz"); mic, made, echo, sent = (z[k][a:b] for k in ("mic", "made", "echo", "sent")); n = len(mic); near = np.zeros(n); lab = np.zeros(n // 960, bool); laid = []; q = np.sqrt(np.convolve((sent[::48] / 32768.) ** 2, np.ones(300) / 300, "same")) > 10 ** (-50 / 20)
    if mode in ("teach", "check"):
        say = [f for f in SAY if (f.split("_")[-1] in KEPT) == (mode == "check")]; k = int(rng.uniform(9, 13) * R)
        while k < n - 2 * R:
            s = rd(str(rng.choice(say))); r = int(rng.uniform(.86, 1.18) * 100); s = in_room(resample_poly(s, 100, r) if r != 100 else s, rng); s *= 10 ** (rng.uniform(-34, -11) / 20) / loud(s); s = s[:n - k]; near[k:k + len(s)] += s; v = active(s); i = np.flatnonzero(v)
            if len(i): b0 = k // 960; m = min(len(v), len(lab) - b0); lab[b0:b0 + m] |= v[:m]; laid.append((b0 + i[0], b0 + min(i[-1], m - 1)))
            k += len(s) + int(rng.uniform(1.5, 6) * R)
        for _ in range(rng.poisson(n / R / 9)): s = noise(rng); s = s[:n - 2]; i = int(rng.uniform(0, n - len(s) - 1)); near[i:i + len(s)] += s * 10 ** (rng.uniform(-44, -18) / 20) / (loud(s))
    if mode == "noise":                                                                                                     # only sounds that are nobody speaking
        k = int(9 * R)
        while k < n - 2 * R: s = noise(rng); s = s[:n - k]; near[k:k + len(s)] += s * 10 ** (rng.uniform(-40, -14) / 20) / loud(s); k += len(s) + int(rng.uniform(1.5, 4) * R)
    if mode == "exam":
        P = [p for p in pickle.load(open(L + "persons.pkl", "rb")) if p["why"] == "person"]; t = 12.0
        while t < n / R - 5:
            i = int(t * 1000)
            if q[i:i + 1200].mean() > .8 and q[max(0, i - 1200):i].mean() > .8:
                j = int(rng.integers(len(P))); s = P[j]["x"].astype(np.float64); k = int(t * R); s = s[:n - k]; near[k:k + len(s)] += s; v = active(s, -22); i = np.flatnonzero(v); lab[k // 960:k // 960 + len(v)] |= v[:len(lab) - k // 960]; laid.append((k // 960 + i[0], k // 960 + i[-1], j)); t += len(s) / R + rng.uniform(4, 8)
            else: t += .25
    f = lambda y: np.sign(y) * np.interp(np.abs(y), peaks.SHOULD, peaks.COMES)
    x = np.clip(mic + f(echo + near) - f(echo), -1, 1) if laid or near.any() else mic
    r = np.load("state/" + os.environ.get("ROOM", "new-room.npz")); e = cutin.Listener(cutin.Net(net or str(SPEAKER / "anve_device" / "cutin.npz")), 109.5, {k: r[k] for k in ("W", "P", "usual", "delay")}, False, True); X = np.zeros((n // 960, 60), np.float32); p = np.zeros(n // 960, np.float32); info = np.zeros((n // 960, 5), np.float32); said = []
    feed = e.features.feed; box = {}; looks, now, left, voice = [], None, [], None
    from anve_device.whose import Suspicion
    def spy(*w): box["x"] = feed(*w); return box["x"]
    e.features.feed = spy
    for k in range(n // 960):
        box.clear(); w = e.hear(x[k * 960:(k + 1) * 960].astype(np.float64) * 32768, made[k * 960:(k + 1) * 960], sent[k * 960:(k + 1) * 960].astype(np.float64))
        if box: X[k] = box["x"]
        if KEEP: left.append(e.clean[-1])
        p[k] = e.p; info[k] = (bool(box), e.loud[-1], e.took[-1] if e.took else 0, e.able, e.near)
        if w: said.append((k, w, e.k - e.since))
        if LOOKS:
            if w == "stop" and now is None: now = Suspicion(e.since); looks.append({"k": k, "since": k - (e.k - e.since), "at": []})
            whole = now.feed(e.k, e.p) if now else None
            if whole is not None:
                looks[-1]["at"].append(((e.k - now.since) * .02, whole, e.words(now.since)))
                if whole: now = None
    if KEEP:                                                       # where the speech detector hears a voice in what is left
        from voice_there import speech
        v = speech(cutin.plain(left).astype(np.float32)); voice = np.interp(np.arange(n // 960) * .02, np.arange(len(v)) * .032 + .016, v) > .5
    return {"voice": voice, "name": name, "from": a0, "X": X, "y": lab, "p": p, "info": info, "laid": laid, "said": said, "spoke": float(q.mean() * n / R), "mode": mode, "looks": looks}
def jobs(mode, seed, names, net="", piece=100):
    return [(mode, m, t, t + piece, seed * 1000 + i * 10 + j, net) for i, m in enumerate(names) for j, t in enumerate(range(0, 300, piece))]
if __name__ == "__main__":
    mode, seed, out = sys.argv[1], int(sys.argv[2]), sys.argv[3]; t = time.time()
    with ProcessPoolExecutor(int(os.environ.get("N", 10))) as ex: Q = list(ex.map(one, jobs(mode, seed, [a for a in sys.argv[4:] if not a.startswith("net=")], next((a[4:] for a in sys.argv if a.startswith("net=")), ""))))
    pickle.dump(Q, open(D + out, "wb")); mins = sum(q["spoke"] for q in Q) / 60; stops = [(q, k) for q in Q for k, w, _ in q["said"] if w == "stop" and k > 400]; hit = lambda q, k: any(a - 5 <= k <= b + 40 for a, b, *_ in q["laid"])
    got = [min([(k - a) * .02 for k, w, _ in q["said"] if w == "stop" and a - 5 <= k <= b + 40] or [9]) for q in Q for a, b, *_ in q["laid"] if a > 400]
    print(f"{mode} {seed}: {mins:.1f} min of her voice; stops with nobody there {sum(not hit(q, k) for q, k in stops)} ({sum(not hit(q, k) for q, k in stops) / mins:.2f} a minute); people {len(got)}, noticed {np.mean(np.array(got) < 9) if got else 0:.0%}, after {np.median([g for g in got if g < 9]) if got else 0:.2f} s; {time.time() - t:.0f} s")
