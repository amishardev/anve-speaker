#!/usr/bin/env python3
"""Tries to lose a meeting (ANVE Box, docs/meetings-and-voices-plan.md, step 1): the program is killed in the middle of a
word, again and again, as when the power goes; the card is full; nobody knows the time after a start without internet.
Every 40 ms of sound carry their own number, so that afterwards it shows what is there, what is missing and what is twice.

    python tools/meeting_break_test.py [RUNS]
"""
import asyncio
import io
import os
import random
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from anve_device import meetings  # noqa: E402
from anvebox_agent.cloud.meeting import MeetingRecording  # noqa: E402

FRAME_N = 640                                              # samples in 40 ms
PIECE_S, SAVE_S = 2.0, 0.4                                 # a tenth of the real ones, and quicker
BAD = []


def check(name, ok, more=""):
    print(("ok    " if ok else "WRONG ") + name + (f"   {more}" if more and not ok else ""), flush=True)
    if not ok:
        BAD.append(name)


class Dry(MeetingRecording):
    """The team's class with everything it does on the card, and no network."""

    async def run(self):
        self._loop = asyncio.get_running_loop()
        while not self._stopping:
            await asyncio.sleep(0.01)
        return {"type": "ended", "reason": "stopped", "text": ""}


def frame(i: int) -> bytes:
    return (i % 30000).to_bytes(2, "little", signed=True) * FRAME_N


def wav(pcm: bytes, want: str):
    return "wav", meetings.wav_bytes(pcm)


def recorder(root, left=None, save_s=SAVE_S):
    return meetings.MeetingRecorder("https://cloud.example", SimpleNamespace(device_id="X"), root, meeting="m" * 32, piece_s=PIECE_S,
                                    recording_factory=Dry, encoder=wav, left=left, save_s=save_s)


def heard(folder: Path) -> list:
    """(where in the meeting in ms, which frame) of everything the pieces on the card hold."""
    found = []
    for h in sorted([*Dry("https://cloud.example", SimpleNamespace(device_id="X"), folder)._waiting()], key=lambda h: h["start_ms"]):
        with wave.open(io.BytesIO((folder / f"piece-{h['seq']:05d}.wav").read_bytes())) as w:
            pcm = w.readframes(w.getnframes())
        assert abs(len(pcm) // 32 - h["duration_ms"]) <= 1, "the header says how long it is"
        found += [(h["start_ms"] + k * 40, int.from_bytes(pcm[i:i + 2], "little", signed=True))
                  for k, i in enumerate(range(0, len(pcm), FRAME_N * 2))]
    return found


async def child(root: str, first: int):
    """Records from frame `first` on, ten times faster than life, until it is killed; says how far it is."""
    there = meetings.look(root)
    left = there[-1] if there else None
    rec = recorder(Path(root), left)
    if left:
        rec.after_a_break(time.time())
    run = asyncio.create_task(rec.run())
    i, began = first, time.monotonic()
    while not run.done():
        while i - first < (time.monotonic() - began) * 250:    # 250 frames a second are 10 s of sound
            rec.feed(frame(i))
            print(i, flush=True)
            i += 1
        await asyncio.sleep(0.004)


def killed(root: Path, first: int, after: float) -> int:
    p = subprocess.Popen([sys.executable, __file__, "--child", str(root), str(first)], stdout=subprocess.PIPE, text=True)
    last, began = first - 1, None
    for line in p.stdout:
        last = int(line)
        began = began or time.monotonic()
        if time.monotonic() - began > after:
            p.kill()                                       # no goodbye, as when the power goes
            break
    for line in p.stdout:
        if line.strip().isdigit():
            last = int(line)
    p.wait()
    return last


async def power_cuts(runs: int):
    worst, lost_twice, wrong = 0, 0, 0
    for seed in range(runs):
        dice, root = random.Random(seed), Path(tempfile.mkdtemp())
        fed, cuts = -1, []
        for _ in range(3):
            fed = killed(root, fed + 1, dice.uniform(0.05, 0.9))
            cuts.append(fed)
        left = meetings.look(root)[-1]
        rec = recorder(root, left)
        rec.after_a_break(time.time())
        run = asyncio.create_task(rec.run())
        await rec.stop()
        await run
        got = heard(left.folder)
        ids = [f for _, f in got]
        if ids != sorted(set(ids)):
            lost_twice += 1
        if [w for w, _ in got] != sorted(w for w, _ in got):
            wrong += 1
        there = set(ids)
        for cut in cuts:
            gone = 0
            while cut - gone not in there and gone < 1000:
                gone += 1
            worst = max(worst, gone)
        missing = [i for i in range(cuts[-1]) if i not in there and not any(c - 200 < i <= c for c in cuts)]
        if missing:
            wrong += 1
            print("      run", seed, "misses", missing[:5], "cuts", cuts)
    # what is saved lies at most SAVE_S behind, and the child feeds ten times faster than life: one save more may be on its way
    check(f"{runs} recordings killed three times each: nothing twice, nothing out of order", not lost_twice and not wrong)
    check("at most the last moments before each cut are missing", worst * 0.04 <= SAVE_S * 3, f"{worst * 0.04:.2f} s")
    print(f"      the most that was lost before a cut: {worst * 0.04:.2f} s, with a save every {SAVE_S} s (in the speaker: every {meetings.SAVE_S:.0f} s)")


async def unsure():
    """A start without internet: nobody knows how long the power was away."""
    root = Path(tempfile.mkdtemp())
    rec = recorder(root)
    run = asyncio.create_task(rec.run())
    for i in range(130):                                   # 5.2 s: two pieces and a bit
        rec.feed(frame(i))
    await rec.rest()
    run.cancel()
    left = meetings.look(root)[-1]
    check("what was being recorded is found with its end", left.state == "open" and left.end_ms == 5200 and left.seq == 3, str(left))
    meetings.CLOCK = root / "no such clock"
    check("without a right clock it isn't known whether it goes on", meetings.goes_on(left, True) is None)
    again = recorder(root, left)
    again.wait_for_the_time()
    run = asyncio.create_task(again.run())
    for i in range(200, 330):
        again.feed(frame(i))
    await asyncio.sleep(0.3)
    held = sorted(p.name for p in left.folder.glob("held-*.json"))
    check("what comes meanwhile is held back", len(held) == 2 and len(again.rec._waiting()) == 3, str(held))
    check("three minutes later by the cloud's clock: it goes on", again.after_a_break(left.last_at + 180 + (time.monotonic() - again._began)))
    for i in range(330, 360):
        again.feed(frame(i))
    await again.stop()
    await run
    got = dict((f, w) for w, f in heard(left.folder))
    check("the sound after the break lies three minutes later", abs(got[200] - 185_200) < 60 and got[359] - got[200] == 159 * 40, str(got.get(200)))
    check("nothing is missing on either side of it", set(got) == {*range(130), *range(200, 360)})

    root = Path(tempfile.mkdtemp())
    rec = recorder(root)
    run = asyncio.create_task(rec.run())
    for i in range(130):
        rec.feed(frame(i))
    await rec.rest()
    run.cancel()
    left = meetings.look(root)[-1]
    again = recorder(root, left)
    again.wait_for_the_time()
    run = asyncio.create_task(again.run())
    for i in range(200, 330):
        again.feed(frame(i))
    await asyncio.sleep(0.3)
    check("a break of eleven minutes: it doesn't go on", not again.after_a_break(left.last_at + 660 + (time.monotonic() - again._began)))
    await again.end_before_the_break()
    await run
    check("... and what was recorded since is forgotten (it may be another room)", {f for _, f in heard(left.folder)} == set(range(130)))
    meetings.CLOCK = root                                  # the clock is right
    os.utime(left.folder / "piece-00002.wav", (time.time() - 700,) * 2)
    for p in left.folder.glob("piece-*.wav"):
        os.utime(p, (time.time() - 700,) * 2)
    (left.folder / "stop").unlink()
    check("with a right clock a long break is known at once", meetings.goes_on(meetings.look_at(left.folder), True) is False)
    for p in left.folder.glob("piece-*.wav"):
        os.utime(p, (time.time() - 60,) * 2)
    check("... and a short one, too", meetings.goes_on(meetings.look_at(left.folder), True) is True)
    check("only the newest meeting goes on", meetings.goes_on(meetings.look_at(left.folder), False) is False)


async def full_card():
    """No room on the card for a while: nothing is lost by that."""
    root = Path(tempfile.mkdtemp())
    rec = recorder(root)
    run = asyncio.create_task(rec.run())
    real, full = rec.rec.put_piece, True

    def put(*a, **k):
        if full:
            raise OSError(28, "No space left on device")
        return real(*a, **k)

    rec.rec.put_piece = put
    for i in range(250):                                   # five pieces
        rec.feed(frame(i))
        if i % 10 == 0:
            await asyncio.sleep(0.01)
    await asyncio.sleep(0.2)
    check("while the card is full the pieces wait in memory", len(rec._unwritten) == 5, str(len(rec._unwritten)))
    full = False
    for i in range(250, 300):
        rec.feed(frame(i))
    await rec.stop()
    await run
    check("once it has room every one is on it", [f for _, f in heard(rec.folder)] == list(range(300)))


async def three_hours():
    rec = recorder(Path(tempfile.mkdtemp()))
    rec._base_ms = meetings.LONGEST_S * 1000 - 200
    for i in range(20):
        rec.feed(frame(i))
    check("after three hours no more is taken, and the speaker can see it", rec.full and rec.samples == 5 * FRAME_N)


async def main(runs: int):
    await unsure()
    await full_card()
    await three_hours()
    await power_cuts(runs)
    print("ALL OK" if not BAD else f"{len(BAD)} WRONG")
    return 1 if BAD else 0


if __name__ == "__main__":
    if "--child" in sys.argv:
        asyncio.run(child(sys.argv[2], int(sys.argv[3])))
    else:
        sys.exit(asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 12)))
