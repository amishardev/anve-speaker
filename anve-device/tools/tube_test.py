#!/usr/bin/env python3
"""The player for what ANVE finds on YouTube (anve_device/tube.py), without a browser, YouTube or sound:

    .venv/bin/python tools/tube_test.py

A stand-in takes the browser's place: it speaks as much of the DevTools Protocol as tube.py uses, and
plays the page's part (window.anve). With skills.Media around it: a song begins quietly in a talk and
comes up after it, other music gives way, and a browser that stops goes on from the same place.
"""
import asyncio
import json
import logging
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import websockets  # noqa: E402

from anve_device import skills, tube  # noqa: E402
from anve_device.tube import Tube  # noqa: E402

ok = total = 0
PAGE = "https://cloud.example/player?box=1"
NUMB = {"id": "kXYiU_JCYtU", "title": "Numb", "by": "Linkin Park"}
END = {"id": "eVTXPUF4Oz4", "title": "In the End", "by": "Linkin Park"}


def check(name, cond, detail=""):
    global ok, total
    total += 1
    ok += bool(cond)
    print(("  ok   " if cond else "  FAIL ") + name + (f"   [{detail}]" if detail and not cond else ""))


async def wait(what, seconds: float = 3.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if v := what():
            return v
        await asyncio.sleep(0.01)
    return None


class StandIn:
    """The browser and the page in it. `calls`: every anve.<do>(given); `levels`: what YouTube's frame was told."""

    def __init__(self):
        self.calls, self.levels, self.ws, self.plays, self.place, self.pages = [], [], None, None, 0, 0
        self.graph = "ok"                              # what setting our own gain up in the frame answers
        self.slow = 0.0                                # seconds until a song begins

    async def start(self):
        self.server = await websockets.serve(self.page, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    def tab(self) -> dict:
        return {"type": "page", "url": PAGE, "webSocketDebuggerUrl": f"ws://127.0.0.1:{self.port}/"}

    async def page(self, ws):
        self.ws, self.pages = ws, self.pages + 1
        async for raw in ws:
            m = json.loads(raw)
            result = {}
            if m["method"] == "Target.setAutoAttach":
                await ws.send(json.dumps({"method": "Target.attachedToTarget", "params": {
                    "sessionId": "frame", "targetInfo": {"type": "iframe", "url": ""}}}))
            elif m["method"] == "Runtime.evaluate":
                value = await self.script(m["params"]["expression"], m.get("sessionId"))
                result = {"result": {"value": value}}
            await ws.send(json.dumps({"id": m["id"], "result": result}))

    async def script(self, code: str, session):
        if session == "frame":
            gain, muffled, over = re.search(r"\}\)\(([\d.]+), (true|false), ([\d.]+)\)$", code).groups()
            self.levels.append((float(gain), muffled == "true"))
            return self.graph
        if ".ready" in code:
            return True
        do, given = re.search(r"anve\.(\w+)\((.*?)\)(?:\)|$)", code).groups()
        given = json.loads(re.sub(r"(\w+):", r'"\1":', given) if given.startswith("{") and '"' not in given else given or "{}")
        self.calls.append((do, given))
        if do == "play":
            asyncio.get_running_loop().call_later(self.slow, lambda: asyncio.ensure_future(self.begin(given)))
        elif do in ("pause", "resume", "stop") and self.plays:
            await self.say({"pause": "paused", "resume": "resumed", "stop": "stopped"}[do], paused=do == "pause")
        return True

    async def begin(self, given: dict):
        self.plays, self.place = given["one"], given.get("from", 0)
        await self.say("failed" if given["one"]["title"] == "refused" else "started")

    async def say(self, why: str, paused: bool = False):
        now = {**self.plays, "position": self.place, "length": 200, "live": False, "paused": paused, "others": 1, "queued": 0, "why": why}
        await self.ws.send(json.dumps({"method": "Runtime.bindingCalled", "params": {"name": "anveSays", "payload": json.dumps({"now": now})}}))


class Browser(skills.Browser):
    """The speaker's browser, whose tabs are the stand-in's."""

    def __init__(self, stand_in):
        super().__init__(port=1)
        self.stand_in, self.runs, self.starts = stand_in, True, 0

    def _targets(self):
        return [{"type": "page", "url": "about:blank"}] if self.runs else []

    async def ensure(self):
        self.starts += not self.runs
        self.runs = True
        return True


async def speaker(**given):
    s = await StandIn().start()
    media = skills.Media(0.3, True, 0.30)
    media.browser = Browser(s)
    media.set_speaker(0.6)                             # music at half of this speaker's scale: 0.125 as a plain gain
    told = []
    media.tube = Tube(media.browser, PAGE, on_change=lambda now, why: told.append((why, now)))
    media.tube._new_tab = s.tab
    return s, media, media.tube, told


async def main():
    s, media, t, told = await speaker()
    check("nothing plays at first", not media.playing and media.now() is None and t.told() is None)
    check("a song begins during a talk", await media.music({"do": "play", "one": NUMB, "others": [END], "similar": True, "repeat": False}, quietly=True))
    check("it counts as playing from the moment it is asked for", media.playing)
    await wait(lambda: s.levels)
    check("the page gets the song and what else fits", ("play", {"one": NUMB, "others": [END], "similar": True}) in s.calls, s.calls)
    check("it is told to the cloud", told and told[0][0] == "started" and told[0][1]["title"] == "Numb", told)
    check("under her words: a third as loud as after them, and muffled", s.levels[-1] == (0.0375, True), s.levels)
    check("YouTube's own volume is the usual one once ours is set", await wait(lambda: s.calls[-1] == ("volume", {"level": 35})), s.calls)
    await media.unduck()
    check("it comes up after the talk", s.levels[-1] == (0.125, False), s.levels)
    n = len(s.levels)
    await media.recap()
    check("nothing is sent when nothing changed", len(s.levels) == n)
    media.set_speaker(0.3)
    await media.recap()
    check("below the limit it is as loud as she is", s.levels[-1] == (1.0, False), s.levels[-1])
    loud = [v * media.cap for v in (0.3, 0.5, 0.7, 0.85, 1.0) if media.set_speaker(v) is None]
    check("a louder speaker leaves the song at its limit: she has to hear who calls her", all(abs(one - 0.3) < 1e-9 for one in loud), loud)
    media.set_speaker(0.3)
    s.place = 50
    await s.say("moved")
    await wait(lambda: told[-1][0] == "moved")
    t.heard_at -= 10
    check("where it is by now", t.told()["position"] == 60, t.told())
    t.heard_at -= 500
    check("never past its end", t.told()["position"] == 200)
    check("for the phone app and the light", media.now()["title"] == "Numb by Linkin Park" and media.now()["duration"] == 200)
    await media.pause()
    await wait(lambda: t.paused)
    check("a pause", t.paused and not media.playing and told[-1][1]["paused"] is True)
    check("goes on again", await media.run({"do": "resume"}) == "" and await wait(lambda: t.playing))
    for order in ({"do": "next"}, {"do": "another"}, {"do": "seek", "by": 30}, {"do": "speed", "rate": 2}, {"do": "add", "one": END}):
        check(f"{order['do']} reaches the page", await media.music(dict(order)) and s.calls[-1] == (order["do"], {k: v for k, v in order.items() if k != "do"}), s.calls[-1])
    check("an order this speaker doesn't know", not await media.music({"do": "explode"}))
    check("off", await media.music({"do": "stop"}) and await wait(lambda: t.now is None) is not False and told[-1] == ("stopped", None), told[-1])
    check("nothing to pause then", not await media.music({"do": "next"}) and not media.playing)

    s.slow = 0.3                                       # "Kesariya laga do" ... "nahi, ruko" before it has begun
    await media.music({"do": "play", "one": NUMB})
    await media.pause()
    check("a stop before it began ends it", s.calls[-1][0] == "stop", s.calls[-1])
    s.slow = 0.0

    await media.music({"do": "play", "one": {**NUMB, "title": "refused"}})
    await wait(lambda: told[-1][0] == "failed")
    check("nothing that fits would play", told[-1][1]["why"] == "failed" and not media.playing and t.now is None, told[-1])

    s.graph = "no: suspended"                          # our own gain can't be set up there
    await media.music({"do": "play", "one": END})
    await wait(lambda: s.calls[-1][0] == "volume" and t.now)
    media.set_speaker(0.6)
    await media.recap()
    check("then YouTube's own volume does it", s.calls[-1] == ("volume", {"level": 4}), s.calls[-1])
    s.graph = "ok"

    await media.music({"do": "play", "one": END, "similar": True, "repeat": True})
    await wait(lambda: told[-1][0] == "started" and s.calls[-1][0] == "volume")
    check("over and over", ("repeat", {"on": True}) in s.calls)
    s.place = 70
    await s.say("moved")
    await wait(lambda: told[-1][0] == "moved")
    media.browser.runs, pages, before = False, s.pages, len(s.calls)
    await s.ws.close()                                 # the browser stops in the middle of the song
    await wait(lambda: s.pages > pages and any(c[0] == "play" for c in s.calls[before:]))
    again = next((c[1] for c in s.calls[before:] if c[0] == "play"), {})
    check("after a browser that stopped it goes on from its place", again.get("one") == END and again.get("from") in (70, 71)
          and again.get("similar") is True and media.browser.starts == 1, again)
    await wait(lambda: t.now and not t._doing.locked())
    t._restarts = [time.monotonic()] * tube.RESTARTS
    await s.ws.close()
    await wait(lambda: told[-1][0] == "stopped")
    check("... but not for ever", told[-1] == ("stopped", None) and not media.playing, told[-1])

    tube.FADE_S = 0.1
    await media.music({"do": "play", "one": NUMB})
    await wait(lambda: t.now)
    await media.music({"do": "sleep", "minutes": 0.01})
    await wait(lambda: t.now is None)
    check("off after a while, faded", told[-1] == ("stopped", None) and (0.0, False) in s.levels[-3:], s.levels[-3:])
    await media.music({"do": "play", "one": NUMB})
    await wait(lambda: t.now)
    await media.music({"do": "sleep", "minutes": 0.01})
    await media.music({"do": "sleep", "minutes": 0})
    await asyncio.sleep(0.8)
    check("... taken back", t.playing)
    media.browser.runs = True
    await media.close()

    s, media, t, told = await speaker()
    t._tried = time.monotonic()
    await t.check()
    check("the page isn't opened at once", s.pages == 0)
    t._tried -= tube.AGAIN_S
    await t.check()
    check("... but before it is needed", s.pages == 1 and t.open)
    await media.close()
    print(f"\n{ok}/{total} " + ("ALL OK" if ok == total else "FAILED"))
    return ok == total


if __name__ == "__main__":
    logging.basicConfig(level=logging.CRITICAL)
    sys.exit(0 if asyncio.run(asyncio.wait_for(main(), 60)) else 1)
