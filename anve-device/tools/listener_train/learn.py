"""The listener learns from this box's own sound: her voice through its loudspeaker and microphone, with made-up people and noises over it.
    python learn.py SEED STEPS OUT.pt TEACH.pkl..."""
import glob, pickle, sys, time
import numpy as np, torch, torch.nn as nn
NB = 15; D = "D:/Anve-Box/local-secrets/talk-log/hour/"; torch.set_num_threads(2)
def prep(F_):
    F_ = np.asarray(F_, np.float32); E, Y, M, X = [F_[:, i * NB:(i + 1) * NB] for i in range(4)]; R = np.maximum.reduce([Y] + [np.vstack([np.full((k, NB), -90, np.float32), Y[:-k]]) - 1.5 * k for k in (1, 2, 3, 4, 5)])
    return np.concatenate([(E + 60) / 20, (R + 60) / 20, (M + 60) / 20, np.clip(E - R, -30, 40) / 15, np.clip(E - X, -20, 40) / 10], 1).astype(np.float32)
class Net(nn.Module):
    def __init__(s, n=48): super().__init__(); s.i = nn.Linear(5 * NB, n); s.g = nn.GRU(n, n, batch_first=True); s.o = nn.Linear(n, 1)
    def forward(s, x, h=None): z, h = s.g(torch.relu(s.i(x)), h); return s.o(z)[..., 0], h
def others():
    """The moments of the later pieces in which people at home could be heard: unknown, so they teach nothing."""
    m = {}
    for q in pickle.load(open(D + "voices.pkl", "rb")):
        if q["name"] >= "006" or q["name"] == "001" and q["from"] == 0: m[q["name"], q["from"]] = np.convolve(q["voice"], np.ones(71), "same") > 0
    if ("001", 0) in m: m["001", 0][70 * 50:] = True
    return m
def pieces(files, only=None):
    """(features, labels, weights) of every stretch in which she speaks"""
    out, m = [], others()
    for f in files:
        for q in pickle.load(open(D + f, "rb")):
            if only and q["name"] not in only: continue
            on = q["info"][:, 0] > 0; y = q["y"].astype(np.float32); w = np.where(y > 0, 1.0, 1.5).astype(np.float32); u = m.get((q["name"], q["from"]))
            for a, b, *_ in q["laid"]: w[a + 2:a + 25] = np.where(y[a + 2:a + 25] > 0, 3.0, w[a + 2:a + 25]); w[a:a + 2] = .2; w[b:b + 10] = 0
            if u is not None: w[u & (y == 0)] = 0
            d = np.flatnonzero(np.diff(np.r_[0, on.astype(int), 0])); x = prep(q["X"])
            for a, b in zip(d[::2], d[1::2]):
                if b - max(a, 300) > 200: a = max(a, 300); out.append((x[a:b], y[a:b], w[a:b]))
    return out
if __name__ == "__main__":
    seed, steps, out = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3]; torch.manual_seed(seed); rng = np.random.default_rng(seed); Q = pieces([a for a in sys.argv[4:] if not a.startswith("only=")], next((a[5:].split(",") for a in sys.argv if a.startswith("only=")), None)); T = 250
    b = np.load("../cutin/box_train_300.npz"); cut = np.r_[0, b["cut"]]; old = []; w = np.where(b["y"], 1.0, 1.5).astype(np.float32)
    for a, c in b["on"]: w[a + 2:a + 25] = 3; w[a:a + 2] = .2; w[c:c + 10] = 0
    for a, c in zip(cut[:-1], cut[1:]): old.append((prep(b["X"][a:c])[350:], b["y"][a:c][350:].astype(np.float32), w[a:c][350:]))
    size = np.array([len(x) - T for x, _, _ in Q], float).clip(1); size2 = np.array([len(x) - T for x, _, _ in old], float).clip(1); print(f"{sum(len(x) for x, _, _ in Q) * .02 / 60:.0f} min of this box, {sum(len(x) for x, _, _ in old) * .02 / 60:.0f} min of the pretend one; somebody speaks in {np.mean(np.concatenate([y for _, y, _ in Q])):.0%}")
    def crop(S_, p):
        x, y, w = S_[rng.choice(len(S_), p=p)]; a = int(rng.integers(0, max(1, len(x) - T))); x, y, w = x[a:a + T], y[a:a + T], w[a:a + T]; n = T - len(x)
        return (x, y, w) if n <= 0 else (np.pad(x, ((0, n), (0, 0))), np.pad(y, (0, n)), np.pad(w, (0, n)))
    net = Net(); opt = torch.optim.AdamW(net.parameters(), 3e-3, weight_decay=1e-3); sch = torch.optim.lr_scheduler.OneCycleLR(opt, 6e-3, total_steps=steps); t = time.time(); run = []
    for k in range(steps):
        B = [crop(Q, size / size.sum()) if rng.random() < .75 else crop(old, size2 / size2.sum()) for _ in range(64)]; x, y, w = (torch.tensor(np.stack([b_[i] for b_ in B])) for i in range(3))
        g = torch.tensor(rng.uniform(-5, 5, (64, 1, 1)), dtype=torch.float32) / 20; tilt = torch.tensor(rng.normal(0, 1.5, (64, 1, NB)), dtype=torch.float32); x[..., :3 * NB] += g; x[..., :NB] += tilt / 20; x[..., 2 * NB:3 * NB] += tilt / 20; x[..., 3 * NB:4 * NB] += tilt / 15; x[..., 4 * NB:] += torch.tensor(rng.normal(0, 1.5, (64, 1, 1)), dtype=torch.float32) / 10
        l = (nn.functional.binary_cross_entropy_with_logits(net(x)[0], y, reduction="none") * w)[:, 30:].mean(); opt.zero_grad(); l.backward(); nn.utils.clip_grad_norm_(net.parameters(), 1.0); opt.step(); sch.step(); run.append(l.item())
        if k % 400 == 399: print(k + 1, round(float(np.mean(run[-400:])), 4), f"{time.time() - t:.0f} s", flush=True)
    torch.save(net.state_dict(), out)
