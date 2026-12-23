"""The corrected microphone: a small program of its own, between the real microphone and the
echo canceller.

    python -m anve_device.micrepair --mic <the microphone's PipeWire node name>

It records the real microphone, puts it back on true time (micclock.py) and offers the
result to PipeWire as one more microphone, `anve_mic_true`. playback.EchoCancel starts it
when `[audio] mic_clock_repair = true` and lets the echo canceller listen to that one. It is
a program of its own so that its work never holds up the speaker's, and it runs all the
time: by the time somebody speaks, it has long learnt the microphone's beat.

It ends when the microphone goes away or either side of it stops; EchoCancel then starts
everything afresh."""
import argparse
import json
import logging
import os
import select
import signal
import subprocess
import sys
import time

from .first import first
from .micclock import RATE, MicClock

NODE = "anve_mic_true"
PIECE = 480 * 2            # bytes: 10 ms
FILL, MOST = 3 * PIECE, 12 * PIECE    # kept ready for PipeWire, so a late moment here is not heard there: 30 ms,
                           # and 10 ms more each time that was not enough (up to 120)
TOO_MUCH = 12 * PIECE      # this much more waiting means nobody reads: let go of it

log = logging.getLogger("anve.micrepair")


class Outlet:
    """Writes to pw-play's pipe with a small, steady reserve. While nobody records from the
    corrected microphone PipeWire reads nothing: new sound is then let go, not queued up,
    or whoever comes next would hear everything late."""

    def __init__(self, fd: int, waiting=None, write=os.write):
        self.fd, self.flowing, self.gaps, self.fill = fd, False, 0, FILL
        self.waiting, self.write = waiting or self._waiting, write

    def _waiting(self) -> int:
        import fcntl
        import struct
        import termios
        return struct.unpack("i", fcntl.ioctl(self.fd, termios.FIONREAD, b"\0" * 4))[0]

    def give(self, piece: bytes):
        left = self.waiting()
        if self.flowing and left > self.fill + TOO_MUCH:
            self.flowing = False
        if not self.flowing:
            if left >= self.fill:
                return
            self.write(self.fd, b"\0" * (self.fill - left - left % 2))
            self.flowing = True
            return
        if left == 0:                                       # it ran dry: build the reserve again
            self.gaps += 1
            self.fill = min(self.fill + PIECE, MOST)
            piece = b"\0" * self.fill + piece
        self.write(self.fd, piece)


class Beat:
    """The beat learnt for each microphone, kept over a restart."""

    def __init__(self, path: str | None):
        self.path = path

    def get(self, mic: str) -> float | None:
        try:
            return float(json.load(open(self.path))[mic])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def put(self, mic: str, beat: float):
        if not self.path:
            return
        try:
            known = json.load(open(self.path))
        except (OSError, ValueError):
            known = {}
        known[mic] = round(beat, 3)
        try:
            with open(self.path + ".new", "w") as f:
                json.dump(known, f)
            os.replace(self.path + ".new", self.path)
        except OSError:
            log.warning("the microphone's beat could not be kept in %s", self.path)


def _end_with_me():
    """For a child: ends when this program does, however it ends. pw-play would otherwise stay behind
    as a second, silent `anve_mic_true` (it only sees that its sound has ended when somebody listens)."""
    import ctypes
    ctypes.CDLL(None).prctl(1, signal.SIGTERM)              # PR_SET_PDEATHSIG


def run(mic: str, name: str, state: str | None) -> int:
    import numpy as np
    raw = ["--raw", "--rate", str(RATE), "--channels", "1", "--format", "s16", "--latency", "10ms"]
    record = subprocess.Popen(
        [*first("pw-record"), *raw, "--target", mic, "-P",
         json.dumps({"node.name": "anve_mic_raw", "node.dont-reconnect": True}), "-"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, preexec_fn=_end_with_me)
    offer = subprocess.Popen(
        [*first("pw-play"), *raw, "--target", "0", "-P",
         json.dumps({"node.name": name, "media.class": "Audio/Source",
                     "node.description": "ANVE mic, on true time"}), "-"],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, preexec_fn=_end_with_me)
    beats = Beat(state)
    clock, outlet = MicClock(period=beats.get(mic)), Outlet(offer.stdin.fileno())
    kept, was, told, busy, since = clock.known, None, time.monotonic(), 0.0, time.monotonic()
    fd, have, began, spent = record.stdout.fileno(), b"", time.monotonic(), 0.0
    log.info("correcting %s%s", mic, f" (its beat was {kept:.2f} before)" if kept else "")
    try:
        while offer.poll() is None:
            if not select.select([fd], [], [], 5.0)[0]:
                log.warning("the microphone has sent nothing for 5 s")
                return 1
            got = os.read(fd, 1 << 16)
            if not got:
                log.warning("the microphone is gone")
                return 1
            have += got
            t = time.monotonic()
            while len(have) >= PIECE:
                piece, have = have[:PIECE], have[PIECE:]
                out = clock.feed(np.frombuffer(piece, dtype="<i2"))
                outlet.give(np.clip(np.round(out), -32768, 32767).astype("<i2").tobytes())
            now = time.monotonic()
            busy += now - t
            spent += now - t
            if clock.locked != was:
                was = clock.locked
                log.info("its clock runs %.0f ppm fast: a drop every %.3f s is being put back" % (
                    clock.ppm, clock.period * 0.016) if was else "no clock fault known: passing it on as it is")
            if was and clock.proven and (not kept or abs(clock.period - kept) > 0.2):
                kept = clock.period
                beats.put(mic, kept)
            if now - told > 600:
                log.info("%s; %d of the last %d drops heard; %d gaps; %.0f %% of one core",
                         f"{clock.ppm:.0f} ppm" if was else "no fault", sum(o > 3.9 for _, o in clock.log),
                         len(clock.log), outlet.gaps, busy / (now - since) * 100)
                told, busy, since = now, 0.0, now
        log.warning("PipeWire stopped taking the corrected microphone")
        return 1
    finally:
        log.info("ending: %d drops put back, %d gaps in %.0f s, %.0f %% of one core", len(clock.log), outlet.gaps,
                 time.monotonic() - began, spent / max(1.0, time.monotonic() - began) * 100)
        for p in (record, offer):
            if p.poll() is None:
                p.terminate()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--mic", required=True, help="the real microphone's PipeWire node name")
    ap.add_argument("--name", default=NODE, help="the corrected microphone's node name")
    ap.add_argument("--state", default=None, help="a file that keeps the beat over a restart")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))   # so that `run` ends its two helpers
    try:
        return run(a.mic, a.name, a.state)
    except (KeyboardInterrupt, BrokenPipeError):
        return 0


if __name__ == "__main__":
    sys.exit(main())
