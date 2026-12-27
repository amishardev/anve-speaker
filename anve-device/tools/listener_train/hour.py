#!/usr/bin/env python3
"""An hour in an empty room (docs/no-gaps-plan.md, step 1): she reads aloud, nobody is there, so every "stop" of the listener is for
nothing. Runs on the box, without the speaker's own program. Keeps the plain microphone beside what was sent to the speaker (~/soak);
nothing leaves the box.

    python hour.py --minutes 60"""
import argparse
import glob
import json
import os
import random
import subprocess
import sys
import threading
import time
import wave

import numpy as np

HOME = os.path.expanduser("~")
OUT = HOME + "/soak"
MIC = "alsa_input.usb-Jieli_Technology_UACDemoV1.0_4150354839393503-00.mono-fallback"
SPK = "alsa_output.usb-GeneralPlus_USB_Audio_Device-00.analog-stereo"
SOFT = -15.0                                    # her voice is this much softer than the volume says (voice-level.json)
lock = threading.Lock()


def say(**k):
    with lock, open(OUT + "/log.jsonl", "a") as f:
        f.write(json.dumps({"t": round(time.time(), 3), **k}) + "\n")
    if k.get("what") != "word":
        print(time.strftime("%T"), json.dumps(k)[:170], flush=True)


def sink_id():
    for o in json.loads(subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=10).stdout):
        if ((o.get("info") or {}).get("props") or {}).get("node.name") == SPK:
            return str(o["id"])
    raise SystemExit("the speaker is not there")


def ports(which, start):
    out = subprocess.run(["pw-link", which], capture_output=True, text=True, timeout=5).stdout
    return sorted(s.strip() for s in out.splitlines() if s.strip().startswith(start))


def recorder(stop):
    """The microphone on the left, what goes to the speaker on the right, in pieces of five minutes."""
    p = subprocess.Popen(["pw-record", "--raw", "--rate", "48000", "--channels", "2", "--channel-map", "FL,FR", "--format", "s16", "--latency", "20ms",
                          "--target", "0", "-P", json.dumps({"node.name": "anve_hour", "node.dont-reconnect": True}), "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    f = subprocess.Popen(["ffmpeg", "-loglevel", "error", "-y", "-f", "s16le", "-ar", "48000", "-ac", "2", "-i", "-", "-c:a", "flac", "-compression_level", "4",
                          "-f", "segment", "-segment_time", "300", OUT + "/rec_%03d.flac"], stdin=subprocess.PIPE)
    for _ in range(50):
        ours, a, b = ports("-i", "anve_hour:input_"), ports("-o", MIC + ":capture_"), ports("-o", SPK + ":monitor_")
        if len(ours) == 2 and a and b:
            for x, y in ((a[0], ours[0]), (b[0], ours[1])):
                subprocess.run(["pw-link", x, y], timeout=5)
            break
        time.sleep(0.2)
    n = 0
    while not stop.is_set():
        raw = p.stdout.read(48000 * 4 // 10)
        if not raw:
            break
        if n == 0:
            say(what="recording", began=time.time() - len(raw) / 192000)
        n += len(raw)
        f.stdin.write(raw)
    p.terminate()
    f.stdin.close()
    f.wait(30)
    say(what="recorded", seconds=round(n / 192000, 1))


def listener():
    """The box's own listener, just as it runs for her every day."""
    os.makedirs("/tmp/soakstate", exist_ok=True)
    p = subprocess.Popen([sys.executable, "-m", "anve_device.cutin", "--mic", MIC, "--speaker", SPK, "--state", "/tmp/soakstate", "--mic-clock"],
                         cwd=HOME + "/anve-device", stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=open(OUT + "/listener.txt", "a"), text=True)

    def read():
        for line in p.stdout:
            try:
                w = json.loads(line)
            except ValueError:
                continue
            say(what="word", **w)
    threading.Thread(target=read, daemon=True).start()
    return p


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=60)
    a = ap.parse_args()
    ident, usual = sink_id(), None
    out = subprocess.run(["wpctl", "get-volume", ident], capture_output=True, text=True).stdout
    usual = float(out.split()[1])
    say(what="begin", volume=usual, minutes=a.minutes)
    stop = threading.Event()
    rec = threading.Thread(target=recorder, args=(stop,))
    ears = listener()
    rec.start()
    now = usual                                                 # plan.json: [[from this minute, volume], ...], read anew before each passage
    t0, played, heard = time.time(), [], 0
    try:
        time.sleep(20)                                          # the empty room itself
        while (gone := (time.time() - t0) / 60) < a.minutes:
            try:
                want = float([v for since, v in json.load(open(OUT + "/plan.json")) if gone >= since][-1])
            except (OSError, ValueError, IndexError):
                want = now
            if want != now:
                subprocess.run(["wpctl", "set-volume", ident, f"{want:.2f}"])
                ears.stdin.write(json.dumps({"louder": (want / now) ** 3}) + "\n")
                ears.stdin.flush()
                say(what="volume", volume=want)
                now = want
                time.sleep(1)
            there = sorted(glob.glob(OUT + "/read/*.wav"))
            fresh = [p for p in there if p not in played]
            path = fresh[0] if fresh else random.choice(there)
            played.append(path)
            try:
                with wave.open(path) as w:
                    x = np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(float)
                    rate = w.getframerate()
            except (OSError, EOFError, wave.Error):             # still on its way here
                time.sleep(1)
                continue
            pcm = np.clip(x * 10 ** (SOFT / 20), -32767, 32767).astype("<i2").tobytes()
            say(what="reads", file=os.path.basename(path), volume=now, seconds=round(len(x) / rate, 1))
            subprocess.run(["pw-play", "--raw", "--target", SPK, "--rate", str(rate), "--channels", "1", "--format", "s16", "--latency", "40ms",
                            "-P", '{"node.name":"anve_hour_play","media.role":"Communication","node.dont-reconnect":true,"state.restore-props":false}', "-"], input=pcm, stderr=subprocess.DEVNULL, timeout=200)
            say(what="read")
            heard += len(x) / rate
            time.sleep(random.uniform(1.2, 3.0))
        time.sleep(3)
    finally:
        subprocess.run(["wpctl", "set-volume", ident, f"{usual:.2f}"])
        say(what="end", she_read_minutes=round(heard / 60, 1), volume=usual)
        ears.terminate()
        stop.set()
        rec.join(40)


if __name__ == "__main__":
    main()
