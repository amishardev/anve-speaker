#!/usr/bin/env python3
"""boxvoice.BoxVoice against a scripted stand-in for the team's VoiceTalk: no network, no
identity, no sound. Checks what the speaker is told and when the talk is hung up.

    python tools/boxvoice_test.py
"""
import asyncio
import base64
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from anve_device.boxvoice import BoxVoice  # noqa: E402

FRAME = bytes(1280)


class FakeTalk:
    """Opens after 0.3 s; the test then plays the cloud's part through `cloud()`."""
    made, refusals = [], []

    cuts = False                                            # does this cloud listen when the speaker pauses her? (D280)
    reads = False                                           # ...and read first what was said? (D315)

    def __init__(self, cloud, identity, *, on_sound=None, on_event=None, again=None, cut=False, pause=False):
        self.on_sound, self.on_event, self.again, self.cut, self.pause = on_sound, on_event, again, cut, pause
        self.ready, self.ended, self.sent, self.hung_up, self.told = asyncio.Event(), None, [], False, []
        self._done = asyncio.Event()
        self.refuse, self.broken = FakeTalk.refusals.pop(0) if FakeTalk.refusals else None, False
        FakeTalk.made.append(self)

    def line_breaks(self):
        self.broken = True
        self._done.set()

    async def run(self):
        await asyncio.sleep(0.3)
        if self.refuse:
            self.ended = self.refuse
            return self.ended
        self.ready.set()
        await self.on_event({"type": "ready", "limit": 600, **({"cut": 1} if self.cut and FakeTalk.cuts else {}),
                             **({"pause": 1} if self.pause and FakeTalk.reads else {})})
        await self._done.wait()
        if self.broken:                                     # the line: no message from the cloud, nothing
            self.ended = {"type": "ended", "reason": "dropped", "text": "The internet connection dropped.", "seconds": 0}
            return self.ended
        self.ended = {"type": "ended", "reason": "hung_up", "text": "", "seconds": 3}
        await self.on_event(self.ended)
        return self.ended

    async def send_sound(self, piece):
        if not self.ready.is_set() or self.ended is not None:
            return False
        self.sent.append(piece)
        return True

    async def tell(self, message):
        if not self.ready.is_set() or self.ended is not None:
            return False
        self.told.append(message)
        return True

    async def end(self):
        self.hung_up = True
        self._done.set()


async def main():
    got, sound, busy = [], [], [False]

    async def on_json(m):
        got.append(m)

    async def on_audio(p):
        sound.append(p)

    async def on_link(up, why):
        got.append({"type": "link", "up": up})

    bv = BoxVoice("https://cloud.example", None, follow_up_s=0.8, silent_s=1.0, on_json=on_json,
                  on_audio=on_audio, on_link=on_link, room_busy=lambda: busy[0], talk_factory=FakeTalk)
    runner = asyncio.create_task(bv.run())
    await asyncio.sleep(0.05)
    bad = []

    def check(name, ok):
        print(("ok    " if ok else "WRONG ") + name)
        if not ok:
            bad.append(name)

    def states():
        return [m["s"] for m in got if m["type"] == "state"]

    check("says the link is up at once, with no connection", got == [{"type": "link", "up": True}])
    check("no microphone is taken before a wake", await bv.send_audio(FRAME) is False)

    # 1. a wake, words spoken while the talk opens, an answer, a follow-up, then silence
    await bv.send({"type": "wake"})
    for _ in range(5):
        await bv.send_audio(FRAME)                          # spoken before "ready"
    t = FakeTalk.made[-1]
    check("nothing is sent before the cloud is ready", t.sent == [])
    await asyncio.sleep(0.5)
    check("the buffered microphone goes out once it is ready", len(t.sent) == 5)
    check("ready -> listening", states() == ["listening"])
    await t.on_event({"type": "heard", "text": "is my box "})
    await t.on_event({"type": "heard", "text": "online"})
    await t.on_event({"type": "offer", "what": "podcast"})
    check("offer -> passed on, so the answer is ANVE's", {"type": "offer", "what": "podcast"} in got)
    await t.on_event({"type": "job", "running": True})
    check("job -> passed on for the light's working layer (ANVE Box K7)", {"type": "job", "running": True} in got)
    await t.on_event({"type": "job", "running": "yes"})
    check("job -> only a real true counts as running", {"type": "job", "running": False} in got)
    heard = "".join(m["text"] for m in got if m["type"] == "transcript.in")
    check("heard -> transcript.in, in pieces", heard == "is my box online")
    check("one request = one 'listening' (the text is not cleared half way)", states() == ["listening", "listening"])
    await t.on_sound(b"\x01\x00" * 100)
    await t.on_sound(b"\x02\x00" * 100)
    check("the first sound -> speaking, and the sound is played", states()[-1] == "speaking" and len(sound) == 2)
    busy[0] = True                                           # the answer is still in the room
    await t.on_event({"type": "turn"})
    check("turn -> turn.done and listening again", got[-3]["type"] == "turn.done" and states()[-1] == "listening")
    await asyncio.sleep(1.2)
    check("no hang-up while the answer is still playing", not t.hung_up)
    busy[0] = False
    await asyncio.sleep(0.4)
    await t.on_event({"type": "heard", "text": "and the lights"})   # a follow-up, no wake word
    check("a follow-up is a new request (listening again)", states()[-1] == "listening" and not t.hung_up)
    await t.on_sound(b"\x03\x00" * 100)
    await t.on_event({"type": "turn"})
    await asyncio.sleep(1.4)
    check("silence after the answer hangs up", t.hung_up)
    await asyncio.sleep(0.1)
    check("ended -> idle, and the talk is gone", states()[-1] == "idle" and bv.talk is None)

    # 2. a wake with nothing said at all
    got.clear()
    await bv.send({"type": "wake"})
    t = FakeTalk.made[-1]
    await asyncio.sleep(1.8)
    check("a talk in which nothing is heard is hung up", t.hung_up and states()[-1] == "idle")

    # 3. a local skill (or a spoken stop) takes the request: the rest of the answer is dropped
    got.clear(); sound.clear()
    await bv.send({"type": "wake"})
    t = FakeTalk.made[-1]
    await asyncio.sleep(0.4)
    await t.on_event({"type": "heard", "text": "play some jazz"})
    await bv.send({"type": "interrupt"})
    await t.on_sound(b"\x04\x00" * 100)
    check("interrupt hangs up and ANVE's answer is not played", t.hung_up and sound == [])
    check("typed turns are refused (the speaker speaks its own lines)", await bv.send({"type": "text", "text": "x"}) is False)
    await asyncio.sleep(0.1)

    # 4. the cloud turns the box away
    got.clear()
    orig = FakeTalk.__init__

    def refusing(self, *a, **k):
        orig(self, *a, **k)
        self.refuse = {"type": "ended", "reason": "unclaimed", "text": "This box isn't added to an account yet.", "seconds": 0}
    FakeTalk.__init__ = refusing
    await bv.send({"type": "wake"})
    await asyncio.sleep(0.5)
    FakeTalk.__init__ = orig
    notice = [m for m in got if m["type"] == "notice"]
    check("a refusal with words for the person becomes a spoken notice, then idle",
          len(notice) == 1 and notice[0]["announce"] and states()[-1] == "idle")

    # a line that breaks in the middle of a talk (22 Dec 2026)
    from anve_device import boxvoice as module
    voice = (b"\x00\x10" + b"\x00\xf0") * 320            # a loud frame

    async def talk_with(words=(), quiet_first=3):
        got.clear(); sound.clear()
        await bv.send({"type": "wake"})
        t = FakeTalk.made[-1]
        await asyncio.sleep(0.4)
        for f in [FRAME] * quiet_first + list(words):
            await bv.send_audio(f)
        await asyncio.sleep(0.15)
        return t

    t = await talk_with([voice] * 10)
    t.line_breaks()
    await asyncio.sleep(0.05)
    await bv.send_audio(voice)                                # still speaking while it is called again
    await asyncio.sleep(0.6)
    n = FakeTalk.made[-1]
    check("the line breaks before ANVE answers: the box calls again and says the words once more",
          n is not t and n.again == "words" and n.sent.count(voice) == 11)
    check("...without a word to the person, and it never stops listening",
          not [m for m in got if m["type"] == "notice"] and "idle" not in states() and states()[-1] == "listening")
    await n.on_event({"type": "heard", "text": "two plus two"})
    await n.on_sound(b"\x01\x00" * 100)
    n.line_breaks()                                           # now in the middle of her answer
    await asyncio.sleep(0.5)
    m = FakeTalk.made[-1]
    check("it breaks in the middle of her answer: called again, nothing is said twice",
          m is not n and m.again == "listening" and voice not in m.sent)
    check("...and a chime says that she is there again", {"type": "earcon", "kind": "chime"} in got and states()[-1] == "listening")
    await bv.send({"type": "interrupt"})
    await asyncio.sleep(0.1)
    check("the end of it is an ordinary end", states()[-1] == "idle" and not [x for x in got if x["type"] == "notice"])

    t = await talk_with([voice] * 10)
    FakeTalk.refusals[:] = [{"type": "ended", "reason": "busy", "text": "ANVE is busy right now.", "seconds": 0},
                            {"type": "ended", "reason": "unreachable", "text": "can't reach the cloud", "seconds": 0}]
    t.line_breaks()
    await asyncio.sleep(3.6)
    n = FakeTalk.made[-1]
    check("busy, then unreachable: it goes on calling, and the words are still there",
          n.ready.is_set() and n.again == "words" and n.sent.count(voice) == 10 and not [x for x in got if x["type"] == "notice"])
    await bv.send({"type": "interrupt"})
    await asyncio.sleep(0.1)

    module.AGAIN_S = 0.5
    t = await talk_with([voice] * 10)
    FakeTalk.refusals[:] = [{"type": "ended", "reason": "unreachable", "text": "can't reach the cloud", "seconds": 0}] * 9
    t.line_breaks()
    await asyncio.sleep(2.0)
    FakeTalk.refusals.clear()
    notice = [x for x in got if x["type"] == "notice"]
    check("it can't be reached again: the person is told once, and the talk is over",
          len(notice) == 1 and "dropped" in notice[0]["text"] and states()[-1] == "idle" and bv.talk is None)
    module.AGAIN_S = 20.0

    t = await talk_with([voice] * 10)
    made = len(FakeTalk.made)
    FakeTalk.refusals[:] = [{"type": "ended", "reason": "quiet", "text": "", "seconds": 7}]
    t.line_breaks()                                           # on her goodbye ("chup raho"): the cloud says it again
    await asyncio.sleep(0.6)
    check("the talk had ended when the line broke: it ends here too, quietly",
          len(FakeTalk.made) == made + 1 and states()[-1] == "idle" and not [x for x in got if x["type"] == "notice"])

    t = await talk_with([voice] * 10)
    made = len(FakeTalk.made)
    bv._leaving = True                                        # muted just as the line broke
    t.line_breaks()
    await asyncio.sleep(0.3)
    check("somebody ended the talk: it is not called again", len(FakeTalk.made) == made and states()[-1] == "idle")

    # somebody speaks over her, with a cloud that helps to make sure (ANVE Box D280)
    await bv._hang_up()
    await asyncio.sleep(0.2)
    await bv.send({"type": "wake"})
    t = FakeTalk.made[-1]
    await asyncio.sleep(0.4)
    check("the speaker says that it decides itself when somebody speaks over her", t.cut is True)
    check("a cloud that doesn't answer to it: all is as before", bv.cuts is False and await bv.send({"type": "wake"}) and t.told == [])
    await bv._hang_up()
    await asyncio.sleep(0.2)
    FakeTalk.cuts = True
    got.clear(); sound.clear()
    await bv.send({"type": "wake"})
    t = FakeTalk.made[-1]
    await asyncio.sleep(0.4)
    check("a cloud that does: the speaker knows", bv.cuts is True)
    await t.on_event({"type": "heard", "text": "tell me about cows"})
    await t.on_sound(b"\x01\x00" * 100)
    number = bv.hold()                                        # the listener thinks somebody spoke: she pauses
    await t.on_sound(b"\x02\x00" * 100)
    await t.on_sound(b"\x03\x00" * 100)
    check("while she pauses, what comes of her answer is kept and not played", len(sound) == 1 and number == 1)
    check("the two recordings go to the cloud as they are",
          await bv.send({"type": "cut", "id": number, "words": "QUJD", "hers": "REVG"}) and t.told == [{"type": "cut", "id": 1, "words": "QUJD", "hers": "REVG"}])
    await t.on_event({"type": "cut", "id": 1, "real": False})
    check("the cloud's answer reaches the speaker", {"type": "cut", "id": 1, "real": False} in got)
    check("nobody had spoken: all that came is given back, in order", bv.take_back() == b"\x02\x00" * 100 + b"\x03\x00" * 100)
    await t.on_sound(b"\x04\x00" * 100)
    check("...and what comes after is played again", len(sound) == 2 and states()[-1] == "speaking")
    number = bv.hold()
    await bv.send({"type": "wake", "word": "", "score": 1.0, "cut": number, "told": False})
    check("somebody had: the cloud is told so, with the same number", t.told[-1] == {"type": "cut", "id": 2, "real": True} and states()[-1] == "listening")
    await t.on_sound(b"\x05\x00" * 100)
    check("...and the rest of the old answer is never heard", len(sound) == 2)
    await t.on_event({"type": "interrupted"})
    await t.on_event({"type": "heard", "text": "ruko"})
    await t.on_sound(b"\x06\x00" * 100)
    number, n = bv.hold(), len(t.told)
    await bv.send({"type": "wake", "word": "", "score": 1.0, "cut": number, "told": True})
    check("the cloud found out itself: it is not told again", len(t.told) == n and number == 3)
    await t.on_event({"type": "heard", "text": "bas"})
    await t.on_sound(b"\x07\x00" * 100)
    await bv.send({"type": "wake"})                           # "Hey ANVE" over her answer, or the button
    check("her name over her answer: the cloud is told too, under a new number", t.told[-1] == {"type": "cut", "id": 4, "real": True, "called": True})
    await t.on_event({"type": "heard", "text": "aur batao"})
    await t.on_sound(b"\x07\x00" * 100)
    number = bv.hold()
    await bv.send({"type": "wake", "word": "", "score": 1.0, "cut": number, "told": False})
    n = len(sound)
    await t.on_sound(b"\x08\x00" * 100)
    await t.on_event({"type": "interrupted"})
    check("the last of her sentence, on its way when she was stopped, is kept: perhaps nobody wanted anything (D314)",
          len(sound) == n and bv.take_back() == b"\x08\x00" * 100)
    await bv.send({"type": "cut", "id": number, "nobody": True})
    check("...and that is what the cloud is told", t.told[-1] == {"type": "cut", "id": number, "nobody": True})
    check("a question about somebody else's words has a number of its own", bv.another() == number + 1)
    await t.on_event({"type": "others"})
    check("other people are in the room: the speaker is told", {"type": "others"} in got)

    # a cloud that reads first what was said over her (ANVE Box D315)
    check("a cloud that can't read what was said: the speaker knows", bv.pauses is False)
    await bv._hang_up()
    await asyncio.sleep(0.2)
    FakeTalk.reads = True
    got.clear(); sound.clear()
    await bv.send({"type": "wake"})
    t = FakeTalk.made[-1]
    await asyncio.sleep(0.4)
    check("one that can: the speaker says that it pauses her, and is answered", t.pause is True and bv.pauses is True and bv.cuts is True)
    await t.on_event({"type": "heard", "text": "tell me about cows"})
    await t.on_sound(b"\x01\x00" * 100)
    number = bv.hold()
    await bv.pause(number, True, b"\x09\x00" * 8000)
    check("she is paused: the cloud is told so, with their words, and the microphone opens",
          t.told[-1] == {"type": "cut", "id": number, "paused": True, "near": True, "words": base64.b64encode(b"\x09\x00" * 8000).decode()} and states()[-1] == "listening")
    await t.on_sound(b"\x02\x00" * 100)
    await t.on_event({"type": "heard", "text": "...late"})
    await t.on_event({"type": "turn"})
    await t.on_sound(b"\x03\x00" * 100)
    check("meanwhile the live AI goes on with her answer, and ends it: all of it is kept, none is played", len(sound) == 1)
    await t.on_event({"type": "cut", "id": number, "real": False, "why": "agreed"})
    check("no words for her: the speaker hears why", got[-1] == {"type": "cut", "id": number, "real": False, "why": "agreed"})
    check("...and gets all that came meanwhile", bv.take_back() == b"\x02\x00" * 100 + b"\x03\x00" * 100)
    await t.on_sound(b"\x04\x00" * 100)
    check("...and what comes after is played again", len(sound) == 2)
    for rest in (True, False):
        await t.on_event({"type": "heard", "text": "aur batao"})
        await t.on_sound(b"\x05\x00" * 100)
        n = len(sound)
        number = bv.hold()
        await bv.pause(number, False)
        await t.on_event({"type": "cut", "id": number, "real": True, "rest": rest})
        await t.on_sound(b"\x06\x00" * 100)
        if rest:
            check("words for her: the end of the old answer, still on its way, is never heard", len(sound) == n)
            await t.on_event({"type": "interrupted"})
            await t.on_sound(b"\x07\x00" * 100)
            check("...and the new one is", len(sound) == n + 1)
        else:
            check("...nothing of the old one was left: the new one is heard at once", len(sound) == n + 1)
    # 28 Dec 2026, on a slow line: no answer had come after 3.8 s, so the speaker decided that somebody spoke; the cloud's
    # "nobody" was on its way. The two crossed, and her sound was kept back for good, while her words went on to the screen.
    for turned in (True, False):
        await t.on_event({"type": "heard", "text": "tum laga lo"})
        await t.on_sound(b"\x05\x00" * 100)
        number = bv.hold()
        await bv.pause(number, True)
        await t.on_sound(b"\x0a\x00" * 100)
        if turned:
            await t.on_event({"type": "turn"})
        await bv.send({"type": "cut", "id": number, "real": True})
        if not turned:
            await t.on_event({"type": "turn"})
        await t.on_event({"type": "cut", "id": number, "real": False, "why": "nobody"})
        when = "after" if turned else "before"
        n = len(sound)
        await t.on_event({"type": "heard", "text": "kal ka mausam"})
        await t.on_sound(b"\x0b\x00" * 100)
        check(f"this speaker decided by itself, {when} her answer was over, and the cloud otherwise: her next one is heard", len(sound) == n + 1)
        await t.on_event({"type": "turn"})
    # found by tools/pause_test.py, 29 Dec 2026
    await t.on_event({"type": "heard", "text": "poster bana do"})
    await t.on_sound(b"\x05\x00" * 100)
    number = bv.hold()
    await bv.pause(number, True)
    await t.on_event({"type": "turn"})
    await t.on_sound(b"\x1a\x00" * 100)
    n = len(sound)
    await bv.send({"type": "cut", "id": number, "real": True})
    await t.on_sound(b"\x1b\x00" * 100)
    check("her next answer began while she was still paused: it is heard from its beginning", sound[n:] == [b"\x1a\x00" * 100, b"\x1b\x00" * 100])
    await t.on_event({"type": "turn"})
    await t.on_event({"type": "heard", "text": "aur batao"})
    await t.on_sound(b"\x05\x00" * 100)
    number = bv.hold()
    await bv.pause(number, True)
    await t.on_event({"type": "turn"})
    await t.on_sound(b"\x1a\x00" * 100)
    await t.on_event({"type": "turn"})
    n = len(sound)
    await bv.send({"type": "cut", "id": number, "real": True})
    check("...also when all of it came in that time", sound[n:] == [b"\x1a\x00" * 100])
    await t.on_event({"type": "turn"})
    await bv.send({"type": "wake"})
    n = len(sound)
    await t.on_sound(b"\x1c\x00" * 100)
    check("called by her name after her answer had come whole: what she says now is heard, though their words never came in writing", len(sound) == n + 1)
    await bv.send({"type": "wake"})
    await t.on_sound(b"\x1d\x00" * 100)
    check("...and in the middle of one, the rest of it is not", len(sound) == n + 1)
    await t.on_event({"type": "interrupted"})
    await t.on_event({"type": "heard", "text": "kal ka"})
    await t.on_sound(b"\x05\x00" * 100)
    bv.hold()
    await t.on_sound(b"\x1e\x00" * 100)
    n = len(sound)
    await t.on_event({"type": "heard", "text": " mausam batao"})
    await t.on_sound(b"\x1f\x00" * 100)
    check("the end of their question comes in writing while she listens whether anybody spoke: she stays paused", len(sound) == n)
    check("...and nothing of her sentence is lost", bv.take_back() == b"\x1e\x00" * 100 + b"\x1f\x00" * 100)
    await t.on_event({"type": "turn"})
    await t.on_event({"type": "heard", "text": "aur batao"})
    await t.on_sound(b"\x05\x00" * 100)
    number = bv.hold()
    await bv.pause(number, True)
    await t.on_event({"type": "cut", "id": number + 50, "real": True, "rest": False})
    n = len(sound)
    await t.on_sound(b"\x0c\x00" * 100)
    check("an answer about somebody else's words changes nothing about this pause", len(sound) == n)
    await t.on_event({"type": "turn"})
    await t.on_sound(b"\x0d\x00" * 100)                      # a new answer has begun meanwhile
    bv._kept_at -= 60                                          # whatever went wrong: a minute later
    await t.on_sound(b"\x0e\x00" * 100)
    check("nothing keeps her sound back for long: she is heard again, the new answer from its beginning",
          sound[n:] == [b"\x0d\x00" * 100, b"\x0e\x00" * 100])
    await t.on_event({"type": "turn"})
    await asyncio.sleep(0.1)
    bv._sent_s = time.monotonic() - bv._ready_t + 1.0
    n = len(bv._q)
    await bv.send_audio(bytes(1280))
    check("ahead of the clock, silence isn't sent: words that hurry have room", len(bv._q) == n)
    await bv.send_audio(b"\x01\x00" * 640)
    check("...but sound is", len(bv._q) == n + 1 or t.sent[-1] == b"\x01\x00" * 640)
    FakeTalk.cuts = FakeTalk.reads = False

    await bv.close()
    await runner
    print(f"{'ALL OK' if not bad else str(len(bad)) + ' WRONG'}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
