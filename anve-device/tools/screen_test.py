#!/usr/bin/env python3
"""The speaker's side of the box's own screen (anve_device/screen.py), without a screen, a cloud or sound:

    .venv/bin/python tools/screen_test.py

A stand-in for the screen's program listens on a port of its own and says what it was told.
"""
import asyncio
import json
import logging
import socket
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from anve_device import skills, tube  # noqa: E402
from anve_device.boxvoice import BoxVoice  # noqa: E402
from anve_device.screen import Both, Screen  # noqa: E402

ok = total = 0


def check(name, cond, detail=""):
    global ok, total
    total += 1
    ok += bool(cond)
    print(("  ok   " if cond else "  FAIL ") + name + (f"   [{detail}]" if detail and not cond else ""))


class Ear:
    """The screen's program, as far as the speaker can tell."""

    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.5)
        self.port, self.sender = self.sock.getsockname()[1], None

    def next(self, kind=None):
        try:
            while True:
                data, self.sender = self.sock.recvfrom(65535)
                m = json.loads(data)
                if kind is None or m["t"] == kind:
                    return m
        except OSError:
            return None

    def empty(self):
        self.sock.setblocking(False)
        try:
            while True:
                self.sock.recvfrom(65535)
        except OSError:
            pass
        self.sock.settimeout(0.5)

    def here(self, page=True, **more):
        self.sock.sendto(json.dumps({"t": "here", "page": page, **more}).encode(), self.sender)


def device(**more):
    d = SimpleNamespace(srv={"s": "idle", "cloud": 0}, ptt=False, cut=None, muted=False, link=True, client=SimpleNamespace(halted=""),
                        mic_ok=True, speaker_ok=True, tool_pending=False, thinking=False, job_running=False, meeting=None, media=None,
                        cfg={"audio": {"speaker_volume": 0.6}}, _look="idle", playback=SimpleNamespace(remaining=lambda: 1.25))
    d.__dict__.update(more)
    return d


def told():
    ear, d = Ear(), device()
    s = Screen(d, ear.port, every=0.2)
    s.set()
    st = ear.next("state")
    check("the state says what she is doing", st["look"] == "idle" and st["volume"] == 60 and st["online"] and st["media"] is None and not st["talk"])
    ear.empty()
    s.set()
    first = time.monotonic()
    check("the same state is only said again by the beat", ear.next("state") is not None and time.monotonic() - first > 0.05)
    check("nobody has seen her yet", not s.on)
    ear.here()
    time.sleep(0.5)
    check("a page that shows her makes the screen on", s.on and s.doing == "")
    ear.here(doing="make_tea")
    time.sleep(0.5)
    check("what she was doing there when she was called", s.doing == "make_tea")
    ear.empty()
    d.srv, d._look, d.tool_pending = {"s": "listening", "cloud": 1}, "listening", True
    s.set()
    st = ear.next("state")
    check("a talk, and a tool at work", st["talk"] and st["busy"] and st["look"] == "listening")
    s.flash((255, 255, 255), 0.15)
    check("her name", ear.next("wake") is not None)
    s.flash((255, 120, 0), 0.6)
    s.on_server({"type": "transcript.in", "text": "Kanpur"})
    check("their words", ear.next("heard")["text"] == "Kanpur")
    s.on_server({"type": "hearing", "text": "Kanpur se"})
    check("their words while they still speak", ear.next("hearing")["text"] == "Kanpur se")
    s.on_server({"type": "transcript.out", "text": "19 km"})
    said = ear.next("said")
    check("her words, and when they'll be heard", said["text"] == "19 km" and said["in"] == 1.25)
    s.on_server({"type": "transcript.in", "text": "typed", "typed": True})
    s.on_server({"type": "tool.call", "name": "working", "tools": ["maps_route"]})
    check("typed words aren't shown; the tools are told", ear.next()["t"] in ("tools", "state"))
    s.on_server({"type": "move", "move": "dance"})
    check("a move", ear.next("move")["move"] == "dance")
    s.on_server({"type": "picture", "url": "http://elsewhere.example/x", "title": "Poster", "width": 720, "height": 960})
    s.on_server({"type": "picture", "url": "https://cloud.example/box/v1/pictures/abc", "title": "Poster", "width": 720, "height": 960})
    one = ear.next("picture")
    check("a picture, by a safe link only", one["url"].endswith("/abc") and (one["title"], one["w"], one["h"]) == ("Poster", 720, 960))
    s.on_server({"type": "job", "running": True, "what": "deck"})
    d.job_running, d.meeting = True, object()
    st = ear.next("state")
    check("what is being made", st["making"] == "deck" and st["job"])
    check("a meeting counts its seconds", st["meeting"] == 0)
    s.on_server({"type": "stop_audio"})
    check("stopped", ear.next("stop") is not None)
    ear.sock.close()
    for _ in range(20):
        s.set()
        s.level(0.4)
    check("a screen that is gone hurts nobody", True)
    s.close()


def both():
    seen = []
    one = SimpleNamespace(set=lambda *a, **k: seen.append("set"), level=lambda v: seen.append("level"), flash=lambda *a: seen.append("flash"),
                          close=lambda: seen.append("close"))
    b = Both(None, one, one)
    b.set("idle", cloud=True), b.level(0.1), b.flash((1, 2, 3), 1), b.close()
    check("the light and the screen are told as one, and a missing one is left out", seen == ["set"] * 2 + ["level"] * 2 + ["flash"] * 2 + ["close"] * 2)


async def hello():
    asked, got = [], []

    class Talk:
        ended = None

        def __init__(self, cloud, identity, *, on_sound=None, on_event=None, **more):
            asked.append(more)

    async def heard(m):
        got.append(m)
    v = BoxVoice("https://cloud.example", None, on_json=heard, talk_factory=Talk)
    v._pump_mic = v._watch_talk = lambda talk: asyncio.sleep(0)
    v._call()
    v.screen = lambda: True
    v._call()
    check("the cloud hears of a screen only when somebody can see her", "screen" not in asked[0] and asked[1].get("screen") is True and asked[1]["cut"])
    check("and that it can show a picture", "pictures" not in asked[0] and asked[1].get("pictures") is True)
    v.doing = lambda: "make_tea"
    v._call()
    check("and of what she was doing there", "doing" not in asked[1] and asked[2].get("doing") == "make_tea" and asked[2]["screen"])

    class Old(Talk):
        def __init__(self, cloud, identity, *, on_sound=None, on_event=None, cut=False, pause=False):
            asked.append({"cut": cut, "pause": pause})
    v._factory = Old
    check("an older copy of the library still talks", v._call() and asked[-1] == {"cut": True, "pause": True})
    for ev in ({"type": "ready", "language": "hindi", "about": "deck"}, {"type": "move", "move": "wave"}, {"type": "working", "tools": ["x"]},
               {"type": "job", "running": True, "what": "deck"}, {"type": "hearing", "text": "Kanpur"},
               {"type": "picture", "url": "https://cloud.example/p", "title": "Poster", "width": 720, "height": 960}):
        await v._on_event(ev)
    kinds = {m["type"]: m for m in got}
    check("language, reason, move, tools and what is made come through", kinds["language"]["language"] == "hindi" and kinds["about"]["what"] == "deck"
          and kinds["move"]["move"] == "wave" and kinds["tool.call"]["tools"] == ["x"] and kinds["job"]["what"] == "deck"
          and kinds["hearing"]["text"] == "Kanpur" and kinds["picture"]["url"] == "https://cloud.example/p" and kinds["picture"]["width"] == 720)


async def browser():
    b = skills.Browser()
    ours = {"type": "page", "url": "http://127.0.0.1:8746/", "webSocketDebuggerUrl": "ws://none"}
    frame = {"type": "iframe", "url": "https://cloud.example/player?box=1", "webSocketDebuggerUrl": "ws://frame"}
    b._targets = lambda: [ours, frame]
    try:
        await b.cdp("Page.navigate", {"url": "https://example.com"})
        away = True
    except RuntimeError:
        away = False
    check("her own page is never led away", not away)
    t = tube.Tube(b, "https://cloud.example/player?box=1")
    check("the player is found inside the screen's page", t._tab() is frame and t.framed)
    b._targets = lambda: [ours, {**frame, "type": "page"}]
    check("or in a tab of its own, as before", t._tab()["type"] == "page" and not t.framed)


logging.disable(logging.CRITICAL)
told()
both()
asyncio.run(hello())
asyncio.run(browser())
print(f"{ok}/{total}")
sys.exit(ok != total)
