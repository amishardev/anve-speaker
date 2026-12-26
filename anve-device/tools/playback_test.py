#!/usr/bin/env python3
"""Her voice on its way to the speaker: whole, with no silence put into it. No sound card: what would be played
goes into a file.

    python tools/playback_test.py

On 26 Dec 2026 the speaker's own sound was recorded for eleven minutes, and had two holes of 0.12 s in the middle
of a word, each two or three seconds after she had gone on from a stop for nothing. What was left of her answer is
one long piece then. The next one came more than a second after that piece was WRITTEN, which was taken for a
speaker that had been quiet, and got the silence such a speaker wakes up on.
"""
import asyncio
import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from anve_device.playback import Playback  # noqa: E402

ok = total = 0
RATE = Playback.RATE
LEAD = int(RATE * 0.12)                       # the silence a speaker wakes up on


def check(name, cond, detail=""):
    global ok, total
    total += 1
    ok += bool(cond)
    print(("  ok   " if cond else "  FAIL ") + name + (f"   [{detail}]" if detail and not cond else ""))


class Filed(Playback):
    """Writes into a file for each stream, in place of pw-play."""

    def __init__(self, folder):
        super().__init__("nowhere")
        self.folder, self.files = Path(folder), []

    async def _spawn(self):
        self.files.append(self.folder / f"{len(self.files)}.raw")
        self._proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import shutil,sys; shutil.copyfileobj(sys.stdin.buffer, open(sys.argv[1], 'wb', 0), 960)",
            str(self.files[-1]), stdin=asyncio.subprocess.PIPE)

    async def heard(self, k=-1):
        """What went into a stream so far."""
        await asyncio.sleep(0.4)
        return np.frombuffer(self.files[k].read_bytes(), "<i2")


def sound(seconds, first=0):
    """Counts up, never nought: a gap, a loss or a repeat shows."""
    return ((np.arange(int(seconds * RATE)) + first) % 30000 + 1).astype("<i2")


def pieces(x, ms=40):
    n = int(RATE * ms / 1000)
    return [x[k:k + n].tobytes() for k in range(0, len(x), n)]


def whole(got, x):
    """The lead first, then exactly what was given."""
    return len(got) == LEAD + len(x) and not got[:LEAD].any() and np.array_equal(got[LEAD:], x)


def told(got, x):
    quiet = np.flatnonzero(got[LEAD:] == 0)
    return f"{len(got)} of {LEAD + len(x)}; {len(quiet)} silent, the first at {(quiet[0] if len(quiet) else -1) / RATE:.2f} s"


async def main():
    with tempfile.TemporaryDirectory() as folder:
        p = Filed(folder)
        p.start()
        x = sound(1.2)
        for one in pieces(x):
            p.play(one)
        await asyncio.sleep(1.6)
        got = await p.heard()
        check("an answer in small pieces: a moment of silence first, then all of it", whole(got, x), told(got, x))

        p.flush()                              # she was stopped for nothing, and goes on after 1.2 s
        await asyncio.sleep(1.2)
        x = sound(2.4)
        p.play(x[:int(1.8 * RATE)].tobytes())  # what was left, in one piece
        for one in pieces(x[int(1.8 * RATE):]):
            p.play(one)                        # what the cloud sent meanwhile
        await asyncio.sleep(2.7)
        got = await p.heard()
        check("going on after a stop for nothing: no hole where what was left ends", whole(got, x), told(got, x))

        await asyncio.sleep(1.5)
        before, y = len(got), sound(0.4)
        for one in pieces(y):
            p.play(one)
        await asyncio.sleep(0.6)
        got = (await p.heard())[before:]
        check("a speaker that has been quiet for a while still gets its moment of silence", whole(got, y), told(got, y))
        await p.close()
        await asyncio.sleep(0.2)
    print(f"{ok} of {total} passed")
    return 0 if ok == total else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
