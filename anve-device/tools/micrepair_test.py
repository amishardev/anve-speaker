#!/usr/bin/env python3
"""How the corrected microphone is handed on (anve_device/micrepair.py) and hooked in
(playback.EchoCancel), with no PipeWire and no sound: a few seconds.

    python tools/micrepair_test.py"""
import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from anve_device import micrepair, playback  # noqa: E402
from anve_device.config import DEFAULTS  # noqa: E402
from anve_device.micrepair import FILL, MOST, PIECE, TOO_MUCH, Beat, Outlet  # noqa: E402

passed = failed = 0


def check(name: str, ok: bool, more: str = ""):
    global passed, failed
    passed, failed = passed + bool(ok), failed + (not ok)
    print(f"  {'ok  ' if ok else 'FAIL'} {name}{': ' + str(more) if more != '' else ''}")


class Pipe:
    """Stands in for pw-play's pipe: what waits in it, and what was taken out."""

    def __init__(self):
        self.held, self.taken = b"", b""
        self.out = Outlet(0, waiting=lambda: len(self.held), write=self._write)
        self.give = self.out.give

    def _write(self, _fd, piece):
        self.held += piece

    @property
    def inside(self) -> int:
        return len(self.held)

    def take(self, n=PIECE):
        self.taken, self.held = self.taken + self.held[:n], self.held[n:]


def outlet():
    print("handing the sound on")
    p = Pipe()
    for i in range(500):
        p.give(bytes([1]) * PIECE)
    check("while nobody listens, old sound does not queue up", p.inside <= FILL + TOO_MUCH + PIECE, f"{p.inside / PIECE * 10:.0f} ms waiting")
    p = Pipe()
    p.give(bytes(PIECE))
    for i in range(300):
        p.take()
        p.give(bytes([i % 250 + 1]) * PIECE)
    p.take(1 << 16)
    got = p.taken[FILL:]
    want = b"".join(bytes([i % 250 + 1]) * PIECE for i in range(300))
    check("with a listener, every piece goes through, in order", got == want and p.out.gaps == 0, f"{len(got) // PIECE} pieces")
    p.take(1 << 16)
    p.give(bytes([7]) * PIECE)
    check("run dry once, it builds a bigger reserve", p.out.gaps == 1 and p.inside == FILL + 2 * PIECE)
    for i in range(40):
        p.take(1 << 16)
        p.give(bytes([7]) * PIECE)
    check("but never without end", p.inside == MOST + PIECE, f"{p.inside / PIECE * 10:.0f} ms")
    for i in range(100):
        p.give(bytes([9]) * PIECE)
    stale = p.inside
    p.take(1 << 16)
    p.give(bytes([5]) * PIECE)
    check("a listener who comes back later is not far behind", stale <= MOST + TOO_MUCH + PIECE and p.out.flowing, f"{stale / PIECE * 10:.0f} ms at worst")


def beats():
    print("keeping the beat over a restart")
    with tempfile.TemporaryDirectory() as d:
        b = Beat(str(Path(d) / "beat.json"))
        check("nothing kept yet", b.get("mic one") is None)
        b.put("mic one", 110.7012)
        b.put("mic two", 90.0)
        check("each microphone has its own", (Beat(b.path).get("mic one"), Beat(b.path).get("mic two")) == (110.701, 90.0))
        Path(b.path).write_text("{ broken")
        check("a damaged file is no trouble", b.get("mic one") is None)
        b.put("mic one", 110.0)
        check("and is written afresh", b.get("mic one") == 110.0)
    check("no file at all is no trouble", Beat("").get("x") is None and Beat("").put("x", 1.0) is None)


class Child:
    def __init__(self, code=None):
        self.returncode, self.ended = code, False

    def terminate(self):
        self.returncode, self.ended = 0, True

    kill = terminate

    async def wait(self):
        return self.returncode


async def hooked():
    print("in front of the echo canceller")
    check("off unless asked for", DEFAULTS["audio"]["mic_clock_repair"] is False
          and playback.EchoCancel("a", "b").clock_repair is False)
    keep = asyncio.create_subprocess_exec, playback.find_node, asyncio.sleep
    started = []

    async def quick(_):
        await keep[2](0)
    try:
        asyncio.sleep = quick
        for child, there, name, want in (
                (Child(), True, "it listens to the corrected microphone", micrepair.NODE),
                (Child(code=1), False, "if the repair ends at once, the plain microphone is used", "real_mic"),
                (Child(), False, "if its microphone never appears, the plain one is used", "real_mic")):
            async def spawn(*a, **k):
                started.append(a)
                return child
            asyncio.create_subprocess_exec = spawn
            playback.find_node = lambda kind, match: match if there else None
            ec = playback.EchoCancel("real", "spk", clock_repair=True)
            got = await ec._corrected("real_mic")
            check(name, got == want and (ec._repair is child) == (want == micrepair.NODE)
                  and (want == micrepair.NODE or child.returncode is not None))
            ec.mic, ec.speaker = got, "spk"
            check("  and the canceller is told so", f'target.object = "{want}"' in ec._args())
        check("the repair is told which microphone", "real_mic" in started[0] and "anve_device.micrepair" in started[0])
    finally:
        asyncio.create_subprocess_exec, playback.find_node, asyncio.sleep = keep


if __name__ == "__main__":
    outlet()
    beats()
    asyncio.run(hooked())
    print(f"{passed}/{passed + failed} passed")
    sys.exit(1 if failed else 0)
