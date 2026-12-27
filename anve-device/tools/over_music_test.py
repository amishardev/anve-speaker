#!/usr/bin/env python3
"""Somebody speaks over the speaker's own music (main.Device._over_music). People who talk to each other leave the song
alone; her name turns it down and opens a talk; "Hey ANVE, ruko" stops it. No sound, no recogniser, no cloud: stand-ins.

    .venv/bin/python tools/over_music_test.py
"""
import asyncio
import base64
import logging
import sys
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from anve_device.cutin import STEP, Listener, Sentence  # noqa: E402
from anve_device.main import Device, updated_at_night  # noqa: E402
from anve_device.wake import Spotter  # noqa: E402

ok = total = 0


def check(name, cond, detail=""):
    global ok, total
    total += 1
    ok += bool(cond)
    print(("  ok   " if cond else "  FAIL ") + name + (f"   [{detail}]" if detail and not cond else ""))


class Media:
    def __init__(self):
        self.playing, self.ducked, self.did = True, False, []
        self.tube = self.episode = None

    async def duck(self):
        self.ducked = "tube"
        self.did.append("down")

    async def unduck(self):
        self.ducked = False
        self.did.append("up")

    async def pause(self):
        self.playing = False
        self.did.append("pause")


def speaker(look=None, whole=None, stop="", takes=0.0):
    """A speaker that plays a song. look, whole: what the recogniser finds in a piece, and in a whole sentence;
    stop: the stop word it reads after her name; takes: how long a look takes it."""
    sent, read = [], []
    nothing = {"stop": "", "wake": False, "end_s": 0.0, "how": "words", "text": "x", "score": 0.5, "model": 0.0, "ms": 1}

    async def send(obj):
        sent.append(obj)
        return True

    async def send_audio(pcm):
        sent.append(len(pcm))
        return True

    async def lower(on):
        pass

    def reads(what, found):
        left = list(found) if isinstance(found, list) else None         # a list: one after the other

        def f(pcm):
            time.sleep(takes if what == "look" else 0)
            read.append(what)
            return {**nothing, **((left.pop(0) if left else {}) if left is not None else found or {})}
        return f

    d = SimpleNamespace(
        media=Media(), index=16000, heard_buf=deque(maxlen=150), streaming=False, srv={"cloud": 0, "s": "idle"},
        muted=False, ptt=False, recording=False, meeting=None, over_said=[], over_best=0.0, _over=None, doubt=0.0, voice_db=None,
        pool=ThreadPoolExecutor(1), wake_t=0.0, stats={"wakes": 0}, trail=SimpleNamespace(on=False, note=lambda *a, **k: None),
        spotter=SimpleNamespace(over_twice=0.6, over_music=reads("whole", whole), named_over_music=reads("look", look), stop_in_sentence=lambda pcm, named: stop),
        client=SimpleNamespace(send=send, send_audio=send_audio), body=None, ring=None,
        playback=SimpleNamespace(play=lambda pcm: sent.append("sound"), flush=lambda: None, lower=lower),
        cfg={"wake": {"word": "Hey ANVE"}}, turn=SimpleNamespace(start=lambda **k: sent.append(k)), segmenter=SimpleNamespace(reset=lambda: None),
        look=lambda: None, chimed_at=0.0, send_from=None, _stop_task=None, drop_reply_until=0.0, reply_until=0.0, _diagnosing=lambda: False)
    for name in ("on_cut_in", "_over_music", "_stop_in", "_woken", "_stop_music_now", "_media_loud"):
        setattr(d, name, getattr(Device, name).__get__(d))
    d._may_cut_in, d._stop_watch = lambda: False, lambda: asyncio.sleep(0)
    d._spoken = lambda pcm: len(pcm) > 48000
    return d, sent, read


async def says(d, *pieces):
    """The listener's words for one sentence: (seconds so far, whole?) for each piece."""
    await d.on_cut_in({"do": "lower"})
    await d.on_cut_in({"do": "stop", "words": "", "hers": ""})
    for seconds, whole in pieces:
        await d.on_cut_in({"do": "said", "whole": whole, "words": base64.b64encode(b"\2\0" * int(16000 * seconds)).decode()})
        await asyncio.sleep(0.02)
    for _ in range(50):
        await asyncio.sleep(0.01)
        if d._over is None or d._over.done():
            break
    await asyncio.sleep(0.05)


async def main():
    talk = (1.2, False), (1.7, False), (2.4, True)

    d, sent, read = speaker()
    for _ in range(3):
        await says(d, *talk)
    check("people talk beside it: the song is left alone, and nothing leaves the speaker", d.media.did == [] and not sent, (d.media.did, sent))
    check("... though every sentence was read to its end", read.count("whole") == 3, read)

    d, sent, _ = speaker(whole={"wake": True, "stop": "ruko"})
    await says(d, *talk)
    check("\"Hey ANVE, ruko\": the song stops", d.media.did == ["pause"] and {"type": "interrupt"} in sent, (d.media.did, sent))

    d, sent, _ = speaker(look={"wake": True, "how": "voice", "model": 0.9})
    await says(d, *talk)
    opened = [x for x in sent if isinstance(x, dict) and x.get("type") == "wake"]
    check("her name, while they are still speaking: the song goes down and one talk opens", d.media.did == ["down"] and len(opened) == 1, (d.media.did, sent[:4]))
    check("... with what they had said so far, and the microphone goes on from there", d.streaming and d.send_from == 16000
          and sum(x for x in sent if isinstance(x, int)) > 16000, d.send_from)
    check("... only her name so far: she waits for the request", {"waiting": True} in sent, sent)

    d, sent, _ = speaker(look={"wake": True, "how": "voice", "model": 0.9}, stop="ruko")
    await says(d, *talk)
    check("... and \"ruko\" at the end of it stops the song", d.media.did == ["down", "pause"], d.media.did)

    d, sent, _ = speaker(look=[{"model": 0.7}, {"model": 0.65}])
    await says(d, *talk)
    check("probably her name, twice in one sentence: it is", d.media.did == ["down"] and d.streaming, (d.media.did, sent[:3]))
    d, sent, _ = speaker(look=[{"model": 0.7}, {"model": 0.1}] * 2, whole=[{"model": 0.2}, {"model": 0.7}])
    await says(d, *talk)
    await says(d, (2.4, True))
    check("... once is not enough, nor is it in two sentences", d.media.did == [] and not sent, (d.media.did, sent[:3]))

    d, sent, read = speaker(stop="ruko")
    d.media.ducked, d.streaming, d.wake_t = "tube", True, time.monotonic() - 9
    await says(d, *talk)
    check("called, and the cloud is not there yet: \"ruko\" stops the song as soon as the sentence ends", d.media.did == ["pause"] and not read, (d.media.did, read))
    d, sent, _ = speaker(stop="ruko")
    d.media.ducked, d.streaming, d.wake_t, d.srv = "tube", True, time.monotonic() - 9, {"cloud": 1, "s": "listening"}
    await says(d, *talk)
    check("... and when it listens, what they say is for the cloud", d.media.did == [] and not sent, (d.media.did, sent))

    s = Spotter(model="tiny.en")
    s.embed = lambda pcm: np.zeros((60, 384))
    for name, said, sure, want in (("her name by its sound, and a stop order read after it", "we ruko", 0.4, ("ruko", True)),
                                   ("a stop order in talk that sounds nothing like her name", "arre ruko", 0.02, ("", False)),
                                   ("her name by its sound alone", "you can see", 0.99, ("", True)),
                                   ("nearly her name by its sound, and read like it", "and we make a total saggy", 0.85, ("", True)),
                                   ("read like her name, but nothing like it by its sound", "and we should finish the deck today", 0.1, ("", False)),
                                   ("her name at the end of the sentence", "its a granabangar though envy", 0.02, ("", True)),
                                   ("an order, and her name at the end", "music band karo anvi", 0.02, ("band karo", True)),
                                   ("it reads like her name, but doesn't sound like it", "anyway lets go", 0.12, ("", False)),
                                   ("nothing of either", "you can see", 0.4, ("", False))):
        s.over_head = SimpleNamespace(session=1, score=lambda e, sure=sure: sure)
        s.words = lambda pcm, **k: ([(w, 0.0, 0.0) for w in said.split()], 0.5)
        got = s.over_music(b"\1\0" * 24000)
        check(f"reading it: {name}", (got["stop"], got["wake"]) == want, got)

    written = []
    for name, sure, (later, quit_), want in (("\"gaana band kar do\" needs no name", 0.02, (0.1, 0.96), ("stop", False)),
                                             ("\"gaana band kar do, Anvi\": less sure of both is enough", 0.02, (0.6, 0.6), ("stop", True)),
                                             ("perhaps a stop order, and no name: it is read, and nothing comes of it", 0.02, (0.1, 0.7), ("", False)),
                                             ("something like her name later in it, as singers have it too: it is read, too", 0.02, (0.99, 0.01), ("", False)),
                                             ("her name at the beginning: nothing has to be read", 0.99, (0.9, 0.01), ("", True))):
        s.over_head = SimpleNamespace(session=1, score=lambda e, sure=sure: sure)
        s.over_sentence = SimpleNamespace(session=1, both=lambda e, a=later, b=quit_: (a, b))
        s.words = lambda pcm, **k: (written.append(1) or [("you", 0.0, 0.0), ("can", 0.0, 0.0), ("see", 0.0, 0.0)], 0.5)
        written.clear()
        got = s.over_music(b"\1\0" * 64000)
        check(f"by its sound: {name}", (("stop" if got["stop"] else ""), got["wake"]) == want and bool(written) == (want == ("", False)), got)
    check("... after her name \"gaana band karo\" is known by its sound too", s.stop_in_sentence(b"\1\0" * 32000, True) == "" and
          setattr(s, "over_sentence", SimpleNamespace(session=1, both=lambda e: (0.0, 0.6))) is None and s.stop_in_sentence(b"\1\0" * 32000, True) != ""
          and s.stop_in_sentence(b"\1\0" * 32000, False) == "")

    d, sent, _ = speaker(whole={"wake": True, "text": ""}, stop="ruko")
    await says(d, (2.4, True))
    check("\"Hey ANVE, ruko\", her name known only at the end: a talk opens at once, and then the song stops", d.media.did == ["down", "pause"], d.media.did)

    d, sent, _ = speaker(whole={"wake": True, "end_s": 0.5, "text": "hey anve ye gaana skip"})
    await says(d, *talk)
    check("her name found only in the whole sentence: a talk opens with the order after it", d.media.did == ["down"]
          and {"waiting": False} in sent and 57000 < sum(x for x in sent if isinstance(x, int)) <= 60800, sent[-3:])

    d, sent, _ = speaker(whole={"wake": True})
    d.streaming = True
    await says(d, *talk)
    check("woken the usual way meanwhile: left alone", d.media.did == [] and not sent, sent)

    d, sent, read = speaker(takes=0.1)
    await says(d, *talk)
    check("a slow look: the later pieces are not waited for, the whole sentence is always read", read[-1] == "whole" and len(read) == 2, read)

    d, sent, read = speaker(whole={"wake": True})
    d.muted = True
    await says(d, *talk)
    check("the microphone is switched off: nothing is read", not read and not sent)

    s, got = Sentence(1000), []
    for k in range(1000, 1300):                                     # they speak for 2 s
        what = s.feed(k, 0.95 if k < 1100 else 0.05)
        if what is not None:
            got.append((k - 1000, what))
        if what:
            break
    check("a sentence of 2 s: looks at 0.9 and 1.4 s, whole 0.36 s after the last word", got == [(45, False), (70, False), (117, True)], got)
    s = Sentence(0)
    check("somebody who talks on and on: 3.6 s at most", next(k for k in range(999) if s.feed(k, 1.0)) == 182)

    e = Listener(None)
    e.k, e.since = 500, 420
    e.clean = [np.ones(STEP) * i / 200 for i in range(200)]
    check("the words over her voice as before, 2.5 s at most; a whole sentence up to 4 s", len(e.words()) == 95 * 640
          and len(e.words(0)) == 200 * 640 and len(e.words(400)) == 115 * 640, (len(e.words()) / 640, len(e.words(0)) / 640))
    check("an update at night makes no sound; switched on at night, or updated by day, it does", updated_at_night(9000, 5) and updated_at_night(9000, 23)
          and not updated_at_night(60, 5) and not updated_at_night(9000, 8) and not updated_at_night(9000, 21))
    print(f"\n{ok}/{total} " + ("ALL OK" if ok == total else "FAILED"))
    return ok == total


if __name__ == "__main__":
    logging.basicConfig(level=logging.ERROR)
    sys.exit(0 if asyncio.run(asyncio.wait_for(main(), 60)) else 1)
