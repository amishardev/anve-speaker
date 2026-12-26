#!/usr/bin/env python3
"""Somebody speaks over the speaker's own music (main.Device._over_music): the song goes down, what they said is
read, and it is stopped, answered, or brought back. No sound, no recogniser, no cloud: stand-ins.

    .venv/bin/python tools/over_music_test.py
"""
import asyncio
import logging
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from collections import deque
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from anve_device.main import FRAME, Device  # noqa: E402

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


def speaker(heard: dict, speaks_for: float = 0.4):
    """A speaker that plays a song. heard: what the recogniser reads. The person goes on for `speaks_for` seconds."""
    sent = []

    async def send(obj):
        sent.append(obj)
        return True

    async def send_audio(pcm):
        sent.append(len(pcm))
        return True

    d = SimpleNamespace(
        media=Media(), index=16000, voiced=0, _near=True, heard_buf=deque(maxlen=150), streaming=False, srv={"cloud": 0, "s": "idle"},
        pool=ThreadPoolExecutor(1), wake_t=0.0, stats={"wakes": 0}, trail=SimpleNamespace(note=lambda *a, **k: None), body=None, ring=None,
        spotter=SimpleNamespace(over_music=lambda pcm: {"stop": "", "wake": False, "end_s": 0.0, "how": "words", "text": "x", "score": 0.5, "ms": 1, **heard},
                                says_stop=lambda pcm: ""),
        client=SimpleNamespace(send=send, send_audio=send_audio), playback=SimpleNamespace(play=lambda pcm: sent.append("sound"), flush=lambda: None),
        cfg={"wake": {"word": "Hey ANVE"}}, turn=SimpleNamespace(start=lambda **k: sent.append(k)), segmenter=SimpleNamespace(reset=lambda: None),
        look=lambda: None, chimed_at=0.0, send_from=None, _stop_task=None, drop_reply_until=0.0, _diagnosing=lambda: False)
    for name in ("_over_music", "_woken", "_stop_music_now", "_stop_watch"):
        setattr(d, name, getattr(Device, name).__get__(d))
    d._spoken = lambda pcm: len(pcm) > 16000

    async def room():
        end = time.monotonic() + speaks_for
        while time.monotonic() < end + 1.5:
            await asyncio.sleep(0.04)
            d.index += FRAME
            d.heard_buf.append(b"\1\0" * FRAME)
            d.voiced += time.monotonic() < end
            d._near = time.monotonic() < end

    d.room = asyncio.ensure_future(room())
    return d, sent


async def main():
    words = b"\2\0" * 9600                                          # 0.6 s, as the listener had them
    d, sent = speaker({"stop": "ruko"})
    t0 = time.monotonic()
    await d._over_music(words)
    check("\"Hey ANVE, ruko\": the song goes down, then stops", d.media.did == ["down", "pause"] and {"type": "interrupt"} in sent, d.media.did)
    check("... within a second and a half of the last word", time.monotonic() - t0 < 1.9, round(time.monotonic() - t0, 2))

    d, sent = speaker({"wake": True, "end_s": 0.5, "text": "hey anve ye gaana skip"}, speaks_for=1.0)
    await d._over_music(words)
    check("her name: a talk opens, with what they said after it", {"type": "wake", "word": "Hey ANVE", "score": 0.5} in sent
          and sum(x for x in sent if isinstance(x, int)) > 16000 and {"waiting": False} in sent, sent[:3])
    check("... the song stays down, and the microphone goes on from there", d.media.did == ["down"] and d.streaming and d.send_from)

    d, sent = speaker({"wake": True, "end_s": 1.0, "how": "words"}, speaks_for=0.1)
    await d._over_music(words)
    check("only her name: she waits for the request", {"waiting": True} in sent, sent)

    d, sent = speaker({})
    await d._over_music(words)
    check("not for her: the song comes back, and nothing leaves the speaker", d.media.did == ["down", "up"] and not sent, (d.media.did, sent))

    d, sent = speaker({"wake": True})
    asyncio.get_running_loop().call_later(0.2, lambda: setattr(d, "streaming", True))
    await d._over_music(words)
    check("woken the usual way meanwhile: left alone", d.media.did == ["down"] and not sent)

    d, sent = speaker({"stop": "stop"}, speaks_for=9)
    t0 = time.monotonic()
    await d._over_music(words)
    check("somebody who talks on and on is waited for three seconds at most", time.monotonic() - t0 < 4.2 and "pause" in d.media.did)
    d.room.cancel()
    print(f"\n{ok}/{total} " + ("ALL OK" if ok == total else "FAILED"))
    return ok == total


if __name__ == "__main__":
    logging.basicConfig(level=logging.ERROR)
    sys.exit(0 if asyncio.run(asyncio.wait_for(main(), 60)) else 1)
