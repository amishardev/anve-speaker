"""Puts a microphone with a wrong clock back on true time, live.

Found on 22 Dec 2026 on the owner's box: the iBall 360Meet X ("UACDemoV1.0") samples
about 0.3 % too fast, but its USB packets hold exactly 48 samples per millisecond. It
gets rid of the surplus by dropping 256 samples (5.3 ms) about every 1.76 s, always on a
16 ms grid of its own. The delay of the speaker's echo therefore slides by 5.3 ms and
jumps back, over and over, and no echo canceller can lock on to it.

`MicClock.feed(samples)` takes 48 kHz mono samples as they arrive and returns the same
sound on true time, about 7 ms later:
    hear     a drop is a sample the last 40 ms of sound could not predict
    learn    all drops share one place on the 16 ms grid and come at a steady beat
    follow   the beat carries on through quiet moments, corrected by each drop heard
    repair   the missing 256 samples are bridged, and the whole is slowed by the
             surplus, so that what comes out runs at exactly 48 kHz
A microphone without this fault never gives a beat to learn: its sound passes unchanged.
Only numpy is needed. It looks only backwards, except for the 0.7 ms after each grid
point that show whether a drop was there. With `look` it waits that many grid points longer
(16 ms each) and puts each piece back at the best of the likely places: worth it for
whoever subtracts the echo sample by sample (cutin.py), not for a listener. `made` tells
which of the samples returned last were made up."""
import numpy as np

RATE = 48000
DROP = 256                 # samples lost at a time
GRID = 768                 # samples between the places where a drop can be (16 ms)
ORDER = 20                 # how many samples the prediction looks back
PEEK = 32                  # samples after a grid point before deciding (0.7 ms)
MARGIN = 72                # samples kept in hand on top of DROP: PEEK, the interpolation, rounding
TAPS, PHASES = 16, 512     # the interpolation's length and fineness
# What the evidence is really worth, measured on 103 drops and 10,897 other grid points of the
# real microphone (22 Dec 2026). About half the drops cannot be heard: silence says very little.
SEEMS = np.array([-6.0, -4.5, -2.5, -1.5, -0.5, 0.5, 1.5, 2.5, 4.0, 6.0, 8.0])
IS_WORTH = np.array([-1.3, -1.2, -0.7, -0.5, 0.8, 2.3, 3.3, 3.9, 4.9, 6.6, 8.7])
STRAY = (0.76, 0.12)       # a drop falls on the beat's exact step, or on the one before or after it
HEARD = 3.9                # evidence (in nats) from which a drop counts as heard
SURE_AGAIN = 20.0          # the same for a beat near one learnt before
NEAR = 0.07                # how far the beat of a microphone may be from the one learnt before
SURE = 34.0                # evidence for a whole beat before anything is changed: about 5e8 beats are possible (20 nats)


def _sinc_table() -> np.ndarray:
    t = np.arange(TAPS) - (TAPS // 2 - 1)
    frac = np.arange(PHASES + 1)[:, None] / PHASES
    x = t[None, :] - frac
    h = np.sinc(x) * np.kaiser(TAPS * 64 + 1, 8.0)[
        np.clip(((x / (TAPS / 2) + 1) / 2 * TAPS * 64).round().astype(int), 0, TAPS * 64)]
    return h / h.sum(1, keepdims=True)


_SINC = _sinc_table()
_WINDOW = np.hanning(2048)


def _predictor(past: np.ndarray) -> np.ndarray:
    """The filter that turns sound like `past` into what could not be predicted of it."""
    w = past[-2048:] * _WINDOW
    r = np.array([w[:w.size - k] @ w[k:] for k in range(ORDER + 1)])
    a, err = np.zeros(ORDER + 1), r[0] * (1 + 1e-7) + 1e-3
    a[0] = 1.0
    for i in range(1, ORDER + 1):                           # Levinson's recursion
        k = -(r[i] + a[1:i] @ r[i - 1:0:-1]) / err
        a[1:i + 1] += k * np.append(a[i - 1:0:-1], 1.0)
        err *= 1 - k * k
    return a


def _evidence(past: np.ndarray, new: np.ndarray) -> np.ndarray:
    """For each sample of `new`: how much more likely a drop just before it is than none
    (log odds). Large where the sound breaks; below zero where it plainly carries on."""
    a = _predictor(past)
    e = np.convolve(np.concatenate([past[-ORDER:], new]), a, "valid")
    before = np.convolve(past[-(400 + ORDER):], a, "valid")
    usual = np.median(before * before)                      # right after a drop everything is unexpected for a moment:
    if new.size > 400:                                      # only a long stretch may speak for itself
        usual = max(usual, np.median(e * e))
    scale = usual / 0.455 + 0.05
    z = e * e / scale
    room = np.clip(2 * np.mean(past[-1200:] ** 2) / scale, 1.0, 1e6)
    # With no drop, the surprise in speech is far from Gaussian (every beat of the voice kicks): Student's t, 2.5 degrees.
    # With one, the next sample has nothing to do with the last: as surprising as the sound is loud.
    none = -0.987 - 1.75 * np.log1p(z / 2.5)
    drop = -0.919 - 0.5 * np.log1p(room) - 0.5 * z / (1 + room)
    return np.interp(drop - none, SEEMS, IS_WORTH)


class MicClock:
    """See the module's text. `period`: the beat learnt earlier for this microphone, in
    grid steps, if known (it only shortens the learning)."""

    LEARN_S = 40           # how far back the learning looks
    LOOK_S = 120           # how far back the following looks
    SHORTEST, LONGEST = 50, 700                             # beats looked for (0.8 to 11 s: 6700 to 480 ppm)

    def __init__(self, period: float | None = None, look: int = 0):
        self.known, self.look = period, look
        self.raw = np.zeros(4096)                           # the last samples as they came
        self.n = 0                                          # samples received
        self.line = np.zeros(4096)                          # the sound with its holes bridged
        self._new = np.zeros(4096, bool)                    # which of it was made up
        self.made = np.zeros(0, bool)                       # the same for what `feed` returned last
        self.wrote = 0                                      # samples ever put on the line
        self.held = np.zeros(0)                             # received, waiting for a grid point's decision
        self.pos = float(-self._reserve)                    # where on the line the next output is read
        self.period = self.due = self.place = None          # the beat; the next drop (grid step); its place on the grid
        self.log: list[tuple[int, float]] = []              # drops put back: (sample received, evidence)
        self.heard = self.missed = self.late = 0
        self.best = 0.0
        self._blocks: list[np.ndarray] = []                 # the learning's memory: evidence per grid step
        self._first = 0
        self._heard_at: list[float] = []                    # evidence at the known place, one per grid step
        self._from = 0                                      # the grid step of the first of them
        self._chance: dict[int, float] = {}                 # how likely the next drop is at each step
        self.due_was = self.score = 0.0
        self._lately: list[float] = []                      # the evidence at the last few drops
        self._doubt = False                                 # looking for the beat again while following this one
        self._shown: list[float] = []                       # the last losses somebody else has seen (grid steps)
        self.set_right = self.shown = 0                     # how often they put the beat right; how often four or more agreed
        if period and look:                                 # the fault is known: put back from the start, at a guess, until
            self.period, self.place = float(period), 0      # the beat is heard or shown (`lost_at`)
            self.due_was, self._given, self._doubt = 0.0, 0, True
            self._expect(self.period)

    @property
    def _reserve(self) -> int:
        return DROP + MARGIN + self.look * GRID

    # ------------------------------------------------------------------ what the caller sees

    @property
    def locked(self) -> bool:
        return self.period is not None

    @property
    def proven(self) -> bool:
        """Is this beat worth remembering: really heard lately, or shown again and again?"""
        return self.locked and (self.shown >= 3 or len(self.log) >= 40 and sum(o > HEARD for _, o in self.log) > len(self.log) / 5)

    @property
    def ppm(self) -> float:
        """How fast the microphone's clock runs, in parts per million (0 when no fault is known)."""
        return DROP / (self.period * GRID) * 1e6 if self.period else 0.0

    def feed(self, samples: np.ndarray) -> np.ndarray:
        x = np.asarray(samples)
        x = x.astype(np.float64)
        out, self._mades = [], []
        for i in range(0, x.size, 256):                     # small steps keep every decision in time
            out.append(self._step(x[i:i + 256]))
        self.made = np.concatenate(self._mades) if self._mades else np.zeros(0, bool)
        return np.concatenate(out) if out else np.zeros(0)

    # ------------------------------------------------------------------ one small step

    def _step(self, x: np.ndarray) -> np.ndarray:
        self.raw = np.concatenate([self.raw[-4096 + x.size:], x])
        before, self.n = self.n, self.n + x.size
        self._given = before                                # samples given out so far
        if not self.locked:
            self._append(np.concatenate([self.held, x]))
            self.held = np.zeros(0)
            if self.n // GRID != before // GRID:
                self._learn()
            return self._read(x.size)
        self.held = np.concatenate([self.held, x])
        if self._doubt and self.n // GRID != before // GRID:
            self._learn()
        while True:
            start = self.n - self.held.size                 # the number of the first sample still held
            step = (start - self.place + GRID - 1) // GRID
            at = step * GRID + self.place                   # the next grid point
            if at + self.look * GRID + PEEK > self.n:
                free = min(self.held.size, max(0, at - start))
                self._append(self.held[:free])
                self.held = self.held[free:]
                return self._read(x.size)
            self._append(self.held[:at - start])
            self.held = self.held[at - start:]
            if self._dropped_here(step, at):
                self._bridge()
            self._append(self.held[:1])                     # move past this grid point
            self.held = self.held[1:]
            if not self.locked:
                self._append(self.held)
                self.held = np.zeros(0)
                return self._read(x.size)

    def _append(self, x: np.ndarray, made: bool = False):
        if x.size:
            self.line = np.concatenate([self.line, x])[-4096:]
            self._new = np.concatenate([self._new, np.full(x.size, made)])[-4096:]
            self.wrote += x.size

    def _read(self, count: int) -> np.ndarray:
        """The next `count` samples at true speed: as many as came in, since what the USB
        link delivers per second is right even when the microphone's own clock is not."""
        speed = 1 + self.ppm * 1e-6 + self._nudge()
        p = self.pos + speed * np.arange(count)
        self.pos += speed * count
        base = np.floor(p).astype(int)
        f = (p - base) * PHASES
        k = f.astype(int)
        f = (f - k)[:, None]
        idx = base - (self.wrote - self.line.size) - (TAPS // 2 - 1)
        self.late += int(idx[-1] + TAPS > self.line.size)   # must stay 0: the reserve was too small
        mid = np.clip(idx + TAPS // 2 - 1, 0, self.line.size - 2)
        self._mades.append(self._new[mid] | self._new[mid + 1])
        seg = self.line[np.clip(idx[:, None] + np.arange(TAPS), 0, self.line.size - 1)]
        return (seg * (_SINC[k] * (1 - f) + _SINC[np.minimum(k + 1, PHASES)] * f)).sum(1)

    def _nudge(self) -> float:
        """A very small speed change (under 20 ppm) that keeps the reserve where it belongs."""
        return float(np.clip(self._off / (20 * RATE), -2e-5, 2e-5)) if self.locked else 0.0

    # ------------------------------------------------------------------ following the beat

    _off = 0.0                                              # samples the reserve is away from its place

    def _dropped_here(self, step: int, at: int) -> bool:
        """Is a drop at this grid point? Every grid point's evidence is remembered; near the
        next expected drop it is weighed against what the beat says, and against the grid
        points after it as far as `look` lets us see them."""
        ahead = step + self.look
        while self._from + len(self._heard_at) <= ahead:    # evidence is taken once per grid point, as soon as it can be
            s = self._from + len(self._heard_at)
            i = self.raw.size - (self.n - (at + (s - step) * GRID))
            near = abs(s - self.due) < (8 if self.look else 5) and i >= 2048    # far from the next drop there is nothing to learn
            self._heard_at.append(float(_evidence(self.raw[i - 2048:i], self.raw[i:i + PEEK])[0]) if near else 0.0)
        while len(self._heard_at) > self.LOOK_S * RATE // GRID:
            self._heard_at.pop(0)
            self._from += 1
        odds = self._heard_at[step - self._from]
        chance = self._chance.get(step, 0.0)
        later = [c * np.exp(min(self._heard_at[s - self._from], 30.0) if s <= ahead else 0.0)
                 for s, c in self._chance.items() if s > step]
        last = not later and step >= self.due - 1           # every beat has its drop: at the last likely step it is put back
        rest = max(later, default=0.0) if self.look else sum(later)
        if not last and (chance == 0.0 or np.exp(min(odds, 30.0)) * chance < rest):
            return False
        self.heard += int(odds > HEARD)
        self.missed += int(odds <= HEARD)
        self.log.append((at, odds))
        del self.log[:-200]
        # Drops not heard where they should be: perhaps it is only loud here, or perhaps a piece of sound was
        # lost on the way and the grid has moved. Look again in the background, and follow this beat meanwhile.
        self._lately = (self._lately + [odds])[-6:]
        if not self._doubt and len(self._lately) == 6 and sum(self._lately) < 3.0:
            self._doubt, self._blocks = True, []
        read = self.pos + (at - self._given) * (1 + self.ppm * 1e-6)
        reserve = self.wrote + DROP - read
        self._refit(step)
        if self.locked:
            late = (step - self.due_was) * GRID * self.ppm * 1e-6
            self._off = reserve - self._reserve + late
        return True

    def _refit(self, drop: int):
        """Fits the beat to all evidence of the last minutes. The microphone drops when its
        store is full, at the first grid step after that: given the beat, every step is known
        exactly. From the best fits come the beat, and how likely the next drop is at each step."""
        if self.set_right and sum(o > HEARD for _, o in self.log[-12:]) < 3:
            self.due_was = self.due                         # nothing is heard here: the beat goes on as it was shown
            self._expect(self.due + self.period)
            return
        v = np.clip(np.array(self._heard_at), -8.0, 9.0)
        x = np.exp(v)
        likely = np.log(STRAY[0] * x + STRAY[1] * (np.append(x[1:], 1.0) + np.insert(x[:-1], 0, 1.0)))
        last = drop - self._from                            # this drop, as a place in v
        span = max(4.0, last / self.period)
        P = self.period + np.linspace(-1, 1, 41) * min(0.9, 6.0 / span)
        F = np.linspace(-1.95, 0.95, 30)                    # the store was full this much before the drop's step (ceil)
        held = np.zeros(30)
        if self.look:                                       # it can see that its last guess was wrong: look wider, and
            F = np.linspace(-5.95, 5.95, 120)               # where nothing is heard the beat goes on as expected
            held = -0.5 * (np.maximum(0.0, np.abs(F - np.clip(self.due - drop, -5.0, 5.0)) - 0.5) / 1.5) ** 2
        n = np.arange(int(last / P[0]) + 1)
        at = np.ceil(last + F[None, :, None] - n[None, None, :] * P[:, None, None]).astype(int)
        ok = (at >= 0) & (at < v.size)
        score = np.where(ok, likely[np.clip(at, 0, v.size - 1)], 0.0).sum(2)
        self.score = float(score.max())
        if self.score < -20.0:                              # nothing speaks for this beat any more
            self._forget()
            return
        score = score + held[None, :]
        w = np.exp(score - score.max())
        w /= w.sum()
        self.period = float((w.sum(1) * P).sum())
        if self.known:
            self.period = float(np.clip(self.period, self.known * (1 - NEAR), self.known * (1 + NEAR)))
        self.due_was = drop + float((w * F[None, :]).sum())
        self.due = self.due_was + self.period
        nxt = np.ceil(drop + F[None, :] + P[:, None]).astype(int)
        self._chance = {}
        for s in range(int(nxt.min()) - 2, int(nxt.max()) + 3):
            c = float(w[nxt == s].sum())
            for d, k in ((0, STRAY[0]), (-1, STRAY[1]), (1, STRAY[1])):
                if c * k > 1e-4:
                    self._chance[s + d] = self._chance.get(s + d, 0.0) + c * k

    def _expect(self, due: float):
        self.due, d = due, int(np.ceil(due))
        self._chance = {d: STRAY[0], d - 1: STRAY[1], d + 1: STRAY[1]}

    def guess_again(self, by: float) -> bool:
        """Put the pieces back `by` beats later from now on: nothing speaks for the present guess."""
        if not self.locked:
            return False
        self._shown = []
        self._beat_at(self.due_was + by * self.period)
        return True

    def _beat_at(self, step: float):
        """From now on the pieces are lost at this grid step and at every beat before and after it."""
        now = (self.n - self.place) / GRID
        self.due_was = step - np.ceil((step - now - 1) / self.period) * self.period     # the last one that is past
        while self.due_was + self.period < now + 1:
            self.due_was += self.period
        self._expect(self.due_was + self.period)
        self._heard_at = [0.0] * len(self._heard_at)                    # what was heard at the wrong moments says nothing
        self._doubt, self._blocks, self._lately = False, [], []
        # read on where the beat put right says that the reserve will be right: whole pieces more or less, at once
        since = (now - self.due_was) * GRID * self.ppm * 1e-6
        off = (self.wrote + self.held.size - self.pos) - (self._reserve - since)
        pieces = int(np.ceil(-off / DROP - 0.05))                       # rather a little more in hand than too little
        for _ in range(pieces):
            self._append(np.zeros(DROP), made=True)
        self.pos += DROP * max(0, -pieces)
        self._off = off + DROP * pieces

    def lost_at(self, sample: float):
        """Somebody who knows better saw a piece being lost at about this sample received: ANVE's own voice comes back
        5.33 ms earlier from there on (follow.py). Half the drops cannot be heard, and when some sound is lost on the way
        the whole grid moves: then nothing is heard any more, and the beat runs on wrongly for good (the owner's box on
        22 and 23 Dec 2026: 0 to 7 of 200 heard). The last few that lie on one beat put it right."""
        if not self.locked:
            return
        step = (sample - self.place) / GRID
        before, self._shown = [s for s in self._shown if 0.5 < (step - s) / self.period < 12.5], (self._shown + [step])[-8:]
        best = (0, 0.0, 0)
        for s in before:                                    # the beat through this one and an earlier one: how many lie on it?
            beats = round((step - s) / self.period)
            P = (step - s) / max(beats, 1)
            agree = sum(abs((step - q + P / 2) % P - P / 2) < 2.5 for q in before)
            # one other alone may be a coincidence: then the beat has to be nearly the one it was
            if beats and abs(P / (self.known or self.period) - 1) < NEAR and (agree > 1 or abs(P / self.period - 1) < 0.03):
                best = max(best, (agree, beats, P))
        agree, beats, P = best
        if not agree or 2 * agree < len(before):
            return
        self.period += (P - self.period) * beats ** 2 / (beats ** 2 + 9)    # the further apart, the better they show the beat
        self.shown = self.shown + 1 if agree > 2 else self.shown
        off = (step - self.due + self.period / 2) % self.period - self.period / 2
        if abs(off) < 1.5:
            return
        self.set_right += 1
        self._beat_at(step)

    def _bridge(self):
        """The 256 missing samples: the sound before them carried on, bent to meet the sound after."""
        a = _predictor(self.line[-2048:])
        y = np.concatenate([self.line[-ORDER:], np.zeros(DROP)])
        c = -a[:0:-1] * (0.998 ** np.arange(ORDER, 0, -1))
        for i in range(ORDER, y.size):
            y[i] = c @ y[i - ORDER:i]
        y = y[ORDER:]
        peak = np.abs(self.line[-1024:]).max() + 1.0
        y = np.clip(y, -peak, peak)
        y[-64:] += np.linspace(0, 1, 64) * (self.held[0] - y[-1])
        self._append(y, made=True)

    def _forget(self):
        self.known, self.period, self.due, self.place = self.period, None, None, None
        self._blocks, self._heard_at, self._chance, self._lately, self._off = [], [], {}, [], 0.0
        self._doubt = False
        self.pos = self.wrote - float(self._reserve) + self._given - self.n

    # ------------------------------------------------------------------ learning the beat

    def _learn(self):
        end = self.raw.size - self.n % GRID                 # the newest whole grid step (by our own count)
        if self.n < 3 * GRID + 2048 or end - GRID - 2048 < 0:
            return
        if not self._blocks:
            self._first = self.n // GRID - 1
        self._blocks.append(_evidence(self.raw[end - GRID - 2048:end - GRID],
                                      self.raw[end - GRID:end]).astype(np.float32))
        keep = self.LEARN_S * RATE // GRID
        if len(self._blocks) > keep:
            self._blocks.pop(0)
            self._first += 1
        if len(self._blocks) % 32 == 0 and len(self._blocks) >= 220:
            self._look_for_beat()

    def _look_for_beat(self):
        E = np.array(self._blocks)
        T = E.shape[0]
        best = (0.0,)
        # It warms up and cools down, but it is the same microphone: another beat than its own is a coincidence.
        low, high = (self.known * (1 - NEAR), self.known * (1 + NEAR)) if self.known else (self.SHORTEST, self.LONGEST)
        many = (E > HEARD).sum(0)
        for place in np.argsort(np.where(E > HEARD, E, 0).sum(0))[::-1][:24]:
            if many[place] < 3:
                continue
            ev = E[:, place]
            hits = np.flatnonzero(ev > HEARD)
            x = np.exp(np.clip(ev, -20, 20))                # a drop falls on the step before, at or after the exact beat
            near = np.log(0.5 * x + 0.25 * np.append(x[1:], 0) + 0.25 * np.insert(x[:-1], 0, 0) + 1e-12)
            seen = set()
            for i in range(len(hits)):
                for j in range(i + 1, len(hits)):
                    for m in range(1, 13):
                        P = (hits[j] - hits[i]) / m
                        if not low <= P <= high or (round(P, 1), hits[i] % max(1, round(P))) in seen:
                            continue
                        seen.add((round(P, 1), hits[i] % max(1, round(P))))
                        k = np.arange(-np.floor(hits[i] / P), np.floor((T - 1 - hits[i]) / P) + 1)
                        at = np.clip(np.round(hits[i] + k * P).astype(int), 0, T - 1)
                        got = near[at]
                        score = float(got.sum())
                        if score > best[0] and (got > HEARD - 1.4).sum() >= 4:
                            best = (score, P, hits[i], k, at, place, got)
        self.best = best[0]                                 # the strongest beat seen while learning
        # A beat known from before needs less proof: only its place and moment are open.
        again = bool(self.known) and best[0] > 0 and abs(best[1] / self.known - 1) < 0.01
        if best[0] < (SURE_AGAIN if again else SURE):
            return
        _, P, h0, k, at, place, got = best
        # The true place is the first broken sample: itself and the next surprise, the one before does not.
        near = np.unique(np.clip(np.concatenate([at - 1, at, at + 1]), 0, T - 1))
        heard = np.array([np.sort(np.clip(E[near, q % GRID], 0, 12))[-len(at):].sum() for q in range(place - 4, place + 5)])
        first = heard[1:-1] + 0.5 * heard[2:] - heard[:-2]
        place = (place - 3 + int(np.argmax(first))) % GRID
        ev = E[:, place]
        where = [max(0, b - 1) + int(np.argmax(ev[max(0, b - 1):b + 2])) for b in at]
        hit = [i for i, b in enumerate(where) if ev[b] > HEARD]
        if len(hit) < 3:
            return
        slope, first = np.polyfit(np.array(k)[hit], np.array(where)[hit], 1)
        if self.locked:
            miss = (self.due - self._first - first) / slope
            if (place - self.place + 2) % GRID <= 4 and abs(miss - round(miss)) * slope < 4:
                self._doubt, self._blocks, self._lately = False, [], []     # the same beat: all is well
                return
        self.period, self.place = float(slope), int(place)
        self._heard_at, self._from, self._blocks, self._off = [float(o) for o in ev], self._first, [], 0.0
        self._doubt, self._lately = False, []
        self._append(self.held)                             # (when changing from another beat)
        self.held = np.zeros(0)
        now = (self.n - self.place) // GRID                 # the newest grid point passed (our own count)
        while self._from + len(self._heard_at) <= now:      # the one after the last whole step, not yet judged
            self._heard_at.append(0.0)
        prev = first + self._first + np.floor((now - first - self._first) / slope) * slope
        self.due = float(prev)
        self._refit(int(np.ceil(prev - 0.5)))
        if not self.locked:
            return
        since = (now - self.due_was) * GRID * self.ppm * 1e-6
        # Start reading where the beat says the reserve will be right (one jump, now).
        self.pos = self._given - self.n + self.wrote - self._reserve + max(0.0, min(float(DROP), since))
