"""The speaker side: the echo canceller that sits between microphone and speaker, the
playback path with its jitter buffer and instant flush, and the device's earcons."""
import asyncio
import logging
import subprocess
import sys
import time

import numpy as np

from . import micrepair
from .audio import find_node
from .first import first
from .ident import state_dir

log = logging.getLogger("anve.audio")


def miswired(links: str, inputs: list[str], wanted: list[str]) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Is the echo canceller listening to the microphone it was given? `links` is what `pw-link -l` prints,
    `inputs` the canceller's input ports and `wanted` the microphone's output ports. Returns the links to make
    and the links to take away, each as (from, to); both empty when all is as it should be."""
    feeds, port = {}, None
    for line in links.splitlines():
        if line and not line[0].isspace():
            port = line.strip()
        elif port and "|<-" in line:
            feeds.setdefault(port, []).append(line.split("|<-", 1)[1].strip())
    make, take = [], []
    for k, to in enumerate(inputs):
        if not wanted:
            break
        want = wanted[min(k, len(wanted) - 1)]
        have = feeds.get(to, [])
        if want not in have:
            make.append((want, to))
        take += [(other, to) for other in have if other != want]
    return make, take


class EchoCancel:
    """PipeWire's echo-cancel module (WebRTC AEC), loaded for as long as the device runs.

    It sits between the real microphone and the real speaker and adds two virtual nodes:
        anve_ec_sink     play here: the audio goes to the speaker AND is the echo reference
        anve_ec_source   record here: the microphone with the speaker's echo removed
    The microphone and the speaker are separate devices on separate clocks (here USB and
    Bluetooth). PipeWire resamples both onto one graph clock, and WebRTC's AEC3 estimates
    and tracks the remaining delay between reference and echo by itself.

    The module is loaded by a `pw-cli -m load-module` child, with the two devices resolved
    by name at that moment. When a device disappears or comes back, it is reloaded.
    `on_state(mic_ok, speaker_ok)` reports what is present.

    `clock_repair`: the microphone's own clock is wrong (the iBall 360Meet X drops 5.3 ms of
    sound every 1.76 s), so the canceller listens to a corrected copy of it, made by
    micrepair.py. If that cannot start, it listens to the microphone as it is.

    The canceller must listen to THAT microphone and no other. After a power-on the corrected copy is a
    moment old when the module asks for it; the session manager did not know it yet and quietly gave the
    module the default microphone instead: the empty socket of the USB sound adapter. The light said ready
    and she heard nothing (the owner's box, 23 and 24 Dec 2026). So the link itself is looked at, right
    after loading and every few seconds from then on, and put right (`_wire`). (PipeWire can be told never
    to take another microphone, `node.dont-fallback`; but then it ends the module's stream when the
    microphone is not there yet, unless the stream is also left behind for good, `node.linger`.)"""

    SINK, SOURCE, CAPTURE = "anve_ec_sink", "anve_ec_source", "anve_ec_capture"

    def __init__(self, mic_match: str, speaker_match: str, *, noise_suppression: bool = True,
                 on_state=None, on_loaded=None, clock_repair: bool = False):
        self.mic_match, self.speaker_match = mic_match, speaker_match
        self.ns, self.on_state, self.on_loaded = noise_suppression, on_state, on_loaded
        self.mic = self.speaker = self.raw_mic = None
        self.ready = asyncio.Event()
        self.clock_repair = clock_repair
        self._proc = self._repair = None
        self._closed = False
        self.rewired = 0                                     # how often the canceller had the wrong microphone
        self._unwired = 0                                    # ...and how often running it could not be put right

    def _args(self) -> str:
        ns = "true" if self.ns else "false"
        return ("{ library.name = aec/libspa-aec-webrtc monitor.mode = false "
                "aec.args = { webrtc.gain_control = false webrtc.high_pass_filter = true "
                f"webrtc.noise_suppression = {ns} webrtc.voice_detection = false "
                "webrtc.transient_suppression = false } "
                "audio.rate = 48000 audio.channels = 1 audio.position = [ MONO ] "
                f'capture.props = {{ node.name = "{self.CAPTURE}" target.object = "{self.mic}" }} '
                f'source.props = {{ node.name = "{self.SOURCE}" '
                'node.description = "ANVE mic, echo-cancelled" } '
                f'sink.props = {{ node.name = "{self.SINK}" '
                'node.description = "ANVE speaker, echo reference" } '
                f'playback.props = {{ node.name = "anve_ec_playback" '
                f'target.object = "{self.speaker}" }} }}')

    async def run(self):
        last = None
        while not self._closed:
            mic = await asyncio.to_thread(find_node, "Audio/Source", self.mic_match)
            spk = await asyncio.to_thread(find_node, "Audio/Sink", self.speaker_match)
            now = (mic, spk)
            alive = (self._proc is not None and self._proc.returncode is None
                     and (self._repair is None or self._repair.returncode is None))
            if now != last or (mic and spk and not alive):
                last = now
                await self._unload()
                if self.on_state:
                    await self.on_state(bool(mic), bool(spk))
                if mic and spk:
                    self.mic, self.speaker, self.raw_mic = mic, spk, mic
                    if self.clock_repair:
                        self.mic = await self._corrected(mic)
                    self._proc = await asyncio.create_subprocess_exec(
                        "pw-cli", "-m", "load-module", "libpipewire-module-echo-cancel",
                        self._args(), stdin=asyncio.subprocess.DEVNULL,
                        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                        start_new_session=True)
                    await asyncio.sleep(1.5)
                    if self._proc.returncode is None:
                        await asyncio.to_thread(self._wire)  # before anything listens to it
                        log.info("echo canceller loaded: mic %s -> speaker %s (noise "
                                 "suppression %s)", self.mic, spk, "on" if self.ns else "off")
                        self.ready.set()
                        if self.on_loaded:
                            await self.on_loaded()
                    else:
                        log.error("the echo-cancel module did not load")
                        last = None
                else:
                    log.warning("audio devices missing: microphone %s, speaker %s",
                                "ok" if mic else f"matching '{self.mic_match}' not found",
                                "ok" if spk else f"matching '{self.speaker_match}' not found")
            elif self.ready.is_set() and not await asyncio.to_thread(self._wire):
                self._unwired += 1
                if self._unwired >= 3:                       # it cannot be put right as it runs: load it anew
                    log.warning("the echo canceller could not be given its microphone: loading it again")
                    self._unwired, last = 0, None
            else:
                self._unwired = 0
            await asyncio.sleep(3)

    @staticmethod
    def _ports(which: str, node: str) -> list[str]:
        out = subprocess.run(["pw-link", which], capture_output=True, text=True, timeout=5).stdout
        return [p.strip() for p in out.splitlines() if p.strip().startswith(node + ":")]

    def _wire(self) -> bool:
        """Looks at what the canceller really listens to, and puts it right. False if it is still wrong."""
        try:
            inputs = [p for p in self._ports("-i", self.CAPTURE) if ":input" in p]
            wanted = [p for p in self._ports("-o", self.mic) if ":capture" in p or ":output" in p]
            if not inputs or not wanted:
                return bool(inputs) or not wanted            # the microphone is away: `run` sees that itself
            links = subprocess.run(["pw-link", "-l"], capture_output=True, text=True, timeout=5).stdout
            make, take = miswired(links, inputs, wanted)
            if not make and not take:
                return True
            self.rewired += 1
            log.warning("the echo canceller was listening to %s, not to the microphone (%s): putting it right",
                        ", ".join(sorted({a.rsplit(":", 1)[0] for a, _ in take})) or "nothing", self.mic)
            for a, b in make:
                subprocess.run(["pw-link", a, b], capture_output=True, timeout=5)
            for a, b in take:
                subprocess.run(["pw-link", "-d", a, b], capture_output=True, timeout=5)
            links = subprocess.run(["pw-link", "-l"], capture_output=True, text=True, timeout=5).stdout
            return miswired(links, inputs, wanted) == ([], [])
        except (OSError, subprocess.SubprocessError):
            return True                                      # nothing could be looked at: not a reason to reload

    async def _corrected(self, mic: str) -> str:
        """Starts the clock repair for `mic`; the name of the corrected microphone, or `mic`
        itself if it does not come up within 4 s."""
        try:
            keep = str(state_dir() / "mic-beat.json")
        except OSError:
            keep = ""
        self._repair = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "anve_device.micrepair", "--mic", mic, "--state", keep,
            stdin=asyncio.subprocess.DEVNULL)
        for _ in range(20):
            await asyncio.sleep(0.2)
            if self._repair.returncode is not None:
                break
            if await asyncio.to_thread(find_node, "Audio/Source", micrepair.NODE):
                return micrepair.NODE
        log.warning("the microphone's clock repair did not start; using the microphone as it is")
        await self._stop(self._repair)
        self._repair = None
        return mic

    @staticmethod
    async def _stop(p):
        if p and p.returncode is None:
            p.terminate()
            try:
                await asyncio.wait_for(p.wait(), 2)
            except asyncio.TimeoutError:
                p.kill()

    async def _unload(self):
        self.ready.clear()
        p, self._proc = self._proc, None
        await self._stop(p)
        p, self._repair = self._repair, None
        await self._stop(p)
        # a module left behind by an earlier run of this program
        k = await asyncio.create_subprocess_exec(
            "pkill", "-f", "pw-cli -m load-module libpipewire-module-echo-cancel",
            stderr=asyncio.subprocess.DEVNULL)
        await k.wait()
        await asyncio.sleep(0.3)

    async def close(self):
        self._closed = True
        await self._unload()


class Playback:
    """24 kHz mono PCM16 to a PipeWire sink, with a small jitter buffer and an instant
    flush.

    Audio from the server arrives in bursts, a little faster than real time. It is queued
    here; writing to the sink starts once `jitter_ms` is buffered (or after a short
    wait), so a late packet does not cause a gap. `flush()` drops the queue and kills the
    `pw-play` child, which discards what PipeWire still held. What a Bluetooth speaker
    has already received (about 0.2 s) cannot be recalled."""

    RATE = 24000
    BPS = RATE * 2
    NODE = "anve-playback"
    LOW = 0.56                                # her voice while somebody may be speaking: 5 dB softer. It was 16 dB until
                                              # 23 Dec 2026: heard as a hole in her voice, and no better at telling them apart

    def __init__(self, sink: str, *, jitter_ms: int = 80, tail_ms: int = 300):
        self.sink = sink
        self.jitter_bytes = int(self.BPS * jitter_ms / 1000)
        self.tail_s = tail_ms / 1000          # output delay after the last sample is written
        self._q: asyncio.Queue = asyncio.Queue()
        self._queued = 0
        self._proc = None
        self._task = None
        self._play_until = 0.0
        self._last_write = 0.0
        self._gen = 0
        self.level = 0.0                      # 0..1, of what is being played now
        self.low = False                      # her voice is down for a moment
        self._turning: asyncio.Task | None = None     # ...and the volume is being changed
        self._recent = bytearray()            # what was accepted since this answer began (see cut)

    def start(self):
        self._task = asyncio.create_task(self._writer())

    def remaining(self) -> float:
        """Seconds until everything accepted so far has left the speaker."""
        now = time.monotonic()
        left = self._queued / self.BPS + max(0.0, self._play_until - now)
        if left > 0:
            return left + self.tail_s
        return max(0.0, self._play_until + self.tail_s - now)

    @property
    def active(self) -> bool:
        return self.remaining() > 0

    def play(self, pcm: bytes):
        if pcm:
            if not self.active:
                self._recent.clear()
            self._recent += pcm
            if len(self._recent) > 120 * self.BPS:
                del self._recent[:60 * self.BPS]
            self._queued += len(pcm)
            self._q.put_nowait((self._gen, pcm))

    async def lower(self, on: bool):
        """Her voice down for a moment, or up again. The volume of the stream itself is changed, so it is
        heard within about 50 ms, whatever is already on its way to the speaker."""
        if on == self.low:
            return
        self.low = on
        # not waited for: the listener's "stop" may be right behind it, and pw-cli hangs when the
        # answer has just ended and its stream is gone (seen on the box, 22 Dec 2026)
        if self._turning is None or self._turning.done():
            self._turning = asyncio.create_task(self._turn())

    async def _turn(self):
        """Brings the stream's volume to what is wanted last."""
        done = None
        while done != self.low:
            done, p = self.low, None
            try:
                p = await asyncio.create_subprocess_exec(
                    "pw-cli", "s", self.NODE, "Props", "{ volume: %.2f }" % (self.LOW if done else 1.0),
                    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                await asyncio.wait_for(p.wait(), 1)
            except Exception as e:                           # noqa: BLE001
                if p and p.returncode is None:
                    p.kill()
                if self._proc is not None:                   # she is speaking: it should have worked
                    log.warning("her volume could not be changed (%s)", type(e).__name__)

    def cut(self, back_s: float = 0.5) -> bytes:
        """Stop sound now, as `flush`, and give back what had not been heard yet, from `back_s`
        before that point: enough to go on from there if it turns out nobody had spoken."""
        left = self._queued / self.BPS + max(0.0, self._play_until - time.monotonic())
        n = min(len(self._recent), int((left + back_s) * self.RATE) * 2)
        rest = bytes(self._recent[-n:]) if n and left > 0 else b""
        self.flush()
        return rest

    def flush(self):
        """Stop sound now (barge-in, `stop_audio`)."""
        self._gen += 1
        self._queued = 0
        while not self._q.empty():
            self._q.get_nowait()
        self._play_until = 0.0
        self.level = 0.0
        self.low = False                                     # the next stream starts at full volume
        self._recent.clear()
        p, self._proc = self._proc, None
        if p and p.returncode is None:
            p.kill()

    async def _spawn(self):
        self._proc = await asyncio.create_subprocess_exec(
            *first("pw-play"), "--raw", "--target", self.sink, "--rate", str(self.RATE),
            "--channels", "1", "--format", "s16", "--latency", "40ms",
            # dont-reconnect: never let PipeWire move this stream straight onto the real
            # speaker, where the echo canceller would not see it as its reference
            # restore-props: PipeWire would remember a lowered volume and start the next answer with it
            "-P", '{"node.name":"' + self.NODE + '","media.role":"Communication",'
                  '"node.dont-reconnect":true,"state.restore-props":false}', "-",
            stdin=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)

    async def _writer(self):
        while True:
            gen, pcm = await self._q.get()
            if gen != self._gen:
                continue
            n = len(pcm)
            now = time.monotonic()
            if now - max(self._last_write, self._play_until) > 1.0:
                # starting after a pause: wait for a little audio to build up, and give a
                # sink that went to sleep (Bluetooth does) some silence to wake up on.
                # A pause is counted from the end of what was playing, not from when it was
                # written: the rest of a stopped answer is one piece of several seconds, and
                # what follows it got this silence in the middle of a word (26 Dec 2026)
                t0 = now
                while self._queued < self.jitter_bytes and time.monotonic() - t0 < 0.15:
                    await asyncio.sleep(0.01)
                if gen != self._gen:
                    continue
                pcm = bytes(int(self.BPS * 0.12) // 2 * 2) + pcm
            try:
                if self._proc is None or self._proc.returncode is not None:
                    await self._spawn()
                self._proc.stdin.write(pcm)
                await self._proc.stdin.drain()
            except Exception:                                # noqa: BLE001
                self._proc = None
                self._queued = max(0, self._queued - n)
                await asyncio.sleep(0.2)
                continue
            if gen != self._gen:
                continue
            self._queued = max(0, self._queued - n)
            now = time.monotonic()
            self._last_write = now
            self._play_until = max(now, self._play_until) + len(pcm) / self.BPS
            a = np.frombuffer(pcm[-1920:], dtype=np.int16).astype(np.float32) / 32768.0
            self.level = float(min(1.0, np.sqrt(np.mean(a * a)) * 4)) if a.size else 0.0
            # do not run far ahead of real time, so a flush has little left to discard
            ahead = self._play_until - now
            if ahead > 0.25:
                await asyncio.sleep(ahead - 0.25)

    async def close(self):
        if self._task:
            self._task.cancel()
        self.flush()


def tone(freqs, *, each: float = 0.075, ring: float = 0.26, gain: float = 0.16,
         rate: int = 24000) -> bytes:
    """The device's earcons: soft bell-like notes that overlap as they ring out.

    Each note starts `each` seconds after the one before (0 = a rest) and rings for
    `ring` seconds: a quick 8 ms attack, then an exponential fade, with two quiet
    overtones so it sounds like a small glass bell and not a test tone."""
    total = int(rate * (each * (len(freqs) - 1) + ring)) + 1
    out = np.zeros(total, dtype=np.float64)
    n = int(rate * ring)
    t = np.arange(n) / rate
    env = np.minimum(t / 0.008, 1.0) * np.exp(-t * 13.0) * np.minimum((ring - t) / 0.02, 1.0)
    for i, f in enumerate(freqs):
        if not f:
            continue
        note = (np.sin(2 * np.pi * f * t) + 0.30 * np.sin(2 * np.pi * 2 * f * t) * np.exp(-t * 9)
                + 0.10 * np.sin(2 * np.pi * 3 * f * t) * np.exp(-t * 18)) * env
        a = int(rate * each * i)
        out[a:a + n] += note
    out *= gain / max(1.0, float(np.max(np.abs(out))))
    return (out * 32767).astype(np.int16).tobytes()


#: wake: a rising fifth, "I'm listening"; end: the same falling, "never mind";
#: chime: a small rising arpeggio for news; alarm: insistent on purpose
EARCONS = {"wake": (880.0, 1318.5), "end": (1318.5, 880.0), "chime": (1046.5, 1318.5, 1568.0),
           # start: a rising major chord, played once when the speaker is ready after power-on
           "start": (523.25, 659.25, 783.99, 1046.5),
           "alarm": (1760, 0, 1760, 0, 1760, 0, 0, 0, 1760, 0, 1760, 0, 1760, 0, 0, 0, 1760, 0, 1760, 0, 1760)}
