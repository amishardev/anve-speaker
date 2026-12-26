"""Which sentences does the net take for her name? python check.py val_9100.npz wake_head_music.onnx"""
import collections, os, sys
from concurrent.futures import ProcessPoolExecutor
import numpy as np
import teach
if __name__ == "__main__":
    import onnxruntime as ort
    import gen as G
    path = os.path.join(teach.HERE, sys.argv[1]); z = np.load(path); n = len(z["call"])
    with ProcessPoolExecutor(5) as ex: out = list(ex.map(teach.vectors, [(path, i, min(i + 60, n)) for i in range(0, n, 60)]))
    X, L = np.concatenate([o[0] for o in out]), np.concatenate([o[1] for o in out])
    s = ort.InferenceSession(os.path.join(teach.HERE, sys.argv[2]), providers=["CPUExecutionProvider"])
    p = np.array([1 / (1 + np.exp(-float(s.run(None, {"x": X[i:i + 1, :max(20, L[i])].astype(np.float32)})[0].reshape(-1)[0]))) for i in range(n)])
    np.savez(path.replace("val_", "said_"), p=p, **{k: z[k] for k in ("call", "box", "whole", "above", "item", "name")})
    hit = collections.defaultdict(list)
    for i in np.flatnonzero(z["box"] & (z["above"] < 90) & (z["above"] >= -12)): hit[(z["item"][i], z["name"][i], bool(z["call"][i]))].append(p[i])
    for hi, lo in ((.9, .6), (.97, .85), (.99, .93), (.995, .97)):
        good = {k: max(v) >= hi or sum(q >= lo for q in v) >= 2 for k, v in hit.items()}
        c, o = [v for k, v in good.items() if k[2]], [k[1] for k, v in good.items() if not k[2] and v]
        rest = sum(not k[2] for k in good); song = p[z["name"] == "song"]
        print(f"{hi} or 2 x {lo}: calls {sum(c)} of {len(c)}; others {len(o)} of {rest}; songs {int(np.sum(song >= hi))} of {len(song)};  " + ", ".join(f"{G.ROOM[int(k[5:])][:34]} x{m}" for k, m in collections.Counter(o).most_common(9)), flush=True)
