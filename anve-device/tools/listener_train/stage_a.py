"""The hour once through the whole chain: the microphone on true time, which samples were made up, and what she herself sounded like there (with her peaks). Kept
for mixing people into it as the microphone would have heard them.   python stage_a.py 000 001 ..."""
import os, sys
for k in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS"): os.environ[k] = "1"
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import numpy as np, sound
SPEAKER = Path(__file__).resolve().parent.parent / "anve-speaker" / "anve-device"; sys.path.insert(0, str(SPEAKER)); D = "D:/Anve-Box/local-secrets/talk-log/hour/"
def one(n):
    import ctypes
    from anve_device import cutin, peaks
    ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x4000)
    s, r = sound.read(f"{D}rec_{n}.flac"); z = np.load("state/new-room.npz"); room = {k: z[k] for k in ("W", "P", "usual", "delay")}; e = cutin.Listener(cutin.Net(str(SPEAKER / "anve_device" / "cutin.npz")), 109.5, room, True); X, M, P, G = [], [], [], []
    for k in range(len(s) // 960):
        q = s[k * 960:(k + 1) * 960].astype(np.float64); x = e.clock.feed(q[:, 0]); made = e.clock.made.copy(); n0 = e.follow.n; e.hear(x, made, q[:, 1]); echo = e.peaks.sound(e.follow, n0, True)
        X.append(x.astype(np.float32) / 32768); M.append(made); P.append((np.zeros(960) if echo is None else echo).astype(np.float32)); G.append(e.took[-1] if e.took else 0)
    np.savez(f"{D}true_{n}.npz", mic=np.concatenate(X), made=np.concatenate(M), echo=np.concatenate(P), sent=s[:len(X) * 960, 1]); np.savez(f"{D}room_{n}.npz", **(e.follow.room() or {}), beat=e.clock.period or 0)
    return n, float(np.median(G[1500:]))
if __name__ == "__main__":
    with ProcessPoolExecutor(5) as ex:
        for n, g in ex.map(one, sys.argv[1:]): print(n, f"{g:.1f} dB")
