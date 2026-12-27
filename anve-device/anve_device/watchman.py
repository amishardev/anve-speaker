"""The speaker's watchman: puts right three faults that only a person could mend before.

    sudo python3 anve_device/watchman.py          run (anve-watchman.service does)
    sudo python3 anve_device/watchman.py --once   what it sees now, changing nothing

1. **The Pi's input chip hangs.** The RP1 carries both USB ports and the light strip. Three days
   running (22, 23 and 24 Dec 2026) it stopped answering: microphone, speaker and light gone,
   while Wi-Fi and the programs went on. Reading its maker's number then gives ffff, and only a
   restart of the Pi brings it back. After two minutes of that the watchman restarts the Pi:
   not while she is talking with somebody, and at most twice in six hours, so a broken chip
   doesn't have it restarting all night.
2. **The microphone comes back mute.** After dropping off USB for a moment it sent nothing but
   zeros (24 Dec 2026, 18:14) while the light said READY. The listener (cutin.py) says so in
   /run/anve/mic-silent; switching the microphone's USB port off and on again brings it back.
3. **One of the two USB controllers dies.** The RP1 goes on, but the kernel gives up on the one
   the microphone is on ("HC died", 27 Dec 2026, 19:38): it was gone for 48 minutes, with a red
   light, until somebody asked. Taking that controller off its driver and giving it back brings
   the microphone up again in five seconds. Whatever else hangs on the other one plays on.

It needs nothing from the speaker's own program, and runs as root with the system's Python: a
hung speaker mustn't take the watchman along."""
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

CHIP = Path("/sys/bus/pci/devices/0002:01:00.0/config")
SILENT = Path("/run/anve/mic-silent")
HISTORY = Path("/var/lib/anve-device/watchman.history")
STATUS = "http://127.0.0.1:8742/api/status"
MICROPHONE = "UACDemo"                    # in /proc/asound/cards
EVERY = 30.0                              # seconds between looks
DEAD_FOR = 120.0                          # the chip has to be gone for this long
TALK_WAIT = 600.0                         # ...and a talk is waited for at most this long: with the chip gone there is no sound
RESTARTS, WITHIN = 2, 6 * 3600.0
REPLUGS, REPLUG_WITHIN, REPLUG_GAP = 3, 3600.0, 180.0
DRIVER = Path("/sys/bus/platform/drivers/xhci-hcd")
WAS_ON = Path("/var/lib/anve-device/microphone.controller")   # the controller it was last seen on, over a restart too
MISSING_FOR = 60.0                        # without a word of the kernel's, somebody may only have moved the plug
TALKING = {"CONNECTING", "LISTENING", "THINKING", "SPEAKING", "RECORDING"}


def chip_gone(path: Path = CHIP) -> bool:
    """Whether the RP1 has stopped answering. Another Pi, or none, has no such address: never gone."""
    try:
        return path.read_bytes()[:2] == b"\xff\xff"
    except OSError:
        return False


def status() -> dict:
    try:
        with urllib.request.urlopen(STATUS, timeout=3) as answer:
            return json.load(answer)
    except (OSError, ValueError):
        return {}


def microphone_port() -> Path | None:
    """The USB port the microphone is on, to be switched off and on."""
    try:
        cards = Path("/proc/asound/cards").read_text()
    except OSError:
        return None
    for line in cards.splitlines():
        if MICROPHONE in line and line[:3].strip().isdigit():
            port = Path(f"/sys/class/sound/card{line[:3].strip()}/device").resolve().parent / "authorized"
            return port if port.exists() else None
    return None


def replug(port: Path) -> None:
    port.write_text("0")
    time.sleep(2)
    port.write_text("1")


def controller() -> str | None:
    """The USB controller the microphone is on now ("xhci-hcd.1"); None while there is no microphone."""
    port = microphone_port()
    return next((part for part in port.parts if part.startswith("xhci-hcd.")), None) if port is not None else None


def dead_controllers() -> set[str]:
    """Those the kernel has given up on since it last brought them up."""
    try:
        said = subprocess.run(["dmesg", "--notime"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    dead: set[str] = set()
    for line in said.splitlines():
        for part in line.replace(":", " ").split():
            if part.startswith("xhci-hcd."):
                if "HC died" in line:
                    dead.add(part)
                elif "new USB bus registered" in line:
                    dead.discard(part)    # brought up again since
    return dead


def alone(name: str) -> bool:
    """Whether nothing else hangs on that controller, such as the loudspeaker: then nobody hears it being restarted."""
    return not any(one.name[:1].isdigit() and ":" not in one.name for one in Path(f"/sys/bus/platform/devices/{name}").glob("usb*/*-*"))


def revive(name: str) -> None:
    try:
        (DRIVER / "unbind").write_text(name)
    except OSError:
        pass                              # it's off its driver already
    time.sleep(3)
    (DRIVER / "bind").write_text(name)


class Watchman:
    def __init__(self, *, gone=chip_gone, silent=SILENT.exists, look=status, port=microphone_port, replug=replug,
                 restart=lambda: subprocess.run(["systemctl", "reboot"], check=False), say=print,
                 clock=time.time, history: Path = HISTORY, on=controller, dead=dead_controllers, alone=alone,
                 revive=revive, was_on: Path = WAS_ON):
        self.gone, self.silent, self.look, self.port = gone, silent, look, port
        self.replug, self.restart, self.say, self.clock = replug, restart, say, clock
        self.history = history
        self.on, self.dead, self.alone, self.revive, self.was_on = on, dead, alone, revive, was_on
        self.missing = None               # when the microphone was first found missing, with the chip there
        self.revived: list[float] = []
        self.since = None                 # when the chip was first found gone
        self.replugged: list[float] = []
        self.told = ""

    def _past(self) -> list[float]:
        try:
            return [float(line.split()[0]) for line in self.history.read_text().splitlines() if line.strip()]
        except (OSError, ValueError):
            return []

    def _once(self, words: str) -> None:
        if words != self.told:            # said once, not every half minute
            self.told = words
            self.say(words)

    def round(self) -> str:
        """One look. Returns what was done, for the tests: "", "restart" or "replug"."""
        now = self.clock()
        if self.gone():
            self.since = self.since or now
            gone_for = now - self.since
            if gone_for < DEAD_FOR:
                self._once("the input chip doesn't answer: no microphone, speaker or light")
                return ""
            if self.look().get("visual") in TALKING and gone_for < DEAD_FOR + TALK_WAIT:
                return ""
            past = [at for at in self._past() if now - at < WITHIN]
            if len(past) >= RESTARTS:
                self._once(f"the input chip is gone again after {len(past)} restarts in six hours: this needs a person")
                return ""
            self.history.parent.mkdir(parents=True, exist_ok=True)
            with self.history.open("a") as file:
                file.write(f"{now:.0f} {time.strftime('%F %T', time.localtime(now))} the input chip was gone for {gone_for:.0f} s\n")
                file.flush()
                os.fsync(file.fileno())
            self.say(f"the input chip has been gone for {gone_for:.0f} s: restarting the Pi, which brings it back")
            self.restart()
            return "restart"
        self.since = None
        done = self._controller(now)
        if done is not None:
            return done
        if self.silent():
            muted = (self.look().get("dims") or {}).get("microphone") not in (None, "enabled")
            self.replugged = [at for at in self.replugged if now - at < REPLUG_WITHIN]
            if muted or (self.replugged and now - self.replugged[-1] < REPLUG_GAP):
                return ""
            if len(self.replugged) >= REPLUGS:
                self._once("the microphone stays silent after three tries: this needs a person")
                return ""
            port = self.port()
            if port is None:
                return ""
            self.replugged.append(now)
            self.say("the microphone sends only silence: its USB port is switched off and on")
            try:
                self.replug(port)
            except OSError as error:
                self.say(f"that didn't work: {error}")
            return "replug"
        self.told = ""
        return ""


    def _controller(self, now: float) -> str | None:
        """The microphone's USB controller. None: the microphone is there, or nothing is known of where it was."""
        there = self.on()
        if there is not None:
            self.missing = None
            try:
                if not self.was_on.exists() or self.was_on.read_text().strip() != there:
                    self.was_on.parent.mkdir(parents=True, exist_ok=True)
                    self.was_on.write_text(there)
            except OSError:
                pass                      # it's found by the kernel's word then
            return None
        self.missing = self.missing or now
        try:
            was = self.was_on.read_text().strip()
        except OSError:
            was = ""
        dead = self.dead()
        name = was if was in dead or not dead else sorted(dead)[0]
        if not name:
            return None
        if name not in dead and (now - self.missing < MISSING_FOR or not self.alone(name)):
            return ""
        self.revived = [at for at in self.revived if now - at < REPLUG_WITHIN]
        if self.revived and now - self.revived[-1] < REPLUG_GAP:
            return ""
        if len(self.revived) >= REPLUGS:
            self._once("the microphone stays away after three tries: this needs a person")
            return ""
        self.revived.append(now)
        self.say(f"the microphone is gone{' and its USB controller died' if name in dead else ''}: {name} is started again")
        try:
            self.revive(name)
        except OSError as error:
            self.say(f"that didn't work: {error}")
        return "revive"


def main() -> None:
    if "--once" in sys.argv:
        print(f"the input chip answers: {not chip_gone()}; the microphone is silent: {SILENT.exists()}; "
              f"its port: {microphone_port()}, on {controller()}; dead controllers: {sorted(dead_controllers()) or 'none'}; "
              f"the speaker says: {status().get('visual')}")
        return
    watchman = Watchman(say=lambda words: print(words, flush=True))
    while True:
        try:
            watchman.round()
        except Exception as error:        # it must never die of one bad look
            print(f"a look failed: {type(error).__name__}: {error}", flush=True)
        time.sleep(EVERY)


if __name__ == "__main__":
    main()
