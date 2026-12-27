"""Which rule for believing the net? Tried on what the net said in the exams, without running anything again.   python judge_try.py EXAM.pkl... """
import pickle, sys, numpy as np
D = "D:/Anve-Box/local-secrets/talk-log/hour/"
def stops(p, ok, notice, nf, sure, sf, last, settle, give=26, wary=75):
    run = w = 0; since = None; l = []; out = []
    for k in range(len(p)):
        if not ok[k]: since, run = None, 0; continue
        w = max(0, w - 1)
        if since is None:
            run = run + 1 if p[k] >= (.9 if w else notice) else 0
            if run >= nf: run, since, l = 0, 0, []
            continue
        since += 1
        if since > settle:
            l = (l + [p[k] >= sure])[-last:]
            if sum(l) >= sf: out.append(k); since = None; continue
        if since >= give: since, w = None, wary
    return out
if __name__ == "__main__":
    Q = [q for f in sys.argv[1:] for q in pickle.load(open(D + f, "rb"))]; rules = [(.6, 3, .9, 6, 9, 6), (.6, 3, .9, 8, 11, 0), (.6, 3, .9, 10, 13, 0), (.6, 3, .9, 12, 15, 0), (.7, 3, .95, 10, 13, 0), (.7, 3, .95, 14, 18, 0), (.7, 3, .95, 18, 24, 0), (.6, 3, .8, 10, 13, 0), (.6, 3, .8, 16, 20, 0)]
    for r in rules:
        fa = n = 0; mins = 0; late = []
        for q in Q:
            i = q["info"]; ok = (i[:, 0] > 0) & (i[:, 3] > 0); ok[:400] = False; st = stops(np.where(i[:, 4] > 0, q["p"], np.minimum(q["p"], .5)), ok, *r); near = np.zeros(len(ok), bool)
            for a, b, *_ in q["laid"]: near[max(0, a - 10):b + 45] = True
            fa += sum(not near[k] for k in st); mins += (ok & ~near).sum() * .02 / 60
            for a, b, *_ in q["laid"]:
                if a < 400: continue
                g = [k for k in st if a - 10 <= k <= b + 45]; n += 1; late.append((g[0] - a) * .02 if g else np.inf)
        late = np.array(late) if late else np.array([np.inf]); print(f"notice {r[0]} x{r[1]}, sure {r[2]} in {r[3]} of {r[4]}, wait {r[5]}: {fa / max(mins, .01) * 10:5.1f} for nothing in 10 min ({fa} in {mins:.0f}); people {n}: noticed {np.mean(np.isfinite(late)):.0%}, half of them within {np.median(late):.2f} s, within 0.5 s {np.mean(late <= .5):.0%}, 0.8 s {np.mean(late <= .8):.0%}")
