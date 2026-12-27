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
#: The three ways a piece lost by the microphone (micclock.py) can stand just now, in samples (5.33 ms): put back
#: rightly; lost and not put back yet; put back, though nothing was missing yet.
SIDES = np.array([0.0, -256 / 6, 256 / 6])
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
HEARD = 12 * STEP           # samples that show whether it is her voice, or only a chime (240 ms)
_WIDE = bands(HEARD)
_FADE = np.hanning(HEARD)


class Front:
    """48 kHz sound to 8 kHz: below 200 Hz removed, high pitches lifted. The same for both
    sides, so its own delay does not matter."""

    LOWEST = 200

    def __init__(self):
        n = np.arange(121) - 60
        self.low = 2 * 3850 / 48000 * np.sinc(2 * 3850 / 48000 * n) * np.kaiser(121, 6.0)
        w = 2 * np.pi * self.LOWEST / RATE                  # a gentle high-pass and the lift, as one short filter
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
        self.plain = y                                      # the same not lifted (peaks.py)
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
    TELLS = 25             # steps of her voice after which the little that is known of a new room tells the sides apart (0.5 s)
    HOLD = 5.0             # this many times the usual leftover: something does not fit
    FREE = 100             # steps of doubt after which the room may be learnt anew (2 s)
    DRIFT = 2e-5           # how quickly the room itself is allowed to change
    BEST = 0.01            # never expect to remove more than 20 dB: a hair's slip of the timing must not look like a person
    WILD, CUT = 0.3, 0.3   # what both add to the leftover to expect
    CLEAR, MOST, TURN = 10.0, 6.0, 8.0     # what one step can say about the side, at most, and what a change of side costs

    def __init__(self, room: dict | None = None):
        self.blocks = ROOM // STEP
        t = np.arange(ROOM) / 8 - LEAD / 8                            # how strong the room can be at each moment
        usual = 10 ** (np.where(t < -3, -25, np.where(t < 12, 0, -13 - (t - 12) * 0.1)) / 10) * 4 / 30
        self.can_be = usual.reshape(self.blocks, STEP).sum(1)[:, None] * np.ones(BINS)
        self.ring = np.zeros(RING)                                    # what was sent, the newest last
        self.n = 0                                                    # samples received
        self.ears = np.zeros(50 * STEP)                               # the last second of the microphone
        self.pieces = np.zeros((3, self.blocks, BINS), complex)       # what was sent, at the timing it arrived with, for each side
        self.was = np.zeros((3, STEP))
        self.side, self.belief = 0, np.array([0.0, -8.0, -8.0])       # which of the three it is, and what speaks for each
        self.gain, self.agree = 1.0, np.zeros(2)                      # how loud she is just now against what the room says
        self.wild = self.cut = 0.0                                    # how much that changes; how much was over the limit
        self.stays = 0                                                # steps of her voice since that changed
        self.fits = 0.0                                               # how much of the last second was explained well (0 to 1)
        self.sure, self.strange = False, 0                            # the room is well known; searches that found nothing
        self.rough, self.inplace = 1.0, 0                             # how much more than usual is left of her just now though
                                                                      # she is in place; how often that was found in a row
        self.turns: list[tuple[int, int, int]] = []                   # (sample it began with, side before, side after)
        self.said: list[tuple[int, np.ndarray]] = []                  # (sample, what spoke against each side), the last ones
        self.when = np.zeros(self.blocks + 2) + 6 * LEAD              # the delay at the end of each step, newest last
        self.timing = Timing(self.when[-1])
        self.noise = np.full(BINS, 1e-5)
        self.calm: list[np.ndarray] = []                              # the last moments without her
        self._forget()
        self.found: bool | str = False
        self.still = 0                                                # steps since anything was sent
        self.odd, self.her, self.fit = False, False, 0.0
        if room:
            self.W, self.P, self.usual = (np.array(room[k]) for k in ("W", "P", "usual"))
            self.when[:] = float(room["delay"])
            self.heard_for, self.found = self.LEARN + 1, "again"
            self.kept, self.kept_usual, self.sure = self.W.copy(), self.usual.copy(), True
        self.log: list[tuple] = []

    def _forget(self):
        self.W = np.zeros((self.blocks, BINS), complex)
        self.P = self.can_be.copy()
        self.usual = np.full(BINS, 0.3)                               # the leftover against her echo, per pitch
        self.recent = np.zeros(BINS)
        self.kept = self.kept_usual = None                            # the room as it was when everything last fitted
        self.sure, self.strange, self.fits = False, 0, 0.0            # so it is not known well any more either
        self.rough, self.inplace = 1.0, 0
        self.side, self.stays, self.belief = 0, 0, np.array([0.0, -self.TURN, -self.TURN])
        self.gain, self.agree, self.wild, self.cut = 1.0, np.zeros(2), 0.0, 0.0
        self.heard_for = self.doubt = self.good = self.since = self.active = 0
        self.guess, self.knob, self.fitted = None, None, -1

    def room(self) -> dict | None:
        """What is worth remembering for the next talk; None while there is nothing yet."""
        if self.found is not True or self.kept is None:
            return None
        return {"W": self.kept, "P": self.P, "usual": self.usual, "delay": self.now}

    @property
    def now(self) -> float:
        """How late her voice arrives just now (samples, less LEAD)."""
        return float(self.when[-1] + SIDES[self.side])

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
        elif fix:
            a = self.when[-1 - fix]
            self.when[-fix:] = a + (delay - a) * np.arange(1, fix + 1) / (fix + 1)
        end = self.n - STEP
        n = np.arange(end - (self.blocks + 1) * STEP, end)
        at = end + (np.arange(self.when.size) - self.when.size + 1) * STEP
        n = n - np.interp(n + 1, at, self.when)
        p = self._sent((n - SIDES[:, None]).ravel()).reshape(3, -1, STEP)
        self.pieces = rfft(np.concatenate([p[:, :-1], p[:, 1:]], 2), axis=2)[:, ::-1]
        self.was = p[:, -1]

    def _predict(self, delay: float):
        """What she should sound like in this step, if her voice comes this late: for each side."""
        a = self.when[-1]
        n = np.arange(self.n - STEP, self.n) - a - (delay - a) * np.arange(1, STEP + 1) / STEP
        new = self._sent((n - SIDES[:, None]).ravel()).reshape(3, STEP)
        x = rfft(np.concatenate([self.was, new], 1), axis=1)
        return new, x, irfft(x * self.W[0] + (self.pieces[:, :-1] * self.W[1:]).sum(1), axis=1)[:, STEP:]

    def _choose(self, left: np.ndarray):
        """Which side is it? `left`: how much each would leave of this step. One clear moment is not enough, two or
        three are: her voice repeats about every 5 ms by itself. After 3 s on one side that one is the middle."""
        against = np.minimum(self.CLEAR * np.log(left / left.min()), self.MOST)
        self.said = (self.said + [(self.n - STEP, against)])[-50:]
        self.belief = np.maximum(self.belief, self.belief.max() - self.TURN) - against
        self.belief -= self.belief.max()
        side = int(np.argmax(self.belief))
        self.stays += 1
        if side != self.side:                                         # since when? Since most speaks for it, counted from now
            more = np.cumsum([q[self.side] - q[side] for _, q in self.said[::-1]])
            self.turns = (self.turns + [(self.said[-1 - int(np.argmax(more))][0], self.side, side)])[-50:]
            self.side, self.stays, self.doubt, self.guess, self.said = side, 0, 0, None, []
        elif side and self.stays > 150:
            by = SIDES[side]
            self.when = self.when + by
            self.timing.centre += by
            self.side, self.stays, self.belief = 0, 0, np.array([0.0, -self.TURN, -self.TURN])
            self._again(0, self.when[-1])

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
        return float(most - j), float(abs(g[j]) / (np.sqrt(np.mean(g ** 2)) + 1e-12))

    def louder_by(self, times: float):
        """The speaker's volume was changed: from now on her voice arrives this many times as loud."""
        self.W = self.W * times
        self.P = self.P * times ** 2
        if self.kept is not None:
            self.kept = self.kept * times

    def _skipped(self, reach: int = 480, size: int = 12 * STEP) -> tuple[int, float, float]:
        """With the remembered room: by how much later she would explain the last 240 ms best, how
        well, and how well it fits as it is."""
        h = irfft(self.W if self.kept is None else self.kept, axis=1)[:, :STEP].ravel()
        h[1000:] = 0
        early = int(np.clip(self.now - 2 * TAPS, 0, reach))           # nothing can come before it was sent
        x = self._sent(np.arange(self.n - size - reach - ROOM + 1, self.n + early) - self.now)
        m = 1 << int(np.ceil(np.log2(x.size)))
        y = irfft(rfft(x, m) * rfft(h, m), m)[ROOM - 1:x.size]
        d = self.ears[-size:]
        g = irfft(rfft(y, m) * np.conj(rfft(d, m)), m)[:reach + early + 1]
        e = np.cumsum(np.insert(y * y, 0, 0))
        e = e[size:size + reach + early + 1] - e[:reach + early + 1]
        g = g / np.sqrt(e * (d @ d) + 1e-12)
        j = int(np.argmax(g))
        self.louder = float(g[j] * np.sqrt(d @ d) / np.sqrt(e[j] + 1e-12))
        return reach - j, float(g[j]), float(g[reach - 8:reach + 9].max())

    def _voice(self) -> bool:
        """Is it her voice, or only a chime? A chord repeats by itself, so it fits the room at many delays. (Until 27 Dec
        2026 the sound the speaker starts with was taken for her: after a restart she was looked for 84 to 130 ms late, once
        25, when she came 117 late, and nobody was heard over her first answers.) Her voice has nine or more of the fifteen
        pitch bands within 30 dB of the strongest, 98 times in 100 within half a second; the speaker's own sounds have
        eight at most."""
        p = np.abs(rfft(self.ring[-HEARD:] * _FADE)) ** 2 @ _WIDE
        return np.count_nonzero(p > p.max() * 1e-3) >= 9

    def _look_for_her(self, new: np.ndarray, x: np.ndarray):
        speaking = np.mean(new[0] * new[0]) > 1e-6 and (self.found != "again" or self._voice())
        self.active += int(speaking)
        if self.found == "again" and speaking and self.active in (6, 10, 14, 18, 24, 32, 42, 55, 70):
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
        self.pieces = np.concatenate([x[:, None], self.pieces[:, :-1]], 1)
        self.was = new
        self.when = np.append(self.when[1:], self.when[-1])

    # ------------------------------------------------------------------ one step

    def step(self, sent: np.ndarray, heard: np.ndarray, made: np.ndarray, top: float = 0.0):
        """20 ms: what is left of `heard`, her part in it, and the leftover to expect per pitch
        band. `made`: which samples the clock repair made up; `top`: how much of it was at the
        microphone's limit. While she is not found yet, all that was heard is left."""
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
            Y = rfft(y * self.gain * ok, FFT)
            Yp = np.abs(Y) ** 2
            i = self.side
            w = (1 / (_smooth(self.usual * Yp[i]) + self.noise + TINY))[USED]
            C = np.zeros((3, BINS), complex)
            C[:, USED] = np.conj(Y[:, USED]) * D[USED] * w
            c = irfft(C, FINE * FFT, axis=1) * FINE * FFT
            both = np.concatenate([c[:, -SEEN:], c[:, :SEEN + 1]], 1) / w.size
            alone = np.sum((np.abs(D[USED]) ** 2 + Yp[:, USED]) * w, 1) / w.size
            left = np.maximum(alone[:, None] - both, 0.3) + 0.7
            if self.sure or self.heard_for > self.TELLS:              # by the side that fits this very step best: by a wrong
                best = left.min(1)                                    # one it would run off at once
                i = int(np.argmin(best)) if best.min() < 0.8 * best[i] else i
            if left[i].min() < 0.7 * (alone[i] + 0.7):                # else she is not there at all: it would only drift
                self.timing.see(base, left[i])
        delay = self.timing.best()
        step = self.n // STEP
        if abs(delay - base) > 0.25:                                  # not where it was believed to be
            self._again(int(np.clip(step - self.fitted - 1, 1, self.blocks)), delay)
        new, x, y = self._predict(delay)
        y = y * self.gain
        self.when = np.append(self.when[1:], delay)
        e = (heard - y) * ok
        Yp = np.abs(rfft(y * ok, FFT)) ** 2
        Ep = np.abs(rfft(e, FFT)) ** 2
        expect = _smooth(self.usual * Yp) + self.noise + TINY
        s = self.side
        self.her = bool(Yp[s][USED].sum() > 8 * self.noise[USED].sum())
        # Which side it is shows as soon as something is known of the room. (It used to wait until the room was well known:
        # a new one took 15 s and more to learn, and beside a fan, where the lost pieces cannot be heard, for ever.)
        if self.her and (self.sure or self.heard_for > self.TELLS):
            left = np.mean((Ep / expect[s])[:, USED], 1) + 0.7
            self._choose(left)
            s = int(np.argmin(left))                                  # for this step the one that leaves least, whatever is believed
        same = s == self.side
        y, e, Yp, Ep, expect = y[s], e[s], Yp[s], Ep[s], expect[s]
        if self.her and not young:
            # Too loud for the microphone, its own limiter turns it to and fro, up to seven times within a tenth of a
            # second (the owner's box at 55 %, 23 Dec 2026). Her loudness is taken from the sound itself, from this step and
            # the last ones: a person's voice has nothing to do with hers and hardly changes it.
            y = y / self.gain
            self.agree = 0.5 * self.agree + np.array([(heard * ok) @ y, (y * ok) @ y])
            was, self.gain = self.gain, float(np.clip(self.agree[0] / (self.agree[1] + 1e-12), 0.1, 4.0))
            self.wild = max(0.7 * self.wild, min(1.0, abs(np.log(self.gain / was))))
            self.cut = max(0.7 * self.cut, float(top > 0) * 0.1 + min(top, 0.4))
            y = y * self.gain
            e = (heard - y) * ok
            Yp = np.abs(rfft(y * ok, FFT)) ** 2
            Ep = np.abs(rfft(e, FFT)) ** 2
            # Her loudness jumps within the step, or her peaks are cut off: more than usual is left of her, for this moment.
            expect = _smooth((self.usual + self.WILD * self.wild ** 2 + self.CUT * self.cut) * Yp) + self.noise + TINY
        else:
            self.gain += 0.1 * (1.0 - self.gain)
        J = float(np.mean(np.minimum(Ep[USED] / expect[USED], 60)))
        self.odd = J > self.HOLD and not young
        if self.her:
            self.fits += 0.05 * (float(Ep[USED].sum() < 0.2 * Yp[USED].sum() + 3 * self.noise[USED].sum()) - self.fits)
        self.heard_for += int(np.mean(new[s] * new[s]) > 1e-6)
        self.since += 1
        skipped = False
        if self.her:
            self.doubt = self.doubt + 1 if self.odd else max(0, self.doubt - 2)
            self.good = max(0, self.good + (1 if J <= self.HOLD else -1))
            self.fit = J
            if not self.odd:
                self.fitted = step
            if self.good >= 20 and not young:
                self.good = self.inplace = 0
                self.rough = max(1.0, 0.8 * self.rough)
                if self.fits > 0.7 or not self.sure and self.kept is None:
                    self.kept, self.kept_usual, self.sure = self.W.copy(), self.usual.copy(), self.fits > 0.7
            if self.doubt >= 8 and self.stays > 14 and self.since >= (4 if self.guess is not None else 10):
                skipped = self._doubt(delay)
        if skipped:
            new, x, y = self._predict(self.when[-1])
            y = y[0] * self.gain
            e = (heard - y) * ok
        elif same and self.gain > 0.2:                                # the room itself, as if she were always equally loud
            g = self.gain
            self._learn(x[s], new[s], e / g, Ep / g ** 2, Yp / g ** 2, expect / g ** 2, young)
        self.pieces = np.concatenate([x[:, None], self.pieces[:, :-1]], 1)
        self.was = new
        return e, y, expect @ _BANDS

    def moved(self) -> bool:
        """Is what is left only her own echo, at another moment than believed (the speaker skipped)?"""
        if self.found is not True:
            return False
        later, fit, now = self._skipped()
        return fit > 0.6 and fit * fit - now * now > 0.2 and abs(later) > 10

    def _rest(self, heard: np.ndarray):
        """A step in which she is silent: only the room's own noise is followed. It is what is there in the softest
        quarter of the last 2.4 s of silence: the person who asked spoke in them too, and does not count. (It used to
        creep up by 4 dB a second from next to nothing: beside a fan all of her seemed odd for minutes, and nothing
        was learnt.)"""
        self.calm = (self.calm + [_smooth(np.abs(rfft(heard, FFT)) ** 2)])[-120:]
        k = len(self.calm) // 4
        if k > 2 and self.n // STEP % 5 == 0:
            now = 1.8 * np.partition(np.array(self.calm), k, axis=0)[k] + 1e-10      # 1.8: from there to the mean
            self.noise = np.minimum(now, 4 * self.noise)
        if self.found is True:
            self.timing.move()
        self.pieces[:] = 0
        self.was = np.zeros((3, STEP))
        self.belief = np.maximum(self.belief, -3.0)                   # what happens meanwhile is not seen
        self.when = np.append(self.when[1:], self.when[-1])
        self.odd = self.her = False
        self.doubt = 0
        return heard, np.zeros(STEP), (self.noise + TINY) @ _BANDS

    def _doubt(self, delay: float) -> bool:
        """Nothing fits. Has the speaker skipped, was a piece lost or put back unseen, was the volume changed? The room
        as it was when everything fitted shows it. True: the memory was read again."""
        self.since = 0
        later, fit, now = self._skipped()
        if abs(later) <= 10 or fit * fit - now * now <= 0.15 or fit <= 0.45:
            if now > 0.5:                                             # she is where she was believed to be
                self.strange = 0
                self.inplace += 1
                if self.inplace > 5:                                  # for over a second, longer than anybody has to speak to
                    self.rough = min(2 * self.rough, 64.0)            # stop her: more is left of her than in the best of times
                    self.inplace = 3                                  # (the microphone is at its limit, she is that loud)
                if fit > 0.85 and abs(np.log(self.louder)) > 0.35:    # only 3 dB louder or softer, twice the same:
                    before, self.knob = self.knob, (self.louder, self.n)
                    if before and abs(np.log(self.louder / before[0])) < 0.12 and self.n - before[1] < 3 * RATE:
                        self.log.append((self.n / RATE, "at another loudness", 20 * np.log10(self.louder), fit))
                        self.W = self.kept.copy() if self.kept is not None else self.W
                        self.louder_by(self.louder)                   # somebody turned a knob
                        self.doubt, self.guess, self.knob = 0, None, None
            else:
                self.strange += 1
                if self.strange > 8:                                  # for 2 s nothing has explained it: another room
                    self.sure, self.strange = False, 0
            return False
        self.strange = 0
        by = float(np.sign(later)) * SIDES[2]
        to = SIDES[self.side] + by
        if self.sure and abs(later - by) < 18 and abs(to) < 50:       # only a piece lost or put back, seen late
            side = int(np.argmin(np.abs(SIDES - to)))
            self.turns = (self.turns + [(self.n - self.doubt * STEP, self.side, side)])[-50:]
            self.side, self.stays, self.doubt, self.guess = side, 0, 0, None
            self.belief = np.full(3, -self.TURN)
            self.belief[side] = 0.0
            self._back()
            return False
        before, self.guess = self.guess, (later, self.n)
        if before is None or abs(later - before[0]) > 8 or self.n - before[1] > 3 * RATE:
            return False                                              # believed when the same answer comes twice
        delay += SIDES[self.side] + later
        self.side, self.stays, self.belief = 0, 0, np.array([0.0, -self.TURN, -self.TURN])
        self.timing = Timing(delay)
        self.when = np.insert(self.when[:-1], 0, 0.0)                 # as before this step
        self._again(self.when.size, delay)
        self._back()
        self.doubt, self.guess = 0, None
        self.log.append((self.n / RATE, "skipped", later / 8, fit))
        return True

    def _back(self):
        """What was learnt while nothing fitted is worth nothing."""
        if self.kept is not None:
            self.W, self.usual = self.kept.copy(), self.kept_usual.copy()

    def _learn(self, x, new, e, Ep, Yp, expect, young):
        may = not self.odd or self.doubt > self.FREE or not self.sure
        s = _smooth(Ep)
        self.recent = 0.6 * self.recent + 0.4 * (np.minimum(s, 4 * expect) if self.odd else s)
        if self.her and may:                                          # the usual leftover: a few bad moments must not raise it
            change = np.exp((0.12 if young else 0.04) * np.tanh(np.log((s + TINY) / expect)))
            # A bad fit must not become the usual one: something is out of place, or a person speaks. Unless she is in place.
            most = np.minimum(1.0, (4 * self.kept_usual + 0.02) * self.rough) if self.sure else 1.0
            self.usual = np.where(self.usual * Yp > self.noise,
                                  np.clip(self.usual * change, self.BEST, most), self.usual)
        # While the room is not well known, what is left may well be she herself: it says nothing about the noise, and the
        # learning goes on. (With a fan beside the microphone it had not seen her clearly enough in the first 3 s, took
        # her for part of the noise, and never learnt anything: the owner's box, 23 Dec 2026.)
        if not self.her and self.sure:
            self.noise = np.where(s < self.noise, 0.8 * self.noise + 0.2 * s,
                                  np.minimum(self.noise * 1.02, s)) + 1e-10
        self.P = self.P + self.DRIFT * np.minimum(self.can_be, _smooth(np.abs(self.W) ** 2) + 0.01 * self.can_be)
        if not (may and (self.her or not self.sure) and np.mean(new * new) > 1e-8):
            return
        X = np.concatenate([x[None], self.pieces[self.side][:-1]])
        power = np.abs(X) ** 2
        E = rfft(np.concatenate([np.zeros(STEP), e]))
        rest = np.maximum(_smooth(np.abs(E) ** 2), 0.5 * self.recent)
        S = (self.P * power).sum(0) + 2 * rest + TINY
        dW = irfft(self.P * np.conj(X) / S * E, axis=1)
        dW[:, STEP:] = 0
        self.W = self.W + rfft(dW, axis=1)
        self.P = np.maximum((1 - 0.5 * self.P * power / S) * self.P, 1e-7 * self.can_be)
