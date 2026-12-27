"""Puts back what the microphone cuts off her voice (docs/no-gaps-plan.md, measured on 27 Dec 2026).

The microphone stands beside the loudspeaker. At 95 % volume her voice comes up to three times as loud as the microphone
can take, and it cuts the peaks off, always in the same way: up to 0.7 of its range all is as it should be, and whatever
should be 1.2 or more comes as 0.93. No filter can explain a voice without its peaks: only 7 dB of it could be taken
away, 12 dB of the moments in between. What was left sounded like a person, and stopped her four times a minute in an
empty room.

What she should sound like is known beforehand (follow.py), beyond the microphone's limit too. So the piece that was cut
off is known, and is put back before anything else is done. A person who speaks meanwhile is heard as before, in all the
moments in between.
Only numpy is needed."""
import numpy as np
from numpy.fft import irfft, rfft

from .follow import RING, ROOM, STEP

#: What should come (of the microphone's range), and what comes. The iBall 360Meet X (72,000 samples of the owner's)...
SHOULD = np.array([0.0, 0.65, 0.75, 0.85, 0.95, 1.10, 1.35, 1.75, 50.0])
COMES = np.array([0.0, 0.65, 0.74, 0.81, 0.86, 0.90, 0.92, 0.93, 0.93])
#: ...and any other microphone: all that fits into the numbers, and nothing beyond.
PLAIN = np.array([0.0, 1.0, 50.0]), np.array([0.0, 1.0, 1.0])
MORE = 40                                       # samples (8 kHz) read before and after the step
SIZE = 3072                                     # of the FFTs: ROOM + STEP + 2 * MORE fit into it
_TURN = -2j * np.pi * np.arange(SIZE // 2 + 1) / SIZE


class Peaks:
    WAY = 60                                    # samples at 48 kHz that follow.Front needs down to 8 kHz

    def __init__(self, soft: bool = True):
        """soft: this is the microphone whose curve is above."""
        self.should, self.comes = (SHOULD, COMES) if soft else PLAIN
        self.soft = float(self.should[1])       # below this nothing is cut off
        n = np.arange(193) - 96
        self.up = 6 * 2 * 3900 / 48000 * np.sinc(2 * 3900 / 48000 * n) * np.kaiser(193, 6.0)
        self.ring = np.zeros(RING)              # what was sent, 8 kHz, not lifted
        self.lost = 0.0                         # the share of the last step's samples in which something was put back

    def feed(self, plain: np.ndarray):
        self.ring = np.concatenate([self.ring[STEP:], plain])

    def sound(self, follow, start: int, always: bool = False) -> np.ndarray | None:
        """What of her reaches the microphone (1 = its range) in the step that begins with the sample `start` of
        follow.py: 960 samples at 48 kHz. None: nothing the microphone could not take, or she isn't found yet."""
        late = follow.now
        if follow.found is not True or follow.heard_for < 50 or late < STEP + MORE + 24 or follow.still > follow.blocks:
            return None
        whole = int(np.floor(late))
        first = start - MORE - ROOM + 1 - whole - (start + STEP - RING)       # the ring ends with this step
        x = self.ring[max(0, first):first + ROOM - 1 + STEP + 2 * MORE]
        if x.size < ROOM + STEP or np.abs(x).max() * np.abs(follow.W).max() < 1e-3:
            return None
        h = irfft(follow.W, axis=1)[:, :STEP].ravel()
        y = irfft(rfft(x, SIZE) * rfft(h, SIZE) * np.exp(_TURN * (late - whole)), SIZE)[ROOM - 1:ROOM - 1 + STEP + 2 * MORE]
        y = y * follow.gain
        if np.abs(y).max() < 0.8 * self.soft and not always:
            return None
        z = np.zeros(6 * y.size)
        z[::6] = y
        return np.convolve(z, self.up)[6 * MORE + 96 + self.WAY:][:6 * STEP]

    def of(self, follow, start: int) -> np.ndarray:
        """...and what of it the microphone cuts off."""
        y = self.sound(follow, start)
        if y is None:
            self.lost = 0.0
            return np.zeros(6 * STEP)
        far = np.abs(y)
        self.lost = float(np.mean(far > self.soft))
        return np.sign(y) * (far - np.interp(far, self.should, self.comes))
