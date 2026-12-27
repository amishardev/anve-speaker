"""Whose voice is it? She talks on while somebody seems to speak over her, until it is the voice she is talking with
(ANVE Box, docs/no-gaps-plan.md, step 3).

Until 27 Dec 2026 the listener (cutin.py) silenced her a third of a second after a sound began, and only then found out
what it was: 263 stops in 52 minutes of her speaking, 94 of them for a person. The person she is talking with may stop
her just by speaking; anybody else says "Hey ANVE" or "ruko" (the owner's rule). Which of them it is their voice tells.

A small public net (WeSpeaker CAM++, trained on VoxCeleb; 28 MB) turns a piece of speech into 512 numbers that are alike
for one voice. The voices are those of this talk only: they are never written down, and nothing of them leaves the
speaker. Needs numpy and onnxruntime."""
import logging
import threading
from collections import deque
from pathlib import Path

import numpy as np

log = logging.getLogger("anve.whose")

MODEL = Path(__file__).resolve().parent.parent / "models" / "voices.onnx"
RATE = 16000


def _mels(n: int = 80, size: int = 512, low: float = 20.0, high: float = 7600.0) -> np.ndarray:
    def mel(f):
        return 1127.0 * np.log(1 + f / 700.0)
    f, e = mel(np.arange(size // 2) * RATE / size), np.linspace(mel(low), mel(high), n + 2)
    up = (f[None] - e[:-2, None]) / (e[1:-1] - e[:-2])[:, None]
    down = (e[2:, None] - f[None]) / (e[2:] - e[1:-1])[:, None]
    return np.maximum(0, np.minimum(up, down)).T


_BANK = _mels()
_WINDOW = (0.5 - 0.5 * np.cos(np.arange(400) * 2 * np.pi / 399)) ** 0.85


def features(x: np.ndarray) -> np.ndarray:
    """What the net reads: 80 pitch bands every 10 ms, exactly as Kaldi makes them (compared on 27 Dec 2026: the same
    voices come out as with the library made for it)."""
    x = np.asarray(x, np.float64) * 32768
    at = np.arange((len(x) + 80) // 160)[:, None] * 160 - 120 + np.arange(400)
    at = np.where(at < 0, -at - 1, at)
    f = x[np.where(at >= len(x), 2 * len(x) - 1 - at, at)]
    f = f - f.mean(1, keepdims=True)
    f = np.concatenate([f[:, :1] * 0.03, f[:, 1:] - 0.97 * f[:, :-1]], 1)
    y = np.log(np.maximum(np.abs(np.fft.rfft(f * _WINDOW, 512)[:, :256]) ** 2 @ _BANK, 1.1920929e-07))
    return (y - y.mean(0)).astype(np.float32)


class Whose:
    SAME = 0.45                                 # this alike and it is a voice of this talk again
    PEOPLE = 3                                  # voices of one talk that are remembered
    LEAST = int(0.4 * RATE)                     # shorter than this says nothing

    def __init__(self, model: str | Path = MODEL):
        self.net, self.people = None, []        # people: (vector, seconds of speech it comes from)
        try:
            import onnxruntime
            few = onnxruntime.SessionOptions()
            few.intra_op_num_threads = few.inter_op_num_threads = 1
            self.net = onnxruntime.InferenceSession(str(model), few, providers=["CPUExecutionProvider"])
            self.of(np.random.default_rng(0).standard_normal(RATE))     # the first time takes longer
        except Exception as e:                  # noqa: BLE001  (no file, not installed: everybody may stop her then)
            self.net = None
            log.warning("voices can't be told apart here (%s)", type(e).__name__)

    def of(self, x: np.ndarray) -> np.ndarray | None:
        """The voice in this piece of speech (16 kHz, as loud as you like) as one vector of length 1."""
        if self.net is None or len(x) < self.LEAST:
            return None
        x = np.asarray(x, np.float64)
        v = self.net.run(None, {"feats": features(x * (0.5 / (np.abs(x).max() + 1e-6)))[None]})[0].ravel()
        return v / (np.linalg.norm(v) + 1e-9)

    def asked(self, x: np.ndarray) -> float:
        """Somebody has asked her something, and she was quiet meanwhile: from now on this voice is one she talks with.
        Returns how much it is like one she knew already."""
        v, s = self.of(x), len(x) / RATE
        if v is None:
            return 0.0
        people = list(self.people)
        alike = [float(v @ w) for w, _s in people]
        best = max(alike, default=0.0)
        if best >= self.SAME:
            was, t = people.pop(alike.index(best))
            t = min(t, 12.0)
            v, s = was * t + v * s, t + s
            v = v / (np.linalg.norm(v) + 1e-9)
        self.people = [*people, (v, s)][-self.PEOPLE:]
        return best

    def forget(self):
        self.people = []

    def like(self, x: np.ndarray) -> float | None:
        """How much this piece is like the voices she is talking with (about 0: somebody else, or nobody; 1: the same).
        None: it can't be said."""
        people = self.people
        v = self.of(x) if people else None
        return None if v is None else max(float(v @ w) for w, _s in people)


class Speech:
    """Is there speech in it at all? The detector the wake word uses (Silero, which comes with faster-whisper)."""

    def __init__(self):
        self.net = None
        try:
            import importlib.util

            import onnxruntime
            home = Path(importlib.util.find_spec("faster_whisper").submodule_search_locations[0])
            few = onnxruntime.SessionOptions()
            few.intra_op_num_threads = few.inter_op_num_threads = 1
            self.net = onnxruntime.InferenceSession(str(next(iter(sorted((home / "assets").glob("silero_vad*.onnx"))))), few,
                                                    providers=["CPUExecutionProvider"])
        except Exception as e:                  # noqa: BLE001
            log.warning("speech can't be told from noise here (%s)", type(e).__name__)

    def of(self, x: np.ndarray) -> float | None:
        """How much its likeliest 0.03 s sounds like speech (0 to 1); None: it can't be said."""
        if self.net is None:
            return None
        h = c = np.zeros((1, 1, 128), np.float32)
        before, most = np.zeros(64, np.float32), 0.0
        for i in range(0, len(x) - 511, 512):
            now = x[i:i + 512].astype(np.float32)
            p, h, c = self.net.run(None, {"input": np.concatenate([before, now])[None], "h": h, "c": c})
            before, most = now[-64:], max(most, float(np.ravel(p)[0]))
        return most


class Suspicion:
    """Somebody seems to speak over her. She talks on; the sentence so far is looked at a few times until it is clear, and
    once more when it ends. `feed` returns None, or whether the sentence is whole."""

    LOOKS = 25, 42, 55, 72, 92, 115             # steps of 20 ms after it began: 0.5, 0.84, 1.1, 1.44, 1.84 and 2.3 s
    OVER = 16                                   # it ends after so many steps without anybody (0.32 s)

    def __init__(self, since: int):
        self.since, self.quiet, self.looks = since, 0, list(self.LOOKS)

    def feed(self, k: int, p: float) -> bool | None:
        self.quiet = 0 if p >= 0.5 else self.quiet + 1
        if self.quiet >= self.OVER or not self.looks:
            return True
        due = [at for at in self.looks if k - self.since >= at]
        self.looks = self.looks[len(due):]
        return (not self.looks) if due else None


class Aside:
    """Runs one thing after the other beside the listener, which may not wait 20 ms for anything. Only the newest look
    counts: older ones that still wait are left out, except what must not be missed."""

    def __init__(self):
        self.todo, self.more = deque(), threading.Condition()
        threading.Thread(target=self._run, daemon=True).start()

    def do(self, what, must: bool = False):
        with self.more:
            if not must:
                self.todo = deque(t for t in self.todo if t[1])
            self.todo.append((what, must))
            self.more.notify()

    def _run(self):
        while True:
            with self.more:
                while not self.todo:
                    self.more.wait()
                what, _must = self.todo.popleft()
            try:
                what()
            except Exception:                   # noqa: BLE001
                log.exception("something beside the listener failed")
