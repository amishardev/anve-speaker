"""The speaker's own reading (Spotter.over_music) of whole sentences over songs it never had; then the rules, tried on what it read."""
import collections, os, re, sys
from concurrent.futures import ProcessPoolExecutor
import numpy as np
import teach
S = None
def read(job):
    global S
    a, b = job
    from anve_device import wake
    if S is None:
        teach.calm(); S = wake.Spotter(model=os.environ.get("WHISPER_TINY", "tiny.en"), threads=2); S.load()
        S.over_head, S.over_sentence = wake.Head(os.path.join(teach.HERE, "wake_head_music.onnx")), wake.SentenceHead(os.path.join(teach.HERE, "wake_sentence.onnx"))
        S.QUIT = S.QUIT_NAMED = S.NAME_LATER = S.over_limit = 2.0                 # nothing is decided early: everything is written out
    z = np.load("late_val_9700.npz"); pcm, cut = z["pcm"], z["cut"]
    return [(i, S.over_music(pcm[cut[i]:cut[i + 1]].tobytes())) for i in PICK[a:b]]
z = np.load("late_val_9700.npz"); LINE = z["line"].astype(str)
PICK = np.flatnonzero((z["box"] & (z["above"] >= -14)) | (LINE == "song"))
if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    from anve_device import wake
    from lessons3 import said
    with ProcessPoolExecutor(3) as ex: got = dict(x for part in ex.map(read, [(a, a + 25) for a in range(0, len(PICK), 25)]) for x in part)
    import json
    json.dump({int(i): {**d, "line": LINE[i], "has_name": int(z["name"][i]), "is_stop": int(z["quit"][i])} for i, d in got.items()}, open("endtoend.json", "w", encoding="utf-8"), ensure_ascii=False)
    SHAPE = re.compile(r"^[aeou][mn]d?[vwb](i|y|e|ie|ee|ey|ay|ei)s?$")
    kind = lambda i: ("song alone" if LINE[i] == "song" else "stop, no name" if LINE[i].startswith("quit") else "stop, with her name" if z["quit"][i] == 1 and z["name"][i] == 1 else "order, name at the end" if LINE[i].startswith("late")
                      else "order, name first" if z["name"][i] == 1 else "bare stop" if LINE[i].startswith("stop") else "other talk")
    for title, rule in (("name anywhere needs its words too", lambda d, w: d["name"] >= .9 and any(SHAPE.match(t) for t in w)), ("... or 0.8", lambda d, w: d["name"] >= .8 and any(SHAPE.match(t) for t in w)), ("words alone, as on the box now", lambda d, w: False)):
        table, wrong = collections.defaultdict(collections.Counter), collections.Counter()
        for i, d in got.items():
            w = d["text"].split(); n = max(d["model"], d["name"])
            stop = d["quit"] >= .95 or (d["quit"] >= .5 and n >= .5) or bool(d["stop"])
            call = d["model"] >= .97 or d["wake"] or rule(d, w)
            r = "stops" if stop else "for her" if call else "nothing"; table[kind(i)][r] += 1
            if kind(i) in ("other talk", "song alone") and r != "nothing": wrong[f"{said(LINE[i])} [{r}: {d['text'][:26]}]"] += 1
        print(title); [print(f"   {k:24} {dict(v)}") for k, v in sorted(table.items())]; print("   wrong:", "; ".join(f"{a} x{b}" for a, b in wrong.most_common(14)))
