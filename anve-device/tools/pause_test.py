#!/usr/bin/env python3
"""Nothing keeps her silent (ANVE Box D339): random talks over a bad line, with the clock running fast.

The real boxvoice.BoxVoice and the real pause of main.Device, with an ANVE Box that does what its agreement says
(docs/box-cloud-agreement.md, "The newer way") and a line that keeps each message for up to three seconds. On 28 Dec 2026
the two decided at the same moment, and differently: her sound was kept back for good, while her words went on to the
screen. This cloud is worse now and then: it never answers about a pause, or it forgets one.

After every talk the person asks one more thing, and that answer has to be heard, all of it. And so has every answer that
nobody wanted to stop.

    python tools/pause_test.py [HOW MANY] [FIRST]        (--old-cloud: one that doesn't say how things stand)
"""
import asyncio
import collections
import logging
import random
import sys
import time
import types
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from anve_device.boxvoice import BoxVoice  # noqa: E402
from anve_device.main import Device  # noqa: E402

PIECE = 1920                                               # 40 ms of her voice
OLD_CLOUD = "--old-cloud" in sys.argv


class Fast(asyncio.SelectorEventLoop):
    """Its clock jumps to the next thing there is to do."""
    now = 1000.0

    def time(self):
        return self.now

    def _run_once(self):
        if not self._ready and self._scheduled:
            self.now = max(self.now, self._scheduled[0]._when)
        super()._run_once()


class Loudspeaker:
    """playback.Playback, as far as a pause needs it. Every piece of hers has a number: `heard` are those that were heard."""

    def __init__(self):
        self.q, self.last, self.at, self.heard, self.moved = b"", b"", time.monotonic(), set(), time.monotonic()

    def _run(self):
        now = time.monotonic()
        n = min(len(self.q), int((now - self.at) * 48000) // 2 * 2)
        if n > 0:
            out, self.q = self.q[:n], self.q[n:]
            self.last = (self.last + out)[-24000:]
            self.heard |= set(np.unique(np.frombuffer(out, dtype="<i2")).tolist())
            self.moved = now
        self.at = now

    def play(self, pcm):
        self._run()
        self.q += pcm

    def cut(self):
        self._run()
        rest, self.q = (self.last + self.q if self.q else b""), b""
        return rest

    def flush(self):
        self._run()
        self.q = b""

    @property
    def active(self):
        self._run()
        return bool(self.q)

    def remaining(self):
        self._run()
        return len(self.q) / 48000


class Line:
    """One direction: messages arrive in their order, each after a while of its own."""

    def __init__(self, rnd, slow, deliver):
        self.rnd, self.slow, self.deliver, self.last, self.q, self.sent = rnd, slow, deliver, 0.0, asyncio.Queue(), 0.0
        self.task = asyncio.create_task(self._run())

    def send(self, *what):
        now, at_once = time.monotonic(), self.sent and time.monotonic() - self.sent < 0.01
        self.sent = now
        if not at_once:                                     # what is sent together arrives together
            self.last = max(self.last, now + self.rnd.uniform(0.02, 0.15) + (self.rnd.uniform(0, self.slow) if self.rnd.random() < 0.15 else 0))
        self.q.put_nowait((self.last, what))

    async def _run(self):
        while True:
            at, what = await self.q.get()
            if at > time.monotonic():
                await asyncio.sleep(at - time.monotonic())
            await self.deliver(*what)


class Cloud:
    """The team's VoiceTalk with the cloud behind it: what it hears of a pause, and what it makes of it."""
    rnd = random.Random()
    now = None

    def __init__(self, cloud, identity, *, on_sound=None, on_event=None, again=None, cut=False, pause=False):
        Cloud.now = self
        self.on_sound, self.on_event = on_sound, on_event
        self.ready, self.ended, self._done = asyncio.Event(), None, asyncio.Event()
        self.answers, self.hers, self.pause, self.went_on, self.turns = 0, None, None, 0, collections.deque()
        self.over, self.stopped = {}, set()                 # what was still to be heard at each pause, and what somebody stopped
        self.slow, self.why = self.rnd.choice((0.3, 1.5, 3.0)), []

    async def run(self):
        self.down, self.up = Line(self.rnd, self.slow, self._arrives), Line(self.rnd, self.slow, self._told)
        self.down.send("event", {"type": "ready", "limit": 600, "ends": "cloud", "cut": 1, "pause": 1})
        await self._done.wait()
        self.ended = {"type": "ended", "reason": "hung_up", "text": "", "seconds": 3}
        for one in (self.down, self.up):
            one.task.cancel()
        return self.ended

    async def _arrives(self, kind, what):
        if kind == "event" and what["type"] == "ready":
            self.ready.set()
        await (self.on_sound if kind == "sound" else self.on_event)(what)

    async def send_sound(self, piece):
        return self.ended is None

    async def tell(self, message):
        if self.ended is not None:
            return False
        self.up.send(message)
        return True

    async def end(self):
        self._done.set()

    # ---------- the live AI ----------

    async def answer(self, seconds, asked="aur batao"):
        """They ask, she answers: the pieces come up to three times as fast as she speaks. What they asked comes in writing
        before that, as a rule: now and then only when she speaks already, and sometimes never."""
        self.answers += 1
        self.hers = mine = self.answers
        pace, pieces = self.rnd.uniform(1.0, 3.0), int(seconds * 25)
        written = 0 if self.rnd.random() < 0.7 else self.rnd.randint(1, 60)
        for k in range(pieces):
            if k == written:
                self.down.send("event", {"type": "heard", "text": asked})
            if self.hers != mine:
                return mine, pieces
            self.down.send("sound", (np.ones(PIECE // 2, dtype="<i2") * (mine * 1000 + k)).tobytes())
            await asyncio.sleep(0.04 / pace)
        if self.hers == mine:
            self.hers = None
            self.down.send("event", {"type": "turn"})
        return mine, pieces

    async def _stops(self, number):
        """Words for her: the live AI hears them, stops, and answers them."""
        speaking, mine = self.hers is not None, self.hers or self.answers
        self.stopped |= {mine, *self.over.get(number, ())}
        self.down.send("event", {"type": "cut", "id": number, "real": True, "rest": speaking})
        await asyncio.sleep(self.rnd.uniform(0.1, 0.8))
        if self.hers == mine and speaking:
            self.hers = None
            self.down.send("event", {"type": "interrupted"})
        await asyncio.sleep(self.rnd.uniform(0.3, 1.2))
        self.turns.append("theirs")

    # ---------- what the box says of a pause ----------

    async def _told(self, m):
        if m.get("type") != "cut":
            return
        n = m["id"]
        if m.get("paused"):
            self.pause = n
            asyncio.create_task(self._reads(n))
        elif "resumed" in m:
            self.pause = None if self.pause == n else self.pause
        elif m.get("nobody"):
            self.why.append(f"{n} nobody")
            self.turns.append("rest")
        elif m.get("real") is True and n == self.went_on and not m.get("called"):
            self.why.append(f"{n} crossed")
            self.stopped |= self.over.get(n, set())         # wanted again, unless they have asked something new by then
            if not OLD_CLOUD:
                self.down.send("event", {"type": "cut", "id": n, "real": True, "rest": self.hers is not None})
        elif m.get("real") is True and self.pause != "lost":
            self.why.append(f"{n} the box is certain")
            self.pause = None
            asyncio.create_task(self._stops(n))

    async def _reads(self, n):
        kind = self.rnd.random()
        await asyncio.sleep(self.rnd.uniform(0.3, 1.2) if kind < 0.8 else self.rnd.uniform(2.0, 4.5))
        if self.pause != n:
            return
        if kind > 0.96:
            self.why.append(f"{n} lost")
            self.pause = "lost"                             # whatever goes wrong: this pause is never spoken of again
            self.stopped |= self.over.get(n, set())         # ...and the box can only guess
        elif self.rnd.random() < 0.6:
            self.why.append(f"{n} goes on")
            self.pause, self.went_on = None, n
            self.down.send("event", {"type": "cut", "id": n, "real": False, "why": self.rnd.choice(("nobody", "agreed", "others"))})
        else:
            self.why.append(f"{n} for her")
            self.pause = None
            await self._stops(n)


def device():
    """main.Device without a sound card, a light or a listener."""
    d = object.__new__(Device)
    nothing = lambda *a, **k: None                          # noqa: E731
    d.playback = Loudspeaker()
    d.srv, d.cfg = {"s": "idle", "cloud": 0, "rec": 0}, {"audio": {"speaker_volume": 0.8}}
    d.trail = types.SimpleNamespace(on=False, note=nothing, clip=nothing)
    d.offers = types.SimpleNamespace(person_starts=lambda: False, anve_said=nothing, idle=nothing)
    d.segmenter = types.SimpleNamespace(reset=nothing)
    d.turn = types.SimpleNamespace(start=nothing, stats={"held": 0, "dropped": 0, "waited": 0, "began": ""})
    d.stats, d.heard_by, d.unsure, d.held, d.mistakes, d.room_talk = collections.Counter(), {}, {}, [], [], []
    d.app = d.screen = d.cutin = d.media = d.pool = d.cut = d.left = d.given_up = d.send_from = d._think_task = d.alike = None
    d.talking = d.muted = d.ptt = d.recording = d.meeting = d.streaming = d.thinking = d.tool_pending = d.holding = False
    d.anve_asked = d.has_spoken = d.job_running = d.heard_offered = d.heard_asked = d.heard_talking = False
    d.reply_until = d.alarm_until = d.deaf_until = d.wary_until = d.company_until = d.drop_reply_until = d.wake_t = d.hold_t = 0.0
    d.voice_db, d.voiced, d.index, d.answers, d.heard, d.her_text, d.skill_done_for = 0.0, 0, 0, 0, "", "", ""
    d.fillers, d.last_filler = None, 0.0

    async def no_sound():
        return None
    d._think_aloud = no_sound
    d.look, d._soft, d._spoken, d._log_talk, d._understand = nothing, lambda pcm: pcm, lambda words: d.speech, nothing, lambda words: False
    return d


async def talk(rnd):
    """One talk. Returns what went wrong, or "", and some numbers."""
    Cloud.rnd = rnd
    d = device()
    d.client = bv = BoxVoice("https://box.example", None, on_json=d.on_json, on_audio=d.on_audio, talk_factory=Cloud)
    done, silent = [False], [0.0]

    async def room():
        """Somebody speaks over her now and then: to her, or not."""
        while not done[0]:
            await asyncio.sleep(rnd.uniform(0.3, 4.0))
            if done[0] or not d._may_cut_in() or d.cut or d.left:
                continue
            d.speech = rnd.random() < 0.7
            until = time.monotonic() + (rnd.uniform(0.2, 7.0) if d.speech else 0.0)
            why = rnd.choice(("speech", "the same voice", "", "", "somebody else, and it was for her"))
            cloud.over[bv._cut_n + 1] = {k // 1000 for k in np.unique(np.frombuffer(d.playback.q, dtype="<i2")).tolist()}
            await d._pause(rnd.uniform(0.2, 1.0), b"\x07\x00" * 8000, why)
            while time.monotonic() < until and not done[0]:
                d.voiced += 1
                await asyncio.sleep(0.04)

    async def ticker():
        while True:
            await asyncio.sleep(0.2)
            if hasattr(d, "_undecided"):
                await d._undecided()
            if bv._drop_sound:
                silent[0] = max(silent[0], time.monotonic() - getattr(bv, "_kept_at", time.monotonic()))

    await bv.send({"type": "wake"})
    await Cloud.now.ready.wait()
    await asyncio.sleep(0.5)
    cloud, running = Cloud.now, [asyncio.create_task(room()), asyncio.create_task(ticker())]
    whole = {}
    for _ in range(rnd.randint(1, 4)):
        n, pieces = await cloud.answer(rnd.uniform(1.0, 9.0))
        whole[n] = pieces
        while True:                                         # until she has said it, and what came of the pauses
            await asyncio.sleep(rnd.uniform(0.5, 3.0))
            if cloud.turns:
                cloud.turns.clear()
                n, pieces = await cloud.answer(rnd.uniform(0.5, 6.0), "ruko, kuch aur batao")
                whole[n] = pieces
            elif not d.playback.active and not isinstance(cloud.pause, int) and not d.cut and not d.left:
                break
    done[0] = True
    await asyncio.sleep(rnd.uniform(4.5, 9.0))              # the line is empty, the room is quiet
    while cloud.turns:
        cloud.turns.clear()
        await cloud.answer(1.0)
        await asyncio.sleep(3.0)
    asked = time.monotonic()
    last, pieces = await cloud.answer(4.0, "kal ka mausam kaisa rahega")
    await asyncio.sleep(12.0)
    d.playback._run()
    missing = [k for k in range(pieces) if last * 1000 + k not in d.playback.heard]
    lost = [n for n, all_of_it in whole.items() if n not in cloud.stopped and any(n * 1000 + k not in d.playback.heard for k in range(all_of_it))]
    for task in running:
        task.cancel()
    await bv._hang_up()
    await asyncio.sleep(0.1)
    wrong = f"{len(missing)} of {pieces} pieces of her last answer were never heard" if missing else \
        f"answer {lost} was cut, and nobody had wanted anything" if lost else ""
    return wrong, cloud.why, len(whole), len(lost), d.stats["cut_ins"], time.monotonic() - asked


async def main(how_many, first):
    async def at_once(what, *a):
        return what(*a)
    asyncio.to_thread = at_once
    bad, answers, lost, pauses, crossed = [], 0, 0, 0, 0
    for seed in range(first, first + how_many):
        try:
            wrong, why, n, cut_short, paused, _ = await talk(random.Random(seed))
        except Exception as error:                          # noqa: BLE001
            logging.exception("talk %d", seed)
            wrong, why, n, cut_short, paused = f"{type(error).__name__}: {error}", [], 0, 0, 0
        answers, lost, pauses, crossed = answers + n, lost + cut_short, pauses + paused, crossed + sum("crossed" in one for one in why)
        if wrong:
            bad.append(seed)
            if len(bad) <= 8:
                print(f"  WRONG talk {seed}: {wrong} ({'; '.join(why)})")
    print(f"{how_many} talks, {answers} answers, {pauses} pauses, the two crossed {crossed} times; "
          f"{lost} answers nobody had wanted to stop were not heard to their end")
    print(f"{'ALL OK' if not bad else str(len(bad)) + ' WRONG'}")
    return 1 if bad else 0


if __name__ == "__main__":
    numbers = [int(a) for a in sys.argv[1:] if a.isdigit()]
    logging.basicConfig(level=logging.ERROR, format="%(message)s")
    loop = Fast()
    time.monotonic = loop.time
    asyncio.set_event_loop(loop)
    raise SystemExit(loop.run_until_complete(main(numbers[0] if numbers else 120, numbers[1] if len(numbers) > 1 else 1)))
