"""The speaker's voice through the ANVE Box cloud ([voice] backend = "anve-box").

The team's handoff of 24 Nov 2026 (box voice, part C of the box-cloud agreement, decision
D39): "Hey ANVE" is answered by the ANVE Box cloud's Gemini voice instead of the old ANVE
platform. The connection itself is the team's own code, vendored unchanged:
`anvebox_agent.cloud.voice.VoiceTalk` (one WebSocket per talk, proved with the box's own
identity, 16 kHz PCM up, 24 kHz PCM down).

This class is the adapter between that and the rest of the speaker. It has the same face
as `client.Client` (send, send_audio, run, close, halted; on_json / on_audio / on_link), and
it turns the box cloud's events into the messages `main.Device.on_json` already knows, so
the wake word, `Turn`, the local skills, the lights and the playback path do not change:

    old platform message        made here from
    ------------------------    ------------------------------------------------------
    state listening (cloud)     `ready`; the first `heard` of a new request; `interrupted`
    transcript.in               `heard`
    tool.call (thinking pulse)  a second of nothing after the last `heard`
    state speaking + audio      the first sound of an answer
    transcript.out              `said`
    stop_audio                  `interrupted`
    turn.done, listening        `turn` (then the follow-up window runs HERE, see below)
    state idle                  `ended`, or the talk could not start
    notice                      `ended` with a text for the person, `warning`

What the old platform did and this cloud does not, so the speaker does it:
  * There is no connection between talks. `send({"type": "wake"})` opens one; nothing
    reaches the cloud before that.
  * The cloud never says "I stopped listening". After ANVE has answered, the speaker keeps
    the talk open for `follow_up_s` once the answer has left the room; a `heard` in that
    time carries on in the same talk, silence hangs up. A talk in which nothing was heard
    at all is hung up after `silent_s`.
  * The microphone is buffered while the talk opens (one to two seconds) and then sent no
    more than 1.5 s ahead of the clock: the cloud does not pass on sound that runs more
    than 2 s ahead.
  * `interrupt` (a spoken "stop", the button, a local skill taking the request): the rest
    of ANVE's answer is thrown away here and the talk is hung up. Gemini needs no message.
  * Typed turns (`text`) do not exist: `send` returns False for them and `can_type` is
    False, so the speaker says its own lines itself.
  * A line that breaks in the middle of a talk (a phone's hotspot, a campus network: several an
    hour on 22 Dec 2026) is called again quietly for `AGAIN_S`, and what the person said and ANVE
    had not answered yet is sent once more. Only if that fails is the person told.

Never logged: the identity, and what was said (the speaker's rule: numbers and states only).
"""
import asyncio
import base64
import logging
import time
from collections import deque

import numpy as np

from anvebox_agent.cloud.voice import VoiceTalk

log = logging.getLogger("anve.boxvoice")
FRAME_S = 0.04
AHEAD_S = 1.5                      # how far ahead of the clock the microphone may be sent
SPARE_S = 0.3                      # ...and how far with nothing but silence (she is speaking)
AGAIN_S = 20.0                     # how long a talk whose line broke is called again
KEPT = 375                         # frames (15 s) of the person's words kept until ANVE answers them
VOICE = 330                        # a frame this loud has a voice in it (-40 dBFS; the speaker brings one to about -18)


def _loud(frame: bytes) -> bool:
    x = np.frombuffer(frame, dtype="<i2").astype(np.float32)
    return x.size > 0 and float(np.sqrt(np.mean(x * x))) > VOICE


class BoxVoice:
    can_type = False               # no typed "say exactly these words" turns on this cloud

    def __init__(self, cloud: str, identity, *, follow_up_s: float = 8.0, silent_s: float = 9.0,
                 on_json=None, on_audio=None, on_link=None, room_busy=None, talk_factory=VoiceTalk):
        self.cloud, self.identity = cloud, identity
        self.follow_up_s, self.silent_s = follow_up_s, silent_s
        self.on_json, self.on_audio, self.on_link = on_json, on_audio, on_link
        self.room_busy = room_busy or (lambda: False)      # is ANVE's voice still in the room?
        self._factory = talk_factory
        self.halted = ""                                   # (the old client's; never set here)
        self.sessions_opened = 0
        self.talk = None
        self._task = self._pump = self._watch = self._think = None
        self._q: deque = deque(maxlen=500)                 # 20 s of microphone waiting to go
        self._said: deque = deque(maxlen=KEPT)             # what went since ANVE last answered: did it arrive?
        self._leaving = False                              # the talk is being ended from here
        self._cut_off = False                              # a broken line cut her answer off
        self._sent_s = 0.0
        self._ready_t = 0.0
        self._state = "idle"
        self._drop_sound = False                           # the rest of an answer nobody wants
        self._dropped: list[bytes] = []                    # ...kept until it is certain that nobody wants it
        self._new_request = True                           # the next `heard` starts a request
        self._last_heard = self._turn_t = 0.0
        self._heard_any = False
        self._cloud_ends = False                           # `ready` said ends: "cloud" (part C, D103)
        self.cuts = False                                  # `ready` said cut: 1 (part C, D280): the cloud never stops
                                                           # her by itself; this speaker says when somebody speaks over her
        self.pauses = False                                # `ready` said pause: 1 (part C, D315): the cloud reads what was said
                                                           # over her first, and the live AI hears it only if it was for her
        self._asking = False                               # ...and this is going on now: what comes of her answer is kept
        self._holding = False                              # she is paused, and this speaker is still listening whether anybody spoke
        self._asked = 0                                    # ...with this number
        self._kept_at = 0.0                                # when her sound began to be kept back
        self._turned, self._new_from = True, 0             # all of her answer has come; and of what is kept, the next one begins here
        self.screen = lambda: False                        # can somebody see her on this box's screen? (screen.py)
        self.doing = lambda: ""                            # ...and what was she doing there when she was called?
        self.songs = False                                 # `ready` said music: true (D313): ANVE plays songs here
        self._lost_at = 0.0                                # when the talk's line broke, until it is back
        self._cut_n = 0                                    # the number of the last such moment in this talk
        self._stop = asyncio.Event()

    # ---------- the old client's face ----------

    @property
    def up(self) -> bool:
        return True

    def resume(self):
        pass

    async def run(self):
        """Nothing is kept open between talks: say "up" once and wait."""
        if self.on_link:
            await self.on_link(True, "")
        await self._stop.wait()

    async def close(self):
        self._stop.set()
        await self._hang_up()

    async def send(self, obj: dict) -> bool:
        t = obj.get("type")
        if t in ("wake", "ptt.start"):
            await self._open(cut=obj.get("cut"), told=bool(obj.get("told")))
            return True
        if t == "cut":
            if obj.get("real") is True and self._asking and obj.get("id") == self._asked:
                # This speaker has waited long enough and decides by itself that somebody spoke. The rest of this answer is
                # done with, and the next one is hers to say, whatever the cloud finds out meanwhile. (On 28 Dec 2026 the two
                # decided at the same moment on a slow line, and differently: her sound was kept back for good.)
                self._asking = False
                told = await self._tell(obj)
                if self._turned:
                    await self._heard_again()
                return told
            return await self._tell(obj)
        if t == "listen":
            # protocol 2: the cloud's `listen`, a talk ANVE opens with its token
            if self.talk is not None and self.talk.ended is None:
                return False                               # a talk is on already
            return await self._open(opening=str(obj.get("opening") or "")) is not False
        if t == "interrupt":
            self._keep_back()
            await self._hang_up()
            return True
        if t == "mute":
            if obj.get("on"):
                await self._hang_up()
            return True
        return False                                       # text, record.stop, ptt.end, ...

    def take_back(self) -> bytes:
        """Nobody had spoken after all (cutin.py): the rest of the answer, as far as it came meanwhile.
        What still comes is heard again."""
        rest, self._dropped, self._drop_sound, self._asking, self._holding = b"".join(self._dropped), [], False, False, False
        return rest

    def _keep_back(self):
        """From here on what comes of her is kept, not played."""
        self._drop_sound, self._dropped, self._kept_at, self._new_from, self._holding = True, [], time.monotonic(), 0, False

    async def _heard_again(self):
        """The old answer is done with, and all of it had come. Of the next one, which may have begun meanwhile ("your
        poster is ready"), what was kept comes first."""
        begun, self._dropped = self._dropped[self._new_from:], self._dropped[:self._new_from]
        self._drop_sound = self._holding = False
        for piece in begun:
            await self._on_sound(piece)

    def hold(self) -> int:
        """Somebody may be speaking over her (D280): what still comes of her answer is kept, not played, until
        `take_back` (nobody was) or the next request. Returns this moment's number, for the `cut` messages."""
        self._keep_back()
        self._asked, self._holding = 0, self.pauses
        self._cut_n += 1
        return self._cut_n

    async def pause(self, n: int, near: bool, words: bytes = b""):
        """She is silent, and the cloud reads what is said now (D315); the live AI goes on with her answer and knows nothing
        of it. What comes of that is kept (`take_back`). near: it is the voice she is talking with, or nobody else is here.
        words: what was heard until now. They go with the message: as sound they would wait for the clock (`_pump_mic`)."""
        self._keep_back()
        self._asking, self._asked = True, n
        self._new_request, self._turn_t = True, 0.0
        said = {"words": base64.b64encode(words[-128000:]).decode()} if len(words) >= 6400 else {}
        await self._tell({"type": "cut", "id": n, "paused": True, "near": near, **said})
        for i in range(0, 0 if said else len(words) - 1279, 1280):
            await self.send_audio(words[i:i + 1280])
        await self._say_state("listening")

    def another(self) -> int:
        """A number for a question to ANVE Box about somebody else's words, while she talks on."""
        self._cut_n += 1
        return self._cut_n

    async def _tell(self, obj: dict) -> bool:
        talk = self.talk
        if talk is None or talk.ended is not None or not hasattr(talk, "tell"):
            return False
        return bool(await talk.tell(obj))

    async def send_audio(self, pcm16: bytes) -> bool:
        """One 40 ms microphone frame. Kept until the talk is ready, then sent in order."""
        if self.talk is None or self.talk.ended is not None:
            return False
        if self._ready_t and self._sent_s - (time.monotonic() - self._ready_t) > SPARE_S and not pcm16.strip(b"\0"):
            return True                                    # silence, and we are ahead of the clock: room for words that hurry
        self._q.append(pcm16)
        return True

    # ---------- one talk ----------

    async def _open(self, opening: str = "", cut: int | None = None, told: bool = False):
        if self.talk is not None and self.talk.ended is None:
            # woken again inside a talk (talking over ANVE): the same talk goes on
            self._keep_back()
            self._drop_sound = not self._turned            # all of it was here: what comes next is her answer to them (their
            self._asking, self._asked = False, 0           # words may come later than that, or never)
            self._new_request = True
            self._turn_t = 0.0
            if self.cuts and not told:
                # D280: the cloud no longer stops her by itself, so it is told, whichever way the person cut
                # in (the listener, "Hey ANVE", the button). cut: the moment's number, if it has one already;
                # without one she was called, and waits for what they want instead of going on (D314).
                called = {} if cut is not None else {"called": True}
                if cut is None:
                    self._cut_n += 1
                await self._tell({"type": "cut", "id": cut if cut is not None else self._cut_n, "real": True, **called})
            await self._say_state("listening")
            return
        self._q.clear()
        self._said.clear()
        self._leaving = self._cut_off = False
        self._lost_at = 0.0
        if not self._call(**({"opening": opening} if opening else {})):
            return False
        self._task = asyncio.create_task(self._run_talk(self.talk))

    def _call(self, **extra) -> bool:
        """One call to the cloud; the talk on it takes what is in `_q` as soon as it is ready."""
        self._sent_s, self._ready_t = 0.0, 0.0
        self._drop_sound, self._new_request, self._heard_any = False, True, False
        self._last_heard = self._turn_t = 0.0
        self._cloud_ends = False
        self._turned, self._asked = True, 0
        self.cuts = self.pauses = self._asking = self._holding = False
        self._cut_n = 0
        try:
            there = {"cut": True, "pause": True, "screen": True}
            seen = [{**there, "pictures": True}, there] if self.screen() else []
            seen = [{**seen[0], "doing": self.doing()}, *seen] if seen and self.doing() else seen
            for more in (*seen, {"cut": True, "pause": True}, {"cut": True}, {}):      # an older copy knows less of it
                try:
                    talk = self._factory(self.cloud, self.identity, on_sound=self._on_sound, on_event=self._on_event, **more, **extra)
                    break
                except TypeError:
                    if not more:
                        raise
        except TypeError:
            log.warning("this copy of the team's anvebox_agent doesn't know %s: copy it again", ", ".join(extra))
            return False
        self.sessions_opened += 1
        self.talk = talk
        self._opened_t = time.monotonic()
        self._pump = asyncio.create_task(self._pump_mic(self.talk))
        self._watch = asyncio.create_task(self._watch_talk(self.talk))
        return True

    async def _call_again(self, wait_s: float) -> bool:
        """The line broke. The same talk goes on over a new one (the cloud keeps the conversation), and the
        person need not do anything: what they said last, and ANVE had not answered yet, goes first."""
        for task in (self._pump, self._watch, self._think):
            if task:
                task.cancel()
        said, voiced = list(self._said), []
        self._said.clear()
        voiced = [i for i, frame in enumerate(said) if _loud(frame)]
        if len(voiced) >= 5:                               # 0.2 s of a voice; less is not a word
            self._q = deque([*said[max(0, voiced[0] - 5):], *self._q], maxlen=self._q.maxlen)
        if self._state == "speaking":
            self._cut_off = True                           # what has arrived of her answer still plays
            await self._say_state("listening")
        if wait_s:
            await asyncio.sleep(wait_s)
        again = "words" if sum(map(_loud, list(self._q))) >= 5 else "listening"
        if self._leaving or not self._call(again=again):
            return False
        log.info("calling again (%s)", "with the words ANVE had not answered" if again == "words" else "nothing was left unanswered")
        return True

    async def _hang_up(self):
        self._leaving = True
        talk = self.talk
        if talk is not None and talk.ended is None:
            try:
                await talk.end()
            except Exception:                                # noqa: BLE001
                pass

    async def _run_talk(self, talk):
        until, lost = 0.0, {}
        while True:
            try:
                ended = await talk.run()
            except Exception as e:                           # noqa: BLE001
                log.exception("the voice talk failed")
                ended = {"type": "ended", "reason": "failed", "text": type(e).__name__, "seconds": 0}
            if self.talk is not talk:
                return
            now, reason = time.monotonic(), str(ended.get("reason") or "")
            broke = reason == "dropped" and talk.ready.is_set()
            if broke and not self._leaving:
                log.info("the line broke in the middle of the talk")
                await self._emit({"type": "line", "up": False})
                until, lost = now + AGAIN_S, ended
                self._lost_at = now
            elif not until or reason not in ("dropped", "unreachable", "failed", "busy"):
                break
            # "busy": the cloud has not let go of the talk on the broken line yet
            if self._leaving or now >= until or not await self._call_again(0.0 if broke else 1.0):
                ended = lost
                break
            talk = self.talk
        reason, text = str(ended.get("reason") or ""), str(ended.get("text") or "")
        log.info("talk over: %s after %s s%s", reason, ended.get("seconds", 0),
                 " (never became ready)" if not talk.ready.is_set() else "")
        for task in (self._pump, self._watch, self._think):
            if task and task is not asyncio.current_task():
                task.cancel()
        self.talk = None
        self._q.clear()
        if reason == "meeting" and ended.get("meeting"):
            # "ANVE, record this meeting": the cloud started one and ended the talk (part D
            # of the agreement). The speaker now records the room for it (meetings.py).
            await self._emit({"type": "meeting.start", "meeting": ended.get("meeting")})
        elif reason not in ("hung_up", "quiet") and text:
            # something the person should know: not added to an account, the owner is
            # already talking to ANVE in the app, the cloud cannot be reached, ...
            await self._emit({"type": "notice", "level": "error" if reason in ("refused", "unreachable", "failed", "dropped") else "info",
                              "announce": True, "reason": reason, "text": text})
        await self._say_state("idle", cloud=0)

    async def _pump_mic(self, talk):
        """Microphone frames to the cloud, in order, never far ahead of the clock."""
        try:
            await talk.ready.wait()
            while talk.ended is None:
                if not self._q:
                    await asyncio.sleep(0.01)
                    continue
                ahead = self._sent_s - (time.monotonic() - self._ready_t)
                if ahead > AHEAD_S:
                    await asyncio.sleep(min(0.2, ahead - AHEAD_S))
                    continue
                frame = self._q.popleft()
                if frame.strip(b"\0"):
                    self._said.append(frame)
                if not await talk.send_sound(frame):
                    return
                self._sent_s += len(frame) / 32000
                # a gap in what the speaker chose to send is not "behind the clock"
                self._sent_s = max(self._sent_s, time.monotonic() - self._ready_t - 0.2)
        except asyncio.CancelledError:
            pass

    async def _watch_talk(self, talk):
        """Hang up when nobody is talking any more (the cloud never does that itself)."""
        try:
            while talk.ended is None:
                await asyncio.sleep(0.25)
                now = time.monotonic()
                if not talk.ready.is_set():
                    continue
                if self._cloud_ends:
                    continue                             # part C, D103: the cloud ends this talk
                if self.room_busy():
                    if self._turn_t:
                        self._turn_t = now               # the window starts when the room is quiet
                    continue
                if self._turn_t and now - self._turn_t > self.follow_up_s and now - self._last_heard > self.follow_up_s:
                    log.info("nobody spoke for %.0f s after the answer: hanging up", self.follow_up_s)
                    await talk.end()
                    return
                if not self._heard_any and now - self._ready_t > self.silent_s:
                    log.info("nothing was heard in %.0f s: hanging up", self.silent_s)
                    await talk.end()
                    return
        except asyncio.CancelledError:
            pass

    # ---------- the cloud's events, as the speaker's old messages ----------

    async def _emit(self, msg: dict):
        if self.on_json:
            try:
                await self.on_json(msg)
            except Exception:                                # noqa: BLE001
                log.exception("handler failed for %s", msg.get("type"))

    async def _say_state(self, s: str, cloud: int = 1):
        self._state = s
        await self._emit({"type": "state", "s": s, "cloud": cloud, "rec": 0})

    KEPT_MOST = 12.5                                       # seconds; every wait of the speaker's own is shorter

    async def _on_sound(self, pcm: bytes):
        if self._drop_sound and pcm and time.monotonic() - self._kept_at > self.KEPT_MOST:
            # Whatever went wrong: nothing silences her for longer than this.
            log.warning("her sound had been kept back for %.0f s: she is heard again", time.monotonic() - self._kept_at)
            self._asking, self._asked = False, 0
            self._new_from = self._new_from if self._turned else len(self._dropped)
            await self._emit({"type": "freed", "after_s": round(time.monotonic() - self._kept_at, 1)})
            await self._heard_again()
        if self._drop_sound and pcm and len(self._dropped) < 3000:
            self._dropped.append(pcm)
        if self._drop_sound or not pcm:
            return
        self._turned = False
        self._said.clear()                                 # she answers: what was said has arrived
        if self._think:
            self._think.cancel()
        if self._state != "speaking":
            await self._say_state("speaking")
        if self.on_audio:
            await self.on_audio(pcm)

    async def _thinking_soon(self):
        try:
            await asyncio.sleep(1.0)
            if self._state == "listening" and self._heard_any and time.monotonic() - self._last_heard >= 0.95:
                # NOT a "thinking" state: the speaker stops sending the microphone outside
                # "listening", and Gemini needs to hear the silence to know the person has
                # finished. This only starts the soft thinking pulse; the first sound of
                # the answer ends it.
                await self._emit({"type": "tool.call", "name": "thinking"})
        except asyncio.CancelledError:
            pass

    async def _on_event(self, ev: dict):
        t = ev.get("type")
        if t == "ready":
            self._ready_t = time.monotonic()
            self._cloud_ends = ev.get("ends") == "cloud"
            self.cuts = ev.get("cut") == 1
            self.pauses = self.cuts and ev.get("pause") == 1
            self.songs = ev.get("music") is True
            if isinstance(ev.get("language"), str):        # for the few fixed words on the screen
                await self._emit({"type": "language", "language": ev["language"]})
            if isinstance(ev.get("about"), str):           # the cloud opened this talk: something is ready, a reminder
                await self._emit({"type": "about", "what": ev["about"]})
            if isinstance(ev.get("log"), str):             # a test box: this talk is logged (talklog.py, D282)
                await self._emit({"type": "log", "talk": ev["log"]})
            if self._lost_at:                                # the line that broke is back
                await self._emit({"type": "line", "up": True, "away_s": round(time.monotonic() - self._lost_at, 2)})
                self._lost_at = 0.0
            log.info("ANVE is listening (%.1f s after the wake word; this talk may last %s s)",
                     self._ready_t - self._opened_t, ev.get("limit"))
            await self._say_state("listening")
            if self._leaving:                              # muted or stopped while the call was on its way
                await self.talk.end()
            elif self._cut_off:
                self._cut_off = False
                await self._emit({"type": "earcon", "kind": "chime"})   # her answer broke off: "I am here again"
        elif t == "heard":
            self._last_heard, self._heard_any = time.monotonic(), True
            self._turn_t = 0.0
            if self._asking or self._holding:
                pass                                         # late words from before her answer: that one isn't over
            elif self._new_request or self._state == "speaking":
                self._new_request, self._drop_sound = False, False
                await self._say_state("listening")           # a new request: main clears its text
            await self._emit({"type": "transcript.in", "text": ev.get("text") or ""})
            if self._think:
                self._think.cancel()
            self._think = asyncio.create_task(self._thinking_soon())
        elif t == "said":
            await self._emit({"type": "transcript.out", "text": ev.get("text") or ""})
        elif t == "interrupted":
            self._drop_sound = self._asking = self._holding = False
            self._turned = True
            await self._emit({"type": "stop_audio"})
            await self._say_state("listening")
        elif t == "turn":
            self._said.clear()
            self._drop_sound = self._asking or self._holding  # paused, and the live AI has finished: the rest is here
            if not self._turned:
                self._turned, self._new_from = True, len(self._dropped)
            self._new_request = True
            self._turn_t = time.monotonic()
            await self._emit({"type": "turn.done"})
            await self._emit({"type": "listening", "until_s": self.follow_up_s})
            await self._say_state("listening")
        elif t in ("action", "rule"):
            log.info("ANVE %s", "did something" if t == "action" else "proposed a rule")
            await self._emit({"type": "tool.result", "name": t, "ok": True, "status": "done"})
        elif t == "working":
            # ANVE is busy with something that takes a while: the soft thinking pulse
            await self._emit({"type": "tool.call", "name": "working", **({"tools": ev["tools"]} if ev.get("tools") else {})})
        elif t == "job":
            # ANVE Box (K7, D259): one of the person's long jobs (a deck, a document, a screen) is being
            # made, or no longer: the light's slow working layer over the listening glow
            await self._emit({"type": "job", "running": ev.get("running") is True, **({"what": ev["what"]} if ev.get("what") else {})})
        elif t == "hearing":
            # what has been understood so far of the request that is still being spoken, for the screen
            await self._emit({"type": "hearing", "text": ev.get("text")})
        elif t == "move":
            # her on the screen: she dances, waves, takes out her laptop (only where somebody can see her)
            await self._emit({"type": "move", "move": ev.get("move")})
        elif t == "picture":
            # D336: a picture she made for them, to stand on this box's own screen: a link that is good for a few minutes
            await self._emit({"type": "picture", **{k: ev.get(k) for k in ("url", "title", "width", "height")}})
        elif t == "cut":
            # D314: nobody wanted anything of her, and she goes on (real: false); or what somebody else said was for
            # her after all (real: true)
            if ev.get("real") is True and ev.get("id") == self._asked:
                self._asking = False
                if ev.get("rest") is False:                  # nothing of the old answer is still to come (D315)
                    self._drop_sound = False
            await self._emit({"type": "cut", "id": ev.get("id"), "real": ev.get("real"), **({"why": ev["why"]} if "why" in ev else {})})
        elif t == "others":
            # D314: what was said just now wasn't meant for ANVE: other people are in the room
            await self._emit({"type": "others"})
        elif t == "clip":
            # D282: the person said that something was wrong: the sound of the last seconds is kept
            await self._emit({"type": "clip", "before": ev.get("before"), "after": ev.get("after")})
        elif t == "warning":
            log.info("a minute of this talk is left")
        elif t == "offer":
            # ANVE is about to offer to play something here ("Sunaoon?"): her answer is hers
            await self._emit({"type": "offer", "what": str(ev.get("what") or "")})
        # "chat", "ended" (handled when run() returns) and unknown types: nothing to do
