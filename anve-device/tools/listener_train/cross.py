"""Honest numbers: each net only on pieces of the hour it was not taught with. People at home (from 07:43) are left out of what counts as "nothing"."""
import pickle, sys, numpy as np
from judge_try import stops, D
def load(f, odd): return [q for q in pickle.load(open(D + f, "rb")) if (int(q["name"]) % 2 == 1) == odd]
V = {(q["name"], q["from"]): np.convolve(q["voice"], np.ones(151), "same") > 0 for q in pickle.load(open(D + "voices.pkl", "rb"))}
def home(q): return V[q["name"], q["from"]] if q["name"] >= "006" else (np.arange(len(q["p"])) * .02 + q["from"] > 70) & (np.arange(len(q["p"])) * .02 + q["from"] < 105) if q["name"] == "001" else np.zeros(len(q["p"]), bool)
def table(sets, rules):
    for r in rules:
        fa = {}; n = 0; late = []; mins = {}
        for q in sets:
            i = q["info"]; ok = (i[:, 0] > 0) & (i[:, 3] > 0); ok[:400] = False; st = stops(np.where(i[:, 4] > 0, q["p"], np.minimum(q["p"], .5)), ok, *r); near = home(q).copy(); vol = "100 %" if q["name"] < "004" else "95 %" if q["name"] < "006" else "75 %" if q["name"] < "008" else "60 %"
            for a, b, *_ in q["laid"]: near[max(0, a - 10):b + 45] = True
            fa[vol] = fa.get(vol, 0) + sum(not near[k] for k in st); mins[vol] = mins.get(vol, 0) + (ok & ~near).sum() * .02 / 60
            for a, b, *_ in q["laid"]:
                if a < 400: continue
                g = [k for k in st if a - 10 <= k <= b + 45]; n += 1; late.append((g[0] - a) * .02 if g else np.inf)
        late = np.array(late) if late else np.array([np.inf]); f, m = sum(fa.values()), sum(mins.values()); print(f"  {r[0]}x{r[1]}, {r[2]} in {r[3]} of {r[4]}, wait {r[5]}: {10 * f / m:4.1f} for nothing in 10 min ({f} in {m:.0f} min; " + ", ".join(f"{k}: {fa[k]} in {mins[k]:.0f}" for k in fa) + f"); people {n}: {np.mean(np.isfinite(late)):.0%}, within 0.36 s {np.mean(late <= .36):.0%}, 0.5 s {np.mean(late <= .5):.0%}, 0.8 s {np.mean(late <= .8):.0%}")
if __name__ == "__main__":
    R = [(.6, 3, .9, 6, 9, 6), (.6, 3, .9, 8, 11, 0), (.6, 3, .9, 10, 13, 0), (.6, 3, .9, 12, 15, 0), (.7, 3, .95, 10, 13, 0), (.7, 3, .95, 13, 17, 0), (.6, 3, .8, 12, 15, 0)]
    print("the old net"); table(load("voices_old.pkl", True) + load("voices_old.pkl", False) + load("exam_old2.pkl", True) + load("exam_old2.pkl", False), R[:4])
    print("the new way of teaching, only pieces it never heard"); table(load("voices_e.pkl", True) + load("voices_o.pkl", False) + load("exam_e.pkl", True) + load("exam_o.pkl", False), R)
