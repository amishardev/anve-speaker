"""One net, two answers about a whole sentence: is her name anywhere in it, and does it tell the music to stop?
    python lessons3.py embed | train STEPS | check NET.onnx"""
import collections, glob, os, sys, time
from concurrent.futures import ProcessPoolExecutor
import numpy as np
import teach
import gen as G, gen3 as G3

T, HERE = teach.T, teach.HERE


def said(n):
    kind, _, line = n.partition("_")
    lines = {"room": G.ROOM, "call": G.CALLS, "late": [w for w, _ in G3.LATE], "quit": G3.QUIT, "talk": G3.TALK}.get(kind)
    return lines[int(line)][:32] if lines else n


def embed():
    for kind in ("train", "val"):
        jobs, meta = [], []
        for p in sorted(glob.glob(os.path.join(HERE, f"late_{kind}_*.npz"))):
            z = np.load(p); n = len(z["name"])
            jobs += [(p, i, min(i + 60, n)) for i in range(0, n, 60)]; meta.append({k: z[k] for k in ("name", "box", "quit", "item", "above", "line")})
        t = time.time()
        with ProcessPoolExecutor(5) as ex: out = list(ex.map(teach.vectors, jobs))
        np.savez(os.path.join(HERE, f"feats3_{kind}.npz"), X=np.concatenate([o[0] for o in out]), L=np.concatenate([o[1] for o in out]), **{k: np.concatenate([m[k] for m in meta]) for k in meta[0]})
        print(f"{kind}: {sum(len(o[1]) for o in out)} sentences, {time.time() - t:.0f} s", flush=True)


def report(p, v):
    for c, (what, key) in enumerate((("her name", "name"), ("stop the music", "quit"))):
        use = v["box"] & (v["above"] < 90) & (v["above"] >= -14) & (v[key] >= 0); y = v[key] == 1; song = p[v["line"] == "song", c]
        for lim in (.5, .8, .9, .95, .98):
            yes, no = p[use & y, c] >= lim, p[use & ~y, c] >= lim
            wrong = collections.Counter(said(str(n)) for n in v["line"][use & ~y][no])
            print(f"{what} at {lim}: {yes.sum()} of {len(yes)} known; wrong {no.sum()} of {len(no)}; songs {int(np.sum(song >= lim))} of {len(song)};  " + ", ".join(f"{n} x{k}" for n, k in wrong.most_common(7)), flush=True)
        if key == "name":
            for kind in ("call", "stop", "order", "late"):
                q = use & y & np.char.startswith(v["line"].astype(str), kind + "_"); print(f"   {kind}: {int(np.sum(p[q, c] >= .9))} of {int(q.sum())} at 0.9", flush=True)


def train(steps):
    import onnxruntime as ort, torch, torch.nn as nn
    teach.calm(); torch.set_num_threads(9); torch.manual_seed(3); rng = np.random.default_rng(3)
    z, v = ({k: d[k] for k in d.files} for d in (np.load(os.path.join(HERE, f"feats3_{k}.npz")) for k in ("train", "val")))
    m = teach.net(); m.out = nn.Linear(m.out.in_features, 2)
    flat = m.forward
    def forward(x, mask=None):
        x = m.drop(x.transpose(1, 2)); h = torch.relu(m.c1(x)); h = torch.relu(m.c2(h)) + h; h = torch.relu(m.c3(h)) + h
        if mask is None: return m.out(m.drop(torch.cat([h.amax(2), h.mean(2)], 1)))
        k = mask[:, None]; return m.out(m.drop(torch.cat([(h - 1e4 * (1 - k)).amax(2), (h * k).sum(2) / k.sum(2)], 1)))
    m.forward = forward
    X, L = torch.from_numpy(z["X"]), z["L"]; Y = np.stack([z["name"], z["quit"]], 1).astype(np.float32); ok = z["above"] > -18
    mask = lambda ln: (torch.arange(T)[None] < torch.from_numpy(np.asarray(ln, np.int64))[:, None]).float()
    def scores(x, ln):
        m.eval()
        with torch.no_grad(): return np.concatenate([torch.sigmoid(m(torch.from_numpy(x[i:i + 256]).float(), mask(ln[i:i + 256]))).numpy() for i in range(0, len(ln), 256)])
    pools = [np.flatnonzero((Y[:, 0] == 1) & ok), np.flatnonzero((Y[:, 1] == 1) & ok), np.flatnonzero((Y[:, 0] == 0) & (Y[:, 1] == 0)), np.flatnonzero((Y[:, 0] == 1) & (Y[:, 1] == 0) & ok), np.flatnonzero((Y[:, 0] == 0) & (Y[:, 1] == 1) & ok)]
    print(f"{len(L)} sentences to learn from ({[len(q) for q in pools]}), {len(v['L'])} to check with", flush=True)
    opt = torch.optim.AdamW(m.parameters(), 1e-3, weight_decay=2e-2); sched = torch.optim.lr_scheduler.OneCycleLR(opt, 2e-3, total_steps=steps); t = time.time(); hard = pools[2]
    for step in range(steps):
        if step and step % (steps // 4) == 0:
            s = scores(z["X"], L); worst = np.maximum(np.where(Y[:, 0] == 0, s[:, 0], 0), np.where(Y[:, 1] == 0, s[:, 1], 0)); hard = np.argsort(-worst)[:len(L) // 10]; m.train()
        i = np.concatenate([rng.choice(q, n) for q, n in zip([*pools, hard], (20, 16, 36, 16, 16, 24))]); x = X[i].float()
        for b in range(0, len(i), 3):
            a = int(rng.integers(5, 130)); x[b, a:a + int(rng.integers(2, 9))] = 0
        y = torch.from_numpy(Y[i]); use = (y >= 0).float()
        loss = (nn.functional.binary_cross_entropy_with_logits(m(x, mask(L[i])), y.clamp(0) * .98 + .01, reduction="none") * use).sum() / use.sum()
        opt.zero_grad(); loss.backward(); opt.step(); sched.step()
    p = scores(v["X"], v["L"]); report(p, v); m.eval(); out = os.path.join(HERE, "wake_sentence.onnx")
    torch.onnx.export(m, (torch.zeros(1, 80, 384),), out, input_names=["x"], output_names=["logits"], dynamic_axes={"x": {1: "T"}}, opset_version=17, dynamo=False)
    s = ort.InferenceSession(out, providers=["CPUExecutionProvider"]); a = np.concatenate([s.run(None, {"x": v["X"][i:i + 1, :max(20, v["L"][i])].astype(np.float32)})[0] for i in range(100)])
    print(f"saved; as a file it says the same to {np.abs(1 / (1 + np.exp(-a)) - p[:100]).max():.3f}; {time.time() - t:.0f} s", flush=True)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    embed() if sys.argv[1] == "embed" else train(int(sys.argv[2]))
