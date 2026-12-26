"""Notices somebody speaking while ANVE speaks: a small program of its own.

    python -m anve_device.cutin --mic <microphone node> --speaker <speaker node>

It records two things in one stream, so that they can never slip against each other: the plain
microphone, and what is being sent to the speaker. Her own voice is taken out (micclock.py,
follow.py); a small network listens to what is left; and nobody is believed at the first sound:
    lower   something sounds like a person: her voice goes down
    stop    with her voice down it still sounds like a person, and it is not her own echo that
            has moved: she stops
    back    it was nothing: her voice comes up again
Each is one line of JSON on the output, read by `CutIn` for main.py. Everything stays on this
device, and nothing is kept unless --keep names a folder (for tests)."""
import argparse
import asyncio
import base64
import json
import logging
import os
import pickle
import select
import signal
import subprocess
import sys
import threading
import time
import wave
from collections import deque
from pathlib import Path

import numpy as np

from .first import first
from .follow import EDGES, PRE, STEP, Follow, Front, bands
from .micclock import MicClock
from .micrepair import Beat, _end_with_me
from .statepack import copied, pack

BANDS = EDGES.size - 1
SPAN = 256                                      # samples per look (32 ms), one look every 20 ms
_WINDOW = np.hanning(SPAN)
_SUM = bands(SPAN)


class Features:
    """What the network is told every 20 ms, in dB per pitch band: what is left, her part in the
    microphone, the microphone itself, and the leftover to expect."""

    def __init__(self):
        self.tail = np.zeros((3, SPAN - STEP))

    def feed(self, left: np.ndarray, hers: np.ndarray, heard: np.ndarray, expect: np.ndarray) -> np.ndarray:
        z = np.concatenate([self.tail, np.stack([left, hers, heard])], 1)
        self.tail = z[:, STEP:]
        power = np.abs(np.fft.rfft(z * _WINDOW, axis=1)) ** 2 @ _SUM / 96
        return 10 * np.log10(np.concatenate([power.ravel(), expect / STEP]) + 1e-9)


def prepare(x: np.ndarray, before: np.ndarray) -> np.ndarray:
    """The network's input for one step. `before`: her part in the five steps before, newest
    first; a voice rings on in a room for a moment."""
    left, hers, heard, expect = x.reshape(4, BANDS)
    rings = np.maximum(hers, (before - 1.5 * np.arange(1, 6)[:, None]).max(0))
    return np.concatenate([(left + 60) / 20, (rings + 60) / 20, (heard + 60) / 20,
                           np.clip(left - rings, -30, 40) / 15, np.clip(left - expect, -20, 40) / 10])


def _sigmoid(x):
    return 1 / (1 + np.exp(-np.clip(x, -30, 30)))


class Net:
    """A few very small recurrent networks (75 -> 48 -> 48 -> 1); their mean counts."""

    def __getstate__(self):                     # a kept state (statepack.py) goes without the weights
        return {k: v for k, v in vars(self).items() if k != "parts"}

    def __init__(self, path: str):
        z = np.load(path)
        self.parts = [{k.split("/")[1]: z[k] for k in z.files if k.startswith(f"{i}/")}
                      for i in range(int(z["count"]))]
        self.reset()

    def reset(self):
        self.h = [np.zeros(p["o.weight"].shape[1]) for p in self.parts]
        self.before = np.full((5, BANDS), -90.0)

    def feed(self, x: np.ndarray) -> float:
        """How likely somebody is speaking now (0 to 1)."""
        v = prepare(x, self.before)
        self.before = np.concatenate([x[None, BANDS:2 * BANDS], self.before[:-1]])
        out = 0.0
        for i, p in enumerate(self.parts):
            a = np.maximum(p["i.weight"] @ v + p["i.bias"], 0)
            n, h = p["o.weight"].shape[1], self.h[i]
            u = p["g.weight_ih_l0"] @ a + p["g.bias_ih_l0"]
            w = p["g.weight_hh_l0"] @ h + p["g.bias_hh_l0"]
            r, z = _sigmoid(u[:n] + w[:n]), _sigmoid(u[n:2 * n] + w[n:2 * n])
            self.h[i] = h = (1 - z) * np.tanh(u[2 * n:] + r * w[2 * n:]) + z * h
            out += float(_sigmoid(p["o.weight"] @ h + p["o.bias"])[0])
        return out / len(self.parts)


class Judge:
    """From a first suspicion to certainty. `feed` returns "lower", "stop", "back" or None."""

    NOTICE, NOTICE_FOR = 0.6, 3                 # this likely for this many steps running: lower her voice
    SURE, SURE_FOR, OF_LAST = 0.9, 6, 9         # with her voice down: this likely in 6 of the last 9 steps
    SETTLE = 6                                  # steps until the lower voice has reached the microphone
    GIVE_UP = 26                                # steps after which it was nothing (0.5 s)
    WARY = 75                                   # after a false one: be harder to convince for 1.5 s

    def __init__(self):
        self.run = self.wary = 0
        self.since = None                       # steps since her voice was lowered
        self.last: list[bool] = []

    def drop(self) -> bool:
        """She has finished: nothing is left to decide. True if her voice was down."""
        down, self.since, self.run = self.since is not None, None, 0
        return down

    def feed(self, p: float, her_echo_moved=lambda: False) -> str | None:
        self.wary = max(0, self.wary - 1)
        if self.since is None:
            line = 0.9 if self.wary else self.NOTICE
            self.run = self.run + 1 if p >= line else 0
            if self.run < self.NOTICE_FOR:
                return None
            self.run, self.since, self.last = 0, 0, []
            return "lower"
        self.since += 1
        if self.since > self.SETTLE:
            self.last = (self.last + [p >= self.SURE])[-self.OF_LAST:]
            if sum(self.last) >= self.SURE_FOR and not her_echo_moved():
                self.since = None
                return "stop"
        if self.since >= self.GIVE_UP:
            self.since, self.wary = None, self.WARY
            return "back"
        return None


class Sentence:
    """What somebody says over the speaker's own music, handed over with the music taken out: after 0.9 and 1.4 s,
    while they are still speaking (is it her name?), and once more whole, when they have finished or after 3.4 s."""

    LOOKS = 45, 70                              # steps after they began
    OVER, MOST = 18, 170                        # it ends after so many steps without them (0.36 s), or here

    def __init__(self, since: int):
        self.since, self.quiet, self.looks = since, 0, list(self.LOOKS)

    def feed(self, k: int, p: float) -> bool | None:
        """None: nothing to hand over now. False: what there is so far. True: it is whole."""
        self.quiet = 0 if p >= 0.5 else self.quiet + 1
        if self.quiet >= self.OVER or k - self.since >= self.MOST:
            return True
        due = [at for at in self.looks if k - self.since >= at]
        self.looks = self.looks[len(due):]
        return False if due else None


class NoFault:
    """In place of a MicClock, for a microphone that keeps time (`[audio] mic_clock_repair = false`). On the virtual
    speaker, whose sound has small gaps just like that fault, the repair broke a healthy microphone (22 Dec 2026)."""

    made = np.zeros(0, bool)
    n = 0

    def lost_at(self, sample: float):
        pass

    def feed(self, mic: np.ndarray) -> np.ndarray:
        self.made = np.zeros(len(mic), bool)
        return mic


class Listener:
    """The whole chain for 20 ms at a time: 960 samples of the plain microphone and of what was
    sent to the speaker (48 kHz, int16 values). `feed` returns what the judge says, if anything."""

    READY = 20                                  # steps after she begins before anything is believed (0.4 s)
    NEAR = 12.0                                 # dB: who is this much quieter than the person who asked is not talking to her
    GONE = 8.0                                  # dB of her voice taken away: enough to believe what is left...
    HUSH = 6.0                                  # ...and so is a leftover this close (dB) to the room without anybody
    SEEN = 0.2                                  # this much of the last 3 s of her voice at least has to have been taken away
    LOST_FOR, AGAIN = 400, 1000                 # hardly ever enough in 8 s of her voice: learn anew, at most every 20 s
    WAY = 0.037                                 # s from the microphone through the clock repair to the follower

    def __init__(self, net: Net, beat: float | None = None, room: dict | None = None, clock: bool = True):
        self.clock = MicClock(period=beat, look=2) if clock else NoFault()
        self.sent, self.mic = Front(), Front()
        self.follow, self.features, self.net, self.judge = Follow(room), Features(), net, Judge()
        self.flags = np.zeros(156, bool)
        self.k = self.began = 0
        self.spoke = -10 ** 6                   # the last step in which something was sent
        self.p = 0.0
        self.since = 0                          # the step in which the present suspicion began
        self.before: list[float] = []           # how loud the room was in the last 6 s without her (dB)
        self.asked: float | None = None         # ...and the voice in it: the person she is answering
        self.loud = [-120.0] * 12               # what is left now, the last 0.24 s (dB)
        self.took: list[float] = []             # dB taken away, one value for each step in which she is played
        self.enough: list[bool] = []            # ...and whether that was enough
        self.fine: list[bool] = []              # ...the same without the moments in which somebody else spoke too
        self.anew = -10 ** 6                    # the step in which the room was last learnt anew
        self.finds = 0                          # how often her voice was found, or found again at another moment
        self.turned = None                      # the last time a piece was lost, or put back, at a wrong moment
        self.answer: list[tuple] = []           # of this answer, step by step: how loud the microphone, whether at its
                                                # very top, how much was taken away (for the log)
        self.hush = -60.0                       # how loud the room is when nobody speaks (dB)
        self.level: dict | None = None          # of the answer just ended: see `told`
        self.clean = [np.zeros(STEP)] * 200     # what was left of the last 4 s: the person's words, whole
        self.said = [np.zeros(960)] * 125       # ...and what was sent to the speaker meanwhile: her own words

    @property
    def able(self) -> bool:
        """Only while hardly anything of her is left may what is left be believed. (Not to be asked anew of every
        answer: somebody who is already speaking when she begins leaves nothing to see it by, and is never heard.)
        And not while next to nothing has been taken away for seconds, whatever the reason: she is so loud that the
        microphone is at its limit, or the speaker has been moved. What is left is she herself then, and she would be
        turned down by her own voice (26 times in 11 answers on 23 Dec 2026: it sounds like a broken speaker).
        A person speaking over her spoils it too, but only for the second it takes to stop her."""
        return (len(self.fine) >= 50 and float(np.mean(self.fine)) >= 0.5
                and float(np.mean(self.enough[-150:])) >= self.SEEN)

    @property
    def lost(self) -> bool:
        """Hardly anything is taken away any more, whatever the reason. It does not mend by itself: with so much left
        over, nothing seems odd to the follower (seen on 22 Dec 2026, after a clock repair that was not needed). A
        person speaking over her spoils only some of the moments: she stops."""
        return len(self.enough) >= self.LOST_FOR and float(np.mean(self.enough)) < 0.2 and self.k - self.anew > self.AGAIN

    def _learn_anew(self):
        """The room, from nothing. Not the microphone's clock: that takes 10 to 20 s to be found, and while it is
        being found hardly anything can be taken away either."""
        log = [*self.follow.log, (self.k * 0.02, "lost, learning the room anew", 0.0, float(np.median(self.took[-200:])))]
        self.follow = Follow()
        self.follow.log = log
        self.took, self.enough, self.fine, self.anew = [], [], [], self.k

    def louder(self, times: float):
        """The volume was changed, by this factor: nothing has to be learnt anew."""
        self.follow.louder_by(times)

    @property
    def speaking(self) -> bool:
        return self.k - self.spoke < 25

    @property
    def near(self) -> bool:
        """Is what is left about as loud as the person who asked? A colleague across the room, or a chair,
        is not somebody speaking to her (the owner's office, 22 Dec 2026: he 20 dB above the others)."""
        l3 = np.convolve(10 ** (np.array(self.loud) / 10), np.ones(3) / 3, "valid").max()
        return self.asked is None or 10 * np.log10(l3) > self.asked - self.NEAR

    def feed(self, mic: np.ndarray, sent: np.ndarray) -> str | None:
        x = self.clock.feed(mic)
        flags = np.concatenate([self.flags, self.clock.made])
        self.flags = flags[-156:]
        made = (np.lib.stride_tricks.sliding_window_view(flags, 157)[::6].any(1) if flags.any()
                else np.zeros(STEP, bool))
        a, b = self.sent.feed(sent / 32768), self.mic.feed(x / 32768)
        left, hers, expect = self.follow.step(a, b, made, float(np.mean(np.abs(x) > 30500)))
        self.k += 1
        self.clean = self.clean[1:] + [left]
        self.said = self.said[1:] + [sent]
        self.loud = self.loud[1:] + [10 * np.log10(np.mean(left * left) + 1e-12)]
        if self.follow.turns and self.follow.turns[-1] != self.turned:
            self.turned = self.follow.turns[-1]
            if self.turned[1:] in ((0, 1), (2, 0), (2, 1)):     # a piece was lost; the sound took WAY to come here
                self.clock.lost_at(self.clock.n - (self.follow.n - self.turned[0]) * 6 - self.WAY * 48000)
        if len(self.follow.log) != self.finds:  # she was not where she was believed to be: all that seemed odd was she
            self.finds, self.since = len(self.follow.log), self.k
            self.net.reset()
            self.p = 0.0
            return "back" if self.judge.drop() else None
        if self.k - self.spoke > 30:            # neither she nor her last echo
            self.before = (self.before + [self.loud[-1]])[-300:]
        if np.mean(a * a) > 1e-7:
            if self.k - self.spoke > 100:       # she begins to speak
                self.began = self.k
                self.net.reset()
                if len(self.before) >= 100:     # a softer voice takes over within a few answers
                    self.hush = float(np.percentile(self.before, 20))
                    self.asked = max(float(np.percentile(self.before, 95)), (self.asked or -120.0) - 3.0)
            self.spoke = self.k
        elif self.k - self.spoke > 100:
            self.p, self.since = 0.0, self.k
            return "back" if self.judge.drop() else None
        self.p = self.net.feed(self.features.feed(left, hers, b * ~made, expect))
        if np.mean(a * a) > 3e-6:               # she is being played, and loud enough to say something (-55 dBFS)
            gone = 10 * np.log10((np.mean(b * b) + 1e-12) / (np.mean(left * left) + 1e-12))
            self.took = (self.took + [gone])[-3000:]
            self.answer.append((np.mean((mic / 32768) ** 2), np.abs(mic).max() > 32000, gone))
            ok = bool(gone > self.GONE or self.loud[-1] < self.hush + self.HUSH)
            self.enough = (self.enough + [ok])[-self.LOST_FOR:]
            if ok or not self.follow.odd:       # what is odd may be a person, and says nothing about her
                self.fine = (self.fine + [ok])[-150:]
            if self.lost:
                self._learn_anew()
                return "back" if self.judge.drop() else None
        near = self.near
        if not near:
            self.p = min(self.p, 0.5)
        if (self.p < 0.3 or not near) and self.judge.since is None:
            self.since = self.k                 # nobody up to here: also while nothing may be believed, or it dates back
        # judged until 0.9 s after her last sound: people often begin right there
        if self.k - self.spoke >= 45 or self.k - self.began < self.READY or not self.able:
            return "back" if self.judge.drop() else None
        return self.judge.feed(self.p, self.follow.moved)


    def told(self) -> str | None:
        """One line about the answer just ended, if it was long enough to say something."""
        a, self.answer = np.array(self.answer, float).reshape(-1, 3), []
        self.level = None
        if len(a) < 100:
            return None
        # for the speaker (main._her_level): how loud she arrived, and how much of the time at the very top
        self.level = {"db": round(float(10 * np.log10(np.mean(a[:, 0]) + 1e-12)), 1), "top": round(float(np.mean(a[:, 1])), 4),
                      "s": round(len(a) * 0.02, 1)}
        return (f"her answer arrived at {10 * np.log10(np.mean(a[:, 0]) + 1e-12):.0f} dBFS ({100 * np.mean(a[:, 1]):.0f} % of it at the "
                f"microphone's limit), {np.median(a[:, 2]):.0f} dB taken away, nearly nothing for {100 * np.mean(a[:, 2] < 5):.0f} % "
                f"of the time; the beat was put right {getattr(self.clock, 'set_right', 0)} times so far")

    def numbers(self) -> dict:
        """What the judge goes by just now, in plain numbers (the talk log)."""
        l3 = np.convolve(10 ** (np.array(self.loud) / 10), np.ones(3) / 3, "valid").max()
        lately = np.array(self.answer[-50:], float).reshape(-1, 3)
        return {"p": round(float(self.p), 2), "left_db": round(float(10 * np.log10(l3 + 1e-12)), 1),
                "asked_db": None if self.asked is None else round(float(self.asked), 1), "hush_db": round(float(self.hush), 1),
                "gone_db": round(float(np.median(lately[:, 2])), 1) if len(lately) else None,
                "mic_db": round(float(10 * np.log10(np.mean(lately[:, 0]) + 1e-12)), 1) if len(lately) else None,
                "top": round(float(np.mean(lately[:, 1])), 3) if len(lately) else 0.0, "near": bool(self.near), "able": bool(self.able)}

    def words(self, since: int | None = None) -> bytes:
        """What the person has said so far over her voice, from a moment before it began: 16 kHz PCM16, at a
        speaking level. The echo canceller of the usual path would have cut holes in it.
        since: a whole sentence, from this step on (see Sentence)."""
        n = int(np.clip(self.k - (self.since if since is None else since) + 15, 25, 125 if since is None else len(self.clean)))
        x = np.convolve(np.concatenate(self.clean[-n:]), PRE ** np.arange(120))[:n * STEP]     # the lift taken out again
        y = np.zeros(2 * x.size)
        y[::2] = x * 2
        t = np.arange(-20, 21)
        y = np.convolve(y, np.sinc(t / 2) / 2 * np.kaiser(41, 6.0), "same")
        loud = np.sqrt(np.sort(np.mean(y[:y.size // 640 * 640].reshape(-1, 640) ** 2, 1))[-5:].mean()) + 1e-6
        return (np.clip(y * min(0.13 / loud, 12.0), -1, 1) * 32767).astype("<i2").tobytes()

    def hers(self) -> bytes:
        """What she herself was saying in that same stretch, as it went to the speaker: 16 kHz PCM16. Beside
        `words` it shows a listener which of the voices in them is only what is left of her (ANVE Box D280:
        with it, 24 of 27 stops for nothing were seen as such; without it, 12 of 25)."""
        n = int(np.clip(self.k - self.since + 15, 25, len(self.said)))
        return np.clip(np.concatenate(self.said[-n:])[::3] * 2, -32767, 32767).astype("<i2").tobytes()


# ---------------------------------------------------------------------- the program

NAME = "anve_cutin"
BLOCK = 960 * 2 * 2                             # bytes: 20 ms of two int16 channels at 48 kHz
log = logging.getLogger("anve.cutin")


def _ports(which: str, start: str) -> list[str]:
    out = subprocess.run(["pw-link", which], capture_output=True, text=True, timeout=5).stdout
    return sorted(s for s in (line.strip() for line in out.splitlines()) if s.startswith(start))


def _join(mic: str, speaker: str, patience: float = 8.0) -> bool:
    """Links the microphone to the recorder's left side and what goes to the speaker to its right."""
    end = time.monotonic() + patience
    while time.monotonic() < end:
        ours = _ports("-i", f"{NAME}:input_")
        a, b = _ports("-o", f"{mic}:capture_"), _ports("-o", f"{speaker}:monitor_")
        if len(ours) == 2 and a and b:
            return all(subprocess.run(["pw-link", x, y], timeout=5).returncode == 0
                       for x, y in ((a[0], ours[0]), (b[0], ours[1])))
        time.sleep(0.2)
    return False


class Memory:
    """The room, kept over a restart: it changes little from talk to talk."""

    def __init__(self, path: str | None, mic: str, speaker: str):
        self.path, self.of, self.saved = path, f"{mic} {speaker}", 0.0

    def get(self) -> dict | None:
        try:
            with np.load(self.path) as z:
                if str(z["of"]) == self.of:
                    return {k: z[k] for k in ("W", "P", "usual", "delay")}
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def put(self, room: dict | None):
        if not self.path or not room or time.monotonic() - self.saved < 60:
            return
        self.saved = time.monotonic()
        try:
            with open(self.path + ".new", "wb") as f:
                np.savez(f, of=self.of, W=room["W"].astype(np.complex64), P=room["P"].astype(np.float32),
                         usual=room["usual"].astype(np.float32), delay=room["delay"])
            os.replace(self.path + ".new", self.path)
        except OSError:
            log.warning("the room could not be kept in %s", self.path)


class Recorder:
    """The last seconds of both sounds, in memory, and clips of them for the talk log when one is asked for
    ({"clip": name, "before": s, "after": s}). With each clip goes what the listener knew when it began."""

    HELD = 45 * 50                              # steps kept in memory (45 s)
    EVERY = 100                                 # ...and its knowledge, every 2 s

    def __init__(self, folder: str | None):
        self.folder = Path(folder) if folder else None
        self.tape: deque = deque(maxlen=self.HELD)
        self.knew: deque = deque(maxlen=self.HELD // self.EVERY + 1)
        self.wanted: list[tuple[int, dict]] = []
        self.k = 0
        self.live = 0                           # steps left in which its knowledge is worth keeping: a talk is on

    def order(self, order: dict):
        self.wanted.append((self.k + int(float(order.get("after") or 0) * 50), order))

    def feed(self, piece: bytes, ears) -> None:
        if self.folder is None:
            return
        if self.live and self.k % self.EVERY == 0:
            try:
                self.knew.append((self.k, copied(ears)))        # before this step is heard
            except (TypeError, pickle.PicklingError) as e:
                log.warning("the listener's state can't be kept: %s", e)
                self.live = 0
        self.live = max(0, self.live - 1)
        self.tape.append(piece)
        self.k += 1
        for end, order in [w for w in self.wanted if w[0] <= self.k]:
            self.wanted.remove((end, order))
            self._write(order)

    def _write(self, order: dict):
        n = min(len(self.tape), int((float(order.get("before") or 6) + float(order.get("after") or 0)) * 50))
        first = self.k - n
        # from a moment whose knowledge was kept, if there is one a little earlier
        kept = [(k, c) for k, c in self.knew if first - self.EVERY <= k <= first + self.EVERY and self.k - k <= len(self.tape)]
        state = None
        if kept:
            k, state = min(kept, key=lambda x: abs(x[0] - first))
            n = self.k - k
        pieces, now = list(self.tape)[-n:], time.time()
        threading.Thread(target=self._save, args=(order, pieces, state, now - n * 0.02), daemon=True).start()

    def _save(self, order: dict, pieces: list[bytes], state, at: float):
        name = "".join(c for c in str(order["clip"]) if c.isalnum())[:32]
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            with wave.open(str(self.folder / f"{name}.wav"), "wb") as w:
                w.setnchannels(2)
                w.setsampwidth(2)
                w.setframerate(48000)
                w.writeframes(b"".join(pieces))
            if state is not None:
                (self.folder / f"{name}.npz").write_bytes(pack(state))
            about = {"talk": order.get("talk", ""), "why": order.get("why", ""), "at": round(at, 3),
                     "seconds": round(len(pieces) * 0.02, 2), "about": order.get("about") or {}}
            new = self.folder / f"{name}.clip.new"
            new.write_text(json.dumps(about))
            os.replace(new, self.folder / f"{name}.clip.json")
        except (OSError, TypeError, ValueError):
            log.warning("a clip for the talk log could not be kept")


def run(mic: str, speaker: str, net: str, state: str | None, keep: str | None, clock: bool = False,
        clips: str | None = None) -> int:
    record = subprocess.Popen(
        [*first("pw-record"), "--raw", "--rate", "48000", "--channels", "2", "--channel-map", "FL,FR",
         "--format", "s16", "--latency", "20ms", "--target", "0", "-P",
         json.dumps({"node.name": NAME, "node.description": "ANVE, listening for an interruption",
                     "node.dont-reconnect": True}), "-"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, preexec_fn=_end_with_me)
    folder = Path(state) if state else None
    memory = Memory(str(folder / "cutin-room.npz") if folder else None, mic, speaker)
    beats = Beat(str(folder / "mic-beat.json") if folder else None)
    beat = beats.get(mic) if clock else None
    ears = Listener(Net(net), beat, memory.get(), clock)
    tape: list[bytes] = []                      # the last 6 s, only with --keep
    recorder = Recorder(clips)
    kept_at, count, sentence = None, {"lower": 0, "stop": 0, "back": 0}, None
    fd, have, busy, steps, told, silent = record.stdout.fileno(), b"", 0.0, 0, time.monotonic(), -1  # -1: nothing heard yet
    orders = [] if sys.stdin is None or sys.stdin.isatty() else [sys.stdin.fileno()]
    try:
        if not _join(mic, speaker):
            log.warning("the microphone or the speaker could not be joined to the recorder")
            return 1
        log.info("listening for an interruption: %s against %s%s%s", mic, speaker,
                 ", the room is known" if ears.follow.found == "again" else "", f", beat {beat:.2f}" if beat else "")
        while True:
            ready = select.select([fd, *orders], [], [], 5.0)[0]
            if not ready:
                log.warning("nothing was recorded for 5 s")
                return 1
            if orders and orders[0] in ready:   # {"louder": 1.5}, {"clip": ...}, {"talk": true}
                told_us = os.read(orders[0], 1 << 12)
                orders = orders if told_us else []
                for line in told_us.splitlines():
                    try:
                        order = json.loads(line)
                        if "clip" in order:
                            recorder.order(order)
                            continue
                        if "talk" in order:     # its knowledge is kept only while a talk is logged
                            recorder.live = 50 * 3600 if order["talk"] else 0
                            continue
                        ears.louder(float(np.clip(order["louder"], 0.05, 20.0)))
                    except (ValueError, KeyError, TypeError):
                        log.warning("an order was not understood")
            if fd not in ready:
                continue
            got = os.read(fd, 1 << 16)
            if not got:
                log.warning("the recorder ended")
                return 1
            have += got
            while len(have) >= BLOCK:
                piece, have = have[:BLOCK], have[BLOCK:]
                t = time.perf_counter()
                x = np.frombuffer(piece, dtype="<i2").reshape(-1, 2).astype(np.float64)
                heard = bool(x[:, 0].any())
                if heard and silent != 0:
                    tell_silent(False)
                silent = 0 if heard else max(0, silent) + 1
                if silent > 500:
                    log.warning("the microphone has been sending nothing but zeros for 10 s")
                    tell_silent(True)
                    return 1
                was = ears.speaking
                recorder.feed(piece, ears)
                said = ears.feed(x[:, 0], x[:, 1])
                if said:
                    count[said] += 1
                    note = {"do": said, "ago": round((ears.k - ears.since) * 0.02 + 0.06, 2), "p": round(ears.p, 2)}
                    if clips:
                        note["n"] = ears.numbers()
                    if said == "stop":
                        note["words"] = base64.b64encode(ears.words()).decode()
                        note["hers"] = base64.b64encode(ears.hers()).decode()
                        sentence = sentence or Sentence(ears.since)
                    print(json.dumps(note), flush=True)
                    log.info("%s (%.0f %% sure, began %.2f s ago)", said, ears.p * 100, note["ago"])
                    if keep and said != "back":
                        kept_at = ears.k + 50
                whole = sentence.feed(ears.k, ears.p) if sentence else None
                if whole is not None:
                    print(json.dumps({"do": "said", "whole": whole,
                                      "words": base64.b64encode(ears.words(sentence.since)).decode()}), flush=True)
                    sentence = None if whole else sentence
                busy += time.perf_counter() - t
                steps += 1
                if keep:
                    tape = (tape + [piece])[-300:]
                    if kept_at == ears.k:
                        _tape(keep, tape)
                if was and not ears.speaking:
                    if np.mean(ears.enough or [0]) > 0.6:       # never a room that takes nothing away
                        memory.put(ears.follow.room())
                    if line := ears.told():
                        log.info(line)
                        print(json.dumps({"do": "level", **ears.level}), flush=True)
                    if clock and ears.clock.proven and (not beat or abs(ears.clock.period - beat) > 0.2):
                        beat = ears.clock.period                # her own voice shows it best
                        beats.put(mic, beat)
            for entry in ears.follow.log:
                log.info("her voice at the microphone: %s, %.1f ms late (%.2f)", entry[1], entry[2], entry[3])
            ears.follow.log.clear()
            if time.monotonic() - told > 600:
                log.info("%.0f %% of one core; her voice goes down by %.0f dB; %d lowered, %d stopped, %d brought back",
                         busy / (steps * 0.02) * 100, np.median(ears.took) if ears.took else 0, *count.values())
                told, busy, steps = time.monotonic(), 0.0, 0
    finally:
        if record.poll() is None:
            record.terminate()


def _tape(folder: str, tape: list[bytes]):
    path = Path(folder) / time.strftime("cutin-%m%d-%H%M%S.wav")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(path), "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(48000)
            w.writeframes(b"".join(tape))
    except OSError:
        log.warning("could not keep %s", path)


SILENT = Path(os.environ.get("RUNTIME_DIRECTORY", "/run/anve").split(":")[0]) / "mic-silent"


def tell_silent(silent: bool) -> None:
    """For the watchman (watchman.py), which can switch the microphone's USB port off and on."""
    try:
        SILENT.touch() if silent else SILENT.unlink(missing_ok=True)
    except OSError:
        pass                                 # no such folder here (a test, a laptop)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--mic", required=True, help="the real microphone's PipeWire node name")
    ap.add_argument("--speaker", required=True, help="the real speaker's PipeWire node name")
    ap.add_argument("--net", default=str(Path(__file__).with_name("cutin.npz")))
    ap.add_argument("--state", default=None, help="the folder that keeps the room and the microphone's beat")
    ap.add_argument("--keep", default=None, help="for tests: keep 6 s of sound around each decision here")
    ap.add_argument("--clips", default=None, help="the talk log: a folder for the clips of sound it asks for")
    ap.add_argument("--mic-clock", action="store_true", help="the microphone's clock is wrong ([audio] mic_clock_repair)")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        return run(a.mic, a.speaker, a.net, a.state, a.keep, a.mic_clock, a.clips)
    except (KeyboardInterrupt, BrokenPipeError):
        return 0


# ---------------------------------------------------------------------- the speaker's side of it


class CutIn:
    """Keeps the program above running next to the speaker and passes its words on:
    `on_word({"do": "lower" | "stop" | "back", "ago": seconds since the person began, ...})`, and after each answer
    `{"do": "level", "db": how loud she arrived at the microphone, "top": the share of it at its very limit}`; with
    "stop" come the person's `words` so far, and `hers`: what she was saying meanwhile (16 kHz PCM16, base64). Then
    `{"do": "said", "words", "whole"}`: their sentence, twice while they speak and once whole (for speech over music)."""

    def __init__(self, on_word, state: str | None = None, keep: str | None = None, clock: bool = False,
                 clips: str | None = None):
        self.on_word, self.state, self.keep, self.clock, self.clips = on_word, state, keep, clock, clips
        self._task = self._proc = None
        self._volume = self._loop = None

    def volume(self, now: float):
        """The speaker's volume is `now` (0 to 1, as PipeWire counts: the sound's strength is its cube). From any
        thread. What goes to the speaker does not show it, so the listener has to be told."""
        before, self._volume = self._volume, max(float(now), 0.01)
        if before and before != self._volume and self._loop and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._tell, {"louder": (self._volume / before) ** 3})

    def _tell(self, order: dict):
        p = self._proc
        if p and p.returncode is None and p.stdin:
            try:
                p.stdin.write(json.dumps(order).encode() + b"\n")
            except (OSError, RuntimeError):
                log.warning("the listener could not be told of the new volume")

    def ask(self, order: dict):
        """An order of the talk log: a clip, or whether a talk is on."""
        self._tell(order)

    async def start(self, mic: str, speaker: str):
        self._loop = asyncio.get_running_loop()
        await self.stop()
        self._task = asyncio.create_task(self._run(mic, speaker))

    async def stop(self):
        task, self._task = self._task, None
        if task:
            task.cancel()
        p, self._proc = self._proc, None
        if p and p.returncode is None:
            p.terminate()
            try:
                await asyncio.wait_for(p.wait(), 2)
            except asyncio.TimeoutError:
                p.kill()

    async def _run(self, mic: str, speaker: str):
        more = [a for k, v in (("--state", self.state), ("--keep", self.keep), ("--clips", self.clips)) if v for a in (k, v)]
        more += ["--mic-clock"] if self.clock else []
        while True:
            self._proc = p = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "anve_device.cutin", "--mic", mic, "--speaker", speaker, *more,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, limit=1 << 20)
            async for line in p.stdout:
                try:
                    word = json.loads(line)
                    await self.on_word(word)
                except Exception:                            # noqa: BLE001
                    log.exception("a word from the listener could not be used")
            await p.wait()
            await self.on_word({"do": "back"})             # never leave her voice down
            log.warning("the listener for interruptions ended (%s); starting it again", p.returncode)
            await asyncio.sleep(5)


if __name__ == "__main__":
    sys.exit(main())
