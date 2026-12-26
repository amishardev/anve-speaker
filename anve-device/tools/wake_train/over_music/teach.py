"""Teaches a small net to know her name over a song, from the pieces sim.py makes: the same net as wake_head.onnx, over the
same Whisper encoder vectors (Spotter.embed), but heard through the listener while music plays.

    python teach.py embed          train_*.npz, val_*.npz -> feats_*.npz
    python teach.py train          -> wake_head_music.onnx, and how it does on voices and songs it never had"""
import ctypes
import glob
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
SPEAKER = os.path.join(HERE, "..", "..", "..")
sys.path.insert(0, SPEAKER)
T = 150
spot = None


def calm():
    if os.name == "nt":
        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x4000)


def vectors(job):
    global spot
    path, a, b = job
    if spot is None:
        calm()
        from anve_device.wake import Spotter
        spot = Spotter(model=os.environ.get("WHISPER_TINY", "tiny.en"), threads=2)
        spot.load()
    z = np.load(path)
    pcm, cut = z["pcm"], z["cut"]
    X, L = np.zeros((b - a, T, 384), np.float16), np.zeros(b - a, np.int32)
    for i in range(a, b):
        e = spot.embed(pcm[cut[i]:cut[i + 1]].tobytes())[:T]
        X[i - a, :len(e)], L[i - a] = e, len(e)
    return X, L


def embed():
    for kind in ("train", "val"):
        jobs, meta = [], []
        for p in sorted(glob.glob(os.path.join(HERE, f"{kind}_*.npz"))):
            z = np.load(p)
            n = len(z["call"])
            jobs += [(p, i, min(i + 100, n)) for i in range(0, n, 100)]
            meta.append({k: z[k] for k in ("call", "box", "whole", "above")} | {"item": np.array([os.path.basename(p) + ":" + s for s in z["item"]])})
        t = time.time()
        with ProcessPoolExecutor(5) as ex:
            out = list(ex.map(vectors, jobs))
        np.savez(os.path.join(HERE, f"feats_{kind}.npz"), X=np.concatenate([o[0] for o in out]), L=np.concatenate([o[1] for o in out]),
                 **{k: np.concatenate([m[k] for m in meta]) for k in meta[0]})
        print(f"{kind}: {sum(len(o[1]) for o in out)} pieces, {time.time() - t:.0f} s", flush=True)


def net():
    import torch
    import torch.nn as nn

    class Head(nn.Module):
        def __init__(self, d=384, h=96):
            super().__init__()
            self.c1 = nn.Conv1d(d, h, 5, padding=2)
            self.c2 = nn.Conv1d(h, h, 5, padding=4, dilation=2)
            self.c3 = nn.Conv1d(h, h, 5, padding=8, dilation=4)
            self.drop = nn.Dropout(0.2)
            self.out = nn.Linear(2 * h, 1)

        def forward(self, x, mask=None):
            x = self.drop(x.transpose(1, 2))
            h = torch.relu(self.c1(x))
            h = torch.relu(self.c2(h)) + h
            h = torch.relu(self.c3(h)) + h
            if mask is None:
                return self.out(self.drop(torch.cat([h.amax(2), h.mean(2)], 1))).squeeze(1)
            m = mask[:, None]
            return self.out(self.drop(torch.cat([(h - 1e4 * (1 - m)).amax(2), (h * m).sum(2) / m.sum(2)], 1))).squeeze(1)
    return Head()


def report(name, p, z, hi, lo):
    """By things said: her name is known if one piece says so surely, or two say so."""
    call, item, above, noticed = z["call"], z["item"], z["above"], z["box"]
    hit = {}
    for i in np.flatnonzero(noticed & (above < 90)):
        hit.setdefault(item[i], (call[i], above[i], []))[2].append(p[i])
    good = lambda s: max(s) >= hi or sum(q >= lo for q in s) >= 2
    line = []
    for a, b in ((-12, -6), (-6, 0), (0, 15)):
        q = [good(s) for c, d, s in hit.values() if c and a <= d < b]
        line.append(f"{a}..{b} dB: {sum(q)} of {len(q)}")
    wrong = [good(s) for c, d, s in hit.values() if not c]
    alone = p[above > 90]
    print(f"{name:22} calls known, {', '.join(line)};  other things said taken for her name: {sum(wrong)} of {len(wrong)};  "
          f"songs alone: {int(np.sum(alone >= hi))} of {len(alone)}", flush=True)


def train():
    import onnxruntime as ort
    import torch
    calm()
    torch.set_num_threads(10)
    z, v = np.load(os.path.join(HERE, "feats_train.npz")), np.load(os.path.join(HERE, "feats_val.npz"))
    z, v = {k: z[k] for k in z.files}, {k: v[k] for k in v.files}
    X, L, y = torch.from_numpy(z["X"]), z["L"], z["call"].astype(np.float32)
    print(f"{len(y)} pieces to learn from, {int(y.sum())} with her name; {len(v['call'])} to check with", flush=True)

    def scores(m, d):
        m.eval()
        with torch.no_grad():
            return np.concatenate([torch.sigmoid(m(torch.from_numpy(d["X"][i:i + 256]).float(), mask(d["L"][i:i + 256]))).numpy()
                                   for i in range(0, len(d["L"]), 256)])

    def mask(ln):
        return (torch.arange(T)[None] < torch.from_numpy(np.asarray(ln, np.int64))[:, None]).float()

    old = ort.InferenceSession(os.path.join(SPEAKER, "models", "wake_head.onnx"), providers=["CPUExecutionProvider"])
    was = np.array([1 / (1 + np.exp(-float(old.run(None, {"x": v["X"][i:i + 1, :max(20, v["L"][i])].astype(np.float32)})[0].reshape(-1)[0])))
                    for i in range(len(v["L"]))])
    report("the wake model so far", was, v, 0.5, 0.5)
    steps, rng = int(sys.argv[2]) if len(sys.argv) > 2 else 1400, np.random.default_rng(1)
    torch.manual_seed(1)
    m = net()
    opt = torch.optim.AdamW(m.parameters(), 1e-3, weight_decay=2e-2)
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, 2e-3, total_steps=steps)
    yes, no = np.flatnonzero(y > 0), np.flatnonzero(y == 0)
    # a call buried under the song cannot be known by anybody: it teaches nothing
    yes = yes[z["above"][yes] > -14]
    hard, t = no, time.time()
    for step in range(steps):
        if step and step % 350 == 0:                    # what is still taken for her name comes up more often
            s = scores(m, {"X": z["X"][no], "L": L[no]})
            hard = no[np.argsort(-s)[:len(no) // 8]]
            print(f"   {step}: {time.time() - t:.0f} s, hardest others {np.round(np.sort(s)[::-1][:5], 2)}", flush=True)
            m.train()
        i = np.concatenate([rng.choice(yes, 64), rng.choice(no, 44), rng.choice(hard, 20)])
        x = X[i].float()
        for b in range(0, len(i), 3):                   # a stretch of it is missing now and then
            a = int(rng.integers(5, 110))
            x[b, a:a + int(rng.integers(2, 9))] = 0
        loss = torch.nn.functional.binary_cross_entropy_with_logits(m(x, mask(L[i])), torch.from_numpy(y[i] * 0.98 + 0.01))
        opt.zero_grad()
        loss.backward()
        opt.step()
        sched.step()
    p = scores(m, v)
    for hi, lo in ((0.5, 0.5), (0.8, 0.5), (0.9, 0.6), (0.95, 0.7)):
        report(f"new, {hi} or 2 x {lo}", p, v, hi, lo)
    m.eval()
    out = os.path.join(HERE, "wake_head_music.onnx")
    torch.onnx.export(m, (torch.zeros(1, 80, 384),), out, input_names=["x"], output_names=["logit"],
                      dynamic_axes={"x": {1: "T"}}, opset_version=17, dynamo=False)
    s = ort.InferenceSession(out, providers=["CPUExecutionProvider"])
    a = np.array([1 / (1 + np.exp(-float(s.run(None, {"x": v["X"][i:i + 1, :v["L"][i]].astype(np.float32)})[0].reshape(-1)[0]))) for i in range(200)])
    print(f"saved, {os.path.getsize(out) // 1024} KB; as a file it says the same to {np.abs(a - p[:200]).max():.3f}; {time.time() - t:.0f} s")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    {"embed": embed, "train": train}[sys.argv[1]]()
