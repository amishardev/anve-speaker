"""Recording a meeting in the room through the ANVE Box cloud (the team's handover of
27 Nov 2026, "meetings on the box", 5.3b; part D of the box-cloud agreement, D95 to D98).

The connection, the proof, keeping pieces on the card until the cloud has them, trying
again after a drop: all of that is the team's own code, vendored unchanged
(`anvebox_agent.cloud.meeting.MeetingRecording`). This module is the speaker's part:

  * `MeetingRecorder`: takes the microphone 40 ms at a time, cuts it into pieces of 55 s
    by SAMPLE COUNT (no overlap, no gap: `start_ms` is the samples before the piece, and
    the times the microphone gave nothing), turns
    each piece into Ogg Opus (ffmpeg, 24 kbit/s, about 10 MB an hour; WAV if that fails,
    about 115 MB an hour) off the event loop, and hands it to `add_piece()` in order.
    It also keeps the last seconds of sound so that, after the wake word, the 3 s that
    followed can be sent as a command clip ("mark that", "stop recording"): a copy, the
    meeting itself is not touched.
    The piece that is being recorded lies on the card too, at most SAVE_S behind
    (`open-...pcm`): when the power goes, no more than that is lost.
  * `look()` and `goes_on()`: at start-up, what lies on the card of earlier meetings. One the
    speaker was recording until at most RESUME_S ago goes on, quietly (the owner, 1 Jan
    2027: a voice would interrupt people): this also holds when only the program was started
    anew. After a longer break the speaker may stand in another room: the meeting ends with
    what there is. Without internet nobody knows yet how long the power was away (a Pi has
    no clock of its own then): it records, holds that back, and decides when it knows.
  * `settle()`: a meeting's copy is only let go once the cloud says that its minutes are
    there and that no piece is missing.
  * `room_for()`: is there space on the card for a whole 3 hour meeting?

Rules kept here: the sound of a meeting goes to the ANVE Box cloud and nowhere else; it is
never logged; nothing of it stays on the card once its minutes are there.
"""
import asyncio
import io
import json
import logging
import os
import shutil
import subprocess
import time
import wave
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from anvebox_agent.cloud.meeting import MeetingRecording

log = logging.getLogger("anve.meetings")
RATE = 16000
PIECE_S = 55                       # seconds a piece, as the cloud expects (D95)
COMMAND_S = 3.0                    # seconds after the wake word sent as a command clip (D96)
COMMAND_MAX_S = 9.0                # ... at most, with the phrase and an order in the same breath (the tail holds 10 s)
LONGEST_S = 3 * 3600               # the cloud's limit for one meeting
MB_AN_HOUR = {"ogg": 11, "wav": 116}
KEEP_DAYS = 7                      # what the cloud hasn't settled by then is not kept longer
SAVE_S = 5.0                       # the piece being recorded is on the card at most this much later
RESUME_S = 600.0                   # a meeting goes on by itself after a break of up to this long
UNKNOWN_BREAK_S = 60.0             # taken for a break nobody can measure
PAUSE_S, HOLE_S, WATCH_S = 0.5, 0.8, 2.0   # no sound for PAUSE_S: after WATCH_S it shows whether HOLE_S or more of it is really missing
SETTLE_S = (30, 120, 300, 900, 3600)   # the cloud is asked after so long whether a copy may go, then every hour
CLOCK = Path("/run/systemd/timesync/synchronized")   # there once the clock has been set since the start


def called(d: dict, model_limit: float | None) -> bool:
    """During a meeting, for one clip the spotter has judged (`d`, wake.Spotter.detect):
    does it call the speaker, so that what was said may be an order for the recording?

    More than a wake outside a meeting (14 Dec 2026: a meeting on the owner's speaker could
    not be stopped by voice, and its journal showed no wake in five minutes). "Hey ANVE,
    stop recording" in one breath is often written "Hey, stop recording", and detect()
    then leaves the stop word to the music ("ANVE stop" is no wake). In a meeting that
    stop word IS the order, so the trained model's verdict on the clip stands
    (`model_limit`: its limit, or None while it only watches). Measured with the owner's
    phrase and a spoken order: such a clip woke 2 or 3 times in 5.

    The order itself is read by the cloud, from the START of the clip (see
    MeetingRecorder.command): it may be in the same breath as the phrase, and a wake by
    the model says only "the phrase ends where the clip ends". The phrase going along
    does no harm: the cloud's recogniser writes it "Can we", "Henry", "Hey Anvi"."""
    model = d.get("model")
    return bool(d.get("wake")) or (model_limit is not None and model is not None and model >= model_limit)


def clear(folder: Path):
    for p in Path(folder).iterdir():
        if p.is_file():
            p.unlink(missing_ok=True)


def clock_known() -> bool:
    return CLOCK.exists()


def append(path: Path, data: bytes):
    """Added to a file and forced onto the card."""
    new = not path.exists()
    with open(path, "ab") as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    if new and os.name == "posix":                        # the file's name, too
        d = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(d)
        finally:
            os.close(d)


def wav_bytes(pcm: bytes) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    return out.getvalue()


def encode(pcm: bytes, want: str = "ogg") -> tuple[str, bytes]:
    """One piece as ("ogg", Ogg Opus) if ffmpeg can, else ("wav", 16-bit PCM)."""
    if want == "ogg" and shutil.which("ffmpeg"):
        try:
            p = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "s16le", "-ar", str(RATE), "-ac", "1",
                 "-i", "pipe:0", "-c:a", "libopus", "-b:a", "24k", "-application", "voip", "-f", "ogg", "pipe:1"],
                input=pcm, capture_output=True, timeout=60)
            if p.returncode == 0 and len(p.stdout) > 200:
                return "ogg", p.stdout
            log.warning("ffmpeg could not make Ogg Opus (exit %s): this piece goes as WAV", p.returncode)
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("ffmpeg failed (%s): this piece goes as WAV", type(e).__name__)
    return "wav", wav_bytes(pcm)


def room_for(folder: Path, fmt: str = "ogg", hours: float = 3.0) -> tuple[bool, int, int]:
    """(enough?, MB free, MB a meeting of `hours` may need if the cloud takes nothing
    for the whole of it, with a quarter to spare)."""
    folder.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(folder).free // (1024 * 1024)
    need = int(MB_AN_HOUR.get(fmt, 116) * hours * 1.25) + 50
    return free >= need, int(free), need


@dataclass
class Left:
    """A meeting that lies on the card from before."""
    folder: Path
    state: str                    # "over": only its copy is left; "stopped": to be sent; "open": it was being recorded
    last_at: float                # when its last sound came, by the clock of then
    end_ms: int                   # where in the meeting that was
    seq: int                      # the number of its next piece


def _open_parts(name: str) -> tuple[int, int] | None:
    """open-00012-660000.pcm: piece 12, which begins 660 s into the meeting."""
    parts = name.removesuffix(".pcm").split("-")
    return (int(parts[1]), int(parts[2])) if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit() else None


def look_at(folder: Path) -> Left | None:
    """What a meeting's folder holds, or None when there is nothing in it."""
    files = [p for p in folder.iterdir() if p.is_file()]
    if not files:
        return None
    last_at, end_ms, seq = 0.0, 0, 0
    for p in files:
        if p.suffix == ".json" and p.name.split("-")[0] in ("piece", "kept", "held"):
            try:
                h = json.loads(p.read_text())
                end_ms, seq = max(end_ms, h["start_ms"] + h["duration_ms"]), max(seq, h["seq"] + 1)
            except (OSError, ValueError, KeyError, TypeError):
                continue
        elif p.name.startswith("open-") and (o := _open_parts(p.name)):
            end_ms, seq = max(end_ms, o[1] + p.stat().st_size // 2 * 1000 // RATE), max(seq, o[0] + 1)
        if p.suffix in (".ogg", ".wav", ".pcm"):
            last_at = max(last_at, p.stat().st_mtime)
    state = "over" if (folder / "over.json").exists() else "stopped" if (folder / "stop").exists() else "open"
    return Left(folder, state, last_at or max(p.stat().st_mtime for p in files), end_ms, seq)


def look(root: Path | str) -> list[Left]:
    """The meetings on the card, oldest first. Empty folders go."""
    root, found = Path(root), []
    if not root.is_dir():
        return found
    for folder in sorted(p for p in root.iterdir() if p.is_dir()):
        left = look_at(folder)
        if left is not None and time.time() - left.last_at > KEEP_DAYS * 86400 and clock_known():
            # the cloud has not settled this one for a week: meeting sound is not kept for ever
            log.warning("a meeting the cloud would not take for %d days is deleted from the card", KEEP_DAYS)
            clear(folder)
            left = None
        if left is None:
            try:
                folder.rmdir()
            except OSError:
                pass
        else:
            found.append(left)
    return found


def goes_on(left: Left, newest: bool) -> bool | None:
    """Does this meeting go on by itself? True, False, or None when it isn't known yet how long the break was.
    (A speaker that never had internet since its start before that has an old clock in its files: the break then looks
    longer than it was, and the meeting may end though it needn't. Nothing recorded is lost by that.)"""
    if left.state != "open" or not newest or left.end_ms >= LONGEST_S * 1000:
        return False
    return time.time() - left.last_at <= RESUME_S if clock_known() else None


def close_open(folder: Path, rec, encoder=encode, fmt: str = "ogg"):
    """What was being recorded when the power went becomes a piece like any other."""
    for p in sorted(folder.glob("open-*.pcm")):
        parts = _open_parts(p.name)
        if parts and not any((folder / f"{kind}-{parts[0]:05d}.json").exists() for kind in ("piece", "kept", "held")):
            pcm = p.read_bytes()
            pcm = pcm[:len(pcm) // 2 * 2]
            if len(pcm) >= RATE // 5:                      # a tenth of a second
                form, sound = encoder(pcm, fmt)
                rec.put_piece(parts[0], parts[1], len(pcm) // 2 * 1000 // RATE, sound, form)
                log.info("the piece the speaker was recording is saved (%.0f s)", len(pcm) / 2 / RATE)
        p.unlink(missing_ok=True)
    rec.wake()


class MeetingRecorder:
    def __init__(self, cloud: str, identity, root: Path | str, *, meeting: str | None = None,
                 on_event=None, fmt: str = "ogg", piece_s: float = PIECE_S,
                 recording_factory=MeetingRecording, encoder=encode, left: Left | None = None,
                 save_s: float = SAVE_S, tick=time.monotonic):
        """`left`: a meeting from before the speaker's start that goes on here."""
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True)
        root.chmod(0o700)                                 # waiting meeting sound: this user only
        self.folder = left.folder if left else root / time.strftime("%Y%m%d-%H%M%S")
        self.fmt, self._encode = fmt, encoder
        self.piece_n = int(piece_s * RATE) * 2            # bytes in a full piece
        self.save_n = int(save_s * RATE) * 2
        self.rec = recording_factory(cloud, identity, self.folder, meeting=meeting, on_event=on_event)
        self.samples = 0                                  # the meeting's clock: samples taken since this start
        self._piece = bytearray()
        self._saved = 0                                   # how much of it is on the card already
        self._piece_start = 0                             # in samples
        self._seq = left.seq if left else 0
        self._tail: deque = deque(maxlen=250)             # the last 10 s: (first sample, frame)
        self._ship = asyncio.Lock()                       # pieces reach the card in order
        self._card = ThreadPoolExecutor(1, thread_name_prefix="meeting-card")   # everything on the card, in order
        self._unwritten: list = []                        # pieces the card had no room for: tried again
        self._pending: set = set()
        self.stopped = False
        self.full = False                                 # three hours: the speaker ends it
        self.told = left is not None or (self.folder / "told").exists()    # the room knows that it is recorded
        self.stats = {"pieces": 0, "bytes": 0, "format": ""}
        # The microphone can stop for a while (plugged in anew, the sound server started anew). By the samples alone everything
        # after that would stand too early: [(sample, ms)], so long nothing came before this sample.
        self._holes: list[tuple[int, int]] = []
        self._tick = tick
        self._last = self._since = None                   # when the last frame came; when the first one began
        self._usual, self._least, self._watched = 0.0, 1e9, 0.0    # how far the sound is behind the clock, at the least
        self._pause: tuple[float, int] | None = None      # the longest time without sound that isn't judged yet
        # After a start of its own: where the meeting was, when that was, and how long the break took (None: not known yet).
        self.left, self._began = left, tick()
        self._base_ms, self._break_ms = (left.end_ms if left else 0), 0
        self.unsure = False
        if left:
            self._card.submit(close_open, left.folder, self.rec, encoder, fmt)

    def _note(self, name: str):
        try:
            (self.folder / name).touch()
        except OSError:
            pass

    def tell(self) -> bool:
        """The room is told once that it is recorded; also when the program is started anew."""
        first, self.told = not self.told, True
        if first:
            self._note("told")
        return first

    # ---------- a break ----------

    def wait_for_the_time(self):
        """Nobody knows yet how long the power was away: what comes now is held back on the card."""
        self.unsure = True

    def after_a_break(self, now: float | None = None) -> bool:
        """It is `now` o'clock, for sure (None: nobody can say how long it was): does the meeting go on? If so, what was
        recorded since begins as much later as the break was long."""
        if self.left is None:
            return True
        gone = UNKNOWN_BREAK_S if now is None else max(0.0, now - (self._tick() - self._began) - self.left.last_at)
        if gone > RESUME_S:
            log.info("the break was %.0f minutes: the meeting ends with what was there before it", gone / 60)
            return False
        self._break_ms, was = int(gone * 1000), self.unsure
        self.unsure = False
        if was:
            self._card.submit(self._release, self._break_ms)
        log.info("the meeting goes on after a break of %.0f s", gone)
        return True

    def _release(self, later_ms: int):
        self.rec.release(later_ms)
        for p in self.folder.glob("open-*.pcm"):           # the piece that is being recorded just now, too
            parts = _open_parts(p.name)
            if parts and parts[1] < self._base_ms + later_ms:
                os.replace(p, self.folder / f"open-{parts[0]:05d}-{parts[1] + later_ms}.pcm")

    # ---------- the sound ----------

    @property
    def started(self) -> asyncio.Event:
        return self.rec.started

    def ms(self, sample: int) -> int:
        """Where in the meeting a sample of this start lies."""
        return self._base_ms + self._break_ms + sample * 1000 // RATE + sum(ms for at, ms in list(self._holes) if at <= sample)

    @property
    def now_ms(self) -> int:
        return self.ms(self.samples)

    def feed(self, frame: bytes):
        """40 ms of the room. Nothing is taken after stop()."""
        if self.stopped or self.full or not frame:
            return
        self._tail.append((self.samples, frame))
        self._piece.extend(frame)
        at, self.samples = self.samples, self.samples + len(frame) // 2
        self._watch(at)
        if len(self._piece) >= self.piece_n:
            self._cut(self.piece_n)
        elif len(self._piece) - self._saved >= self.save_n:
            self._save()
        if self.now_ms >= LONGEST_S * 1000:
            self.full = True

    def _watch(self, at: int):
        """Is sound missing before this sample? A program that was busy falls behind the clock and catches up at once; a
        microphone that was away stays behind by as long as it was away."""
        now = self._tick()
        if self._last is None:
            self._last = self._since = now - (self.samples - at) / RATE
            self._watched = now
            if self.left is not None and self._since - self._began > PAUSE_S:   # the microphone was up later than the program
                self._holes.append((0, int((self._since - self._began) * 1000)))
        step, self._last = now - self._last, now
        if step > PAUSE_S:
            self._pause = max(self._pause or (0.0, 0), (step, at))
            self._watched, self._least = now, 1e9
        self._least = min(self._least, now - self._since - self.samples / RATE)
        if now - self._watched < WATCH_S:
            return
        missing, pause = self._least - self._usual, self._pause
        self._usual, self._least, self._watched, self._pause = self._least, 1e9, now, None
        if pause and missing > HOLE_S:
            self._hole(pause[1], int(missing * 1000))

    def _hole(self, at: int, ms: int):
        """So long the microphone gave nothing before this sample: a piece ends there, and the next one begins as much later."""
        if (at - self._piece_start) < RATE // 10:          # the piece has only just begun: all of it comes after the hole
            at = self._piece_start
        self._holes.append((at, ms))
        log.warning("no sound for %.1f s at %.0f s of the meeting: what follows stands at its right time", ms / 1000, self.ms(at) / 1000)
        if at > self._piece_start:
            self._cut((at - self._piece_start) * 2)

    def _save(self):
        """What is there of the open piece goes onto the card, beside the audio loop."""
        new, self._saved = bytes(self._piece[self._saved:]), len(self._piece)
        if new:
            self._card.submit(self._append, self._seq, self._piece_start, new)

    def _append(self, seq: int, start: int, data: bytes):
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            there = next(iter(self.folder.glob(f"open-{seq:05d}-*.pcm")), None)
            append(there or self.folder / f"open-{seq:05d}-{self.ms(start)}.pcm", data)
        except OSError as e:
            log.warning("the open piece could not be saved (%s)", type(e).__name__)
        self._try_again()

    def _cut(self, n: int):
        pcm, self._piece, self._saved = bytes(self._piece[:n]), self._piece[n:], 0
        seq, start = self._seq, self._piece_start
        at = time.time() - (self.now_ms - self.ms(start)) / 1000 if clock_known() else None
        self._seq += 1
        self._piece_start += len(pcm) // 2
        t = asyncio.create_task(self._ship_piece(seq, start, pcm, at))
        self._pending.add(t)
        t.add_done_callback(self._pending.discard)

    async def _ship_piece(self, seq: int, start: int, pcm: bytes, at: float | None):
        async with self._ship:
            fmt, sound = await asyncio.to_thread(self._encode, pcm, self.fmt)
            await asyncio.get_running_loop().run_in_executor(self._card, self._keep, seq, start, len(pcm) // 2, fmt, sound, at)
            self.rec.wake()

    def _keep(self, seq: int, start: int, n: int, fmt: str, sound: bytes, at: float | None) -> bool:
        """On the card: one piece, whole or not at all. Without room for it, it waits in memory and is tried again."""
        try:
            self.rec.put_piece(seq, self.ms(start), n * 1000 // RATE, sound, fmt, held=self.unsure, at=at)
        except Exception as e:                               # noqa: BLE001
            log.warning("piece %d could not be put on the card (%s): it is tried again", seq, type(e).__name__)
            self._unwritten.append((seq, start, n, fmt, sound, at))
            self._make_room()
            return False
        for p in self.folder.glob(f"open-{seq:05d}-*.pcm"):
            p.unlink(missing_ok=True)
        self.stats["pieces"] += 1
        self.stats["bytes"] += len(sound)
        self.stats["format"] = fmt
        log.info("piece %d on the card (%.0f s, %d kB, %s)", seq, n / RATE, len(sound) // 1024, fmt)
        return True

    def _try_again(self):
        waiting, self._unwritten = self._unwritten, []
        for one in waiting:
            self._keep(*one)
        if waiting and not self._unwritten:
            log.info("the card has room again: every piece is on it")

    def _make_room(self):
        """The card may be full: the copies of what the cloud has already are the first to go."""
        try:
            for p in self.folder.parent.glob("*/kept-*"):
                if p.suffix != ".json":
                    p.unlink(missing_ok=True)
        except OSError:
            pass

    def mark(self) -> int:
        """A tap: a mark here. Returns where (ms into the meeting)."""
        at = self.now_ms
        self.rec.mark(at)
        return at

    def clip(self, at_sample: int, until_sample: int) -> bytes:
        """What was said from one sample to another, if it is among the last 10 s."""
        return b"".join(f for s, f in list(self._tail) if s + len(f) // 2 > at_sample and s < until_sample)

    async def command(self, at_sample: int, until_sample: int | None = None, *, here=None) -> str:
        """What was said from `at_sample` of the meeting goes to the cloud to be
        understood: "mark", "stop", "nothing" or "unsent". The 3 s from there (the wake
        word's end, D96), or up to `until_sample` when that is later: from the start of
        the wake word's clip to 3 s after the tick, COMMAND_MAX_S at most.
        `here(pcm)`: reads it on the speaker itself when there is no cloud to ask."""
        at_sample = max(0, min(at_sample, self.samples))
        want = max(at_sample + int(COMMAND_S * RATE), until_sample or 0)
        want = min(want, at_sample + int(COMMAND_MAX_S * RATE))
        for _ in range(int((COMMAND_MAX_S + 2.0) / 0.05)):   # until that much has been heard
            if self.samples >= want or self.stopped:
                break
            await asyncio.sleep(0.05)
        pcm = self.clip(at_sample, want)
        if len(pcm) < RATE:                                # under half a second: nothing to send
            return "unsent"
        answer = await self.rec.command(self.ms(at_sample), wav_bytes(pcm))
        return await here(pcm) if answer == "unsent" and here else answer

    async def rest(self):
        """The speaker's program is being stopped: everything is on the card, and the meeting goes on with its next start."""
        if self._piece:
            self._save()
        if self._pending:
            await asyncio.gather(*list(self._pending), return_exceptions=True)
        await asyncio.get_running_loop().run_in_executor(self._card, lambda: None)   # the last of it is written
        self.stopped = True

    async def stop(self):
        """The last piece, then no more: the cloud ends the meeting once it has them all."""
        if self.stopped:
            return
        self.stopped = True
        if self.unsure:
            self.after_a_break(None)                      # it is over before anybody could say how long the break was
        if self._piece:
            self._cut(len(self._piece))
        if self._pending:
            await asyncio.gather(*list(self._pending), return_exceptions=True)
        for _ in range(3):                                # a card that was full
            if not self._unwritten:
                break
            await asyncio.sleep(1.0)
            await asyncio.get_running_loop().run_in_executor(self._card, self._try_again)
        await asyncio.get_running_loop().run_in_executor(self._card, lambda: None)
        self.rec.stop()
        log.info("recording stopped after %.0f s: %d pieces, %d kB (%s)", self.now_ms / 1000,
                 self.stats["pieces"], self.stats["bytes"] // 1024, self.stats["format"] or "nothing")

    async def end_before_the_break(self):
        """The break was too long: what came since isn't part of this meeting, and is forgotten."""
        self.stopped = True
        self._piece.clear()
        if self._pending:
            await asyncio.gather(*list(self._pending), return_exceptions=True)
        await asyncio.get_running_loop().run_in_executor(self._card, self._forget_since)
        self.rec.stop()

    def _forget_since(self):
        self.rec.drop_held()
        for p in self.folder.glob("open-*.pcm"):
            p.unlink(missing_ok=True)

    async def run(self) -> dict:
        ended = await self.rec.run()
        try:                                              # the team's class emptied it: tidy up
            if not any(self.folder.iterdir()):
                self.folder.rmdir()
        except OSError:
            pass
        return ended


async def finish(cloud: str, identity, left: Left, *, recording_factory=MeetingRecording, encoder=encode, fmt: str = "ogg") -> dict:
    """A meeting from before the start that doesn't go on: what there is of it goes up, and it ends. Returns the cloud's end;
    its copy on the card stays for settle()."""
    rec = recording_factory(cloud, identity, left.folder)
    await asyncio.to_thread(close_open, left.folder, rec, encoder, fmt)
    await asyncio.to_thread(rec.release, int(UNKNOWN_BREAK_S * 1000))   # held back since a break before this one
    rec.stop()
    log.info("a meeting from before the restart still has %d file(s) on the card: sending them",
             sum(1 for _ in left.folder.iterdir()))
    ended = await rec.run()
    log.info("that earlier meeting is over: %s", ended.get("reason"))
    if left.folder.is_dir() and not any(left.folder.iterdir()):
        left.folder.rmdir()
    return ended


async def settle(cloud: str, identity, root: Path | str, *, recording_factory=MeetingRecording, busy=lambda: False, wait=asyncio.sleep):
    """For as long as the speaker runs: meetings that are over are let go once the cloud has all of them and their minutes."""
    asked: dict[Path, tuple[int, float]] = {}             # how often, and when next
    while True:
        await wait(15)
        if busy():
            continue
        for left in await asyncio.to_thread(look, root):
            if left.state != "over":
                continue
            times, due = asked.get(left.folder, (0, time.monotonic() + SETTLE_S[0]))
            if time.monotonic() < due:
                asked[left.folder] = times, due
                continue
            try:
                said = await recording_factory(cloud, identity, left.folder).settle()
            except Exception as e:                           # noqa: BLE001
                log.warning("the cloud could not be asked about an earlier meeting (%s)", type(e).__name__)
                said = "offline"
            if said in ("done", "gone"):
                log.info("an earlier meeting is settled (%s): its copy is gone from the card", said)
                asked.pop(left.folder, None)
                try:
                    left.folder.rmdir()
                except OSError:
                    pass
            else:
                asked[left.folder] = times + 1, time.monotonic() + SETTLE_S[min(times + 1, len(SETTLE_S) - 1)]
