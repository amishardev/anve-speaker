"""The watchman (anve_device/watchman.py): when it restarts the Pi, when it doesn't, and the microphone.
    python tools/watchman_test.py"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from anve_device import watchman as W  # noqa: E402

n = 0


def check(what, ok):
    global n
    n += 1
    if not ok:
        print("FAILED:", what)
        sys.exit(1)


class World:
    def __init__(self, folder):
        self.now, self.gone, self.silent, self.visual, self.mic, self.done = 1e9, False, False, "READY", "enabled", []
        self.said = []
        self.man = W.Watchman(gone=lambda: self.gone, silent=lambda: self.silent,
                              look=lambda: {"visual": self.visual, "dims": {"microphone": self.mic}},
                              port=lambda: Path("port"), replug=lambda _p: None, restart=lambda: None,
                              say=self.said.append, clock=lambda: self.now, history=Path(folder) / "history")

    def go(self, seconds):
        for _ in range(int(seconds / W.EVERY)):
            self.now += W.EVERY
            did = self.man.round()
            if did:
                self.done.append(did)
        return self.done


with tempfile.TemporaryDirectory() as folder:
    w = World(folder)
    check("nothing to do", w.go(3600) == [])
    w.gone = True
    check("not at once: it may come back", w.go(90) == [])
    w.gone = False
    w.go(60)
    w.gone = True
    check("a moment's absence starts the count again", w.go(120) == [])
    check("two minutes gone: a restart", w.go(30) == ["restart"])
    again = World(folder)       # the Pi has started again, and it hangs once more
    again.now, again.gone = w.now + 600, True
    check("a second time too", again.go(300)[:1] == ["restart"])
    third = World(folder)
    third.now, third.gone = again.now + 600, True
    check("not all night", third.go(3600) == [] and any("needs a person" in one for one in third.said))
    check("said once", sum("needs a person" in one for one in third.said) == 1)
    later = World(folder)
    later.now, later.gone = again.now + W.WITHIN + 60, True
    check("another day, again", later.go(300)[:1] == ["restart"])

with tempfile.TemporaryDirectory() as folder:
    w = World(folder)
    w.gone, w.visual = True, "SPEAKING"
    check("never in a talk", w.go(600) == [])
    w.visual = "READY"
    check("right after it", w.go(30) == ["restart"])

with tempfile.TemporaryDirectory() as folder:
    w = World(folder)
    w.silent = True
    check("a silent microphone is switched off and on", w.go(60) == ["replug"])
    check("and given time", w.go(90) == ["replug"])
    check("three times an hour at most", w.go(1800) == ["replug"] * 3 and "needs a person" in w.said[-1])
    m = World(folder)
    m.silent, m.mic = True, "muted"
    check("not when its owner muted it", m.go(3600) == [])

with tempfile.TemporaryDirectory() as folder:
    chip = Path(folder) / "config"
    check("no such chip here", W.chip_gone(chip) is False)
    chip.write_bytes(bytes.fromhex("e41d0100"))
    check("it answers", W.chip_gone(chip) is False)
    chip.write_bytes(b"\xff" * 64)
    check("it doesn't", W.chip_gone(chip) is True)
print(f"all {n} checks passed")
