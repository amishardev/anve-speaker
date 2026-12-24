"""The talk log, this speaker's side (ANVE Box D282, docs/talk-log-plan.md there).

On a test box the cloud answers a talk with an id to log it under. From then on everything that decides when
ANVE speaks, stops or stays silent is noted here with its numbers, and short clips of sound are kept around the
moments that matter. All of it waits on the card until nobody is talking to ANVE, and then goes to the cloud.

Nothing is kept outside a talk, except the last seconds before "Hey ANVE" (what woke it, and what nearly did),
which go with the talk that follows or are forgotten. On any other box the cloud gives no id, and all of this
does nothing. It must never disturb a talk: every way in is a few lines that can't fail or wait."""
import asyncio
import hashlib
import json
import logging
import os
import shutil
import time
import uuid
from collections import deque
from pathlib import Path

log = logging.getLogger("anve.talklog")

BEFORE_S = 20.0                    # what was noted this long before a talk goes with it
SPOOL_MAX = 400 << 20              # bytes waiting on the card at most: the oldest clips go first
CLIP_GAP_S = 8.0                   # not more than one clip of a kind in this time
WAITED_S = 2.5                     # she hasn't answered for so long: that silence is worth a clip
NET_S = 300.0                      # what the network did goes to the cloud this often at least
SAVE_S = 60.0                      # a talk's notes are put on the card this often
LOGGED = "logged"                  # the file that says: the cloud logs this box
SPEECH_ON, SPEECH_OFF = 3, 10      # frames (40 ms) that begin and end somebody's speech


def code() -> str:
    """Which listener this is: a fingerprint of its files, so that a replay knows whose decisions it compares."""
    here, all_ = Path(__file__).parent, hashlib.sha256()
    for name in ("cutin.py", "cutin.npz", "follow.py", "micclock.py"):
        try:
            all_.update((here / name).read_bytes().replace(b"\r\n", b"\n"))
        except OSError:
            return ""
    return all_.hexdigest()[:12]


def keep(folder: Path, events: list, name: str):
    """Events as one file among those that wait, whole or not at all."""
    path = Path(folder) / f"{name}.events.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        new = path.with_suffix(".new")
        new.write_text(json.dumps(events, default=str))
        os.replace(new, path)
    except OSError:
        log.warning("events for the talk log could not be kept")


def net_notes(folder: Path):
    """For the other program (boxlink.py): what the network does to its line goes beside this one's notes, and
    leaves with them. Nothing is written unless this box is logged."""
    count = [0]

    def listener(kind: str, fields: dict):
        if (Path(folder) / LOGGED).exists():
            count[0] += 1
            now = time.time()
            keep(folder, [{"at": round(now, 3), "talk": "", "net": True, "kind": kind, **fields}],
                 f"{int(now * 1000)}-link-{count[0]}")
    return listener


class Trail:
    def __init__(self, folder: Path, clip=None, clock=time.time):
        """clip(order): asks the listener (cutin.py) for the sound of the last seconds."""
        self.folder, self.ask, self.clock = Path(folder), clip, clock
        self.talk = ""
        self.events: list[dict] = []
        self._before: deque = deque(maxlen=400)
        self._clips: dict[str, float] = {}
        self._playing = self._speaking = False
        self._run = self._still = 0
        self._spoke_at = self._silent_from = 0.0
        self._asked_silence = False
        self._written = 0
        self.logged = (self.folder / LOGGED).exists()    # found out at the first talk the cloud logs
        self._net: list[dict] = []
        self._net_at = clock()

    # ---------- in the talk ----------

    @property
    def on(self) -> bool:
        return bool(self.talk)

    def note(self, kind: str, at: float | None = None, **fields):
        try:
            event = {"at": round(at if at is not None else self.clock(), 3), "kind": kind, **fields}
            if self.talk:
                self.events.append({**event, "talk": self.talk})
                if len(self.events) >= 2000:
                    self._write()
            else:
                self._before.append(event)
        except Exception:                                    # noqa: BLE001
            log.exception("an event could not be noted")

    def net(self, kind: str, fields: dict):
        """What the network did (netlog.py, netwatch.py): in the talk, if one is on, and by itself in any case:
        a line breaks between two talks as well."""
        if not self.logged:
            return
        self.note(kind, **fields)
        self._net.append({"at": round(self.clock(), 3), "talk": "", "net": True, "kind": kind, **fields})
        if len(self._net) >= 500:
            self._write_net()

    def _write_net(self):
        events, self._net, self._net_at = self._net, [], self.clock()
        self._write(events)

    def begin(self, talk: str):
        """The cloud logs this talk under this id."""
        if not self.logged:
            self.logged = True
            try:
                self.folder.mkdir(parents=True, exist_ok=True)
                (self.folder / LOGGED).touch()
            except OSError:
                log.warning("the talk log has no folder")
        if self.talk:
            self.end("another talk began")
        self.talk = str(talk)
        since = self.clock() - BEFORE_S
        self.events = [{**e, "talk": self.talk} for e in self._before if e["at"] >= since]
        self._before.clear()
        self._playing = self._speaking = self._asked_silence = False
        self._spoke_at, self._silent_from = 0.0, self.clock()

    def end(self, why: str = ""):
        if not self.talk:
            return
        for kind, is_on in (("voice", self._playing), ("speech", self._speaking)):
            if is_on:
                self.note(kind, on=False)
        self._playing = self._speaking = False
        self.note("closed", why=why)
        self._write()
        self.talk = ""

    def _write(self, events: list | None = None):
        """The events so far as one file, on another thread: the card may be slow."""
        if events is None:
            events, self.events = self.events, []
        if not events:
            return
        self._written += 1
        name = f"{int(self.clock() * 1000)}-{self._written}"
        try:
            asyncio.get_running_loop().run_in_executor(None, keep, self.folder, events, name)
        except RuntimeError:
            keep(self.folder, events, name)

    def frame(self, playing: bool, speech: bool, level: float):
        """One 40 ms frame of the microphone: is her voice in the room, is anybody speaking? Only the
        changes are noted, each at the moment it began."""
        if not self.talk:
            return
        now = self.clock()
        if playing != self._playing:
            self._playing = playing
            self.note("voice", on=playing)
        if speech:
            self._run, self._still = self._run + 1, 0
            if not self._speaking and self._run >= SPEECH_ON:
                self._speaking = True
                self.note("speech", at=now - self._run * 0.04, on=True, db=round(float(level), 1), over_her=playing)
        else:
            self._run, self._still = 0, self._still + 1
            if self._speaking and self._still >= SPEECH_OFF:
                self._speaking, self._spoke_at = False, now - self._still * 0.04
                self.note("speech", at=self._spoke_at, on=False)
        if playing or self._speaking:
            self._silent_from, self._asked_silence = now, False
        elif not self._asked_silence and self._spoke_at and now - self._silent_from > WAITED_S \
                and self._spoke_at >= self._silent_from - 1.0:
            self._asked_silence = True                       # somebody spoke, and nothing has come since
            self.clip("silence")

    def clip(self, why: str, before: float = 6.0, after: float = 4.0, **about):
        """The sound from `before` seconds ago until `after` seconds from now."""
        now = self.clock()
        if not self.talk or self.ask is None or now - self._clips.get(why, 0.0) < CLIP_GAP_S:
            return
        self._clips[why] = now
        try:
            self.ask({"clip": uuid.uuid4().hex[:12], "talk": self.talk, "why": why, "before": before, "after": after,
                      "about": about})
        except Exception:                                    # noqa: BLE001
            log.exception("a clip could not be asked for")

    # ---------- afterwards ----------

    def waiting(self) -> list:
        """What waits on the card, the events first: the cloud needs the talks before their sound."""
        from anvebox_agent.cloud.talklog import Item
        items = [Item(p, "events") for p in sorted(self.folder.glob("*.events.json"))]
        for about in sorted(self.folder.glob("*.clip.json")):
            try:
                a = json.loads(about.read_text())
            except (OSError, ValueError):
                about.unlink(missing_ok=True)
                continue
            name = about.name.removesuffix(".clip.json")
            for ending, kind, form in ((".flac", "clip", "flac"), (".wav", "clip", "wav"), (".npz", "state", "npz")):
                path = self.folder / (name + ending)
                if path.exists() and not (ending == ".wav" and (self.folder / (name + ".flac")).exists()):
                    items.append(Item(path, kind, a["talk"], a["at"], a["seconds"], form,
                                      {"why": a.get("why", ""), "clip": name, **(a.get("about") or {})}))
        return items

    def gone(self, item):
        """The cloud has it: off the card."""
        item.path.unlink(missing_ok=True)
        if item.kind != "events":
            name = item.path.name.rsplit(".", 1)[0]
            if not any((self.folder / (name + e)).exists() for e in (".flac", ".wav", ".npz")):
                (self.folder / (name + ".clip.json")).unlink(missing_ok=True)

    def clear(self):
        self.logged, self._net = False, []
        shutil.rmtree(self.folder, ignore_errors=True)

    def _trim(self):
        files = sorted((p for p in self.folder.glob("*") if p.is_file()), key=lambda p: p.stat().st_mtime)
        size = sum(p.stat().st_size for p in files)
        for p in files:
            if size <= SPOOL_MAX:
                break
            if p.name != LOGGED and not p.name.endswith(".events.json"):
                size -= p.stat().st_size
                p.unlink(missing_ok=True)

    async def _smaller(self):
        """Each clip as FLAC, half the size and nothing lost, at the lowest priority."""
        for wav in sorted(self.folder.glob("*.wav")):
            flac = wav.with_suffix(".flac")
            if not wav.with_name(wav.name.removesuffix(".wav") + ".clip.json").exists():
                continue                                     # still being written
            try:
                p = await asyncio.create_subprocess_exec(
                    "nice", "-n", "19", "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(wav),
                    "-c:a", "flac", str(flac) + ".new.flac", stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                if await asyncio.wait_for(p.wait(), 60) == 0:
                    os.replace(str(flac) + ".new.flac", flac)
                    wav.unlink(missing_ok=True)
            except (OSError, asyncio.TimeoutError):
                return                                       # it goes as it is

    async def hand_over(self, cloud: str, identity, busy) -> str:
        """All that waits goes to the cloud, if nobody is talking to her."""
        from anvebox_agent.cloud.talklog import send_log
        if not self.folder.exists():
            return ""
        await asyncio.to_thread(self._trim)
        await self._smaller()
        items = self.waiting()
        if not items or busy():
            return ""
        said = await send_log(cloud, identity, items, done=self.gone, busy=busy)
        if said == "off":
            self.clear()
        if said != "sent":
            log.info("the talk log: %s", said)
        else:
            log.info("the talk log: %d files handed over", len(items))
        return said

    async def run(self, cloud: str, identity, busy):
        quiet = 0
        while True:
            await asyncio.sleep(5)
            if self.events and self.clock() - self.events[0]["at"] > SAVE_S:
                self._write()                                # a restart in a long talk then costs a minute of it at most
            quiet = 0 if busy() or self.talk else quiet + 1
            if quiet < 2:
                continue
            if self._net and self.clock() - self._net_at > NET_S:
                self._write_net()
                await asyncio.sleep(1)
            try:
                said = await self.hand_over(cloud, identity, lambda: busy() or bool(self.talk))
            except Exception:                                # noqa: BLE001
                log.exception("the talk log could not be handed over; it is tried again")
                said = "failed"
            if said and said not in ("sent", "busy"):
                await asyncio.sleep(60)
