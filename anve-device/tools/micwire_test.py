#!/usr/bin/env python3
"""Does the echo canceller listen to the microphone it was given? (playback.miswired, EchoCancel._wire)
No sound and no PipeWire: `pw-link` is played by a stand-in.

    python tools/micwire_test.py
"""
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from anve_device import playback  # noqa: E402
from anve_device.playback import EchoCancel, miswired  # noqa: E402

ok = total = 0


def check(name, cond, detail=""):
    global ok, total
    total += 1
    ok += bool(cond)
    print(("  ok   " if cond else "  FAIL ") + name + (f"   [{detail}]" if detail and not cond else ""))


MIC, ADAPTER, IN = "anve_mic_true:capture_MONO", "alsa_input.usb-GeneralPlus_USB_Audio_Device-00.mono-fallback:capture_MONO", "anve_ec_capture:input_MONO"
RIGHT = f"""{MIC}
  |-> {IN}
{IN}
  |<- {MIC}
anve_ec_source:capture_MONO
  |-> anve-capture:input_MONO
anve-capture:input_MONO
  |<- anve_ec_source:capture_MONO
"""
WRONG = RIGHT.replace(MIC, ADAPTER)                         # what the owner's box had after a power-on


class PwLink:
    """`pw-link` for the test: keeps the links, and can refuse to make one."""

    def __init__(self, links, refuse=False, mic=True):
        self.links, self.refuse, self.mic, self.calls = set(links), refuse, mic, []

    def __call__(self, cmd, **_):
        self.calls.append(cmd)
        out = ""
        if cmd[1] == "-i":
            out = f"{IN}\nanve-capture:input_MONO\nanve_cutin:input_FL\n"
        elif cmd[1] == "-o":
            out = (f"{MIC}\n" if self.mic else "") + f"{ADAPTER}\nanve_ec_source:capture_MONO\n"
        elif cmd[1] == "-l":
            for a, b in sorted(self.links):
                out += f"{b}\n  |<- {a}\n"
        elif cmd[1] == "-d":
            self.links.discard((cmd[2], cmd[3]))
        elif not self.refuse:
            self.links.add((cmd[1], cmd[2]))
        return subprocess.CompletedProcess(cmd, 0, out, "")


def main():
    print("which links are wrong")
    check("the right microphone: nothing to do", miswired(RIGHT, [IN], [MIC]) == ([], []))
    check("another microphone: ours is linked, the other taken away", miswired(WRONG, [IN], [MIC]) == ([(MIC, IN)], [(ADAPTER, IN)]),
          str(miswired(WRONG, [IN], [MIC])))
    both = RIGHT.replace(f"  |<- {MIC}", f"  |<- {MIC}\n  |<- {ADAPTER}")
    check("ours and another at once: the other is taken away", miswired(both, [IN], [MIC]) == ([], [(ADAPTER, IN)]))
    check("no microphone at all (it waits for its own): ours is linked", miswired("", [IN], [MIC]) == ([(MIC, IN)], []))
    check("nothing known about the microphone: nothing is touched", miswired(WRONG, [IN], []) == ([], []))
    stereo = ["anve_ec_capture:input_FL", "anve_ec_capture:input_FR"]
    check("a canceller with two inputs and a microphone with one: both get it",
          miswired("", stereo, [MIC]) == ([(MIC, stereo[0]), (MIC, stereo[1])], []))

    print("the canceller's own check")
    ec = EchoCancel("mic", "speaker")
    ec.mic = "anve_mic_true"
    real, playback.subprocess.run = playback.subprocess.run, None
    try:
        playback.subprocess.run = pw = PwLink({(ADAPTER, IN)})
        check("the wrong microphone is put right, and it says so", ec._wire() and pw.links == {(MIC, IN)} and ec.rewired == 1, str(pw.links))
        n = len(pw.calls)
        check("all right: it only looks", ec._wire() and ec.rewired == 1 and not [c for c in pw.calls[n:] if c[1] not in ("-i", "-o", "-l")])
        playback.subprocess.run = pw = PwLink(set())
        check("linked to nothing: ours is linked", ec._wire() and pw.links == {(MIC, IN)})
        playback.subprocess.run = pw = PwLink({(ADAPTER, IN)}, refuse=True)
        check("it cannot be put right: it says so, so that the canceller is loaded again", ec._wire() is False)
        playback.subprocess.run = pw = PwLink({(ADAPTER, IN)}, mic=False)
        check("the microphone is away: nothing is touched", ec._wire() and pw.links == {(ADAPTER, IN)})

        def gone(cmd, **_):
            raise OSError("no pw-link")
        playback.subprocess.run = gone
        check("pw-link cannot be run: no reason to load anything again", ec._wire() is True)
    finally:
        playback.subprocess.run = real
    check("the canceller still asks for its microphone by name",
          'node.name = "anve_ec_capture" target.object = "anve_mic_true" }' in ec._args(), ec._args()[:300])
    print(f"{ok} of {total} passed")
    return 0 if ok == total else 1


if __name__ == "__main__":
    sys.exit(main())
