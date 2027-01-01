"""The ANVE speaker: one asyncio program.

    microphone -> PipeWire echo canceller (+ high-pass, noise suppression) -> AGC
               -> wake word on this device      (idle: nothing is uploaded)
               -> ANVE over the session socket  (after a wake, in push-to-talk, while a
                                                 meeting is being recorded)
    ANVE reply audio -> jitter buffer -> echo-cancel sink -> speaker
    ANVE `state`     -> LED strip          buttons -> mute / push-to-talk / interrupt

Run:  .venv/bin/python -m anve_device.main [--config config.toml] [--url ws://...]
"""
import argparse
import asyncio
import base64
import json
import logging
import math
import os
import re
import signal
import statistics
import subprocess
import threading
import time
import wave
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import config as C
from . import nlu
from . import skills
from .appapi import AppApi, pair_file
from .audio import Capture, nodes
from .client import Client
from .cutin import CutIn
from .dsp import Agc
from .ident import state_dir
from .playback import EARCONS, EchoCancel, Playback, tone
from .netwatch import NetWatch
from .talklog import Trail, code
from .turn import Turn
from .wake import RATE, Burst, Enrolled, Head, Segmenter, SentenceHead, SileroVAD, Spotter

log = logging.getLogger("anve.device")
FRAME = 640
SILENCE = bytes(FRAME * 2)          # one 40 ms frame of digital silence


#: a sentence that begins like an order to the speaker itself (music, its browser)
COMMAND_LIKE = re.compile(r"\W*((hey|hi|ok|okay) [\w']+\W+)?(please |can you |could you |will you )?"
                          r"(play|pause|stop|resume|skip|next|open|volume|put on|turn (it|the)|"
                          r"(set|change|make|increase|decrease|raise|lower|reduce|turn up|turn down) "
                          r"(the )?(speaker )?volume)\b", re.I)


def _be_nice():
    try:
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
    except OSError:
        pass


MEETING_HOLD_START_S = 3.0         # the action button held this long starts a meeting
MEETING_HOLD_STOP_S = 1.5          # ... and held this long during a meeting stops it


def updated_at_night(up: float | None = None, hour: int | None = None) -> bool:
    """Started again between 22:00 and 08:00 on a machine that has been on for a while: an update, and somebody may be
    asleep. Whoever has just switched it on wants to hear that it is ready."""
    if up is None:
        try:
            up = float(Path("/proc/uptime").read_text().split()[0])
        except (OSError, ValueError):
            return False
    return up > 300 and not 8 <= (time.localtime().tm_hour if hour is None else hour) < 22


class Device:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.body = None                              # protocol 2 (boxbody.py), with the ANVE Box cloud
        self.tube_page = ""                           # the cloud's page that plays what ANVE finds (tube.py)
        s, a, w = cfg["server"], cfg["audio"], cfg["wake"]
        v = cfg.get("voice") or {}
        if v.get("backend") == "anve-box":
            # the ANVE Box cloud's Gemini voice: one connection per talk (boxvoice.py)
            from .boxlink import load_identity
            from .boxvoice import BoxVoice
            self.client = BoxVoice(cfg["boxlink"]["cloud"], load_identity(),
                                   follow_up_s=float(v.get("follow_up_s", 8)),
                                   on_json=self.on_json, on_audio=self.on_audio, on_link=self.on_link,
                                   room_busy=lambda: time.monotonic() < self.reply_until)
            log.info("voice: the ANVE Box cloud (%s), one connection per talk", cfg["boxlink"]["cloud"])
            if cfg["boxlink"].get("speaker_socket"):
                # protocol 2: the cloud runs the box's body through the box link (boxbody.py)
                from .boxbody import BoxBody
                self.body = BoxBody(self, cfg["boxlink"]["speaker_socket"], cfg["lumina"].get("dashboard_port", 8742))
                self.tube_page = C.player_page(cfg)
        else:
            self.client = Client(s["url"], s["key_file"], engine=s["engine"], mode=s["mode"],
                                 speak=s["speak"], codec=s["codec"], on_json=self.on_json,
                                 on_audio=self.on_audio, on_link=self.on_link)
        self.ec = EchoCancel(a["mic"], a["speaker"], noise_suppression=a["noise_suppression"],
                             on_state=self.on_devices, on_loaded=self.on_canceller,
                             clock_repair=a["mic_clock_repair"])
        self.capture = Capture(EchoCancel.SOURCE)
        spool = str(state_dir() / "talklog")
        self.cutin = CutIn(self.on_cut_in, str(state_dir()), w["cut_in_keep"] or None,
                           clock=bool(a["mic_clock_repair"]), clips=spool) if w["cut_in"] else None
        # The talk log (ANVE Box D282): does nothing unless the cloud logs this box's talks.
        self.trail = Trail(Path(spool), clip=self.cutin.ask if self.cutin else None)
        if v.get("backend") == "anve-box":
            from anvebox_agent.cloud import netlog
            netlog.listen(self.trail.net)             # what becomes of its lines to the cloud (D283)
        self.her_text = ""                            # what she has said in this answer, for the log
        self.cut: dict | None = None                  # an answer just cut off, until it is certain that somebody spoke
        self.given_up: dict | None = None             # ...and one this speaker gave up before the cloud's word on it had come
                                                      # ("held": only paused, and nothing of the room goes out yet)
        self.left: dict | None = None                 # the rest of an answer that a person stopped, until their words come
        self.unsure: dict = {}                        # other people's words over her: ANVE Box is asked whether they are for her
        self.alike: float | None = None               # how much the voice at the last stop was like the one she is talking with
        self.wary_until = 0.0                         # she was paused for nothing just before: until then she talks on while it is read
        self.voiced = 0                               # frames with speech in them so far (40 ms each)
        self.talking = False                          # what the listener was told last: is a talk on?
        self.company_until = 0.0                      # other people have been heard here: until then their voices are told apart
        self.room_talk: list[float] = []              # when somebody spoke here lately, and not to her
        self.doubt = 0.0                              # when the listener last thought somebody began over her voice
        self.kept_back: list = []                     # the microphone since her answer ended, until it has decided
        self.mistakes: list[float] = []               # when she had stopped, and nobody had spoken
        self.voice_db = self._kept_level()            # her voice, this much softer than the volume says (see _her_level)
        self.too_loud = False                         # her last answer was at the microphone's limit
        self.heard_by: dict = {}                      # the listener's numbers at the last stop, for the log
        self.deaf_until = 0.0                         # ...twice in a short time: she speaks on until then
        self.playback = Playback(EchoCancel.SINK, jitter_ms=a["jitter_ms"],
                                 tail_ms=a["output_tail_ms"])
        self.agc = Agc(a["agc_target_db"], a["agc_max_gain_db"])
        self.vad = SileroVAD()
        self.segmenter = Segmenter(early_s=w["early_s"], own_vad=False)
        # the owner's recorded "Hey ANVE" (tools/wake_enroll.py); no file = text rules only
        enrolled = Enrolled(Path(__file__).resolve().parent.parent / w["enrol_file"],
                            w["enrol_whole"], w["enrol_prefix"]) if w.get("enrol_file") else None
        if enrolled and enrolled.templates:
            log.info("wake word: also matching %d recordings of the owner's voice", len(enrolled.templates))
        stop = Enrolled(Path(__file__).resolve().parent.parent / w["stop_file"],
                        w["enrol_whole"], w["enrol_prefix"]) if w.get("stop_file") else None
        if stop and stop.templates:
            log.info("ANVE stop: matching %d recordings of the owner's voice", len(stop.templates))
        self.spotter = Spotter(w["model"], w["threads"], tokens=w["tokens"], enrolled=enrolled, stop=stop)
        if w.get("model_file"):
            self.spotter.head = Head(Path(__file__).resolve().parent.parent / w["model_file"])
            self.spotter.head_limit, self.spotter.head_live = w["model_limit"], bool(w["model_live"])
            if self.spotter.head.session is not None:
                log.info("wake word: trained model loaded (limit %.2f, %s)", w["model_limit"],
                         "live" if w["model_live"] else "shadow: it only reports, it wakes nothing")
        music_model = Path(__file__).resolve().parent.parent / "models" / "wake_head_music.onnx"
        if music_model.exists():
            self.spotter.over_head = Head(music_model)
            if self.spotter.over_head.session is not None:
                log.info("wake word over music: a trained model of its own (sure at %.2f, or twice at %.2f)", self.spotter.over_limit, self.spotter.over_twice)
        sentence_model = music_model.with_name("wake_sentence.onnx")
        if sentence_model.exists():
            self.spotter.over_sentence = SentenceHead(sentence_model)
            if self.spotter.over_sentence.session is not None:
                log.info("over music, whole sentences: her name anywhere, and \"gaana band karo\", by their sound")
        self.last_intent, self.last_intent_t = None, 0.0     # for "thoda aur", "again"
        self.heard_buf = deque(maxlen=150)
        self._stop_task = None
        self.burst = Burst()                          # a voice standing out of our own music
        # The wake-word decodes run at low priority (nice 10): sound in and out must never
        # wait for them. Heard as stutter in music before this. The model's own worker
        # threads are created from this thread and inherit its priority.
        self.pool = ThreadPoolExecutor(1, thread_name_prefix="anve-wake", initializer=_be_nice)
        self.ring = self.screen = None                # the light; and her on the box's own screen (screen.py)
        # 15 s of processed 40 ms frames: (sample index, frame, speech?, silent?)
        self.buf: deque = deque(maxlen=375)
        self.turn = Turn(cfg["listen"]["start_s"], cfg["listen"]["pause_s"])
        self._flags: deque = deque()                  # the two flags, delayed like the uplink frame
        self.index = 0
        # what the server last said, and what this device is doing
        self.link = False
        self.srv = {"s": "idle", "cloud": 0, "rec": 0}
        self.mic_ok = self.speaker_ok = False
        self.muted = False
        self.streaming = False
        self.send_from = None                         # sample index to resume sending from
        self.ptt = False
        self.recording = False
        self.action_down = False
        self.action_t = self.last_tap = 0.0
        self.reply_until = 0.0                        # when the reply's sound has left the room
        self.alarm_until = 0.0
        self.last_wake_start = -1
        self.wake_t = 0.0
        # skills the speaker runs itself (its own browser, music), and thinking sounds
        self.media = skills.Media(cfg["skills"].get("duck", 0.3), cfg["skills"].get("muffle", True),
                                  cfg["skills"].get("music_max", 0.0)) \
            if cfg["skills"]["enabled"] else None
        if self.media and self.tube_page:
            from .tube import Tube
            self.media.browser.not_mine = self.tube_page.split("://", 1)[-1]
            self.media.tube = Tube(self.media.browser, self.tube_page, on_change=self.body.music_changed)
        self.song_t = 0.0                             # a song was in the room's sound up to here
        self.nears: list = []                         # how loud the speaker is at the microphone here (_song_limit)
        if self.media and self.media.music_max:
            self.media.music_max = self._kept_limit(self.media.music_max)
        self.fillers = skills.Fillers() if cfg["thinking"]["mode"] == "voice" else None
        self.heard = ""                               # this request, as ANVE reports it
        self.offers = nlu.OfferWatch()                # does the next request answer ANVE's offer to play?
        self.answers = 0                              # how often she has begun to speak so far
        self.has_spoken = False                       # ANVE has said something in this talk...
        self.heard_talking = False                    # ...before this request: it is a conversation
        self.heard_offered = False                    # this request does: see _ctx
        self.anve_asked = False                       # ANVE asked something since the last request ("?")
        self.heard_asked = False                      # ...before this request: see _ctx
        self.skill_done_for = ""
        self.drop_reply_until = 0.0                   # ANVE's own answer to a local skill
        self.thinking = self.tool_pending = False
        self.job_running = False                      # one of the person's long jobs is being made (the light)
        self.last_filler = 0.0
        self._think_task = None
        self.chimed_at = 0.0                          # when the listening chime last played
        self.started_sound = False                    # the once-per-start "ready" chord
        self.holding, self.hold_t = False, 0.0        # ANVE's answer held back (see on_audio)
        self.held: list = []
        # the thinking pulse: two very soft notes, a fourth apart, that alternate
        self._ticks = (tone((587.3,), ring=0.20, gain=0.055), tone((784.0,), ring=0.20, gain=0.055))
        self.win: deque = deque(maxlen=75)            # last 3 s, for the wake check over music
        self.win_n = 0
        self.spot_busy = False
        self.spot_next = None                         # the newest segment waiting for the recogniser
        self._diag_checked, self._diag_until = 0.0, 0.0
        self._over = None                             # somebody speaks over our own music just now (_over_music)
        self.over_said: list = []                     # ...and what they say: (sound, whole?, up to this sample)
        self.over_best = 0.0                          # how much the earlier pieces of this sentence sounded like her name
        self.stats = {"wakes": 0, "barges": 0, "cut_ins": 0, "waited": 0, "replaced": 0, "spot_ms": deque(maxlen=200)}
        self._look = "idle"
        # the phone app's API on the local network (appapi.py)
        self.app = AppApi(self, cfg) if cfg["app"]["enabled"] else None
        # a meeting being recorded in the room (meetings.py): the recorder, and where on
        # the microphone's sample counter it began
        self.meeting = None
        self.meeting_origin = 0
        self._meeting_task = None
        self._meeting_starting = False                # a start is under way (the voice and the cloud may both ask)

    # ---------- LEDs ----------

    def look(self):
        """What the speaker is doing, as one word: shown on the LEDs and in the app."""
        now = time.monotonic()
        s = self.srv["s"]
        if self.client.halted:
            look = "halted"
        elif self.meeting and self.mic_ok:
            look = "recording"                            # also without the cloud: the recording goes on
        elif not self.link or not (self.mic_ok and self.speaker_ok) or s == "error":
            look = "error"
        elif self.muted or s == "muted":
            look = "muted"
        elif now < self.alarm_until:
            look = "alarm"
        elif self.ptt or (self.cut and self.cut.get("held")):
            look = "listening"                        # also while she pauses to hear whether somebody spoke
        elif s == "speaking" or (s != "thinking" and now < self.reply_until):
            look = "speaking"
        elif self.recording and s in ("idle", "listening"):
            look = "recording"
        else:
            look = s
        self._look = look
        if self.ring:
            self.ring.set(look, cloud=bool(self.srv.get("cloud")) or self.ptt)
        if self.body:
            self.body.report()                        # what the box is doing, for the cloud (protocol 2)

    # ---------- server -> device ----------

    async def on_link(self, up: bool, why: str):
        self.link = up
        if up:
            log.info("connected")
            if self.muted:
                await self.client.send({"type": "mute", "on": True, "hw": True})
            asyncio.create_task(self._startup_sound())
        else:
            self.streaming = self.ptt = False
            self.recording = bool(self.meeting)       # a meeting goes on here without the cloud, and its light with it
            self.srv = {"s": "idle", "cloud": 0, "rec": 0}
            self.thinking = self.tool_pending = False
            if self.media and self.media.ducked:
                await self.media.unduck()
        self.look()

    async def on_audio(self, pcm: bytes):
        self.thinking = self.tool_pending = False
        now = time.monotonic()
        if now < self.drop_reply_until:
            return                       # a local skill answered this request instead
        pcm = self._soft(pcm)
        self.left = None                 # she answers them: the rest of the old answer is not wanted any more
        if self.holding:
            # The request began like a command to the speaker ("play ..."). ANVE cannot
            # play music and starts "Sorry, I can't ..."; that was audible before the
            # speaker took over. So its answer waits here until the speaker has decided:
            # thrown away if the speaker handles the request, played if it does not.
            if now - self.hold_t < 5.0:
                self.held.append(pcm)
                return
            self._release_held()
        self.playback.play(pcm)
        self.reply_until = time.monotonic() + self.playback.remaining()

    def _release_held(self):
        """Not a request for the speaker after all: let ANVE's answer be heard."""
        held, self.held, self.holding = self.held, [], False
        for pcm in held:
            self.playback.play(pcm)
        if held:
            self.reply_until = time.monotonic() + self.playback.remaining()

    # ---------- thinking sounds and local skills ----------

    def _media_on(self) -> bool:
        return bool(self.media and self.media.playing)

    def _media_loud(self) -> bool:
        """Music at full volume: nobody is talking to the assistant right now."""
        return bool(self.media and self.media.playing and not self.media.ducked)

    def _filler(self, kind: str):
        now = time.monotonic()
        if not self.fillers or self.recording or now < self.drop_reply_until or \
                now < self.reply_until or now - self.last_filler < 2.5:
            return
        clip = self.fillers.pick(kind)
        if clip:
            self.last_filler = now
            self.playback.play(clip)

    async def _think_aloud(self):
        """ANVE is working: let the person hear that, until the answer starts.

        "tone" (the default): two very soft notes that alternate, about one a second,
        a quiet "still here" pulse. "voice": spoken fillers from a speech synthesizer
        (the owner found that voice robotic, so it is no longer the default)."""
        t = self.cfg["thinking"]
        if t["mode"] == "off":
            return
        await asyncio.sleep(t["after_s"])
        for n in range(45):
            if not (self.thinking or self.tool_pending):
                return
            now = time.monotonic()
            quiet = now >= self.reply_until and now >= self.drop_reply_until and not self.recording
            if t["mode"] == "voice":
                self._filler("FIRST" if n == 0 else "LONG")
                await asyncio.sleep(t["again_s"])
            else:
                if quiet:
                    self.playback.play(self._ticks[n % 2])
                await asyncio.sleep(0.85)

    def _ctx(self) -> dict:
        """What the speaker is doing, for nlu.understand: the same words mean different
        things with music on, with music paused, with a podcast episode paused, right after
        a volume change, or just after ANVE offered to play something ("Sunaoon?" "Sunao":
        the answer is ANVE's)."""
        m = self.media
        playing = bool(m and (m.playing or m.ducked))
        return {"playing": playing,
                "paused": bool(m and not playing and (m.browser.has_media or m.tube and m.tube.paused)),
                "episode": bool(m and m.episode.paused is not None and not m.episode.playing),
                "last": self.last_intent, "age": time.monotonic() - self.last_intent_t,
                "talking": self.heard_talking,
                "offered": self.heard_offered, "asked": self.heard_asked}

    def _understand(self, text: str) -> dict | None:
        if not self.media:
            return None
        intent = nlu.understand(text, self._ctx())
        if getattr(self.client, "songs", False) and intent and intent["do"] not in ("pause", "maker"):
            # ANVE plays songs here (their D313) and knows what is meant; only a plain "stop" and "who made
            # you" are quicker, or right, from here. This word list read "fan chala do" as a song's name.
            return None
        if intent and intent["do"] == "volume" and self.body and self.body.offers("set_volume"):
            return None                               # ANVE does it with the box's own tool (D113)
        if intent and intent["do"] == "time" and not getattr(self.client, "can_type", True):
            # The ANVE Box cloud's Gemini knows the local time (asked 24 Nov 2026 at 15:04
            # IST, it said "3:04 PM") and says it in its own voice. The speaker's own clock
            # line was only for the old platform, which answered "4 PM" at 5:15 PM; on this
            # cloud it could only be spoken by the plain built-in voice.
            return None
        if not intent:
            old = skills.parse(text)                  # the browser orders: "open ...", "search ..."
            intent = old if old and old["do"] in ("open", "search") else None
        return intent

    async def _say_exactly(self, line: str, why: str):
        """ANVE's voice says one line the speaker worked out itself (a typed turn)."""
        await asyncio.sleep(0.3)                      # let the interrupted answer stop
        if not getattr(self.client, "can_type", True):
            await self._say_locally(line)             # the ANVE Box cloud takes no typed turns
            return
        await self.client.send({"type": "text", "text":
                                f"[From the speaker device] {why}, so call no tool and do not correct it. "
                                f"Say exactly these words and nothing before or after them: {line}"})

    async def _say_locally(self, line: str):
        """The speaker's own (plain) voice, for a line no cloud voice can say for it."""
        log.info("the speaker says a line itself (%d characters)", len(line))
        clip = await asyncio.to_thread(skills.render, line)
        self.playback.play(clip or tone(EARCONS["end"]))
        self.reply_until = time.monotonic() + self.playback.remaining()

    async def _maybe_skill(self):
        """Is this request one the speaker handles itself (music, its browser)?"""
        # The transcript arrives in pieces. Acting on the first piece once turned "Play
        # How You Feel by Amishar" into a bare "Play" (and the radio came on, and the
        # interrupt we send cut the rest of the sentence off). So wait until no new piece
        # has arrived for 1.2 s; a later piece starts its own wait.
        before = self.heard
        await asyncio.sleep(1.2)
        if self.heard != before:
            return
        text = self.heard.strip()
        intent = self._understand(text)
        if not intent and COMMAND_LIKE.match(text):
            # a command to the device itself that was not understood: worth seeing
            log.info("device-style request left to ANVE: %r", text[:90])
        if not intent or text == self.skill_done_for:
            self._release_held()                      # ANVE's own answer stands
            return
        self.skill_done_for = text
        self.held, self.holding = [], False           # the speaker handles it: drop ANVE's answer
        log.info("local skill: %s %r", intent["do"],
                 intent.get("query") or intent.get("station") or intent.get("name") or "")
        # ANVE will answer too ("I can't play music"): stop that answer and drop it
        self.drop_reply_until = time.monotonic() + 12
        self.thinking = self.tool_pending = False
        self.playback.flush()
        self.reply_until = 0.0
        await self.client.send({"type": "interrupt"})
        # "Playing <song> by <artist>", in ANVE's own voice, while the search runs. The
        # speaker has no voice of its own worth hearing, so it asks ANVE to say the line:
        # a typed turn through the same socket (it is recorded in the session as typed).
        line = ""
        if intent["do"] == "youtube":
            line = f"Playing {intent['query']}."
        elif intent["do"] == "radio":
            line = f"Playing {skills.RADIO.get(intent.get('station'), skills.RADIO['default'])[0]}."
        if intent["do"] in ("volume", "next"):        # what "more" / "again" will refer to
            self.last_intent, self.last_intent_t = intent, time.monotonic()
        if intent["do"] == "time":
            # the cloud does not know this device's local time: ANVE says the Pi's clock
            await self._say_exactly(skills.time_line(), "The speaker read its own clock")
            return
        if intent["do"] == "maker":
            # "Who made you?" The owner asked for this answer, and only when someone asks.
            # Where the cloud takes no typed turns it is a recorded line in a natural voice
            # (sounds/maker.pcm: Kokoro "af_heart", Apache-2.0), not the plain built-in one.
            line = "I was made by Amish Sharma."
            clip = b""
            if not getattr(self.client, "can_type", True):
                try:
                    clip = (Path(__file__).resolve().parent / "sounds" / "maker.pcm").read_bytes()
                except OSError:
                    pass
            if clip:
                await asyncio.sleep(0.3)
                self.playback.play(clip)
                self.reply_until = time.monotonic() + self.playback.remaining()
            else:
                await self._say_exactly(line, "The speaker knows who built it")
            return
        if intent["do"] == "nowplaying":
            now = self.media.now()
            await self._say_exactly(f"This is {now['title']}." if now else "Nothing is playing right now.",
                                    "The speaker looked at its own music player")
            return
        if intent["do"] == "volume_query":
            await self._say_exactly(f"The volume is {round(self.cfg['audio']['speaker_volume'] * 100)} percent.",
                                    "The speaker read its own volume")
            return
        if line and self.cfg["skills"].get("announce", True) and getattr(self.client, "can_type", True):
            await asyncio.sleep(0.3)                  # let the interrupted answer stop
            # reply audio stays discarded until the server echoes this typed turn back
            # (see transcript.in): nothing of the interrupted answer can slip through
            await self.client.send({"type": "text", "text":
                                    "[From the speaker device] The speaker is doing this itself right now, "
                                    "so call no tool. Do not apologise and do not say you cannot play "
                                    f"music. Say exactly these words and nothing before or after them: {line}"})
        try:
            if intent["do"] == "volume":
                a = self.cfg["audio"]
                if "level" in intent:                 # "set volume to 30 percent": exactly that
                    a["speaker_volume"] = round(intent["level"], 2)
                else:                                 # "volume up" / "volume down": 10 % steps
                    a["speaker_volume"] = round(max(0.1, min(1.0, a["speaker_volume"] + intent["step"])), 2)
                await asyncio.to_thread(self._set_volume)
                await asyncio.to_thread(self._remember_volume, a["speaker_volume"])
                say = ""
                self.playback.play(tone(EARCONS["chime"]))     # heard at the new volume
            else:
                say = await self.media.run(intent)
        except Exception:                                    # noqa: BLE001
            log.exception("local skill failed")
            say = "Sorry, that did not work."
        if say:
            log.info("local skill said: %s", say)
            # a falling chime, not a synthesized sentence, unless spoken fillers are on
            clip = await asyncio.to_thread(skills.render, say) if self.fillers else b""
            self.playback.play(clip or tone(EARCONS["end"]))

    async def media_watch(self):
        """Keep `media.playing` true to what the browser is really doing."""
        while self.media:
            await asyncio.sleep(5)
            if not self.media.ducked:
                await self.media.refresh()
                await self.media.recap()

    async def _unduck_when_quiet(self):
        """The conversation is over: bring the music back if we paused it for it."""
        for _ in range(120):
            await asyncio.sleep(0.5)
            if self.streaming or self.ptt or self.srv["s"] != "idle":
                return                                # still talking: a later idle resumes it
            if time.monotonic() >= self.reply_until + 0.5:
                break
        if self.media and self.media.ducked:
            await self.media.unduck()

    async def on_json(self, m: dict):
        t = m.get("type")
        if self.app:
            self.app.on_server(m)
        if self.screen:
            self.screen.on_server(m)
        if t == "state":
            self.srv = {"s": m.get("s", "idle"), "cloud": m.get("cloud", 0),
                        "rec": m.get("rec", 0)}
            s = self.srv["s"]
            self.trail.note("state", s=s)
            if s == "idle" and not self.srv["cloud"]:
                self._log_talk("")
            if self.cutin and bool(self.srv["cloud"]) != self.talking:
                self.talking = bool(self.srv["cloud"])
                self.cutin.ask({"talking": self.talking})
                self.cutin.ask({"reads": bool(getattr(self.client, "pauses", False))})
                now = time.monotonic()
                self.room_talk = [t for t in self.room_talk if now - t < 180]
                if self.talking and len(self.room_talk) >= 3:
                    self._in_company("people were talking here before it")
                elif self.talking:
                    self.cutin.ask({"company": now < self.company_until})
            if s == "listening" and self.srv["cloud"]:
                self.heard, self.drop_reply_until = "", 0.0       # a new request begins
                self.skill_done_for = ""
                self.holding, self.held = False, []
                self.thinking = self.tool_pending = False
            elif s == "thinking":
                self.thinking = True
                if self._think_task is None or self._think_task.done():
                    self._think_task = asyncio.create_task(self._think_aloud())
            elif s == "speaking":
                self.thinking = self.tool_pending = False
                self.has_spoken = True
                self.answers += 1
            elif s == "idle":
                self.thinking = False                 # a pending tool keeps the fillers going
                if not self.srv["cloud"]:
                    self.job_running = False          # the talk is over: its working layer goes with it
                self.offers.idle()
                self.anve_asked = self.has_spoken = False
                if self.media and self.media.ducked:
                    asyncio.create_task(self._unduck_when_quiet())
            if m.get("rec"):
                self.recording = True
            # stream only while the server is listening; it tells us when to stop
            was = self.streaming
            self.streaming = self.srv["s"] == "listening" and not self.muted
            if s == "listening":
                self.her_text = ""
            if self.streaming and not was:
                self.turn.start(waiting=False)        # a follow-up: the server is listening already
            elif was and not self.streaming:
                t = self.turn.stats                   # numbers only, never what was said
                log.info("turn over: began by %s after %.1f s of waiting, %d pause frames held back, "
                         "%d of them never sent", t["began"] or "?", t["waited"] * 0.04, t["held"], t["dropped"])
                self.trail.note("mic_turn", began=t["began"], waited_s=round(t["waited"] * 0.04, 2), held=t["held"],
                                dropped=t["dropped"])
                self.turn.stats = {"held": 0, "dropped": 0, "waited": 0, "began": ""}
            if not self.streaming:
                self.send_from = None
            log.info("state %s%s%s", self.srv["s"], " cloud" if self.srv["cloud"] else "",
                     " rec" if self.srv["rec"] else "")
        elif t == "earcon":
            kind = m.get("kind", "chime")
            notes = EARCONS.get(kind, EARCONS["chime"])
            if kind == "wake" and time.monotonic() - self.chimed_at < 3.0:
                pass                                  # already chimed when the word was heard
            elif kind == "alarm":
                rounds = self.cfg["alarm"]["rounds"]
                pcm = b"".join(tone(notes, each=0.09, gain=0.3) + bytes(24000) for _ in range(rounds))
                self.alarm_until = time.monotonic() + len(pcm) / 48000
                log.info("alarm ringing")
                self.playback.play(pcm)
            else:
                self.playback.play(tone(notes))
        elif t == "stop_audio":
            self.playback.flush()
            self.reply_until = 0.0
            if self.cut and self.cut.get("held"):     # ANVE Box stopped her for good: it heard a person
                await self._spoke(self.cut, "the cloud heard a person", told=True)
        elif t == "log":
            self._log_talk(str(m.get("talk") or ""))
        elif t == "clip":
            self.trail.clip("marked", before=min(40.0, float(m.get("before") or 40.0)), after=float(m.get("after") or 0.0))
        elif t == "line":
            self.trail.note("line", up=bool(m.get("up")), **({"away_s": m["away_s"]} if "away_s" in m else {}))
        elif t == "cut":
            theirs = self.unsure.pop(m.get("id"), None)
            if theirs and m.get("real") is True:
                await self._they_meant_her(theirs)
            elif self.left and self.left["id"] == m.get("id") and m.get("real") is False:
                self._take_up(self.left, agreed=m.get("why") == "agreed")   # nobody wanted anything of her: the rest of her sentence
            elif self.given_up and self.given_up["id"] == m.get("id") and m.get("real") is False:
                late, self.given_up = self.given_up, None      # its word comes late: nobody had wanted anything
                if self.left is None and not self.playback.active and self.answers == late["answer"] and time.monotonic() - late["at"] < 9:
                    self._take_up(late)
            elif self.left and self.left["id"] == m.get("id") and m.get("real") is True:
                self.trail.note("spoke", id=self.left["id"], why="their words", after_s=round(time.monotonic() - self.left["at"], 2))
                self.left = None                      # the live AI hears them now (D315)
        elif t == "listening":
            log.info("follow-up window open for %.1f s", float(m.get("until_s") or 0))
        elif t == "turn.done":
            if m.get("latency_ms") is not None:
                log.info("turn done: server latency %s ms", m["latency_ms"])
        elif t == "transcript.in":
            log.debug("%s %s", t, m.get("text"))
            if not (self.left and self.left.get("asks") or getattr(self.client, "pauses", False) and self.cut and self.cut.get("held")):
                # (while she is paused the live AI hears nobody: such words are late ones from before this answer)
                self.cut = self.left = self.given_up = None   # somebody did speak: the old answer is done with
            if self.mistakes and time.monotonic() - self.mistakes[-1] < 1.0:
                self.mistakes.pop()                   # "achha", and she goes on: that was no mistake
                self.deaf_until = 0.0
            if m.get("typed"):
                # our own "say this line" request, echoed: from here on the audio is the
                # announcement, so stop throwing reply audio away
                self.drop_reply_until = 0.0
            else:
                if not self.heard:                    # a request's first words: had ANVE just offered?
                    # kept with them past the talk's end; the offer is answered once they speak
                    self.heard_offered = self.offers.person_starts()
                    self.heard_asked, self.anve_asked = self.anve_asked, False
                    self.heard_talking = self.has_spoken
                self.heard += str(m.get("text") or "")
                if self.media:
                    if not self.holding and (COMMAND_LIKE.match(self.heard) and not getattr(self.client, "songs", False)
                                             or self._understand(self.heard)):
                        self.holding, self.hold_t, self.held = True, time.monotonic(), []
                        self.playback.flush()         # cut a "Sorry" that already started
                        self.reply_until = 0.0
                    asyncio.create_task(self._maybe_skill())
        elif t == "freed":
            self.trail.note("freed", after_s=m.get("after_s"))   # her sound had been kept back for too long
        elif t == "others":
            self._in_company("the cloud says that some words weren't for her")
        elif t == "job":
            self.job_running = m.get("running") is True   # ANVE Box K7: the light's working layer
        elif t == "offer":
            # The ANVE Box cloud has asked ANVE to offer to play something at this box ("Aapka
            # podcast ready hai. Sunaoon?"): the answer that follows is hers (nlu, ctx "offered").
            self.offers.offer()
        elif t == "transcript.out":
            log.debug("%s %s", t, m.get("text"))
            self.her_text = (self.her_text + str(m.get("text") or ""))[-240:]
            self.offers.anve_said(str(m.get("text") or ""))
            if "?" in str(m.get("text") or "") or "？" in str(m.get("text") or ""):
                self.anve_asked = True
        elif t == "tool.call":
            log.info("tool call: %s", m.get("name"))
            if m.get("name") not in ("confirm_action", "cancel_action"):
                self.tool_pending = True
                self._filler("TOOL")                  # spoken only in "voice" mode
                if self._think_task is None or self._think_task.done():
                    self._think_task = asyncio.create_task(self._think_aloud())
        elif t == "tool.result":
            log.info("tool result: %s ok=%s status=%s", m.get("name"), m.get("ok"),
                     m.get("status"))
            if m.get("name") == "stop_recording" and m.get("ok"):
                self.recording = False
        elif t == "confirm.request":
            log.info("confirmation waiting (%s), voice_ok=%s: confirm on the ANVE screen",
                     m.get("action"), m.get("voice_ok"))
            if not m.get("voice_ok"):
                self.playback.play(tone(EARCONS["chime"]))
                if self.ring:
                    self.ring.flash((255, 120, 0), 0.6)
        elif t == "confirm.result":
            log.info("confirmation %s: %s", m.get("status"), str(m.get("summary"))[:120])
            card = m.get("card") or {}
            if isinstance(card, dict) and card.get("kind") == "recording" and \
                    m.get("status") == "done":
                self.recording = True
                log.info("meeting recording started: streaming the room continuously")
        elif t == "recording":
            self.recording = m.get("state") == "on"
            log.info("recording %s %s", m.get("state"), m.get("note") or "")
        elif t == "notice":
            log.info("notice (%s%s): %s", m.get("level"),
                     ", announcement" if m.get("announce") else "", str(m.get("text"))[:200])
            if m.get("announce") and not getattr(self.client, "can_type", True):
                # the ANVE Box cloud ended a talk with something the person must know
                # ("this box isn't added to an account yet", "busy", cannot be reached)
                self.playback.flush()
                asyncio.create_task(self._say_locally(str(m.get("text"))[:200]))
        elif t == "notices":
            for it in m.get("items") or []:
                log.info("waiting notice: %s", str(it)[:200])
        elif t == "job":
            log.info("job %s %s: %s", m.get("kind"), m.get("id"), m.get("status"))
        elif t == "meeting.start":
            # "ANVE, record this meeting": the voice talk ended by starting one (boxvoice.py)
            asyncio.create_task(self.meeting_start(m.get("meeting"), "by voice"))
        elif t == "ready":
            if not m.get("voice_confirm"):
                log.info("room device: spoken confirmations are refused; use the screen")
        self.look()

    # ---------- audio devices ----------

    async def on_devices(self, mic_ok: bool, speaker_ok: bool):
        self.mic_ok, self.speaker_ok = mic_ok, speaker_ok
        if speaker_ok:
            await asyncio.to_thread(self._set_volume)
        self.look()

    async def on_canceller(self):
        """The echo canceller was (re)loaded: its nodes are new, so both streams must be
        opened again on them."""
        await self.capture.kick()
        self.playback.flush()
        if self.cutin:
            await self.cutin.start(self.ec.raw_mic, self.ec.speaker)
        asyncio.create_task(self._startup_sound())

    async def _startup_sound(self):
        """Once per start: a rising chord when the speaker can really be used, that is
        when the microphone and speaker are up AND ANVE is connected. After a power-on
        this is how you know it is ready. If the speaker is switched on later, it plays
        then."""
        if self.started_sound or not (self.link and self.ec.ready.is_set()):
            return
        self.started_sound = True
        if updated_at_night():
            log.info("ready (no sound: an update at night)")
            return
        if self.meeting:
            log.info("ready (no sound: a meeting goes on)")
            return
        await asyncio.sleep(2.0)                      # let a Bluetooth speaker wake up
        self.playback.play(bytes(int(24000 * 2 * 0.6)) +
                           tone(EARCONS["start"], each=0.11, ring=0.55, gain=0.2))
        log.info("ready: startup sound played")

    async def route_watchdog(self):
        """Every 10 s, check that the capture really records from the echo-cancelled
        source. PipeWire once moved it onto the Bluetooth speaker's silent input."""
        from .playback import EchoCancel as EC
        while True:
            await asyncio.sleep(10)
            if not self.ec.ready.is_set():
                continue
            src = await asyncio.to_thread(self.capture.linked_to)
            if src and src != EC.SOURCE:
                log.warning("the capture was recording from %s, not the echo-cancelled "
                            "microphone; reopening it", src)
                await self.capture.kick()

    def _remember_volume(self, vol: float):
        """Write a volume asked for by voice into config.toml, so it survives a restart."""
        try:
            p = self.cfg["_path"]
            s = open(p).read()
            s2, n = re.subn(r"(?m)^(speaker_volume\s*=\s*)[0-9.]+", lambda m: f"{m.group(1)}{vol:.2f}", s, count=1)
            if n and s2 != s:
                open(p, "w").write(s2)
        except OSError:
            log.warning("could not save the volume to the config file")

    def _set_volume(self):
        want = self.cfg["audio"]["speaker_volume"]
        match = self.cfg["audio"]["speaker"].lower()
        for n in nodes("Audio/Sink"):
            if match in n["name"].lower() or match in n["description"].lower():
                subprocess.run(["wpctl", "set-volume", str(n["id"]), f"{want:.2f}"],
                               capture_output=True)
                subprocess.run(["wpctl", "set-mute", str(n["id"]), "0"], capture_output=True)
                log.info("speaker volume set to %.0f %%", want * 100)
                if getattr(self, "cutin", None):
                    self.cutin.volume(want)
        if self.media:
            self.media.set_speaker(want)
            if self.media.cap < 1.0:
                log.info("music is held to the loudness of %.0f %% (the microphone overloads above it)",
                         self.media.music_max * 100)

    async def bluetooth_keeper(self):
        mac = self.cfg["audio"]["bluetooth_mac"]
        if not mac:
            return
        while True:
            await asyncio.sleep(15)
            if self.speaker_ok:
                continue          # the output exists: leave a working link alone
            info = await asyncio.to_thread(
                subprocess.run, ["bluetoothctl", "info", mac], capture_output=True, text=True)
            if "Connected: yes" not in info.stdout:
                log.warning("Bluetooth speaker not connected; trying %s", mac)
                await asyncio.to_thread(
                    subprocess.run, ["bluetoothctl", "--timeout", "12", "connect", mac],
                    capture_output=True)

    async def keep_speaker_awake(self):
        """Many Bluetooth speakers switch themselves off after some minutes without
        audio (this one dropped off 20 minutes after its last sound, 16 Nov 2026). Every
        `keepalive_s` seconds of silence, send it one second of a 25 Hz tone at -50 dBFS:
        a real audio stream, far below what the driver can reproduce or anyone can hear.
        Whether this particular speaker's power-off timer honours it is not verified."""
        every = float(self.cfg["audio"].get("keepalive_s", 0) or 0)
        if every <= 0:
            return
        import numpy as np
        t = np.arange(24000) / 24000.0
        env = np.minimum(1.0, np.minimum(t, 1.0 - t) / 0.2)
        quiet = (np.sin(2 * np.pi * 25 * t) * env * 0.003 * 32767).astype(np.int16).tobytes()
        last = time.monotonic()
        while True:
            await asyncio.sleep(5)
            if self.playback.active:
                last = time.monotonic()
            elif self.speaker_ok and time.monotonic() - last >= every:
                self.playback.play(quiet)
                last = time.monotonic()

    # ---------- microphone ----------

    async def _send_backlog(self):
        """After a wake: the audio from the end of the wake word up to now."""
        start, self.send_from = self.send_from, None
        rest = [(f, v, q) for idx, f, v, q in list(self.buf) if idx + FRAME > start]
        if self.ptt or self.recording:                # the button, a meeting: everything, as it is
            for f, _v, _q in rest:
                await self.client.send_audio(f)
            return
        for n, (f, v, q) in enumerate(rest):
            # all but the newest were heard before the chime: they do not use up the
            # person's time to start (turn.py)
            for out in self.turn.feed(f, v, q, live=n == len(rest) - 1):
                await self.client.send_audio(out)

    async def mic_loop(self):
        await self.ec.ready.wait()
        async for raw in self.capture.frames():
            prob = self.vad.feed(raw)                 # judged before any gain is applied
            speech = prob >= 0.5
            self.voiced += speech
            # the uplink frame comes out 2 frames (80 ms) late, with its gate decided
            # with hindsight; the spotter gets this frame now, ungated
            # music turned down underneath a request: only frames that stand clearly above
            # it count as speech, so the server still sees silence when you stop talking
            under_music = self._media_on()
            frame = self.agc.process(raw, speech, gate_open=prob >= 0.15 and not under_music,
                                     strict=under_music)
            heard = self.agc.ungated
            self.heard_buf.append(heard)             # the last 6 s, ungated (see _stop_watch)
            idx = self.index
            self.index += FRAME
            if self.meeting:
                # A meeting is being recorded: every frame goes to it, nothing goes to a
                # voice talk, and the wake word is only listened for so that "mark that"
                # and "stop recording" can be passed on (see _spot_one).
                self.meeting.feed(heard)
                if self.meeting.full and not self._meeting_starting:
                    self._meeting_starting = True             # once
                    asyncio.create_task(self._meeting_full())
                if self.ring:
                    self.ring.level(self.agc.meter())
                for kind, pcm, start in self.segmenter.feed(heard, idx, speech):
                    if not (kind == "final" and start == self.last_wake_start):
                        self._spot_or_wait(pcm, start, False)
                continue
            # for turn-taking: is this speech, or silence (no speech AND down at the room's
            # own noise)? Decided now, used when the delayed uplink frame comes out.
            self._flags.append((self.agc.speech, not self.agc.speech and self.agc.level_in <= self.agc.floor + 6.0))
            voiced, quiet = self._flags.popleft() if len(self._flags) > self.agc.lookahead else (False, True)
            self.buf.append((idx - self.agc.delay_samples, frame, voiced, quiet))
            now = time.monotonic()
            self.trail.frame(now < self.reply_until, speech, self.agc.level_in)
            if self.ring:
                self.ring.level(self.playback.level if getattr(self, "_look", "") == "speaking"
                                else self.agc.meter())
            if self.muted or not self.link:
                continue
            if self.ptt or self.recording:
                if self.send_from is not None:
                    await self._send_backlog()
                else:
                    await self.client.send_audio(frame)
                continue
            # While the speaker's own music plays at full volume, nothing is streamed: the
            # echo canceller cannot remove music completely, and the server answered the
            # lyrics as if they were requests. "Hey ANVE" turns the music down to half
            # (it keeps playing) and from then until the conversation is over the
            # microphone is streamed as usual, with a stricter speech gate (see below).
            # ...and nothing while she only pauses to find out whether somebody spoke (D280): what is left of
            # her own voice, sent on as a person's words, is what broke her sentences.
            held = bool(self.cut and self.cut.get("held"))
            if self.streaming and not self._media_loud() and not held:
                if now < self.reply_until:
                    # our own reply is still in the room: not a request. Send silence,
                    # not nothing: the server measures a request in frames received, and
                    # with no frames it once sat in "listening" for 2.5 minutes.
                    await self.client.send_audio(SILENCE)
                    continue
                if self.cutin and (self.doubt or now - self.reply_until < 0.35):
                    # somebody may have begun just as she was ending: in a moment the listener is certain, and has
                    # their words from the first one (see _late); nothing goes out until then
                    if not self.doubt or now - self.doubt < 1.2:
                        self.kept_back.append((frame, voiced, quiet))
                        continue
                    self.doubt = 0.0
                if self.kept_back:
                    kept, self.kept_back = self.kept_back, []
                    for f, v, q in kept:
                        for out in self.turn.feed(f, v, q):
                            await self.client.send_audio(out)
                if self.send_from is not None:
                    await self._send_backlog()
                else:
                    for out in self.turn.feed(frame, voiced, quiet):
                        await self.client.send_audio(out)
                continue
            if self.streaming:
                await self.client.send_audio(SILENCE)    # music at full volume, or a pause: same reason
            # idle, thinking or speaking: nothing leaves the device; spot locally
            speaking = now < self.reply_until
            if speaking and not self.cfg["wake"]["barge_in"]:
                continue
            for kind, pcm, start in self.segmenter.feed(heard, idx, speech):
                if kind == "final" and start == self.last_wake_start:
                    continue
                self._spot_or_wait(pcm, start, False)
            if self._media_on():
                # a short sound that stands out of the music: is it the owner's phrase?
                for pcm, start in self.burst.feed(heard, idx):
                    self._spot_or_wait(pcm, start, "burst")
                # A song keeps the "speech" going, so "Hey ANVE" never starts a segment.
                # While music plays, also check the last 3 s every 2 s for the wake
                # phrase anywhere in it (the phrase is under 1 s, the overlap is 1 s).
                # Every 2 s, not 1.5: one decode takes about 1 s, and the music needs the
                # processor too.
                self.win.append(heard)
                self.win_n += 1
                if self.win_n >= 50 and len(self.win) >= 60:
                    self.win_n = 0
                    pcm = b"".join(self.win)
                    self._spot_or_wait(pcm, idx + FRAME - len(pcm) // 2, True)
            elif self.win:
                self.win.clear()
                self.burst.reset()

    def _spot_or_wait(self, pcm: bytes, start: int, anywhere: bool):
        """Give a piece of sound to the recogniser, or keep it until the recogniser is free.

        One decode takes a second or more. Until 19 Nov 2026 whatever arrived meanwhile was
        thrown away, and that is how "Hey ANVE" went unheard: the early look at a phrase
        (often cut in the middle of the name) was being decoded when the whole phrase
        arrived, and the whole phrase was dropped. Replaying the owner's recording of five
        wake phrases that way woke the speaker once. Now the newest arrival waits: one
        place, the newer one wins, and a real segment is never pushed out by one of the
        "anywhere" windows used while music plays."""
        if self._over is not None and not self._over.done():
            return                             # what is said over the music is being read, and that comes first
        if not self.spot_busy:
            self.spot_busy = True
            asyncio.create_task(self._spot(pcm, start, anywhere))
            return
        if self.spot_next is not None:
            if anywhere is True and self.spot_next[2] is not True:
                return                         # a window never replaces a segment or a burst
            self.stats["replaced"] += 1
        self.spot_next = (pcm, start, anywhere)
        self.stats["waited"] += 1

    async def _spot(self, pcm: bytes, start: int, anywhere: bool = False):
        try:
            await self._spot_one(pcm, start, anywhere)
        except Exception:                                    # noqa: BLE001
            log.exception("handling a spotted segment failed")
        finally:
            nxt, self.spot_next = self.spot_next, None
            if nxt is None:
                self.spot_busy = False
            else:
                asyncio.create_task(self._spot(*nxt))        # still busy: straight on to the next

    def _diagnosing(self) -> bool:
        """True while someone has asked for a look at the wake word (tools/wake_diag.sh):
        for those minutes only, what the recogniser heard is logged and the clips are kept."""
        now = time.time()
        if now - self._diag_checked > 5.0:
            self._diag_checked = now
            try:
                self._diag_until = float((pair_file().parent / "diagnose-until").read_text().strip())
            except (OSError, ValueError):
                self._diag_until = 0.0
        return now < self._diag_until

    def _diag_keep(self, pcm: bytes, d: dict, anywhere: bool):
        try:
            folder = Path(__file__).resolve().parent.parent / "recordings" / "live"
            folder.mkdir(parents=True, exist_ok=True)
            name = time.strftime("%H%M%S") + ("-wake" if d["wake"] else "-veto" if d["vetoed"] else "-no") + \
                ("-burst" if anywhere == "burst" else "-music" if anywhere else "") + ".wav"
            with wave.open(str(folder / name), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(16000)
                w.writeframes(pcm)
            # oldest by file time, not by name: names are the time of day, so yesterday
            # evening's clips sorted after today's and every new clip was deleted at once
            for old in sorted(folder.glob("*.wav"), key=lambda p: p.stat().st_mtime)[:-400]:
                old.unlink(missing_ok=True)
            mt = d.get("match")
            if d.get("model") is not None:
                name = name.replace(".wav", "-m%02d.wav" % int(d["model"] * 99))
            if d.get("stop_music"):
                name = name.replace("-no", "-stop")
            log.info("diag %s: %.1f s, %d ms, heard %r%s", name, len(pcm) / 32000, d["ms"], d["text"][:80],
                     (" voice match %.3f / %.3f" % (mt["whole"], mt["prefix"]) if mt else "") +
                     (" stop match %.3f" % d["stop_match"]["whole"] if d.get("stop_match") else "") +
                     (" model %.2f" % d["model"] if d.get("model") is not None else ""))
        except OSError:
            pass

    async def _stop_music_now(self, why: str):
        log.info("stop heard (%s): music stopped", why)
        await self.media.pause()
        self.media.ducked = False
        self.playback.flush()
        self.playback.play(tone(EARCONS["end"]))
        # the cloud is listening to the same words: its answer to them is not wanted
        self.drop_reply_until = time.monotonic() + 6
        try:
            await self.client.send({"type": "interrupt"})
        except Exception:                                    # noqa: BLE001
            pass

    async def _stop_watch(self):
        """Woken while our own music plays: listen here, on the device, for "stop".

        Until 23 Nov 2026 only the cloud listened after the wake, and it never got the
        words: under music the speaker waits for the speech detector to say "they have
        started", which it did not, so after 4 s it gave up ("I didn't catch that") with
        the song still playing. Five times out of six in the owner's evening. The music
        is turned down and muffled by now, so a short order is readable: the last 3 s
        are decoded 1.2, 2.2, 3.3 and 4.5 s after the wake (which also covers "Hey ANVE
        stop the music" said in one breath), and a stop word pauses the music at once."""
        try:
            for look, wait in enumerate((1.2, 1.0, 1.1, 1.2, 1.2, 1.2, 1.2)):
                await asyncio.sleep(wait)
                if not self.media or not (self.media.playing or self.media.ducked) or (look >= 4 and self.srv["s"] != "idle"):
                    return                                   # from the fifth look on: only while the cloud isn't there yet
                pcm = b"".join(self.heard_buf)
                word = await asyncio.get_running_loop().run_in_executor(
                    self.pool, self.spotter.says_stop, pcm)
                if word:
                    if self.media.playing or self.media.ducked:
                        await self._stop_music_now("after the wake word")
                    return
        except Exception:                                    # noqa: BLE001
            log.exception("the stop watch failed")

    async def _spot_one(self, pcm: bytes, start: int, anywhere: bool = False):
        try:
            if anywhere == "burst":
                d = await asyncio.get_running_loop().run_in_executor(
                    self.pool, self.spotter.detect_burst, pcm, self.cfg["wake"]["enrol_music"])
            elif anywhere and self.spotter.enrolled and self.spotter.enrolled.templates:
                d = await asyncio.get_running_loop().run_in_executor(
                    self.pool, self.spotter.detect_window, pcm, self.cfg["wake"]["enrol_window"])
            else:
                d = await asyncio.get_running_loop().run_in_executor(
                    self.pool, self.spotter.detect, pcm, anywhere)
        except Exception:                                    # noqa: BLE001
            log.exception("wake spotter failed")
            return
        self.stats["spot_ms"].append(d["ms"])
        if self.meeting:
            # Recording a meeting: the speaker does not join the conversation. The wake
            # word only means "what follows may be an order for the recording". Nothing
            # of a meeting is ever kept by the wake diagnostics.
            from . import meetings
            now = time.monotonic()
            limit = self.spotter.head_limit if self.spotter.head_live else None
            if meetings.called(d, limit) and start != self.last_wake_start and now - self.wake_t > 4.0:
                self.last_wake_start, self.wake_t = start, now
                # Heard: a soft tick. There is no listening chime in a meeting, and someone
                # who waits for one would use up the time their order has.
                self.playback.play(tone((1568.0,), ring=0.16, gain=0.10))
                asyncio.create_task(self._meeting_command(start))
            return
        if self._diagnosing():
            self._diag_keep(pcm, d, anywhere)
            # recording the owner's phrases (tools/wake_diag.sh record): keep the clip and
            # do nothing with it, so a phrase being recorded does not wake the speaker
            if (pair_file().parent / "record-only").exists():
                return
        if not d["wake"] and (float(d.get("model") or 0) >= 0.5 * (self.spotter.head_limit or 1)
                              or float(d.get("score") or 0) >= 0.3):
            # nearly her name: kept only if a talk follows within seconds (talklog.py)
            self.trail.note("wake_near", score=round(float(d.get("score") or 0), 2), model=d.get("model"), ms=d["ms"],
                            text=str(d.get("text") or "")[:80])
        if not (d["wake"] or anywhere or self.srv.get("cloud") or self._media_on()) and len(str(d.get("text") or "").split()) >= 3:
            self.room_talk = [*self.room_talk[-9:], time.monotonic()]   # people talk here, and not to her
        # what the room said stays out of the journal unless someone asks for DEBUG
        log.debug("spotter: %.1f s segment, %d ms, wake=%s barge=%s vetoed=%s heard %r",
                  len(pcm) / 32000, d["ms"], d["wake"], d["barge"], d["vetoed"], d["text"][:80])
        if self.muted or self.ptt or self.recording or not self.link or \
                (self.streaming and not self._media_loud()):
            return
        if d.get("model") is not None and not self.spotter.head_live and                 (d["model"] >= self.spotter.head_limit) != bool(d["wake"]):
            # shadow mode: where the trained model and today's rules disagree, say so
            # (numbers only, no words) so the model can be judged before it may wake
            log.info("model %.2f, rules %s (%.1f s clip)", d["model"],
                     "woke" if d["wake"] else "did not wake", len(pcm) / 32000)
        if anywhere == "burst" and not d["wake"] and d.get("match") and len(pcm) >= int(1.2 * RATE) * 2                 and d["match"]["prefix"] <= self.cfg["wake"]["enrol_music"] + 0.05                 and self.media and self.media.playing and not self.media.ducked and not self.streaming:
            # a longer burst out of the music that BEGINS rather like the owner's phrase:
            # "Hey ANVE stop the music" in one breath? Read it; a stop word settles it.
            word = await asyncio.get_running_loop().run_in_executor(self.pool, self.spotter.says_stop, pcm)
            if word:
                await self._stop_music_now("in one breath with the name, %.3f" % d["match"]["prefix"])
                return
        if d.get("stop_music") or (d["barge"] and not d["wake"] and time.monotonic() >= self.reply_until):
            # "stop" in the owner's voice, or written out by the recogniser ("stop",
            # "ANVE stop") from anyone: the music stops here and now
            if self.media and (self.media.playing or self.media.ducked):
                log.info("stop heard (%s): music stopped",
                         "owner's voice %.3f" % d["stop_match"]["whole"] if d.get("stop_music") else "as text")
                await self.media.pause()
                self.media.ducked = False
                self.playback.play(tone(EARCONS["end"]))
                return
        speaking = time.monotonic() < self.reply_until
        by_voice = bool(d.get("match") and d["match"]["hit"])
        if by_voice and speaking:
            return                # while ANVE talks, only the written phrase interrupts it
        if d["wake"] and time.monotonic() - self.wake_t < 4.0:
            return                # the same "Hey ANVE", caught again in an overlapping window
        if d["wake"] and start != self.last_wake_start:
            self.last_wake_start = start
            self.stats["wakes"] += 1
            if self.cut and self.cut.get("held"):
                self.trail.note("spoke", id=self.cut["id"], why="wake")
            self.cut = self.left = None               # her name settles it: the paused answer is done with
            self.trail.note("wake", score=round(float(d["score"]), 2), ms=d["ms"], by="voice" if by_voice else "words",
                            over_her=speaking, text=str(d.get("text") or "")[:80])
            if self.body:
                self.body.wake()
            if speaking:
                self.playback.flush()
                self.reply_until = 0.0
            if self.media:
                await self.media.duck()               # music goes quiet while you talk
            # the listening chime, at once: no waiting for the server to ask for it
            self.playback.play(tone(EARCONS["wake"]))
            self.chimed_at = time.monotonic()
            log.info("wake word (score %.2f, decode %d ms%s%s)", d["score"], d["ms"],
                     ", barge-in" if speaking else "",
                     ", by the owner's voice %.3f / %.3f" % (d["match"]["whole"], d["match"]["prefix"])
                     if by_voice else "")
            await self.client.send({"type": "wake", "word": self.cfg["wake"]["word"],
                                    "score": d["score"]})
            # nothing is sent until the request begins; over music only a voice counts as a start
            self.turn.start(waiting=True, loud_ok=not self._media_on())
            self.send_from = start + int(d["end_s"] * RATE)
            self.streaming, self.wake_t = True, time.monotonic()
            self.segmenter.reset()
            if self.media and (self.media.playing or self.media.ducked):
                # woken over our own music: "stop" is the likeliest thing to follow
                if self._stop_task is None or self._stop_task.done():
                    self._stop_task = asyncio.create_task(self._stop_watch())
            if self.ring:
                self.ring.flash((255, 255, 255), 0.15)
        elif speaking and (d["barge"] or d["stop_word"]):
            self.stats["barges"] += 1
            log.info("spoken stop (decode %d ms)", d["ms"])
            self.playback.flush()
            self.reply_until = 0.0
            await self.client.send({"type": "interrupt"})
        elif self.media and self.media.playing and d["barge"]:
            # a plain "stop" or "pause" while music plays: no wake word needed
            log.info("spoken stop: music paused")
            self.media.ducked = False
            await self.media.pause()
        self.look()

    # ---------- somebody speaks while ANVE speaks (cutin.py) ----------

    def _log_talk(self, talk: str):
        """The cloud logs this talk (its id), or the talk is over ("")."""
        if not talk:
            if self.trail.on:
                self.trail.end()
                if self.cutin:
                    self.cutin.ask({"talk": False})
            return
        self.trail.begin(talk)
        if self.cutin:
            self.cutin.ask({"talk": True})
        self.trail.note("box", listener=code(), volume=self.cfg["audio"]["speaker_volume"], voice_db=self.voice_db, rewired=self.ec.rewired,
                        cut_in=bool(self.cutin), deaf=self.deaf_until > time.monotonic())
        # The sound of the talk's beginning: from two seconds before her name was heard, never more.
        woke = next((e["at"] for e in reversed(self.trail.events) if e["kind"] == "wake"), self.trail.clock())
        self.trail.clip("wake", before=min(12.0, 2.0 + self.trail.clock() - woke), after=4.0)

    async def _log_health(self):
        """Once a minute in a logged talk: how the box is doing."""
        while True:
            await asyncio.sleep(60)
            if not self.trail.on:
                continue
            try:
                heat = int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000
                self.trail.note("health", load=round(os.getloadavg()[0], 2), heat=round(heat, 1), rewired=self.ec.rewired,
                                mic=self.mic_ok, speaker=self.speaker_ok)
            except (OSError, ValueError, AttributeError):
                pass

    def _may_cut_in(self) -> bool:
        """Is this a moment in which a person may simply speak over ANVE? While her answer plays in a talk, also
        with music turned down under it: the listener takes out all that goes to the speaker. (Until 22 Dec 2026
        any music switched it off. A song opened by mistake then made her deaf to "ruko" for the whole talk.)"""
        return bool(self.deaf_until < time.monotonic() < self.reply_until and self.playback.active and self.srv.get("cloud")
                    and not (self.muted or self.ptt or self.recording or self.meeting or self._media_loud()))

    async def on_cut_in(self, word: dict):
        do = word.get("do")
        if do == "level":
            self.trail.note("level", db=word.get("db"), top=word.get("top"), s=word.get("s"), voice_db=self.voice_db)
            self._her_level(word)
            return
        if do == "said":                                     # their sentence, the music taken out of it
            said = base64.b64decode(word.get("words") or "")
            if self._media_loud() and not (self.muted or self.ptt or self.recording or self.meeting):
                self.over_said = [*self.over_said[-2:], (said, bool(word.get("whole")), self.index)]
                if self._over is None or self._over.done():
                    self._over = asyncio.create_task(self._over_music())
            elif word.get("whole") and self.media and self.media.ducked and time.monotonic() - self.wake_t < \
                    (5.0 if self.srv["s"] != "idle" else 12.0):          # until the cloud hears them itself
                asyncio.create_task(self._stop_in(said))
            return
        if self.trail.on:
            self.trail.note({"stop": "sure", "lower": "lower", "back": "back", "somebody": "somebody", "other": "other", "ask": "ask"}.get(str(do), "listener"),
                            ago=word.get("ago"), may=self._may_cut_in(), **({"why": word["why"], "like": word.get("like")} if "why" in word else {}),
                            **(word.get("n") or {}))
        if do in ("stop", "other") and self._media_loud():
            return                                           # over our own music: their sentence comes in a moment
        reads = getattr(self.client, "pauses", False)            # ANVE Box reads what was said, in half a second (D315)
        if do == "ask" or do == "stop" and reads and self._may_cut_in() and (
                str(word.get("why") or "").startswith("probably") or time.monotonic() < self.wary_until):
            # it isn't certain enough for a pause: she talks on while it is read
            if reads and self._may_cut_in():
                asyncio.create_task(self._somebody_else(base64.b64decode(word.get("words") or ""), base64.b64decode(word.get("hers") or ""),
                                                        self.index, word.get("like"), so_far=do == "ask"))
            return
        if do == "stop" and self._may_cut_in():
            self.heard_by, self.alike = word.get("n") or {}, word.get("like")
            self.doubt, self.kept_back = 0.0, []
            await self._cut_in(float(word.get("ago") or 0.5), base64.b64decode(word.get("words") or ""),
                               base64.b64decode(word.get("hers") or ""), str(word.get("why") or ""))
        elif do == "stop" and self.doubt and self.streaming:
            await self._late(base64.b64decode(word.get("words") or ""))
        elif do == "other" and self._may_cut_in():
            asyncio.create_task(self._somebody_else(base64.b64decode(word.get("words") or ""), base64.b64decode(word.get("hers") or ""),
                                                    self.index, word.get("like")))
        elif do in ("lower", "somebody") and self._may_cut_in():
            self.doubt = time.monotonic()                      # she talks on, as loud as before
        elif do == "lower" and self.streaming and time.monotonic() - self.reply_until < 0.35:
            self.doubt = time.monotonic()                      # her last word is just over
        elif do in ("back", "other"):
            self.doubt = 0.0

    async def _somebody_else(self, words: bytes, hers: bytes, after: int, like: float | None = None, so_far: bool = False):
        """Somebody spoke over her, and it isn't the voice she is talking with. That one may stop her just by speaking;
        anybody else says her name or "ruko" (the owner's rule, 27 Dec 2026). She talks on meanwhile. ANVE Box is asked
        too, without a hurry: was it a person, and were the words for her? The voice may have been known wrongly.
        One that reads what was said (D315) answers in half a second, and knows "ruko" better than this speaker does (on
        27 Dec 2026 it took somebody's Hindi for "okay let's listen", and stopped her)."""
        theirs = {"words": words, "after": after, "at": time.monotonic(), "answer": self.answers}
        if getattr(self.client, "pauses", False):
            n = self.client.another()
            self.unsure = {**dict(list(self.unsure.items())[-5:]), n: theirs}
            await self.client.send({"type": "cut", "id": n, "unsure": True, "words": base64.b64encode(words).decode(),
                                    "hers": base64.b64encode(hers).decode(), **({"like": like} if like is not None else {}), **({"so_far": True} if so_far else {})})
            return
        try:
            d = await asyncio.get_running_loop().run_in_executor(self.pool, self.spotter.over_her, words)
        except Exception:                                      # noqa: BLE001
            log.exception("what somebody else said could not be read")
            d = {"wake": False, "stop": "", "ms": 0}
        self.trail.note("other_said", wake=d["wake"], stop=d["stop"], text=str(d.get("text") or "")[:80], ms=d["ms"], s=round(len(words) / 32000, 1))
        if not self._may_cut_in():
            return
        theirs["at"] = time.monotonic()
        if d["wake"] or d["stop"]:
            log.info("somebody else calls her (%s)", d["stop"] or "her name")
            await self._they_meant_her(theirs)
        elif getattr(self.client, "cuts", False) and hasattr(self.client, "another"):
            n = self.client.another()
            self.unsure = {**dict(list(self.unsure.items())[-3:]), n: theirs}
            await self.client.send({"type": "cut", "id": n, "unsure": True, "words": base64.b64encode(words).decode(),
                                    "hers": base64.b64encode(hers).decode()})

    COMPANY_S = 600.0

    def _in_company(self, how: str):
        """Other people are in the room. For the next ten minutes only the voice she is talking with stops her just by
        speaking (cutin.Sure); while nobody else is there it is quicker to believe whoever speaks."""
        if time.monotonic() > self.company_until:
            log.info("in company (%s): whose voice it is counts for %.0f minutes", how, self.COMPANY_S / 60)
            self.trail.note("company", how=how)
        self.company_until = time.monotonic() + self.COMPANY_S
        if self.cutin:
            self.cutin.ask({"company": True})

    async def _they_meant_her(self, theirs: dict):
        """What somebody else said was for her after all: she stops, if she is still in that answer."""
        if not self._may_cut_in() or theirs["answer"] != self.answers or time.monotonic() - theirs["at"] > 6:
            return
        await self._cut_in(time.monotonic() - theirs["at"], theirs["words"], b"", "somebody else, and it was for her", theirs["after"])

    async def _over_music(self):
        """Somebody near speaks while our own music plays: is it for ANVE? What they say comes from the listener
        (cutin.py) with the music taken out, twice while they are still speaking and once whole. The song stays as it
        is unless her name is in it: a song that goes down whenever people talk beside it defeats its purpose (the
        owner, 26 Dec 2026, about the hour in which it did)."""
        while self.over_said:
            said, whole, at = self.over_said.pop(0)
            if self.over_said and not whole:
                continue                                     # a later piece holds this one and more
            if len(said) < 22400 or not self._media_loud() or self.streaming or self.srv.get("cloud"):
                continue
            read = self.spotter.over_music if whole else self.spotter.named_over_music
            try:
                d = await asyncio.get_running_loop().run_in_executor(self.pool, read, said)
            except Exception:                                # noqa: BLE001
                log.exception("what was said over the music could not be read")
                continue
            if not d["wake"] and min(d["model"], self.over_best) >= self.spotter.over_twice:
                d = {**d, "wake": True, "how": "voice"}      # twice in one sentence
            self.over_best = 0.0 if whole else max(self.over_best, d["model"])
            if whole and self._diagnosing():
                self._diag_keep(said, {**d, "vetoed": False}, True)
            if whole or d["wake"]:
                self.trail.note("over_music", text=d["text"][:80], stop=d["stop"], wake=d["wake"], how=d["how"], ms=d["ms"],
                                model=d["model"], name=d.get("name"), quit=d.get("quit"), whole=whole, s=round(len(said) / 32000, 1))
                log.info("somebody spoke over the music (%.1f s%s, read in %d ms, %.2f like her name%s): %s", len(said) / 32000,
                         "" if whole else " so far", d["ms"], d["model"],
                         ", %.2f with it later on, %.2f like \"gaana band karo\"" % (d["name"], d["quit"]) if d.get("quit") is not None else "",
                         "stop" if d["stop"] else "her name (%s)" % d["how"] if d["wake"] else "not for her")
            if not self._media_loud() or self.streaming or self.srv.get("cloud") or time.monotonic() - self.wake_t < 2.0:
                continue                                     # "Hey ANVE" was heard the usual way meanwhile
            if d["stop"]:
                await self._stop_music_now("over the music")
            elif d["wake"]:
                await self.media.duck()
                await self._woken(d, at, said[int(d["end_s"] * RATE) * 2:])
                if whole and not d["text"]:                  # known by its sound alone: "Hey ANVE, ruko" is still to be read
                    asyncio.create_task(self._stop_in(said))

    async def _stop_in(self, said: bytes):
        """A sentence has ended after her name: is it "ruko"? The song stops here, without the cloud: on 26 Dec 2026
        the office's network needed eleven seconds until ANVE listened, and the owner's stop waited with it. (The
        usual watch reads the microphone, in which the song was still loud.)"""
        named = time.monotonic() - self.wake_t < 3.0           # the sentence in which she was called
        word = await asyncio.get_running_loop().run_in_executor(self.pool, self.spotter.stop_in_sentence, said, named)
        if word and self.media.ducked:
            await self._stop_music_now("after her name, over the music")

    async def _woken(self, d: dict, after: int, said: bytes):
        """Her name was called over the music: as after any "Hey ANVE", with what they said already."""
        self.stats["wakes"] += 1
        self.trail.note("wake", score=round(float(d["score"]), 2), ms=d["ms"], by=d["how"], over_her=False, text=d["text"][:80])
        if self.body:
            self.body.wake()
        self.playback.play(tone(EARCONS["wake"]))
        self.chimed_at = self.wake_t = time.monotonic()
        await self.client.send({"type": "wake", "word": self.cfg["wake"]["word"], "score": d["score"]})
        for i in range(0, len(said) - FRAME * 2 + 1, FRAME * 2):
            await self.client.send_audio(said[i:i + FRAME * 2])
        # only her name so far: nothing goes out until their request begins, as after a chime
        self.turn.start(waiting=not await asyncio.to_thread(self._spoken, said))
        self.send_from, self.streaming = after, True
        self.segmenter.reset()
        if self._stop_task is None or self._stop_task.done():
            self._stop_task = asyncio.create_task(self._stop_watch())
        if self.ring:
            self.ring.flash((255, 255, 255), 0.15)
        self.look()

    async def _late(self, words: bytes):
        """Somebody began while she was ending, and it became certain only after her last word: nothing is left to
        stop, but the beginning of their sentence must not be lost ("Shall I go on?" "Haan!")."""
        self.doubt, self.kept_back = 0.0, []                   # the words go up to this moment
        self.trail.note("late", words_s=round(len(words) / 32000, 2))
        self.reply_until = 0.0                                 # once: the listener goes on naming the same person
        log.info("somebody began as the answer ended: their words from the first one (%.1f s)", len(words) / 32000)
        for i in range(0, len(words) - FRAME * 2 + 1, FRAME * 2):
            await self.client.send_audio(words[i:i + FRAME * 2])

    async def _cut_in(self, ago: float, words: bytes = b"", hers: bytes = b"", why: str = "", after: int | None = None):
        """A person has begun to speak over her answer, `ago` seconds ago: she stops, and the same talk goes on
        with their words from the first one, just as after a "Hey ANVE" inside a talk, only without the chime.
        With ANVE Box, which leaves it to this speaker (D280), nothing of her answer is lost by it: see `_pause`."""
        if getattr(self.client, "cuts", False):
            await self._pause(ago, words, why, after)
            return
        self.stats["cut_ins"] += 1
        log.info("somebody speaks over the answer (since %.2f s): stopping", ago)
        self.cut = cut = {"rest": self.playback.cut(), "words": words}
        self.reply_until = 0.0
        await self.client.send({"type": "wake", "word": "", "score": 1.0})
        # Their words so far come from the listener, whole; without them, from the usual path.
        for i in range(0, len(words) - FRAME * 2 + 1, FRAME * 2):
            await self.client.send_audio(words[i:i + FRAME * 2])
        self.send_from = None if words else self.index - int((ago + 0.3) * RATE)
        self.streaming, self.wake_t = True, time.monotonic()
        self.segmenter.reset()
        self.look()
        asyncio.create_task(self._carry_on(cut))

    async def _carry_on(self, cut: dict, wait_s: float = 3.0, settle_s: float = 0.5):
        """It was a noise, and nobody was heard after it: she takes up her answer where she stopped. After
        something that sounded like speech she stays silent, also when ANVE made nothing of it ("ruko").
        The box listens for itself: what ANVE understood comes only seconds after a long sentence, and on
        22 Dec 2026 she played the end of her old answer over the person's question."""
        if await asyncio.to_thread(self._spoken, cut["words"]):
            return
        await asyncio.sleep(settle_s)                          # her last words have left the room by then
        before, end = self.voiced, time.monotonic() + wait_s - settle_s
        while time.monotonic() < end:
            if self.voiced - before >= 5:                      # 0.2 s of speech: they are talking
                return
            await asyncio.sleep(0.1)
        if self.cut is not cut or not self.srv.get("cloud") or not hasattr(self.client, "take_back"):
            return
        self.cut = None
        rest = cut["rest"] + self._soft(self.client.take_back())
        if len(rest) > 48000 * 1.2 and not self.playback.active:   # half a second of it had been heard already
            log.info("nobody had spoken: going on with the answer (%.1f s of it left)", len(rest) / 48000)
            now = time.monotonic()
            self.mistakes = [t for t in self.mistakes if now - t < 40] + [now]
            if len(self.mistakes) >= 2:                        # something is wrong with the listening just now
                self.deaf_until = now + 8.0
            self.playback.play(rest)
            self.reply_until = time.monotonic() + self.playback.remaining()
            self.look()

    # ---------- her voice, never louder than the microphone can take ----------

    LEVEL_FILE = "voice-level.json"
    TOP, LOUD, FINE = 0.01, -14.0, -22.0   # at the limit for 1 % of an answer, or arriving above -14 dBFS: too loud;
                                           # never at it and below -22 dBFS: room to come back up
    AIM, SOFTEST = -17.0, -15.0            # where she should arrive (dBFS); and the most she is ever turned down (dB)

    def _kept_level(self) -> float:
        try:
            return float(min(0.0, max(self.SOFTEST, json.loads((state_dir() / self.LEVEL_FILE).read_text())["db"])))
        except (OSError, ValueError, KeyError, TypeError):
            return 0.0

    def _soft(self, pcm: bytes) -> bytes:
        """Her voice at the level the microphone can take (16-bit sound, whatever its rate)."""
        if not self.voice_db or not pcm:
            return pcm
        import numpy as np
        return (np.frombuffer(pcm[:len(pcm) // 2 * 2], dtype="<i2") * 10 ** (self.voice_db / 20)).astype("<i2").tobytes()

    def _her_level(self, word: dict):
        """After each answer the listener says how loud she arrived at the microphone. At its very limit nothing
        can be taken out of what it hears any more: what is left of her then looks like a person speaking, and
        she is stopped by her own voice (24 Dec 2026, at volume 0.50: -10 dBFS, 5 % of the answer at the limit).
        Twice running: her voice, and only hers, comes down by what is too much. It comes back half a decibel
        an answer once there is room (the volume was turned down, the microphone moved away)."""
        try:
            db, top, lasted = float(word["db"]), float(word["top"]), float(word.get("s") or 0)
        except (KeyError, TypeError, ValueError):
            return
        if time.monotonic() - self.song_t < lasted + 1.5:
            return                                             # a song was in it: that says nothing about her voice
        self._song_limit(db, top)
        loud, was, before = top >= self.TOP or db > self.LOUD, self.too_loud, self.voice_db
        self.too_loud = loud
        if loud and was:
            self.voice_db = max(self.SOFTEST, before - min(6.0, max(1.5, db - self.AIM)))
        elif not loud and top == 0 and db < self.FINE and before < 0:
            self.voice_db = min(0.0, before + 0.5)
        if self.voice_db == before:
            return
        log.info("her voice arrived at %.0f dBFS, %.1f %% of it at the microphone's limit: she speaks %.1f dB %s from now on (%.1f dB under the volume)",
                 db, top * 100, abs(self.voice_db - before), "softer" if self.voice_db < before else "louder", -self.voice_db)
        try:
            (state_dir() / self.LEVEL_FILE).write_text(json.dumps({"db": round(self.voice_db, 1)}))
        except OSError:
            pass                                               # kept for this run only

    # ---------- songs, as loud as this place allows ----------

    LIMIT_FILE = "music-limit.json"
    SONG_AT = -21.0                                            # so loud a song may arrive at the microphone (dBFS)
    LEAST, MOST = 0.20, 0.70                                   # ...and never quieter or louder than the speaker at this volume

    def _kept_limit(self, usual: float) -> float:
        try:
            return float(min(self.MOST, max(self.LEAST, json.loads((state_dir() / self.LIMIT_FILE).read_text())["limit"])))
        except (OSError, ValueError, KeyError, TypeError):
            return usual

    def _song_limit(self, db: float, top: float):
        """How loud songs may be here, from how loud she arrived in her last answers. A voice that calls over a song
        is known while the song isn't more than about 12 dB louder at the microphone (models/WAKE_MODEL.md), and that
        hangs on where the microphone stands: 30 % of the volume was right in the owner's office and at their home
        with it beside the loudspeaker (26 and 27 Dec 2026); a metre away it may be half as much again."""
        volume = float(self.cfg["audio"]["speaker_volume"])
        if not self.media or not self.media.music_max or volume < 0.05:
            return
        # what the whole volume would bring to the microphone; at its limit it hides how much louder she was
        self.nears = [*self.nears[-4:], db + min(4.0, 12 * top) - self.voice_db - 60 * math.log10(volume)]
        if len(self.nears) < 2:
            return
        limit = round(min(self.MOST, max(self.LEAST, 10 ** ((self.SONG_AT + 2 - statistics.median(self.nears)) / 60))), 3)
        if abs(limit - self.media.music_max) < 0.01:
            return
        log.info("songs may be as loud here as the speaker at %.0f %% (until now %.0f %%)", limit * 100, self.media.music_max * 100)
        self.media.music_max = limit
        self.media.set_speaker(volume)
        self.body.report()                                     # what she may say about it has changed (set_volume)
        try:
            (state_dir() / self.LIMIT_FILE).write_text(json.dumps({"limit": limit}))
        except OSError:
            pass                                               # kept for this run only

    # ---------- ...with ANVE Box, which leaves it to this speaker (D280, D314) ----------

    UNDECIDED_S = 8.0                  # ...and in no case longer than this without anything being decided
    LISTENS_S = 1.0                    # she is silent this long at most for a sound that wasn't speech
    WORDS_S, NO_WORDS_S = 2.4, 1.2     # after the last sound of somebody who spoke: their words come within 2.1 s nine times of ten
    WHOLE_S = 1.0                      # ...when the whole answer had arrived before she was stopped

    async def _pause(self, ago: float, words: bytes, why: str = "", after: int | None = None):
        """The listener is certain: somebody speaks over her, and may. She is silent at once, and the rest of her answer
        is kept until their words, or a new answer, have really come. (Until 27 Dec 2026 it was thrown away as soon as a
        voice was heard: 87 answers in 52 minutes of her speaking ended in the middle of a sentence, and nobody had said
        anything to her.)"""
        self.stats["cut_ins"] += 1
        self.left = None
        self.cut = cut = {"id": self.client.hold(), "rest": self.playback.cut(), "words": words, "held": True,
                          "at": time.monotonic(), "from": self.index if after is None else after,
                          "whole": self.srv["s"] != "speaking"}      # all of this answer is here already: ANVE Box is done with it
        self.reply_until = 0.0
        self.trail.note("pause", id=cut["id"], ago=round(ago, 2), why=why, volume=self.cfg["audio"]["speaker_volume"], voice_db=self.voice_db,
                        her_words=self.her_text[-160:], rest_s=round(len(cut["rest"]) / 48000, 1),
                        **{k: v for k, v in self.heard_by.items() if k not in ("p",)}, p=self.heard_by.get("p"))
        self.trail.clip("pause", id=cut["id"])
        log.info("somebody speaks over the answer (since %.2f s; %s): silent", ago, why)
        self.look()
        if why.startswith(("speech", "the same voice", "probably the same voice", "somebody else")):
            await self._spoke(cut, why)
        else:
            asyncio.create_task(self._decide(cut))

    async def _decide(self, cut: dict, settle_s: float = 0.5):
        """Whose voice it was isn't known (it was too short, or nobody's is yet). Was it speech at all? Then it counts.
        If not: do they go on, now that she is silent and the room is easy to hear? Nobody: she takes up her answer from
        half a second before the pause, and the live AI never hears of it."""
        if await asyncio.to_thread(self._spoken, cut["words"]):
            await self._spoke(cut, "there was speech in it")
            return
        await asyncio.sleep(settle_s)                          # her last words have left the room by then
        heard = self.voiced
        while self.cut is cut:
            if not self.srv.get("cloud"):                      # the talk is over
                self.cut = None
                return
            if self.voiced - heard >= 5:                       # 0.2 s of speech
                await self._spoke(cut, "they went on speaking")
                return
            if time.monotonic() - cut["at"] >= self.LISTENS_S:
                await self._go_on(cut)
                return
            await asyncio.sleep(0.04)

    async def _spoke(self, cut: dict, why: str, told: bool = False):
        """Somebody did speak over her: the same talk goes on with their words from the first one, as after a
        "Hey ANVE" inside a talk, only without the chime. told: ANVE Box knows already (it found out itself)."""
        if self.cut is not cut:
            return
        self.cut = None
        self.left = left = {"id": cut["id"], "rest": cut["rest"] + self._soft(self.client.take_back()), "at": cut["at"], "why": why,
                            "whole": cut["whole"]}
        if getattr(self.client, "pauses", False) and not told and (len(left["rest"]) > 14400 or not cut["whole"]):
            await self._ask(left, cut)                         # something is left of her answer to protect
            return
        self.trail.note("spoke", id=cut["id"], why=why, after_s=round(time.monotonic() - cut["at"], 2), told=told)
        log.info("somebody spoke over the answer (%s, %.1f s after she paused)", why, time.monotonic() - cut["at"])
        await self.client.send({"type": "wake", "word": "", "score": 1.0, "cut": cut["id"], "told": told})
        words = cut["words"]
        for i in range(0, len(words) - FRAME * 2 + 1, FRAME * 2):
            await self.client.send_audio(words[i:i + FRAME * 2])
        self.send_from = cut["from"]                           # ...and all the room has heard since the pause
        self.streaming, self.wake_t = True, time.monotonic()
        self.segmenter.reset()
        self.look()
        asyncio.create_task(self._or_nobody(left))

    NEAR = 0.45                        # this much like the one she is talking with: their words need no second look
    QUIET_S, KNOWN_S = 0.28, 3.8       # they have fallen silent; and how long ANVE Box may take to say what it was

    async def _ask(self, left: dict, cut: dict):
        """With an ANVE Box that reads first what was said (D315): their words go to it from the first one, she is silent
        meanwhile, and the live AI goes on with her answer and knows nothing. Words for her: it hears them, and this
        answer is done with. None, or "achha": she plays on from here, in the same voice. (On 27 Dec 2026 the live AI was
        still told at every stop, and began the rest as a new answer: once as a man, and deaf to who really spoke.)"""
        left["asks"] = True
        certain = left["why"].startswith("somebody else")      # it has read them already
        near = certain or time.monotonic() > self.company_until or (self.alike or 0.0) >= self.NEAR
        await self.client.pause(left["id"], near, cut["words"])
        if certain:
            await self._was_said(left, left["why"])
        self.send_from = cut["from"]
        self.streaming, self.wake_t = True, time.monotonic()
        self.segmenter.reset()
        self.look()
        asyncio.create_task(self._until_known(left))

    async def _was_said(self, left: dict, why: str):
        """ANVE Box needn't look any further: the live AI is to hear them, and this answer is done with."""
        self.left = None
        self.given_up = {**left, "answer": self.answers} if why == "no answer came" else None
        self.trail.note("spoke", id=left["id"], why=why, after_s=round(time.monotonic() - left["at"], 2))
        await self.client.send({"type": "cut", "id": left["id"], "real": True})

    async def _until_known(self, left: dict):
        """Says when they fall silent, and when they go on. Without an answer this speaker decides by itself."""
        before, voiced, last, quiet = self.voiced, self.voiced, time.monotonic(), False
        while self.left is left and self.srv.get("cloud"):
            now = time.monotonic()
            if self.voiced != voiced:
                voiced, last = self.voiced, now
            if (now - last > self.QUIET_S) != quiet:
                quiet = not quiet                              # more: something was said since she fell silent (one frame is
                await self.client.send({"type": "cut", "id": left["id"], "quiet": quiet,    # the last of her in the room)
                                        **({"more": self.voiced > before + 1} if quiet else {})})
            if now - left["at"] > self.KNOWN_S and not quiet:
                await self._was_said(left, "no answer came")
            elif now - left["at"] > self.KNOWN_S:
                await self.client.send({"type": "cut", "id": left["id"], "resumed": round(now - left["at"], 1)})
                self._take_up(left)
            await asyncio.sleep(0.04)

    async def _or_nobody(self, left: dict):
        """...and if no words come of it, and no answer, nobody had wanted anything: ANVE Box lets her go on with her
        sentence, and she begins with what was kept of it here. (As a rule the live AI does that by itself, and sooner.)
        Was the whole answer here already, one stop in seven, then nobody but this speaker can finish it: it does so
        after a second. Should words come after all, she answers them once she has said her last few."""
        voiced, last = self.voiced, time.monotonic()
        wait = self.WHOLE_S if left["whole"] else self.NO_WORDS_S if left["why"] == "they went on speaking" else self.WORDS_S
        while self.left is left and self.srv.get("cloud"):
            now = time.monotonic()
            if self.voiced != voiced:
                voiced, last = self.voiced, now
            if now - left["at"] > 12.0:
                self.left = None                               # the room talks on and on: it is too late for that sentence
            elif now - last > wait and left["whole"]:
                await self.client.send({"type": "cut", "id": left["id"], "resumed": round(now - left["at"], 1)})
                self._take_up(left)
                return
            elif now - last > wait:
                self.trail.note("nobody", id=left["id"], after_s=round(now - left["at"], 2))
                log.info("no words came of it: she goes on")
                await self.client.send({"type": "cut", "id": left["id"], "nobody": True})
                return
            await asyncio.sleep(0.05)

    async def _undecided(self):
        """Whatever went wrong with a pause: she isn't left silent and deaf (D339)."""
        if self.cut and self.cut.get("held") and time.monotonic() - self.cut["at"] > self.UNDECIDED_S:
            log.warning("nothing was decided about a pause for %.0f s: she goes on", self.UNDECIDED_S)
            await self._go_on(self.cut)

    async def _go_on(self, cut: dict):
        """Nobody had spoken: her answer goes on, with what came of it meanwhile. The live AI never heard of it."""
        self.cut = None
        await self.client.send({"type": "cut", "id": cut["id"], "resumed": round(time.monotonic() - cut["at"], 1)})
        self._resume(cut, "nobody had spoken")

    def _take_up(self, left: dict, agreed: bool = False):
        """The live AI goes on with the sentence it was stopped in: first what was kept of it here."""
        self.left = None
        self._resume(left, "only \"achha\"" if agreed else "nobody had wanted anything of her", agreed)

    def _resume(self, kept: dict, why: str, agreed: bool = False):
        rest = kept["rest"] + self._soft(self.client.take_back())
        silent = time.monotonic() - kept["at"]
        self.trail.note("resume", id=kept["id"], silent_s=round(silent, 2), why=why, rest_s=round(len(rest) / 48000, 1))
        now = time.monotonic()
        self.mistakes = [t for t in self.mistakes if now - t < 40] + ([] if agreed else [now])
        if len(self.mistakes) >= 2 and getattr(self.client, "pauses", False):
            self.wary_until = now + 12.0                       # a lively room: she talks on, and stops once words for her are read
        elif len(self.mistakes) >= 2:                          # something is wrong with the listening just now
            self.deaf_until = now + 8.0
        if rest and not self.playback.active:
            log.info("%s: going on with the answer after %.1f s (%.1f s of it left)", why, silent, len(rest) / 48000)
            if self.cutin and getattr(self.client, "pauses", False):
                self.cutin.ask({"passing": True})              # who spoke in the pause isn't the one she is talking with
            self.playback.play(rest)
            self.reply_until = time.monotonic() + self.playback.remaining()
        self.look()

    @staticmethod
    def _spoken(words: bytes) -> bool:
        """Is there speech in it (a sixth of a second or more)? The box's own speech detector decides."""
        if not words:
            return False
        vad, n = SileroVAD(), 0
        for i in range(0, len(words) - 1023, 1024):
            n += vad.feed(words[i:i + 1024]) >= 0.5
        return n >= 5

    async def open_talk(self, opening: str):
        """The cloud's `listen` (protocol 2): a talk in which ANVE speaks first, such as
        "your deck is ready". After that it is an ordinary talk."""
        if self.media:
            await self.media.duck()
        if not await self.client.send({"type": "listen", "opening": opening}):
            log.info("the talk ANVE asked for could not be opened")
            return
        self.turn.start(waiting=True, loud_ok=not self._media_on())
        self.send_from = self.index
        self.streaming, self.wake_t = True, time.monotonic()
        self.segmenter.reset()
        self.look()

    async def tap(self) -> str:
        """A touch of the box's screen: the same as her name. While she speaks, or something rings, it stops that.
        Returns why nothing happened, or ""."""
        now = time.monotonic()
        if now < self.alarm_until or now < self.reply_until or self.cut and self.cut.get("held"):
            speaks = now >= self.alarm_until
            self.alarm_until = self.reply_until = 0.0
            self.cut = self.left = None
            self.playback.flush()
            if speaks:
                log.info("stopped by a touch")
                await self.client.send({"type": "interrupt"})
            self.look()
            return ""
        if self.muted or self.meeting or not self.link:
            return "muted" if self.muted else "a meeting is being recorded" if self.meeting else "no connection"
        log.info("woken by a touch")
        if self.body:
            self.body.wake()
        if self.media:
            await self.media.duck()
        self.playback.play(tone(EARCONS["wake"]))
        self.chimed_at = self.wake_t = now
        await self.client.send({"type": "wake", "word": self.cfg["wake"]["word"], "score": 1.0})
        self.turn.start(waiting=True, loud_ok=not self._media_on())
        self.send_from, self.streaming = self.index, True
        self.segmenter.reset()
        if self.ring:
            self.ring.flash((255, 255, 255), 0.15)
        self.look()
        return ""

    # ---------- meetings (the ANVE Box cloud; meetings.py) ----------

    def _clip(self, name: str) -> bytes:
        """A recorded line or sound from sounds/ (24 kHz PCM); empty if it is not there."""
        try:
            return (Path(__file__).resolve().parent / "sounds" / f"{name}.pcm").read_bytes()
        except OSError:
            return b""

    def _play_line(self, name: str, fallback=EARCONS["chime"]):
        self.playback.play(self._clip(name) or tone(fallback))
        self.reply_until = time.monotonic() + self.playback.remaining()

    async def meeting_start(self, meeting_id: str | None, how: str) -> str:
        """Start recording the room. `meeting_id`: from the voice talk or the cloud's
        `record`, or None for a new meeting (the button, the control page). Returns "" or
        why not. With protocol 2 the voice's "record this meeting" and the cloud's `record`
        both arrive for the same meeting: the second finds the first under way."""
        if self.meeting or self._meeting_starting:
            return "a meeting is already being recorded"
        self._meeting_starting = True
        try:
            return await self._meeting_start(meeting_id, how)
        finally:
            self._meeting_starting = False

    async def _meeting_start(self, meeting_id: str | None, how: str) -> str:
        from . import meetings
        mc = self.cfg["meetings"]
        if not mc["enabled"] or not hasattr(self.client, "identity"):
            log.info("a meeting was asked for (%s), but recording needs the ANVE Box cloud", how)
            return "recording a meeting needs the ANVE Box cloud ([voice] backend = \"anve-box\")"
        ok, free, need = meetings.room_for(Path(mc["folder"]), mc["format"])
        if not ok:
            log.warning("no room on the card for a 3 hour meeting: %d MB free, %d MB needed", free, need)
            await self._say_locally("There is not enough room on my card to record a meeting.")
            return "not enough room on the card"
        # the speaker stays out of the meeting: no talk, no music
        await self.client.send({"type": "interrupt"})
        if self.media:
            self.media.ducked = False
            await self.media.pause()
        self.streaming = self.ptt = False
        self.playback.flush()
        rec = meetings.MeetingRecorder(self.cfg["boxlink"]["cloud"], self.client.identity, mc["folder"],
                                       meeting=meeting_id, fmt=mc["format"], piece_s=mc["piece_s"],
                                       on_event=self._on_meeting_event)
        log.info("meeting recording started %s (%d MB free on the card)", how, free)
        self._meeting_here(rec)
        asyncio.create_task(self._meeting_tell(rec, 2.5))  # without the cloud nobody else would say it
        return ""

    def _meeting_here(self, rec):
        """From now on the room goes to this meeting."""
        self.meeting, self.meeting_origin = rec, self.index
        self.segmenter.reset()
        self.recording = True
        self._meeting_task = asyncio.create_task(self._meeting_run(rec))
        self.look()

    async def _meeting_tell(self, rec, after: float = 0.0):
        """"This meeting is being recorded.": once, when the cloud has it or after a moment without it. Never again in the
        same meeting, whatever its line or the speaker's power did meanwhile."""
        if after:
            try:
                await asyncio.wait_for(rec.started.wait(), after)
            except asyncio.TimeoutError:
                pass
        if self.meeting is rec and not rec.stopped and rec.tell():
            self._play_line("meeting_on")

    async def _meeting_full(self):
        """Three hours: the longest one meeting may be, also without a cloud that says so."""
        try:
            await self.meeting_stop("after three hours")
        finally:
            self._meeting_starting = False

    async def _on_meeting_event(self, ev: dict):
        t = ev.get("type")
        if t == "started":
            log.info("the cloud has the meeting (it may last %s s more)", ev.get("limit"))
            if self.meeting and self.meeting.unsure:
                await self._meeting_break(self.meeting, ev.get("now"))
            if self.meeting:
                await self._meeting_tell(self.meeting)
        elif t == "warning":
            log.info("the meeting ends in about %s s (a limit)", ev.get("left"))
            self._play_line("meeting_minute")             # "Recording ends in a minute."
        elif t == "refused":
            log.warning("the cloud refused a %s (%s)", ev.get("for"), ev.get("error"))

    async def _meeting_run(self, rec):
        """Until the cloud says the meeting is over (it uploads what is left, so this can
        outlive the recording itself by minutes after a network cut)."""
        from . import meetings
        try:
            ended = await rec.run()
        except Exception as e:                               # noqa: BLE001
            log.exception("the meeting connection failed")
            ended = {"reason": "failed", "text": type(e).__name__}
        reason, text = str(ended.get("reason") or ""), str(ended.get("text") or "")
        log.info("meeting over: %s (%d pieces, %d kB sent as %s)", reason, rec.stats["pieces"],
                 rec.stats["bytes"] // 1024, rec.stats["format"] or "nothing")
        if self.meeting is rec:
            # ended by the cloud, not by a stop here: a limit, or it would not take it
            rec.stopped = True
            self.meeting, self.recording = None, False
            self.segmenter.reset()
            if text:
                await self._say_locally(text[:200])
            else:
                self._play_line("meeting_off")
            self.look()
        elif text and reason != "stopped":
            await self._say_locally(text[:200])

    async def meeting_mark(self) -> str:
        if not self.meeting:
            return "no meeting is being recorded"
        at = self.meeting.mark()
        log.info("mark at %.1f s", at / 1000)
        self.playback.play(tone((1318.5, 1568.0), each=0.07, gain=0.12))
        return ""

    async def meeting_stop(self, how: str) -> str:
        rec = self.meeting
        if not rec:
            return "no meeting is being recorded"
        self.meeting, self.recording = None, False       # no more of the room is taken
        self.segmenter.reset()
        log.info("meeting recording stopped %s after %.0f s", how, rec.samples / RATE)
        self._play_line("meeting_off")                    # "Recording stopped."
        if not rec.rec.online:
            self._play_line("meeting_later")              # "I'll send it when the internet is back."
        self.look()
        await rec.stop()                                  # the last piece, then "stop"
        return ""

    async def _meeting_command(self, at_index: int):
        """The wake word was heard during a meeting, in the clip that began at `at_index`:
        let the cloud read from there (the order may be in the same breath as the phrase)
        until 3 s from now (for someone who waited for the tick)."""
        from . import meetings
        rec = self.meeting
        if not rec:
            return
        until = self.index + int(meetings.COMMAND_S * RATE)
        answer = await rec.command(at_index - self.meeting_origin, until - self.meeting_origin, here=self._meeting_order)
        log.info("after the wake word in a meeting: %s", answer)
        if answer == "mark":
            self.playback.play(tone((1318.5, 1568.0), each=0.07, gain=0.12))
        elif answer == "stop" and self.meeting is rec:
            await self.meeting_stop("by voice")

    async def _meeting_order(self, pcm: bytes) -> str:
        """Without the cloud: "stop recording" after the wake word is read on the speaker itself. Nothing else is."""
        stop = await asyncio.get_running_loop().run_in_executor(self.pool, self.spotter.says_stop, pcm[-3 * RATE * 2:], True)
        return "stop" if stop else "nothing"

    async def _meeting_leftovers(self):
        """At start-up: a meeting the speaker was recording a moment ago goes on, quietly; what else lies on the card of
        earlier ones goes up. And for as long as the speaker runs, copies the cloud no longer needs are let go."""
        from . import meetings
        mc = self.cfg["meetings"]
        if not mc["enabled"] or not hasattr(self.client, "identity"):
            return
        cloud, identity = self.cfg["boxlink"]["cloud"], self.client.identity
        try:
            there = await asyncio.to_thread(meetings.look, mc["folder"])
            for left in there:
                goes_on = meetings.goes_on(left, left is there[-1])
                if goes_on is not False:
                    rec = meetings.MeetingRecorder(cloud, identity, mc["folder"], fmt=mc["format"], piece_s=mc["piece_s"],
                                                   on_event=self._on_meeting_event, left=left)
                    if goes_on is None:
                        rec.wait_for_the_time()
                        asyncio.create_task(self._meeting_clock(rec))
                    else:
                        rec.after_a_break(time.time())
                    self._meeting_here(rec)
                elif left.state != "over":
                    asyncio.create_task(meetings.finish(cloud, identity, left, fmt=mc["format"]))
        except Exception:                                    # noqa: BLE001
            log.exception("could not look for earlier meetings")
        await meetings.settle(cloud, identity, mc["folder"], busy=lambda: bool(self.meeting or self.streaming))

    async def _meeting_clock(self, rec):
        """After a start without internet: as soon as the clock is right, it is known how long the power was away. (The
        cloud says what time it is, too, with its "started": whichever comes first.)"""
        from . import meetings
        while rec.unsure and not rec.stopped:
            if meetings.clock_known():
                return await self._meeting_break(rec, time.time())
            await asyncio.sleep(1.0)

    async def _meeting_break(self, rec, now):
        if not rec.unsure or rec.after_a_break(float(now) if isinstance(now, (int, float)) else None):
            return
        if self.meeting is rec:                               # it stood still for too long: this may be another room
            self.meeting, self.recording = None, False
            self.segmenter.reset()
            self.look()
        await rec.end_before_the_break()

    # ---------- buttons ----------

    async def press_mute(self):
        self.muted = not self.muted
        self.streaming = self.ptt = False
        log.info("mute %s (hardware button)", "on" if self.muted else "off")
        await self.client.send({"type": "mute", "on": self.muted, "hw": True})
        self.look()

    async def hold_mute(self):
        if self.client.halted:
            log.info("mute button held: trying the server again")
            self.client.resume()

    async def press_action(self):
        now = time.monotonic()
        self.action_down, self.action_t = True, now
        press_index = self.index
        if self.meeting:
            # While a meeting is recorded the button belongs to it: a tap marks the moment
            # (see release_action), holding it for 1.5 s stops the recording.
            await asyncio.sleep(MEETING_HOLD_STOP_S)
            if self.action_down and self.action_t == now and self.meeting:
                self.action_t = 0.0                   # this press has done its work
                await self.meeting_stop("by a long press")
            return
        was_speaking = now < self.reply_until
        if now < self.alarm_until or was_speaking:
            self.alarm_until = 0.0
            self.playback.flush()
            self.reply_until = 0.0
            if was_speaking:
                log.info("action button while speaking: interrupt")
                await self.client.send({"type": "interrupt"})
        self.look()
        await asyncio.sleep(self.cfg["buttons"]["tap_s"])
        if self.action_down and self.action_t == now and not self.muted and self.link:
            log.info("push-to-talk start")
            if self.media:
                await self.media.duck()
            self.playback.play(tone(EARCONS["wake"]))
            self.chimed_at = time.monotonic()
            self.cut = self.left = None               # a paused answer is done with
            await self.client.send({"type": "ptt.start"})
            self.send_from = press_index
            self.ptt = True
            self.look()
            # Held on for 3 s in all: not push-to-talk but "record this meeting" (the
            # team's handover: a long press starts one). The talk it opened is dropped.
            await asyncio.sleep(MEETING_HOLD_START_S - self.cfg["buttons"]["tap_s"])
            if self.action_down and self.action_t == now and self.ptt and not self.meeting \
                    and self.cfg["meetings"]["enabled"] and hasattr(self.client, "identity"):
                self.action_t = 0.0
                self.ptt = False
                if self.body and self.body.on:
                    # protocol 2 (D114): the cloud decides, and starts the meeting with `record`
                    log.info("button held for %.0f s: the cloud is told (it starts the meeting)", MEETING_HOLD_START_S)
                    await self.client.send({"type": "interrupt"})
                    self.look()
                    if self.body.long_press():
                        return
                log.info("button held for %.0f s: start a meeting", MEETING_HOLD_START_S)
                await self.meeting_start(None, "by a long press")

    async def release_action(self):
        now = time.monotonic()
        self.action_down = False
        if self.meeting:
            if self.action_t and now - self.action_t < MEETING_HOLD_STOP_S:
                await self.meeting_mark()                 # a tap during a meeting: mark this moment
            self.last_tap = now
            return
        if self.ptt:
            self.ptt = False
            log.info("push-to-talk end (%.1f s)", now - self.action_t)
            await self.client.send({"type": "ptt.end"})
        elif self.recording and now - self.last_tap < 0.6:
            log.info("double tap during a recording: record.stop")
            await self.client.send({"type": "record.stop"})
        self.last_tap = now
        self.look()

    def _buttons(self, loop):
        from gpiozero import Button
        b = self.cfg["buttons"]
        fire = lambda coro: loop.call_soon_threadsafe(asyncio.ensure_future, coro())  # noqa: E731
        self._mute_btn = Button(b["mute_gpio"], pull_up=True, bounce_time=0.03, hold_time=3)
        self._mute_btn.when_pressed = lambda: fire(self.press_mute)
        self._mute_btn.when_held = lambda: fire(self.hold_mute)
        self._act_btn = Button(b["action_gpio"], pull_up=True, bounce_time=0.03)
        self._act_btn.when_pressed = lambda: fire(self.press_action)
        self._act_btn.when_released = lambda: fire(self.release_action)
        log.info("buttons: mute on GPIO%d, action on GPIO%d", b["mute_gpio"], b["action_gpio"])

    # ---------- run ----------

    async def ticker(self):
        while True:
            await asyncio.sleep(0.2)
            if self.media and self.media.playing:
                self.song_t = time.monotonic()
            # a wake the server never answered (no `state listening` within 8 s): stop
            # streaming rather than keep uploading the room. 8, not 3: on a network that loses
            # calls the line may need its third or fourth one (anvebox_agent/cloud/dial.py)
            if self.streaming and self.srv["s"] != "listening" and \
                    time.monotonic() - self.wake_t > 8.0:
                log.warning("the server did not start listening after the wake; stopped streaming")
                self.streaming, self.send_from = False, None
                self.playback.play(tone(EARCONS["end"]))      # audible "that went nowhere"
                if self.media and self.media.ducked:
                    asyncio.create_task(self.media.unduck())  # give the music its volume back
            await self._undecided()
            self.look()

    async def run(self, *, leds: bool = True, buttons: bool = True):
        loop = asyncio.get_running_loop()
        if leds and self.cfg["lumina"]["enabled"]:
            # The light strip belongs to LUMINA, a separate program (lumina/): the speaker
            # only reports its state to it (lights.py). The speaker itself never opens the
            # strip then, whatever [leds] says: one program on the SPI bus, not two.
            try:
                from .lights import Lights
                self.ring = Lights(self, self.cfg["lumina"]["port"])
            except Exception as e:                           # noqa: BLE001
                log.warning("lights unavailable (%s)", e)
        elif leds and self.cfg["leds"]["enabled"]:
            try:
                from .led import Strip
                from .ring import Ring
                self.ring = Ring(Strip(self.cfg["leds"]["count"], self.cfg["leds"]["brightness"]))
            except Exception as e:                           # noqa: BLE001
                log.warning("LEDs unavailable (%s)", e)
        if self.cfg["screen"]["enabled"]:
            from .screen import Both, Screen
            self.screen = Screen(self, self.cfg["screen"]["port"])
            self.ring = Both(self.ring, self.screen)
            self.client.screen = lambda: self.screen.on
            self.client.doing = lambda: self.screen.doing
        if buttons:
            try:
                self._buttons(loop)
            except Exception as e:                           # noqa: BLE001
                log.warning("buttons unavailable (%s)", e)
        self.look()
        log.info("loading the wake-word model %s", self.cfg["wake"]["model"])
        await loop.run_in_executor(self.pool, self.spotter.load)
        if self.fillers:
            await asyncio.to_thread(self.fillers.load)
            log.info("thinking sounds: %d phrases ready",
                     sum(len(v) for v in self.fillers.clips.values()))
        self.playback.start()
        tasks = [asyncio.create_task(c) for c in (
            self.ec.run(), self.mic_loop(), self.client.run(), self.ticker(),
            self.bluetooth_keeper(), self.keep_speaker_awake(), self.route_watchdog(),
            self.media_watch(), self._meeting_leftovers(), self._log_health())]
        if (self.cfg.get("voice") or {}).get("backend") == "anve-box":
            def busy() -> bool:
                return self.streaming or self.playback.active or bool(self.srv.get("cloud")) or bool(self.meeting)
            cloud = self.cfg["boxlink"]["cloud"]
            tasks.append(asyncio.create_task(self.trail.run(cloud, self.client.identity, busy)))
            tasks.append(asyncio.create_task(NetWatch(self.trail.net, cloud, wanted=lambda: self.trail.logged, busy=busy).run()))
        if self.app:
            tasks.append(asyncio.create_task(self.app.run()))
        if self.body:
            tasks.append(asyncio.create_task(self.body.run()))
        stop = asyncio.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        await stop.wait()
        log.info("stopping")
        if self.meeting:
            # the program is being stopped in the middle of a meeting: all of it goes on the card, and the
            # meeting goes on when it runs again (within ten minutes; otherwise it ends there, and goes up)
            try:
                await asyncio.wait_for(self.meeting.rest(), 12)
            except Exception:                                # noqa: BLE001
                log.warning("the last seconds of the meeting may not have reached the card")
        await self.client.close()
        for t in tasks:
            t.cancel()
        if self.cutin:
            await self.cutin.stop()
        if self.media:
            await self.media.close()
        await self.capture.close()
        await self.playback.close()
        await self.ec.close()
        if self.ring:
            self.ring.set("off")
            await asyncio.sleep(0.1)
            self.ring.close()


def main():
    ap = argparse.ArgumentParser(description="ANVE smart speaker")
    ap.add_argument("--config")
    ap.add_argument("--url", help="override the server URL (e.g. the mock server)")
    ap.add_argument("--key-file")
    ap.add_argument("--mode", choices=("wake", "ptt"))
    ap.add_argument("--no-leds", action="store_true")
    ap.add_argument("--no-buttons", action="store_true")
    # DEBUG also logs what the wake-word spotter heard (words spoken in the room): use
    # it for a diagnosis, not as the normal setting
    ap.add_argument("--log-level", default=os.environ.get("ANVE_LOG_LEVEL", "INFO"))
    a = ap.parse_args()
    logging.basicConfig(level=a.log_level.upper(), format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("faster_whisper").setLevel(logging.WARNING)
    # At DEBUG the websockets library logs the whole handshake, including the
    # "Authorization: Bearer <device key>" header. Never let it go below INFO.
    for name in ("websockets", "websockets.client", "websockets.server", "asyncio"):
        logging.getLogger(name).setLevel(logging.INFO)
    cfg = C.load(a.config)
    if a.url:
        cfg["server"]["url"] = a.url
    if a.key_file:
        cfg["server"]["key_file"] = a.key_file
    if a.mode:
        cfg["server"]["mode"] = a.mode
    log.info("config %s; server %s; mode %s", cfg["_path"], cfg["server"]["url"],
             cfg["server"]["mode"])
    asyncio.run(Device(cfg).run(leds=not a.no_leds, buttons=not a.no_buttons))


if __name__ == "__main__":
    main()
