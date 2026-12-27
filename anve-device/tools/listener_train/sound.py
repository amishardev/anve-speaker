"""The hour's recordings: FLAC written to a pipe, so its length isn't in the file. Written out once as WAV, then read as any other. (One that is still being
written: what there is of it, kept nowhere.)"""
from pathlib import Path
import numpy as np, soundfile
def read(path):
    p = Path(path); w = p.with_suffix(".wav")
    if w.exists(): return soundfile.read(str(w), dtype="int16", always_2d=True)
    import av
    out, rate, whole = [], 48000, True
    with av.open(str(p)) as c:
        try:
            for f in c.decode(audio=0): rate = f.sample_rate; x = f.to_ndarray(); out.append(x.reshape(-1, 2) if x.shape[0] == 1 else x.T)
        except av.error.InvalidDataError: whole = False
    x = np.concatenate(out); x = (x >> 16).astype(np.int16) if x.dtype == np.int32 else x.astype(np.int16)
    if whole and len(x) == 300 * rate: soundfile.write(str(w), x, rate, subtype="PCM_16")
    return x, rate
