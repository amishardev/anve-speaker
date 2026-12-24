#!/usr/bin/env python3
"""The talk log on the speaker (ANVE Box D282): what is noted, which sound is kept, and that a kept clip played
to the listener again gives the very same decisions. No network and no sound card.

    python tools/talklog_test.py
"""
import asyncio
import json
import sys
import tempfile
import time
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import cutin_test as T  # noqa: E402
from anve_device.cutin import Listener, Net, Recorder  # noqa: E402
from anve_device.statepack import copied, pack, unpack  # noqa: E402
from anve_device.talklog import Trail  # noqa: E402

ok = total = 0
NET = str(Path(__file__).resolve().parent.parent / "anve_device" / "cutin.npz")


def check(name, cond, detail=""):
    global ok, total
    total += 1
    ok += bool(cond)
    print(("  ok   " if cond else "  FAIL ") + name + (f"   [{detail}]" if detail and not cond else ""))


def a_talk():
    """Her voice in a room, and somebody speaking over it from the 13th second."""
    lines = T.lines()
    her = np.concatenate([np.concatenate([q, np.zeros(14000)]) for q in lines[1:]] * 6)[:18 * 48000]
    her = her / np.std(her[np.abs(her) > 0.01]) * 0.12
    mic = T.played(her, T.room())
    who = np.interp(np.arange(0, len(lines[0]), 0.82), np.arange(len(lines[0])), lines[0])[:2 * 48000]
    mic[13 * 48000:13 * 48000 + len(who)] += who / np.std(who[np.abs(who) > 0.01]) * 0.1
    n = min(len(mic), len(her)) // 960 * 960
    rng = np.random.default_rng(3)
    mic = mic[:n] + rng.normal(0, 0.0004, n)
    return (np.stack([np.clip(mic, -1, 1), np.clip(her[:n], -1, 1)], 1) * 32767).astype("<i2")


def test_replay(folder):
    print("a clip, played again")
    sound = a_talk()
    ears, recorder = Listener(Net(NET), None, None, True), Recorder(str(folder))
    recorder.live = 10 ** 9
    said, cost = [], []
    for k in range(len(sound) // 960):
        piece = sound[k * 960:(k + 1) * 960]
        t = time.perf_counter()
        recorder.feed(piece.tobytes(), ears)
        cost.append(time.perf_counter() - t)
        x = piece.astype(np.float64)
        word = ears.feed(x[:, 0], x[:, 1])
        if word:
            json.dumps(ears.numbers())                       # they go to the speaker's program as text
            said.append((k, word))
            if word == "stop" and not recorder.wanted and not list(folder.glob("*.json")):
                recorder.order({"clip": "abc123", "talk": "t", "why": "pause", "before": 6, "after": 3})
    for _ in range(200):
        if (folder / "abc123.clip.json").exists():
            break
        time.sleep(0.05)
    about = json.loads((folder / "abc123.clip.json").read_text())
    check("the clip, what the listener knew, and what it is about are kept",
          (folder / "abc123.wav").exists() and (folder / "abc123.npz").exists() and about["why"] == "pause" and 8.5 < about["seconds"] < 11.5, str(about))
    with wave.open(str(folder / "abc123.wav")) as w:
        clip = np.frombuffer(w.readframes(w.getnframes()), "<i2").reshape(-1, 2)
        check("both sounds, as the listener gets them", w.getnchannels() == 2 and w.getframerate() == 48000)
    again = unpack((folder / "abc123.npz").read_bytes(), Listener(Net(NET), None, None, True))
    first = again.k
    twice = []
    for k in range(len(clip) // 960):
        x = clip[k * 960:(k + 1) * 960].astype(np.float64)
        word = again.feed(x[:, 0], x[:, 1])
        if word:
            twice.append((first + k, word))
    end = first + len(clip) // 960
    check("played to the listener again, it decides exactly the same, step by step", twice and twice == [s for s in said if first <= s[0] < end],
          f"{twice[:6]} / {[s for s in said if first <= s[0] < end][:6]}")
    size = (folder / "abc123.npz").stat().st_size
    check("what it knew takes little room", size < 3_000_000, f"{size}")
    worst = sorted(cost)[-3:]
    check("keeping it never takes long enough to miss a step (20 ms)", max(cost) < 0.012, f"{[round(c * 1000, 1) for c in worst]} ms")
    print(f"       (a kept state: {size // 1024} kB, {1000 * max(cost):.1f} ms at worst, {1000 * sum(cost) / len(cost):.3f} ms a step)")


def test_state():
    print("a kept state")
    ears = Listener(Net(NET), None, None, True)
    data = pack(copied(ears))
    back = unpack(data, Listener(Net(NET), None, None, True))
    check("a listener comes back whole", back.k == ears.k and len(back.clean) == len(ears.clean) and type(back.follow).__name__ == "Follow")
    from anve_device import statepack
    try:
        statepack._back({"~o": "Popen", "has": {}}, {}, ears)
        check("a state can't name anything else to make", False)
    except ValueError:
        check("a state can't name anything else to make", True)


async def test_trail(folder):
    print("what is noted")
    asked, now = [], [1000.0]
    trail = Trail(folder, clip=asked.append, clock=lambda: now[0])

    def frames(n, playing=False, speech=False):
        for _ in range(n):
            now[0] += 0.04
            trail.frame(playing, speech, -30.0)
    trail.note("wake_near", score=0.4)
    frames(50, speech=True)
    trail.clip("pause")
    check("outside a talk nothing is kept but the last seconds, and no sound", trail.events == [] and asked == [] and not list(folder.glob("*")))
    now[0] += 30
    trail.note("wake", score=0.9)
    now[0] += 1.0
    trail.begin("talk-1")
    check("a talk begins with what woke her, not with what was 30 s ago", [e["kind"] for e in trail.events] == ["wake"] and trail.events[0]["talk"] == "talk-1")
    began = now[0]
    frames(2, speech=True)
    frames(3)
    frames(25, speech=True)
    frames(20)
    speech = [e for e in trail.events if e["kind"] == "speech"]
    check("speech from its first frame to its last, a click left out", [e["on"] for e in speech] == [True, False]
          and abs(speech[0]["at"] - (began + 0.24)) < 0.05 and abs(speech[1]["at"] - (began + 1.2)) < 0.05, str(speech))
    frames(70)
    check("she hasn't answered for 2.5 s: that silence is recorded, once", [a["why"] for a in asked] == ["silence"], str(asked))
    frames(25, playing=True)
    trail.clip("pause", id=1)
    trail.clip("pause", id=2)
    check("one clip of a kind at a time", [a["why"] for a in asked] == ["silence", "pause"] and asked[1]["about"] == {"id": 1})
    frames(100)
    check("a silence after her own words is nobody's fault: no clip", len(asked) == 2)
    trail.end("over")
    await asyncio.sleep(0.3)
    [file] = folder.glob("*.events.json")
    kept = json.loads(file.read_text())
    check("the talk is one file, and says that it is closed", kept[-1]["kind"] == "closed" and {e["talk"] for e in kept} == {"talk-1"} and not trail.on)
    (folder / "x1.flac").write_bytes(b"f")
    (folder / "x1.npz").write_bytes(b"n")
    (folder / "x1.clip.json").write_text(json.dumps({"talk": "talk-1", "why": "pause", "at": 5.0, "seconds": 10, "about": {"id": 1}}))
    items = trail.waiting()
    check("the events go first, then each clip with what the listener knew", [i.kind for i in items] == ["events", "clip", "state"] and items[1].about["clip"] == "x1")
    for item in items:
        trail.gone(item)
    check("what the cloud has is off the card", [p.name for p in folder.glob("*")] == ["logged"])
    trail.note("x", bad=object())
    trail.begin("t2")
    trail.note("x", bad=object())
    trail.end()
    check("something that can't be written never disturbs the talk", not trail.on)


async def test_long_talk(folder):
    print("a long talk")
    from anve_device import talklog
    trail, asleep = Trail(folder), asyncio.sleep
    talklog.SAVE_S, was = 0.0, talklog.SAVE_S
    trail.begin("t")
    trail.note("wake")
    talklog.asyncio.sleep = lambda s: asleep(0.02)           # its rounds, quicker
    try:
        task = asyncio.create_task(trail.run("http://127.0.0.1:9", None, lambda: True))
        await asleep(0.4)
        task.cancel()
    finally:
        talklog.asyncio.sleep, talklog.SAVE_S = asleep, was
    kept = list(folder.glob("*.events.json"))
    check("its notes are on the card before it is over", len(kept) == 1 and trail.on and not trail.events, str(kept))


async def test_net(folder):
    print("the network")
    from anve_device import netwatch as N
    from anve_device.talklog import LOGGED, net_notes
    check("nmcli's lines, with a colon inside a field", N.fields("*:AA\\:BB\\:CC:6:130 Mbit/s:63:My\\: net") == ["*", "AA:BB:CC", "6", "130 Mbit/s", "63", "My: net"])
    proc = "Inter-| sta-|   Quality\n wlan0: 0000   47.  -63.  -256        0      0      0    527      0        3\n"
    check("the Wi-Fi's strength and retries", N.wireless(proc, "wlan0") == {"signal_dbm": -63, "wifi_retries": 527, "wifi_missed": 3}, str(N.wireless(proc, "wlan0")))
    ping = "4 packets transmitted, 3 received, 25% packet loss, time 602ms\nrtt min/avg/max/mdev = 5.576/7.852/11.484/2.595 ms"
    check("the router's answers", N.pinged(ping) == {"router_loss": 25, "router_ms": 7.9, "router_worst_ms": 11.5})
    check("a router that never answers", N.pinged("4 packets transmitted, 0 received, 100% packet loss, time 3060ms")["router_loss"] == 100)

    told, now = [], [1000.0]
    trail = Trail(folder / "a", clock=lambda: now[0])
    trail.net("wifi", {"what": "lost"})
    net_notes(folder / "a")("line_closed", {"line": "link"})
    check("on a box nobody logs, nothing is kept", trail._net == [] and not (folder / "a").exists())
    trail.begin("t")
    trail.net("line_quality", {"rtt_ms": 30})
    check("a line's state is in the talk and by itself", trail.events[-1]["talk"] == "t" and trail._net[0]["talk"] == "" and trail._net[0]["net"])
    trail.end()
    trail._write_net()
    await asyncio.sleep(0.3)
    net_notes(folder / "a")("line_closed", {"line": "link", "up_s": 5})
    names = sorted(p.name for p in (folder / "a").glob("*.events.json"))
    check("both programs' notes wait together", len(names) == 3 and any("link" in n for n in names) and (folder / "a" / LOGGED).exists(), str(names))
    check("the box remembers that it is logged", Trail(folder / "a").logged)
    trail.clear()
    check("...until the cloud says it isn't", not Trail(folder / "a").logged)

    watch, way = N.NetWatch(lambda k, f: told.append((k, f)), "http://127.0.0.1:1", root=folder), {}

    async def link():
        return dict(way)

    async def wifi():
        return {"signal_dbm": -60}
    watch.link, watch.wifi = link, wifi
    for state in ({"up": True, "router": "r", "address": "a", "changes": 2}, {"up": False, "router": "", "address": "", "changes": 3},
                  {"up": True, "router": "r", "address": "b", "changes": 4}, {"up": True, "router": "r", "address": "b", "changes": 6},
                  {"up": True, "router": "q", "address": "b", "changes": 6}, {"up": True, "router": "q", "address": "b", "changes": 6}):
        way = state
        await watch.look()
    check("Wi-Fi lost, back, blinked and moved to another router", [f["what"] for _, f in told] == ["lost", "back", "blinked", "moved"]
          and told[3][1]["new_router"] and told[1][1]["away_s"] is not None, str(told))
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    good = await N.NetWatch(None, f"http://127.0.0.1:{port}").probe()
    bad = await N.NetWatch(None, "http://127.0.0.1:9").probe()
    server.close()
    check("how many new calls get through", (good["tried"], good["answered"]) == (3, 3) and good["cloud_ms"] is not None and (bad["tried"], bad["answered"]) == (3, 0), f"{good} {bad}")
    told.clear()
    await watch.sample()
    json.dumps(told)
    check("a look at the whole way", told[0][0] == "net" and {"signal_dbm", "tried", "router_ms"} <= set(told[0][1]), str(told))


def main():
    with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
        test_state()
        test_replay(Path(a))
        asyncio.run(test_trail(Path(b)))
    with tempfile.TemporaryDirectory() as c:
        asyncio.run(test_net(Path(c)))
    with tempfile.TemporaryDirectory() as d:
        asyncio.run(test_long_talk(Path(d)))
    print(f"{ok} of {total} passed")
    return 0 if ok == total else 1


if __name__ == "__main__":
    sys.exit(main())
