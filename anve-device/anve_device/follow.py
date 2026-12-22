"""Takes ANVE's own voice out of the microphone while she speaks, closely enough to notice
somebody speaking over her (cutin.py).

Why not the echo canceller PipeWire brings: that one is made for a call. It never locks on to
this speaker's clock, and what it cannot remove it mutes, the person included. This one only
subtracts. Found on the owner's box on 22 Dec 2026:
    * the USB sound adapter plays a little too slow for some seconds, then a little too fast
      (200 to 700 ppm), so her echo wanders to and fro by up to 1.5 ms
    * the room rings on: a memory of 50 ms leaves 12 dB, 300 ms leaves 17
    * squares and cubes of the sound explain nothing more: the speaker itself is clean enough

`Follow.step(sent, heard, made)` takes 20 ms at a time of what was sent to the speaker and what
the microphone heard, recorded in lockstep, 8 kHz, both through a `Front`. It returns what is
left and what it took away.
    find    the first second of her voice shows how late it reaches the microphone
    learn   the room (300 ms) is learnt in FFT blocks, each with its own Kalman gain
    follow  every possible timing and speed keeps its own probability, and each 20 ms of sound
            multiplies in how well each of them explains the microphone. A turn of the
            speaker's clock during a pause is then nothing special
    doubt   when nothing explains the microphone the room stays as it was, and a skip of the
            speaker (PipeWire resynchronising it) is looked for
Only numpy is needed. It looks only backwards."""
import numpy as np
from numpy.fft import irfft, rfft

RATE = 8000
STEP = 160                  # samples per step (20 ms)
FFT = 2 * STEP
BINS = FFT // 2 + 1
USED = slice(8, 156)        # the pitches that say something about the timing (200 to 3900 Hz)
ROOM = 2400                 # samples of the room remembered (300 ms)
LEAD = 96                   # the room starts this much before the expected arrival (12 ms)
PRE = 0.9                   # high pitches are lifted by this much, so that they count too
TINY = 1e-9 * STEP
FINE = 16                   # timings are kept to 1/16 sample (8 us)
SEEN = 20 * FINE            # how far around the expected timing each step looks (2.5 ms)
LAGS = np.arange(-SEEN, SEEN + 1)
RING = 24000                # samples of what was sent that are kept (3 s)
TAPS, PHASES = 16, 128      # reading between the samples
#: pitch bands of the detector (Hz)
EDGES = np.array([200, 300, 400, 520, 650, 800, 970, 1160, 1380, 1630, 1910, 2230, 2600, 3000,
                  3450, 3950])


def lift(freq: np.ndarray) -> np.ndarray:
    """How much the pre-emphasis changes the power at each pitch."""
    return np.abs(1 - PRE * np.exp(-2j * np.pi * freq / RATE)) ** 2


def bands(size: int) -> np.ndarray:
    """Sums an FFT's power per pitch band, with the pre-emphasis taken out again."""
    f = np.arange(size // 2 + 1) * RATE / size
    return ((f[:, None] >= EDGES[:-1]) & (f[:, None] < EDGES[1:])) / lift(f)[:, None]


def _smooth(z: np.ndarray, k: int = 2) -> np.ndarray:
    """The mean over 2k+1 neighbouring pitches (last axis)."""
    z = np.concatenate([np.repeat(z[..., :1], k + 1, -1), z, np.repeat(z[..., -1:], k, -1)], -1)
    z[..., 0] = 0
    c = np.cumsum(z, -1)
    return (c[..., 2 * k + 1:] - c[..., :-2 * k - 1]) / (2 * k + 1)


def _between() -> np.ndarray:
    t = np.arange(TAPS) - (TAPS // 2 - 1)
    x = t[None, :] - np.arange(PHASES + 1)[:, None] / PHASES
    u = np.clip(1 - (x / (TAPS / 2)) ** 2, 0, 1)
    h = np.sinc(x) * np.i0(6.0 * np.sqrt(u)) / np.i0(6.0)
    return h / h.sum(1, keepdims=True)


_BETWEEN = _between()
_WHERE = np.arange(TAPS) - (TAPS // 2 - 1)
_BANDS = bands(FFT)


class Front:
    """48 kHz sound to 8 kHz: below 200 Hz removed, high pitches lifted. The same for both
    sides, so its own delay does not matter."""

    def __init__(self):
        n = np.arange(121) - 60
        self.low = 2 * 3850 / 48000 * np.sinc(2 * 3850 / 48000 * n) * np.kaiser(121, 6.0)
        w = 2 * np.pi * 200 / RATE                          # a gentle high-pass and the lift, as one short filter
        a = np.sin(w) / np.sqrt(2)
        b = np.array([1, -2, 1]) * (1 + np.cos(w)) / 2 / (1 + a)
        c1, c2 = -2 * np.cos(w) / (1 + a), (1 - a) / (1 + a)
        x = np.zeros(162)
        x[2] = 1.0
        y = np.zeros(162)
        for i in range(2, 162):
            y[i] = b @ x[i - 2:i + 1][::-1] - c1 * y[i - 1] - c2 * y[i - 2]
        self.high = np.convolve(y[2:], [1, -PRE])[:160]
        self.a = np.zeros(120)
        self.b = np.zeros(159)

    def feed(self, x: np.ndarray) -> np.ndarray:
        """`x`: a whole number of 6 samples at 48 kHz, full scale = 1."""
        self.a = np.concatenate([self.a, x])
        y = np.lib.stride_tricks.sliding_window_view(self.a, 121)[::6] @ self.low
        self.a = self.a[-120:]
        z = np.concatenate([self.b, y])
        self.b = z[-159:]
        return np.convolve(z, self.high, "valid")


class Timing:
    """What is believed about the timing: a probability for each delay (1/16 sample apart, 3 ms
    each way) and each speed of the speaker's clock."""

    SPEEDS = np.array([-700, -400, -150, 150, 400, 700]) * 1e-6
    REACH = 24 * FINE

    def __init__(self, centre: float = 0.0, wide: float = 1.0, turn: float = 0.006,
                 jump: float = 1e-6, sharp: float = 30.0):
        self.x = np.arange(-self.REACH, self.REACH + 1) / FINE
        self.p = np.tile(np.exp(-0.5 * (self.x / wide) ** 2), (6, 1))
        self.p /= self.p.sum()
        self.centre, self.jump, self.sharp = float(centre), jump, sharp
        i, j = np.indices((6, 6))
        far = np.where((i < 3) == (j < 3), np.abs(i - j), 9)          # 9: the other way, a turn
        self.change = np.select([far == 0, far == 1, far == 2], [1 - turn - 0.02, 0.012, 0.004], turn / 3)
        self.change /= self.change.sum(1, keepdims=True)

    def move(self):
        """20 ms go by."""
        q = self.change.T @ self.p
        out = np.empty_like(q)
        for i, v in enumerate(self.SPEEDS * STEP * FINE):
            k = int(np.floor(v))
            a = np.roll(q[i], k)
            out[i] = (1 - v + k) * a + (v - k) * np.roll(a, 1)
        out[:, 1:-1] = 0.03 * out[:, :-2] + 0.94 * out[:, 1:-1] + 0.03 * out[:, 2:]
        self.p = out / out.sum() * (1 - self.jump) + self.jump / out.size
        m = int(round(float((self.p.sum(0) * self.x).sum()) * FINE))
        if abs(m) > 8 * FINE:                                         # keep the likely timings in the middle
            self.p = np.roll(self.p, -m, 1)
            self.p[:, slice(-m, None) if m > 0 else slice(0, -m)] = self.jump / self.p.size
            self.p /= self.p.sum()
            self.centre += m / FINE

    def best(self) -> float:
        q = self.p.sum(0)
        j = int(np.argmax(np.convolve(q, np.ones(5), "same")))
        a, b = max(0, j - 6), j + 7
        w = q[a:b]
        return self.centre + float((w * self.x[a:b]).sum() / w.sum())

    def see(self, base: float, left: np.ndarray):
        """`left[i]`: what would be left with the delay base + LAGS[i]/16, against the usual."""
        score = -self.sharp * np.log(left)
        full = np.full(self.p.shape[1], float(score.min()))
        i = int(round((base - self.centre) * FINE)) + self.REACH + LAGS
        ok = (i >= 0) & (i < full.size)
        full[i[ok]] = score[ok]
        self.p *= np.exp(full - full.max())
        self.p /= self.p.sum() + 1e-300


class Follow:
    """See the module's text. `room`: what `room()` returned in an earlier talk."""

    LEARN = 150            # steps of her voice before anything is doubted (3 s)
    HOLD = 5.0             # this many times the usual leftover: something does not fit
    FREE = 100             # steps of doubt after which the room may be learnt anew (2 s)
    DRIFT = 2e-5           # how quickly the room itself is allowed to change
    BEST = 0.01            # never expect to remove more than 20 dB: a hair's slip of the timing must not look like a person

    def __init__(self, room: dict | None = None):
        self.blocks = ROOM // STEP
        t = np.arange(ROOM) / 8 - LEAD / 8                            # how strong the room can be at each moment
        usual = 10 ** (np.where(t < -3, -25, np.where(t < 12, 0, -13 - (t - 12) * 0.1)) / 10) * 4 / 30
        self.can_be = usual.reshape(self.blocks, STEP).sum(1)[:, None] * np.ones(BINS)
        self.ring = np.zeros(RING)                                    # what was sent, the newest last
        self.n = 0                                                    # samples received
        self.ears = np.zeros(50 * STEP)                               # the last second of the microphone
        self.pieces = np.zeros((self.blocks, BINS), complex)          # what was sent, at the timing it arrived with
        self.was = np.zeros(STEP)
        self.when = np.zeros(self.blocks + 2) + 6 * LEAD              # the delay at the end of each step, newest last
        self.timing = Timing(self.when[-1])
        self.noise = np.full(BINS, 1e-5)
        self._forget()
        self.found: bool | str = False
        self.still = 0                                                # steps since anything was sent
        self.odd, self.her, self.fit = False, False, 0.0
        if room:
            self.W, self.P, self.usual = (np.array(room[k]) for k in ("W", "P", "usual"))
            self.when[:] = float(room["delay"])
            self.heard_for, self.found = self.LEARN + 1, "again"
        self.log: list[tuple] = []

    def _forget(self):
        self.W = np.zeros((self.blocks, BINS), complex)
        self.P = self.can_be.copy()
        self.usual = np.full(BINS, 0.3)                               # the leftover against her echo, per pitch
        self.recent = np.zeros(BINS)
        self.kept = None                                              # the room as it was when everything last fitted
        self.heard_for = self.doubt = self.good = self.since = self.active = 0
        self.guess, self.fitted = None, -1

    def room(self) -> dict | None:
        """What is worth remembering for the next talk; None while there is nothing yet."""
        if self.found is not True or self.kept is None:
            return None
        return {"W": self.kept, "P": self.P, "usual": self.usual, "delay": self.when[-1]}

    # ------------------------------------------------------------------ reading what was sent

    def _sent(self, q: np.ndarray) -> np.ndarray:
        """What was sent at the (fractional) moments `q`."""
        q = np.clip(q - (self.n - RING), TAPS, RING - TAPS - 1)
        i = q.astype(int)
        f = (q - i) * PHASES
        k = f.astype(int)
        f = (f - k)[:, None]
        return (self.ring[i[:, None] + _WHERE] * (_BETWEEN[k] * (1 - f) + _BETWEEN[k + 1] * f)).sum(1)

    def _again(self, fix: int, delay: float):
        """After a correction: the last `fix` steps are read again with what is known now."""
        if fix >= self.when.size:
            self.when[:] = delay
        else:
            a = self.when[-1 - fix]
            self.when[-fix:] = a + (delay - a) * np.arange(1, fix + 1) / (fix + 1)
        end = self.n - STEP
        n = np.arange(end - (self.blocks + 1) * STEP, end)
        at = end + (np.arange(self.when.size) - self.when.size + 1) * STEP
        p = self._sent(n - np.interp(n + 1, at, self.when)).reshape(-1, STEP)
        self.pieces = rfft(np.concatenate([p[:-1], p[1:]], 1), axis=1)[::-1]
        self.was = p[-1]

    def _predict(self, delay: float):
        """What she should sound like in this step, if her voice comes this late."""
        a = self.when[-1]
        n = np.arange(self.n - STEP, self.n)
        new = self._sent(n - a - (delay - a) * np.arange(1, STEP + 1) / STEP)
        x = rfft(np.concatenate([self.was, new]))
        return new, x, irfft(x * self.W[0] + (self.pieces[:-1] * self.W[1:]).sum(0))[STEP:]

    # ------------------------------------------------------------------ finding her

    def _find(self) -> tuple[float, float]:
        """Without knowing the room: the delay at which the last second of the microphone and what
        was sent agree best, and how clearly (0 to 380 ms)."""
        size, most = self.ears.size, 3040
        x = self._sent(np.arange(self.n - size - most, self.n))
        m = 1 << int(np.ceil(np.log2(size + x.size)))
        c = rfft(self.ears, m) * np.conj(rfft(x, m))
        c /= np.abs(c) ** 0.8 + 1e-12
        g = irfft(c, m)
        g = np.append(g[-most:], g[:1])[::-1]                         # g[j]: the ears are j..most later
        j = int(np.argmax(np.abs(g)))
        return float(most - j), float(abs(g[j]) / np.sqrt(np.mean(g ** 2)))

    def _skipped(self, reach: int = 480, size: int = 12 * STEP) -> tuple[int, float, float]:
        """With the remembered room: by how much later she would explain the last 240 ms best, how
        well, and how well it fits as it is."""
        h = irfft(self.W if self.kept is None else self.kept, axis=1)[:, :STEP].ravel()
        h[1000:] = 0
        reach = int(min(reach, self.when[-1] - 2 * TAPS))             # nothing can come before it was sent
        if reach < 8:
            self.louder = 1.0
            return 0, 0.0, 0.0
        x = self._sent(np.arange(self.n - size - reach - ROOM + 1, self.n + reach) - self.when[-1])
        m = 1 << int(np.ceil(np.log2(x.size)))
        y = irfft(rfft(x, m) * rfft(h, m), m)[ROOM - 1:x.size]
        d = self.ears[-size:]
        g = irfft(rfft(y, m) * np.conj(rfft(d, m)), m)[:2 * reach + 1]
        e = np.cumsum(np.insert(y * y, 0, 0))
        e = e[size:size + 2 * reach + 1] - e[:2 * reach + 1]
        g = g / np.sqrt(e * (d @ d) + 1e-12)
        j = int(np.argmax(g))
        self.louder = float(g[j] * np.sqrt(d @ d) / np.sqrt(e[j] + 1e-12))
        return reach - j, float(g[j]), float(g[reach - 8:reach + 9].max())

    def _look_for_her(self, new: np.ndarray, x: np.ndarray):
        speaking = np.mean(new * new) > 1e-6
        self.active += int(speaking)
        if self.found == "again" and speaking and self.active in (13, 18, 24, 32, 42, 55, 70):
            later, fit, _ = self._skipped(800)
            if fit > 0.78:                                            # the room of the last talk
                self.when += later
                self.timing = Timing(self.when[-1], wide=1.5)
                self.W *= self.louder
                self.P = np.maximum(self.P * self.louder ** 2,
                                    0.1 * _smooth(np.abs(self.W) ** 2) + 0.01 * self.can_be)
                self.found = True
                self.log.append((self.n / RATE, "the room of before", self.when[-1] / 8, fit))
            elif self.active == 70:
                self._forget()
                self.found, self.active = False, 30
        elif self.found is False and speaking and self.active >= 40 and self.active % 10 == 0:
            delay, clear = self._find()
            if clear > 9 or (self.active >= 100 and clear > 6.5):     # else: is the speaker on at all?
                self.when[:] = delay - LEAD
                self.timing = Timing(delay - LEAD)
                self.found = True
                self.log.append((self.n / RATE, "found", delay / 8, clear))
        self.pieces = np.concatenate([x[None], self.pieces[:-1]])
        self.was = new
        self.when = np.append(self.when[1:], self.when[-1])

    # ------------------------------------------------------------------ one step

    def step(self, sent: np.ndarray, heard: np.ndarray, made: np.ndarray):
        """20 ms: what is left of `heard`, her part in it, and the leftover to expect per pitch
        band. `made`: which samples the clock repair made up. While she is not found yet, all
        that was heard is left."""
        self.ring = np.concatenate([self.ring[STEP:], sent])
        self.n += STEP
        ok = ~made
        heard = heard * ok
        self.ears = np.concatenate([self.ears[STEP:], heard])
        self.still = 0 if np.mean(sent * sent) > 1e-9 else self.still + 1
        if self.still > self.blocks + 4 + self.when[-1] / STEP:         # she is silent and the room has died away
            return self._rest(heard)
        if self.found is not True:
            new, x, _ = self._predict(self.when[-1])
            self._look_for_her(new, x)
            self.odd, self.her = True, False
            return heard, np.zeros(STEP), np.full(EDGES.size - 1, 1e-6)
        young = self.heard_for < self.LEARN
        D = rfft(heard, FFT)
        self.timing.move()
        c = self.timing.centre
        base = c + round((self.timing.best() - c) * FINE) / FINE
        if self.heard_for > 10:                                       # how well would each timing explain this step?
            _, _, y = self._predict(base)
            Y = rfft(y * ok, FFT)
            Yp = np.abs(Y) ** 2
            w = (1 / (_smooth(self.usual * Yp) + self.noise + TINY))[USED]
            C = np.zeros(BINS, complex)
            C[USED] = np.conj(Y[USED]) * D[USED] * w
            c = irfft(C, FINE * FFT) * FINE * FFT
            both = np.concatenate([c[-SEEN:], c[:SEEN + 1]]) / w.size
            alone = np.sum((np.abs(D[USED]) ** 2 + Yp[USED]) * w) / w.size
            self.timing.see(base, np.maximum(alone - both, 0.3) + 0.7)
        delay = self.timing.best()
        step = self.n // STEP
        if abs(delay - base) > 0.25:                                  # not where it was believed to be
            self._again(int(np.clip(step - self.fitted - 1, 1, self.blocks)), delay)
        new, x, y = self._predict(delay)
        self.when = np.append(self.when[1:], delay)
        e = (heard - y) * ok
        Yp = np.abs(rfft(y * ok, FFT)) ** 2
        Ep = np.abs(rfft(e, FFT)) ** 2
        expect = _smooth(self.usual * Yp) + self.noise + TINY
        self.her = bool(Yp[USED].sum() > 8 * self.noise[USED].sum())
        J = float(np.mean(np.minimum(Ep[USED] / expect[USED], 60)))
        self.odd = J > self.HOLD and not young
        self.heard_for += int(np.mean(new * new) > 1e-6)
        self.since += 1
        skipped = False
        if self.her:
            self.doubt = self.doubt + 1 if self.odd else max(0, self.doubt - 2)
            self.good = max(0, self.good + (1 if J <= self.HOLD else -1))
            self.fit = J
            if not self.odd:
                self.fitted = step
            if self.good >= 20 and not young:
                self.kept, self.good = self.W.copy(), 0
            if self.doubt >= 8 and self.since >= (4 if self.guess is not None else 10):
                skipped = self._doubt(delay)
        if skipped:
            new, x, y = self._predict(self.when[-1])
            e = (heard - y) * ok
        else:
            self._learn(x, new, e, Ep, Yp, expect, young)
        self.pieces = np.concatenate([x[None], self.pieces[:-1]])
        self.was = new
        return e, y, expect @ _BANDS

    def moved(self) -> bool:
        """Is what is left only her own echo, at another moment than believed (the speaker skipped)?"""
        if self.found is not True:
            return False
        later, fit, now = self._skipped()
        return fit > 0.6 and fit * fit - now * now > 0.2 and abs(later) > 10

    def _rest(self, heard: np.ndarray):
        """A step in which she is silent: only the room's own noise is followed."""
        s = _smooth(np.abs(rfft(heard, FFT)) ** 2)
        self.noise = np.where(s < self.noise, 0.8 * self.noise + 0.2 * s,
                              np.minimum(self.noise * 1.02, s)) + 1e-10
        if self.found is True:
            self.timing.move()
        self.pieces[:] = 0
        self.was = np.zeros(STEP)
        self.when = np.append(self.when[1:], self.when[-1])
        self.odd = self.her = False
        self.doubt = 0
        return heard, np.zeros(STEP), (self.noise + TINY) @ _BANDS

    def _doubt(self, delay: float) -> bool:
        """Nothing fits: has the speaker skipped? Believed when the same answer comes twice."""
        self.since = 0
        later, fit, now = self._skipped()
        if not (fit > 0.45 and fit * fit - now * now > 0.15 and abs(later) > 10):
            return False
        before, self.guess = self.guess, (later, self.n)
        if before is None or abs(later - before[0]) > 8 or self.n - before[1] > 3 * RATE:
            return False
        self.timing = Timing(delay + later)
        self.when = np.insert(self.when[:-1], 0, 0.0)                 # as before this step
        self._again(self.when.size, delay + later)
        if self.kept is not None:
            self.W = self.kept.copy()
        self.doubt, self.guess = 0, None
        self.log.append((self.n / RATE, "skipped", later / 8, fit))
        return True

    def _learn(self, x, new, e, Ep, Yp, expect, young):
        may = not self.odd or self.doubt > self.FREE
        s = _smooth(Ep)
        self.recent = 0.6 * self.recent + 0.4 * (np.minimum(s, 4 * expect) if self.odd else s)
        if self.her and may:                                          # the usual leftover: a few bad moments must not raise it
            change = np.exp((0.12 if young else 0.04) * np.tanh(np.log((s + TINY) / expect)))
            self.usual = np.where(self.usual * Yp > self.noise,
                                  np.clip(self.usual * change, self.BEST, 1.0), self.usual)
        if not self.her:
            self.noise = np.where(s < self.noise, 0.8 * self.noise + 0.2 * s,
                                  np.minimum(self.noise * 1.02, s)) + 1e-10
        self.P = self.P + self.DRIFT * np.minimum(self.can_be, _smooth(np.abs(self.W) ** 2) + 0.01 * self.can_be)
        if not (may and (self.her or young) and np.mean(new * new) > 1e-8):
            return
        X = np.concatenate([x[None], self.pieces[:-1]])
        power = np.abs(X) ** 2
        E = rfft(np.concatenate([np.zeros(STEP), e]))
        rest = np.maximum(_smooth(np.abs(E) ** 2), 0.5 * self.recent)
        S = (self.P * power).sum(0) + 2 * rest + TINY
        dW = irfft(self.P * np.conj(X) / S * E, axis=1)
        dW[:, STEP:] = 0
        self.W = self.W + rfft(dW, axis=1)
        self.P = np.maximum((1 - 0.5 * self.P * power / S) * self.P, 1e-7 * self.can_be)
