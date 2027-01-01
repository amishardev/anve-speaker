#!/usr/bin/env python3
"""meetings.MeetingRecorder with a stand-in for the team's MeetingRecording: no network,
no identity, no microphone. Checks the cutting (by sample count, no gap, no overlap), the
order pieces reach the card in, marks, the command clip, stopping and the leftovers.

    python tools/meeting_test.py
"""
import asyncio
import io
import sys
import tempfile
import wave
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from anve_device import meetings  # noqa: E402

FRAME_N = 640                                              # samples in 40 ms


class FakeRecording:
    made = []

    def __init__(self, cloud, identity, folder, *, meeting=None, on_event=None):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.meeting, self.on_event = meeting, on_event
        self.started = asyncio.Event()
        self.pieces, self.marks, self.commands, self.stopped = [], [], [], False
        self._done = asyncio.Event()
        FakeRecording.made.append(self)

    online = True

    def put_piece(self, seq, start_ms, duration_ms, sound, format="wav", held=False, at=None):
        self.pieces.append((seq, start_ms, duration_ms, format, sound))

    def wake(self):
        pass

    def release(self, later_ms):
        return 0

    def mark(self, at_ms):
        self.marks.append(at_ms)

    async def command(self, at_ms, clip, format="wav"):
        self.commands.append((at_ms, clip))
        return "mark"

    def stop(self):
        self.stopped = True
        self._done.set()

    async def run(self):
        self.started.set()
        await self._done.wait()
        return {"type": "ended", "reason": "stopped", "text": ""}


def frame(i: int) -> bytes:
    """A frame whose every sample says which frame it is, so order and gaps show."""
    return (i % 30000).to_bytes(2, "little", signed=True) * FRAME_N


def slow_wav(pcm: bytes, want: str):
    """An encoder that is slower for the first piece: order must still hold."""
    import time
    time.sleep(0.15 if pcm[:2] == b"\x00\x00" else 0.01)
    return "wav", meetings.wav_bytes(pcm)


async def heard(story, *, left=None, late=0.0, piece_s=600.0) -> list:
    """[(start ms, duration ms)] of the pieces after this story: ("sound", seconds), ("busy", seconds): the program is late and then
    gets all of it at once, ("away", seconds): the microphone gives nothing."""
    clock = [1000.0]
    rec = meetings.MeetingRecorder("https://cloud.example", None, left.folder if left else Path(tempfile.mkdtemp()), meeting="m0", piece_s=piece_s,
                                   recording_factory=FakeRecording, encoder=lambda pcm, want: ("wav", pcm), left=left, tick=lambda: clock[0])
    clock[0] += late
    i = 0
    for what, seconds in story:
        if what == "away":
            clock[0] += seconds
            continue
        for k in range(round(seconds / 0.04)):
            clock[0] += seconds if what == "busy" and k == 0 else 0.0 if what == "busy" else 0.04 * (1 + (seconds > 1000) * 0.0003)
            rec.feed(frame(i))
            i += 1
            if i % 2000 == 0:
                await asyncio.sleep(0)
    await rec.stop()
    return [(p[1], p[2]) for p in rec.rec.pieces]


async def main():
    bad = []

    def check(name, ok):
        print(("ok    " if ok else "WRONG ") + name)
        if not ok:
            bad.append(name)

    root = Path(tempfile.mkdtemp())
    # pieces of 2 s (50 frames) so the test is quick; 5.3 pieces' worth of sound
    rec = meetings.MeetingRecorder("https://cloud.example", None, root, meeting="m1", piece_s=2.0,
                                   recording_factory=FakeRecording, encoder=slow_wav)
    fake = FakeRecording.made[-1]
    run = asyncio.create_task(rec.run())
    n = 265
    for i in range(n):
        rec.feed(frame(i))
        if i == 120:
            at = rec.mark()
            check("a mark is where the microphone's samples say (4.84 s)", at == 121 * 40)
        if i % 25 == 0:
            await asyncio.sleep(0)
    cmd = asyncio.create_task(rec.command(200 * FRAME_N))  # the wake word ended at frame 200
    await asyncio.sleep(0.05)
    for i in range(n, n + 80):                             # the 3 s after it arrive
        rec.feed(frame(i))
    check("the wake word during a meeting -> the cloud's answer", await cmd == "mark")
    at_ms, clip = fake.commands[0]
    with wave.open(io.BytesIO(clip)) as w:
        pcm = w.readframes(w.getnframes())
    first = int.from_bytes(pcm[:2], "little", signed=True)
    check("the command clip is the 3 s from the wake word (frames 200..274), a copy",
          at_ms == 8000 and first == 200 and len(pcm) == 75 * FRAME_N * 2)
    await rec.stop()
    rec.feed(frame(999))                                   # after stop: not taken
    ended = await run
    seqs = [p[0] for p in fake.pieces]
    check("pieces reach the card in order though the first was slowest to encode", seqs == list(range(len(seqs))))
    check("every piece but the last is exactly 2 s", all(p[2] == 2000 for p in fake.pieces[:-1]))
    starts_ok = all(fake.pieces[k][1] == sum(p[2] for p in fake.pieces[:k]) for k in range(len(fake.pieces)))
    check("no gap and no overlap: each start is the sum of what came before", starts_ok)
    total = sum(p[2] for p in fake.pieces)
    check("all the sound fed is in the pieces, and nothing after stop()", total == (n + 80) * 40)
    all_pcm = b""
    for p in fake.pieces:
        with wave.open(io.BytesIO(p[4])) as w:
            all_pcm += w.readframes(w.getnframes())
    ids = [int.from_bytes(all_pcm[i:i + 2], "little", signed=True) for i in range(0, len(all_pcm), FRAME_N * 2)]
    check("the samples are the ones fed, in order", ids == list(range(n + 80)))
    check("stop() tells the team's class, and run() returns the cloud's end", fake.stopped and ended["reason"] == "stopped")
    check("the meeting id from the voice talk is passed on", fake.meeting == "m1")

    # the microphone was away for a while: what follows stands at its right time (found on the real box, 1 Jan 2027)
    near = lambda a, b: abs(a - b) <= 60                   # noqa: E731
    got = await heard([("sound", 10), ("busy", 3), ("sound", 10)])
    check("a program that was busy for 3 s and then gets everything at once: one piece, no hole", got == [(0, 23000)])
    got = await heard([("sound", 10), ("away", 7), ("sound", 10)])
    check(f"the microphone gave nothing for 7 s: a piece ends there, the next begins 7 s later ({got})",
          len(got) == 2 and got[0] == (0, 10000) and near(got[1][0], 17000) and got[1][1] == 10000)
    got = await heard([("sound", 10), ("away", 1.5), ("sound", 1), ("away", 1.5), ("sound", 1), ("away", 1.5), ("sound", 10)])
    check(f"three short breaks in a row: the end is where the clock says ({got})", near(sum(got[-1]), 26500) and sum(d for _, d in got) == 22000)
    got = await heard([("sound", 20), ("away", 300), ("sound", 20)], piece_s=10)
    check("five minutes without a microphone, pieces on both sides", [d for _, d in got if d] == [10000] * 4 and near(got[2][0], 320000))
    got = await heard([("sound", 3600)], piece_s=3601)
    check("a clock that runs a little faster for an hour is no hole", got == [(0, 3600000)])
    old = Path(tempfile.mkdtemp())
    got = await heard([("sound", 10)], left=meetings.Left(old, "open", 0.0, 60000, 3), late=4.0)
    check(f"after a start the microphone is up 4 s later than the program ({got})", len(got) == 1 and near(got[0][0], 64000))

    # Ogg Opus through ffmpeg, if this computer has it (the Pi does)
    import shutil
    if shutil.which("ffmpeg"):
        import math, struct
        tone = b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * 440 * i / 16000))) for i in range(16000 * 5))
        fmt, sound = meetings.encode(tone, "ogg")
        check("ffmpeg makes Ogg Opus, much smaller than WAV", fmt == "ogg" and sound[:4] == b"OggS" and len(sound) < len(tone) / 4)
    else:
        print("skip  ffmpeg is not on this computer: Ogg Opus is checked on the Pi")

    # leftovers after a power cut
    root2 = Path(tempfile.mkdtemp())
    (root2 / "old").mkdir()
    (root2 / "old" / "piece-00000.wav").write_bytes(b"x")
    (root2 / "empty").mkdir()
    (root2 / "old" / "stop").write_bytes(b"")
    found = meetings.look(root2)
    check("a folder with sound left is found, an empty one is removed", [f.state for f in found] == ["stopped"] and not (root2 / "empty").exists())
    await meetings.finish("https://cloud.example", None, found[0], recording_factory=FakeRecording)
    check("... and is handed back and told to stop", FakeRecording.made[-1].stopped)
    ok, free, need = meetings.room_for(root2, "ogg")
    check("room on the card is measured in MB", isinstance(free, int) and need > 40)

    # An order in the same breath as the wake word, and time for someone who waits for the
    # tick (14 Dec 2026: a meeting on the owner's speaker could not be stopped by voice).
    called = meetings.called
    check("in a meeting: no wake word, no order", not called({"wake": False, "model": 0.2}, 0.9))
    check("a wake is a call", called({"wake": True, "model": 0.1}, 0.9) and called({"wake": True}, None))
    check('"Hey, stop recording": the stop word is the order, so the model\'s verdict stands',
          called({"wake": False, "barge": True, "model": 1.0}, 0.9))
    check("while the model only watches, its verdict calls nobody", not called({"wake": False, "model": 1.0}, None))
    check("under its limit, or with no model, the other rules alone decide",
          not called({"wake": False, "model": 0.89}, 0.9) and not called({"wake": False}, 0.9))

    rec2 = meetings.MeetingRecorder("https://cloud.example", None, Path(tempfile.mkdtemp()), meeting="m2", piece_s=60.0,
                                    recording_factory=FakeRecording, encoder=slow_wav)
    fake2 = FakeRecording.made[-1]
    run2 = asyncio.create_task(rec2.run())
    for i in range(300):                                   # 12 s of the room; the last 10 s are kept
        rec2.feed(frame(i))

    def clip_of(command) -> tuple[int, int, int]:
        at_ms, clip = command
        with wave.open(io.BytesIO(clip)) as w:
            pcm = w.readframes(w.getnframes())
        return at_ms, int.from_bytes(pcm[:2], "little", signed=True), len(pcm) // (FRAME_N * 2)

    await rec2.command(100 * FRAME_N, 250 * FRAME_N)      # the clip began at 4 s; 3 s after the tick is 10 s
    check("an order from the start of the wake word's clip until 3 s after the tick (frames 100..249)",
          clip_of(fake2.commands[-1]) == (4000, 100, 150))
    await rec2.command(60 * FRAME_N, 400 * FRAME_N)
    check("... but never more than 9 s (frames 60..284)", clip_of(fake2.commands[-1]) == (2400, 60, 225))
    await rec2.command(200 * FRAME_N)
    check("with no later end, the 3 s after the wake word, as before (frames 200..274)",
          clip_of(fake2.commands[-1]) == (8000, 200, 75))
    await rec2.command(200 * FRAME_N, 210 * FRAME_N)
    check("an end sooner than 3 s still gives the 3 s", clip_of(fake2.commands[-1]) == (8000, 200, 75))

    # the room is told once: on 31 Dec 2026 a line that broke for 2 s had it said again in the middle of a meeting
    from anve_device.main import Device
    said = []
    dev = SimpleNamespace(meeting=rec2, _play_line=said.append)
    dev._meeting_tell = lambda rec, after=0.0: Device._meeting_tell(dev, rec, after)
    for _ in range(3):
        await Device._on_meeting_event(dev, {"type": "started", "limit": 10800})
    check("a meeting whose line comes back isn't announced again", said == ["meeting_on"])
    dev.meeting = meetings.MeetingRecorder("https://cloud.example", None, Path(tempfile.mkdtemp()), meeting="m3",
                                           recording_factory=FakeRecording)
    await Device._on_meeting_event(dev, {"type": "started", "limit": 10800})
    check("the next meeting is announced", said == ["meeting_on"] * 2)
    dev.meeting = meetings.MeetingRecorder("https://cloud.example", None, Path(tempfile.mkdtemp()), meeting="m4",
                                           recording_factory=FakeRecording)
    await Device._meeting_tell(dev, dev.meeting, 0.05)
    check("without the cloud the room is told all the same, after a moment", said == ["meeting_on"] * 3)
    await rec2.stop()
    await run2
    print("ALL OK" if not bad else f"{len(bad)} WRONG")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
