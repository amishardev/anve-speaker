""""Hey ANVE", spotted on the device, so nothing is uploaded before the wake word.

This is the platform's own box-side spotter (server/anve/services/assistant/wakeword.py)
ported to run on the Pi: the microphone stream is cut into speech segments,
faster-whisper `tiny.en` transcribes the start of each one, and a segment is a wake when
its first words are a greeting followed by the name. The rules (GREETING, NAMES, VETO,
BARGE, the second unbiased decode) are the platform's, unchanged, because each one is
there for a measured reason (docs/wake-word.md).

What differs from the server, and why (all measured on this Pi, 16 Nov 2026):
  * the decode is bounded (temperature 0, no fallback, at most 24 new tokens). With the
    library defaults a noisy segment took 8 to 12 s, because Whisper retries at higher
    temperatures and repeats itself;
  * the second, unbiased decode (the veto) pads its clip to 10 s instead of Whisper's
    usual 30 s, which cuts its encoder time from 765 ms to 131 ms; the main decode
    keeps 30 s because the short pad misses the name far more often;
  * speech is found by the Silero VAD model, not by level alone (see SileroVAD);
  * it runs on 2 threads: 4 threads were no faster and pulled the 5 V rail under the
    Pi's limit on the charger this device was built with;
  * a segment is decoded EARLY, as soon as it is `early_s` long, instead of only when
    the speaker pauses, so "Hey ANVE, what's the weather" is recognised as a wake while
    the request is still being spoken.

Licences: faster-whisper (MIT), Whisper tiny.en weights (MIT), Silero VAD (MIT). No
openWakeWord pretrained model is used (those are CC BY-NC-SA, non-commercial).
"""
import re
import threading
import time
from collections import deque

import numpy as np

RATE = 16000
FRAME = 640                                  # samples per 40 ms frame
FRAME_BYTES = FRAME * 2
GREETING = {"hey", "hi", "hello", "ok", "okay", "hay", "a"}
NAMES = {"anve", "anvé", "anvee", "anvey", "anv"}
BARGE = {"stop", "cancel", "quiet", "enough", "shut up", "be quiet", "never mind",
         "nevermind", "pause"}
STOP_WORDS = {"stop", "cancel", "quiet", "enough", "pause", "silence", "shut"}
# The same in Hindi, as this English model writes it once it is told to expect it: 74 of 78 spoken "ruko", "ruk
# jao", "band karo", "band kar do", "gaana band karo", "bas" and "bas karo" in six voices, and none of 65 other
# orders over music ("agla lagao", "Kesariya laga do") read as one; nor did any of 89 clips of loud music alone (26 Dec 2026).
STOP_HINT = "Hey ANVE, ruko. Band karo. Bas karo. Stop the music"
WAIT_HINT = "Hey ANVE. Ruko. Ek minute, suno. Bas. Wait, listen"
_STOP_HINDI = re.compile(r"\b(ruko+|roko|rok ?do\w*|ruk ?jao|rook ?ja\w*|band ?(karo?|kar do|ho jao?)|gana ?band? ?karo|bas ?karo?|bos ?karo|chup)\b|^(gana )?bas$")
# ...and what may stand beside them: "ruko la la dao" is how it once wrote "agla lagao"
_STOP_TALK = set("ruko rukoo roko rok ruk rook jao jal ja band bandh karo kar kara karna do doi dow ho gana gaana ganabankaro ganabandkaro bas bos "
                 "baskaro boskaro chup zara the this it one music song isko ise ye yeh please yaar bhai na ab abhi video youtube".split())
# "Stop after twenty minutes", "bees minute baad band kar dena", "band mat karna": not now, or not at all
_NOT_NOW = {"after", "in", "baad", "bad", "minute", "minutes", "minat", "mat", "dont", "don't", "nahi", "nehi", "until", "tak"}
# ...and something else than the music: "meeting cancel karo", "light band karo", "stop the timer"
_OTHER_THING = {"meeting", "meetings", "light", "lights", "fan", "reminder", "reminders", "alarm", "timer", "call", "ac", "tv", "order",
                "booking", "ticket", "recording", "agent"}
# "Cancel" and the like stop the music only when nothing else is said
_ALONE = {"cancel", "quiet", "enough", "silence", "shut", "up", "be", "that", "thats", "now", "off", "playing", "ok", "okay"}
# "Stop the music", said over a song, was read as "start the music" both times the owner said it (26 Dec 2026): nobody
# asks for that while it plays. Again, or from the beginning, is another matter.
_START = re.compile(r"\bstart(ed|ing|s)? (the |this |that )?(music|song|gan[ae]|gaana|video)\b")
_ANEW = {"again", "beginning", "start-over", "over", "from", "another", "new", "next", "other", "phir", "phirse", "shuru"}
VETO = {"annie", "andy", "anna", "anne", "any", "anyway", "navy", "anvay", "andrew",
        "ammy", "amy", "honey"}


def dbfs(pcm16: bytes) -> float:
    a = np.frombuffer(pcm16, dtype=np.int16).astype(np.float32)
    if not a.size:
        return -100.0
    rms = float(np.sqrt(np.mean(a * a))) / 32768.0
    return 20 * np.log10(max(rms, 1e-6))


class EnergyVAD:
    """The SERVER's speech detector (wakeword.py), kept here so the mock server can
    judge the uplink exactly as the platform will: speech / non-speech per 40 ms frame
    against an adaptive noise floor (10th percentile of the last ~10 s, never above
    -35 dBFS); speech is 10 dB over the floor and above -55 dBFS."""

    def __init__(self, hang_frames: int = 12, preroll_frames: int = 8, margin: float = 10.0):
        self.hist = deque(maxlen=250)
        self.pre = deque(maxlen=preroll_frames)
        self.run = self.quiet = 0
        self.active = False
        self.hang, self.margin = hang_frames, margin
        self.level = -100.0

    @property
    def floor(self) -> float:
        if len(self.hist) < 5:
            return -70.0
        return min(float(np.percentile(self.hist, 10)), -35.0)

    def feed(self, pcm16: bytes) -> str:
        db = self.level = dbfs(pcm16)
        speech = db > max(self.floor + self.margin, -55.0)
        self.hist.append(db)
        if not self.active:
            self.pre.append(pcm16)
        if speech:
            self.run += 1
            self.quiet = 0
            if not self.active and self.run >= 3:
                self.active = True
                return "start"
        else:
            self.run = 0
            if self.active:
                self.quiet += 1
                if self.quiet >= self.hang:
                    self.active = False
                    self.quiet = 0
                    return "end"
        return ""

    def take_preroll(self) -> bytes:
        out = b"".join(self.pre)
        self.pre.clear()
        return out


class SileroVAD:
    """Speech probability per 32 ms window from the Silero VAD model that ships with
    faster-whisper, run as a stream: the LSTM state and the 64-sample context are kept
    between calls. A fraction of a millisecond of CPU per window on the Pi 5.

    Why not level alone: in the room this device was built in, a steady non-speech sound
    at about -25 dBFS kept a level detector "in speech" for seconds at a time, and
    Whisper then invented "Hey, hey, hey". Silero scored that sound 0.00 and the owner's
    voice about 0.8.

    The state it carries is cleared after every second in which nothing sounded like
    speech, and settled again on the last half second of that quiet. Why: left alone, the
    state drifts on steady room noise and the detector goes dull. Measured on 14 Dec 2026
    on a box in a quiet room (noise suppression on, so the quiet is very even): a "Hey
    ANVE" that a fresh detector scored 0.93, 17 frames of speech, scored 0.64 after one
    quiet minute and 0.55, 1 to 3 frames, after five. The segmenter needs two speech
    frames in a row, so the first phrase after a quiet spell was often never decoded at
    all, and the request after a wake was not taken for a start (turn.py waited out its
    4 s and passed on the last 0.8 s only). Cleared so, the same phrases scored 0.92 to
    0.96 after an hour of quiet, also when the clearing came in the very window before
    the phrase, and the room's noise still scored 0.00. The settling is for the first
    window after a clearing: on plain noise it scored up to 0.24, enough to open the
    uplink's gate (dsp.Agc); after half a second of the room it scores as before."""

    WINDOW, CONTEXT = 512, 64
    HINT = 0.3               # a window scoring this or more "sounded like speech"
    QUIET_WINDOWS = 31       # about a second (32 ms each) with none: clear the state
    SETTLE_WINDOWS = 16      # ... and settle it on the last half second again

    def __init__(self):
        from faster_whisper.vad import get_vad_model
        self.session = get_vad_model().session
        self.reset()

    def reset(self):
        self._clear()
        self.pending = np.zeros(0, dtype=np.float32)
        self.prob = 0.0
        self.quiet_n = 0
        self.recent = deque(maxlen=self.SETTLE_WINDOWS)

    def _clear(self):
        self.h = np.zeros((1, 1, 128), dtype=np.float32)
        self.c = np.zeros((1, 1, 128), dtype=np.float32)
        self.ctx = np.zeros(self.CONTEXT, dtype=np.float32)

    def _score(self, win: np.ndarray) -> float:
        inp = np.concatenate([self.ctx, win])[None, :]
        out, self.h, self.c = self.session.run(
            None, {"input": inp, "h": self.h, "c": self.c})
        self.ctx = win[-self.CONTEXT:]
        return float(np.asarray(out).reshape(-1)[0])

    def feed(self, pcm16: bytes) -> float:
        """The highest speech probability among the windows this frame completed (the
        last known one if it completed none)."""
        x = np.frombuffer(pcm16, dtype=np.int16).astype(np.float32) / 32768.0
        self.pending = np.concatenate([self.pending, x])
        best = None
        while self.pending.size >= self.WINDOW:
            win, self.pending = self.pending[:self.WINDOW], self.pending[self.WINDOW:]
            p = self._score(win)
            best = p if best is None else max(best, p)
            self.recent.append(win)
            self.quiet_n = 0 if p >= self.HINT else self.quiet_n + 1
            if self.quiet_n >= self.QUIET_WINDOWS:
                # a quiet second: start afresh, on the room as it sounds now
                self.quiet_n = 0
                self._clear()
                for old in self.recent:
                    self._score(old)
        if best is not None:
            self.prob = best
        return self.prob


class Segmenter:
    """Turns 40 ms frames into decode requests.

    feed(frame, index, speech) returns a list of (kind, pcm, start_index):
      "early"  the segment so far, once it is `early_s` long (speech still going on)
      "final"  the whole segment, when the speaker pauses or it reaches `max_s`
    `speech` is the caller's speech / non-speech decision for this frame; left out, the
    segmenter runs its own SileroVAD on the frame. `index` is the absolute sample index
    of the frame's first sample, so the caller can map Whisper's word timestamps back
    onto its own audio buffer. A segment starts after 2 speech frames (80 ms), keeps the
    `preroll_frames` before that, and ends after `hang_frames` non-speech frames."""

    def __init__(self, early_s: float = 1.3, max_s: float = 6.0, hang_frames: int = 10,
                 preroll_frames: int = 12, own_vad: bool = True):
        self.vad = SileroVAD() if own_vad else None
        self.early_n = int(early_s * RATE) * 2
        self.max_n = int(max_s * RATE) * 2
        self.hang = hang_frames
        self.pre = deque(maxlen=preroll_frames)
        self.seg = bytearray()
        self.start_index = 0
        self.early_sent = False
        self.active = False
        self.run = self.quiet = 0

    def feed(self, frame: bytes, index: int, speech: bool | None = None) -> list:
        if speech is None:
            speech = self.vad.feed(frame) >= 0.5
        out, ev = [], ""
        if not self.active:
            self.pre.append(frame)
        if speech:
            self.run += 1
            self.quiet = 0
            if not self.active and self.run >= 2:
                self.active, ev = True, "start"
        else:
            self.run = 0
            if self.active:
                self.quiet += 1
                if self.quiet >= self.hang:
                    self.active, self.quiet, ev = False, 0, "end"
        if ev == "start":
            pre = b"".join(self.pre)                 # ends with this frame
            self.pre.clear()
            self.seg = bytearray(pre)
            self.start_index = index + len(frame) // 2 - len(pre) // 2
            self.early_sent = False
        elif self.active or ev == "end":
            self.seg.extend(frame)
        if self.active and not self.early_sent and len(self.seg) >= self.early_n:
            self.early_sent = True
            out.append(("early", bytes(self.seg), self.start_index))
        if self.seg and (ev == "end" or len(self.seg) >= self.max_n):
            out.append(("final", bytes(self.seg), self.start_index))
            self.seg = bytearray()
            if ev != "end":                          # capped mid-speech: start a new one
                self.start_index = index + len(frame) // 2
                self.early_sent = True
        return out

    def reset(self):
        self.seg = bytearray()
        self.early_sent = False
        self.active = False
        self.run = self.quiet = 0


class Burst:
    """While the speaker's own music plays: cut out a short sound that stands out of it.

    The speech detector is no use then (singing is speech), and a fixed 3 s window every
    2 s cut "Hey ANVE" in two as often as not. What is left of the music after echo
    cancelling is steady and quiet once the microphone no longer overloads (about
    -38 dBFS), and a voice in the room is 15 to 20 dB over it. So: a frame is "hot" when
    it is `rise_db` over the floor (the 20th percentile of the last 3 s); a burst starts
    after 3 hot frames, keeps the 12 frames before it (the same lead-in the Segmenter
    gives, so the owner's recordings line up) and ends after 6 frames that are not hot.
    Only bursts of 0.5 to 2.2 s are passed on: a drum hit is shorter, a chorus longer.

    feed(frame, index) returns [(pcm, start_index)], empty most of the time."""

    def __init__(self, rise_db: float = 8.0):
        self.rise = rise_db
        self.levels = deque(maxlen=75)
        self.pre = deque(maxlen=12)
        self.seg = bytearray()
        self.active = False
        self.run = self.quiet = self.hot_n = 0
        self.start_index = 0

    def reset(self):
        self.seg = bytearray()
        self.active = False
        self.run = self.quiet = self.hot_n = 0

    def feed(self, frame: bytes, index: int) -> list:
        db = dbfs(frame)
        floor = float(np.percentile(self.levels, 20)) if len(self.levels) >= 25 else 0.0
        hot = db > floor + self.rise and db > -50.0
        if not self.active:
            self.levels.append(db)                   # the floor is the music, not the burst
            self.pre.append(frame)
            self.run = self.run + 1 if hot else 0
            if self.run >= 3:
                self.active, self.quiet, self.hot_n = True, 0, 3
                pre = b"".join(self.pre)
                self.seg = bytearray(pre)
                self.start_index = index + len(frame) // 2 - len(pre) // 2
                self.pre.clear()
            return []
        self.seg.extend(frame)
        self.hot_n += hot
        self.quiet = 0 if hot else self.quiet + 1
        if self.quiet < 6 and len(self.seg) < int(3.2 * RATE) * 2:
            return []
        ended, pcm, n = self.quiet >= 6, bytes(self.seg), self.hot_n
        self.reset()                                 # too long = the music itself got louder
        # 8 hot frames (0.32 s), not 12: the owner's "stop" alone is that short
        return [(pcm, self.start_index)] if ended and 8 <= n <= 55 else []


def _norm(word: str) -> str:
    return re.sub(r"[^a-zé]+", "", word.lower())


def find_wake(words: list) -> float | None:
    """End time (s) of the wake phrase if the segment starts with one, else None. The
    name must come within the first three words, after a greeting, or be the very first
    word: since 23 Nov 2026 a bare "ANVE" wakes it too, alone or with the request right
    behind it ("ANVE, what's the weather"), as the owner asked."""
    toks = [(_norm(w), e) for w, _s, e in words]
    toks = [(t, e) for t, e in toks if t]
    for i, (t, e) in enumerate(toks[:3]):
        name = t in NAMES or (t.startswith("anve") and len(t) <= 7)
        if name and (i == 0 or toks[i - 1][0] in GREETING):
            return e
    return None


def find_wake_anywhere(words: list) -> float | None:
    """End time (s) of a greeting followed by the name, wherever it is in the clip.
    For use while the speaker's own music plays: singing keeps the "speech" going, so
    the wake phrase never falls at the start of a segment and find_wake cannot see it."""
    toks = [(_norm(w), e) for w, _s, e in words]
    toks = [(t, e) for t, e in toks if t]
    for i in range(1, len(toks)):
        t, e = toks[i]
        if (t in NAMES or (t.startswith("anve") and len(t) <= 7)) and toks[i - 1][0] in GREETING:
            return e
    return None


def is_barge(words: list) -> bool:
    """'stop', 'cancel' ... as the platform's box-side spotter judges it."""
    text = " ".join(_norm(w) for w, _s, _e in words).strip()
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"^(hey |hi |ok |okay )?(anve )?", "", text)
    return text in BARGE or any(text.startswith(b + " ") for b in ("stop", "cancel"))


def has_stop_word(words: list) -> bool:
    """Looser than is_barge, for use WHILE the device itself is talking. The person's
    "stop" reaches Whisper mixed with what is left of the device's own voice and came
    out as "You can hit me stop here" in testing, which is_barge rejects. Here any stop
    word in a short segment counts."""
    toks = [t for t in (_norm(w) for w, _s, _e in words) if t]
    return 0 < len(toks) <= 12 and any(t in STOP_WORDS for t in toks)


def stop_in(toks: list) -> str:
    """The stop order in these few words, said right after "Hey ANVE" while music plays; "" if none."""
    if (_NOT_NOW | _OTHER_THING) & set(toks) or len(toks) > 14:
        return ""
    rest = toks
    while rest and (rest[0] in GREETING or rest[0] in NAMES or rest[0].startswith("anv")):
        rest = rest[1:]
    while rest and rest[-1] in _NAME_READ:                 # "gaana band karo, Anvi"
        rest = rest[:-1]
    hit = [t for t in toks if t in STOP_WORDS or t in ("stopped", "stopping", "stops")]
    if hit and (hit[0].startswith(("stop", "pause")) or set(rest) <= _STOP_TALK | _ALONE):
        return hit[0]
    if _START.search(" ".join(rest)) and not _ANEW & set(rest):
        return "stop, read as start"
    m = _STOP_HINDI.search(" ".join(rest)) if len(rest) <= 5 and set(rest) <= _STOP_TALK else None
    return m.group(0) if m else ""


# The one order a meeting's recording takes without the cloud, as this model writes it. What the hint holds it likes to
# hear, so "recording band mat karo" (don't) stands there as well.
RECORD_HINT = "Hey ANVE, stop recording. Recording band karo. Recording band mat karo"
_RECORDING = re.compile(r"\b(re?c+or?d\w*|ric?k?o?r?d\w*|rikar?d\w*|meeting\w*|miting\w*)\b")
# ("rok do" is written "rock though", "rogue though", "rope dough")
_NO_MORE = re.compile(r"\b(stop\w*|band|bandh|bun?d|k?h?att?h?[aou]+m|khatm|finish\w*|end|ruk\w*|rok\w*|close|ro[bcgkp]\w* ?(do|though|dough)|robedo)\b")
_NOT_ENDED = re.compile(r"m[aeiu]t+\b|\bmaka|\bdo ?n'?t\b|\b(not|never|nahi|nehi|until|tak|after|baad|minute\w*|kab\w*|when|start\w*|shuru|why|kyun|did|music|gaana?|song|timer|alarm)\b")
_ONLY_STOP = {"stop", "ruko", "bas", "band", "karo", "karna", "kar", "do", "please", "now", "ab", "it", "ok", "okay", "khatam"}


def ends_recording(heard: list) -> bool:
    """"Stop recording", "recording band karo" in what was read of a few seconds after "Hey ANVE" in a meeting (a list of words for
    each stretch); or nothing but "stop". A "don't" anywhere, and it goes on: a recording that goes on too long hurts nobody."""
    if any(_NOT_ENDED.search(" ".join(toks)) for toks in heard):
        return False
    for toks in heard:
        said = " ".join(toks)
        if _RECORDING.search(said) and _NO_MORE.search(said):
            return True
    first = heard[0] if heard else []
    at = next((i for i, t in enumerate(first) if t in ("stop", "ruko", "bas", "band", "khatam")), -1)
    # ("Hey ANVE" in front of it is often misread: "here and we stop")
    return at >= 0 and len("".join(first[:at])) <= 10 and len(first) - at <= 4 and set(first[at:]) <= _ONLY_STOP


def stop_after_name(toks: list) -> str:
    """The same when her name is known by its sound, and may be misread in front of the order: "what can we ruko"."""
    stop, other = stop_in(toks), (_NOT_NOW | _OTHER_THING) & set(toks)
    for i in range(1, len(toks)):
        if stop or other or len("".join(toks[:i])) > 9:
            break
        stop = stop_in(toks[i:])
    return stop


#: What people say to get a word in while she speaks, as this model writes it.
_WAIT = re.compile(r"\b(ruk(o+|na|iye|iya|ie)?|ruk ?ja\w*|rook(o|na|iye)|e?k min(ute?|at|it)?|ek sec(ond)?|ek baat|meri baat|suno+|suniye|sun ?na|"
                   r"wait|hold on|hang on|one (minute|second|sec)|listen|stop|bas( ?karo?)?|chup)\b")


def asks_her_to_wait(toks: list) -> str:
    """"Ruko", "ek minute, suno", "wait": said by somebody who isn't the one she is talking with, that stops her too
    (the owner's rule, 27 Dec 2026). Only a short sentence: in a longer one among themselves it is for somebody else."""
    m = _WAIT.search(" ".join(toks)) if 0 < len(toks) <= 5 else None
    return m.group(0) if m else ""


# "Hey ANVE" as this model writes it when it is said over a song: "And we", "What can we stop?", "It's an with
# what I say is ganico skip" (the owner's box, 26 Dec 2026). Only believed while somebody near is known to speak
# over the music (cutin.py), and only at the beginning.
_NAME_LIKE = re.compile(r"^.{0,9}?(an[dn]?[wvb][eiay]|en[dn]?[wv][eiy]|a[mn]y?way|(hey){2,})")


_ORDER_LIKE = re.compile(r"skip|next|stop|volume|loud|gan[aeiu]|song|music|agla|agli|pause|play|karo|laga|baja|band|ruko|aage|peech")


# Her name as this model writes it at the end of a sentence: "gaana band kar do, Anvi" came out as "its a granabangar
# though envy", and "stop the music, Hey ANVE" as "and we start the music and we envy" (the owner, 26 and 27 Dec 2026).
_NAME_READ = {"envy", "envi", "anvi", "anvy", "anvie", "envie", "unvi", "unvy"} | NAMES


def name_like(toks: list) -> bool:
    """Her name, or nearly, at the beginning of a few words, or of an order about the music. "And we should finish
    the deck today" is neither."""
    return bool(_NAME_LIKE.match("".join(toks[:5]))) and (len(toks) <= 4 or bool(_ORDER_LIKE.search("".join(toks[1:]))))


class Enrolled:
    """The owner's own "Hey ANVE", matched by sound instead of by spelling.

    Why: on the right charger, in a quiet room, the recogniser wrote the owner's phrase as
    "Hey ANVE" 3 times in 12 (23 Nov 2026); the rest came out as "Hey AVE", "Here we go.",
    "Hey Andy!", "Yeah, I'm good." A made-up name has no spelling Whisper knows, and a
    bigger model (base.en) was slower and no better. So the phrase is also compared with
    recordings of the owner saying it (tools/wake_enroll.py makes the file): the Whisper
    encoder turns a clip into one vector per 20 ms, and dynamic time warping measures how
    far the new clip is from each recording (mean cosine distance along the best path;
    the score is the mean of the 3 nearest recordings).

    Measured on the Pi, each of those 12 clips against the other 11: 0.07 to 0.15, ten of
    them under 0.122. Against 158 clips that were not the phrase (six minutes of talk in
    the same room, the owner reading aloud, the day before's questions): 0.125 and up,
    and the two nearest (0.125, 0.142) may well have been the phrase said in passing.
    So the limit is 0.122: 10 of 12 by sound, 11 of 12 together with the text rules,
    none of the 158. The margin is thin; the journal prints the two scores with every
    wake made this way, so the limit can be moved on evidence. Two tests:
      whole   the clip IS the phrase                         (bare "Hey ANVE")
      prefix  the clip STARTS with the phrase and goes on    ("Hey ANVE, what's the ...")
    The prefix test is the looser kind of match, so its limit is tighter.

    It only ever adds a wake; everything the text rules accept still counts. It knows one
    voice: other people are heard by the text rules alone, as before."""

    def __init__(self, path, whole: float = 0.122, prefix: float = 0.110):
        self.whole, self.prefix = whole, prefix
        try:
            with np.load(path) as z:
                self.templates = [z[k] for k in z.files]
        except (OSError, ValueError):
            self.templates = []

    @staticmethod
    def _dtw(t: np.ndarray, q: np.ndarray) -> tuple[float, float, int]:
        """(whole, prefix, frames of q the prefix match used) for template t, query q."""
        d = (1.0 - t @ q.T).tolist()
        n, k = len(d), len(d[0])
        inf = float("inf")
        prev = [0.0] + [inf] * k
        for i in range(n):
            cur, di, left = [inf] * (k + 1), d[i], inf
            for j in range(1, k + 1):
                a, b = prev[j], prev[j - 1]
                m = a if a < b else b
                if left < m:
                    m = left
                left = cur[j] = di[j - 1] + m
            prev = cur
        whole, best, at = prev[k] / (n + k), inf, k
        for j in range(max(1, int(n * 0.6)), k + 1):
            v = prev[j] / (n + j)
            if v < best:
                best, at = v, j
        return whole, min(best, whole), at

    @staticmethod
    def _inside(t: np.ndarray, q: np.ndarray) -> tuple[float, int]:
        """Template t somewhere INSIDE q (free start and end): (mean cost per step of
        the best path, the frame of q where it ends)."""
        d = (1.0 - t @ q.T).tolist()
        n, k = len(d), len(d[0])
        inf = float("inf")
        pc, pl = [0.0] * (k + 1), [0] * (k + 1)
        for i in range(n):
            di, cc, cl = d[i], [inf] * (k + 1), [0] * (k + 1)
            for j in range(1, k + 1):
                a, b, c = pc[j], pc[j - 1], cc[j - 1]
                if b <= a and b <= c:
                    m, ln = b, pl[j - 1]
                elif a <= c:
                    m, ln = a, pl[j]
                else:
                    m, ln = c, cl[j - 1]
                cc[j], cl[j] = di[j - 1] + m, ln + 1
            pc, pl = cc, cl
        best, at = inf, k
        for j in range(max(1, n // 2), k + 1):
            v = pc[j] / pl[j]
            if v < best:
                best, at = v, j
        return best, at

    def inside(self, e: np.ndarray, limit: float) -> dict:
        """The phrase anywhere in a 3 s window of the speaker's own music. The scale is
        not the one `match` uses: here the owner's phrase over a song scored 0.22 to
        0.44 and windows without it 0.37 and up (64 windows, 23 Nov 2026), so this
        catches about half and is the second net under Burst, not the first."""
        if len(self.templates) < 3 or len(e) < 40:
            return {"hit": False, "whole": 9.0, "prefix": 9.0, "end_s": 0.0}
        r = sorted(self._inside(t[6:], e) for t in self.templates)[:3]   # less lead-in
        s = float(np.mean([x[0] for x in r]))
        return {"hit": s <= limit, "whole": s, "prefix": s,
                "end_s": float(np.median([x[1] for x in r])) * 0.02}

    def match(self, e: np.ndarray, whole_limit: float | None = None) -> dict:
        """{'hit', 'whole', 'prefix', 'end_s'} for one clip's encoder vectors.
        `whole_limit`: use this limit for the whole-clip test and skip the prefix test
        (a burst cut out of music, see Burst: the clip is the phrase or it is nothing)."""
        if len(self.templates) < 3 or len(e) < 20:
            return {"hit": False, "whole": 9.0, "prefix": 9.0, "end_s": 0.0}
        r = [self._dtw(t, e) for t in self.templates]
        whole = float(np.mean(sorted(x[0] for x in r)[:3]))
        near = sorted(r, key=lambda x: x[1])[:3]
        prefix = float(np.mean([x[1] for x in near]))
        if whole_limit is not None:
            # (Tried 23 Nov 2026 and taken out again: also accepting a burst that only
            # STARTS with the phrase, for "ANVE stop" in one breath. 0 of 8 over a song.)
            return {"hit": whole <= whole_limit, "whole": whole, "prefix": prefix,
                    "end_s": len(e) * 0.02}
        if whole <= self.whole:
            return {"hit": True, "whole": whole, "prefix": prefix, "end_s": len(e) * 0.02}
        return {"hit": prefix <= self.prefix, "whole": whole, "prefix": prefix,
                "end_s": float(np.median([x[2] for x in near])) * 0.02}


class Head:
    """The trained wake model: a small convolution net over the same encoder vectors
    (`Spotter.embed`), made on the owner's laptop on 23 Nov 2026 from the phrase in 28
    synthetic voices (Kokoro, Apache-2.0), audiobook speech (LibriSpeech, CC BY 4.0) and
    the owner's own recordings. See models/WAKE_MODEL.md for the data, the licences and
    the measured results. score(e) is 0..1: how sure it is that the clip starts with
    "Hey ANVE" / "ANVE". Unlike `Enrolled` it is meant to know other voices too."""

    def __init__(self, path):
        self.session = None
        try:
            import onnxruntime as ort
            o = ort.SessionOptions()
            o.intra_op_num_threads = 1
            self.session = ort.InferenceSession(str(path), o, providers=["CPUExecutionProvider"])
        except Exception:                                    # noqa: BLE001  (no file, no runtime)
            pass

    def score(self, e: np.ndarray) -> float:
        if self.session is None or len(e) < 20:
            return 0.0
        z = float(self.session.run(None, {"x": e[None, :150].astype(np.float32)})[0].reshape(-1)[0])
        return 1.0 / (1.0 + float(np.exp(-z)))


class SentenceHead(Head):
    """The same kind of net over a whole sentence, with two answers (models/WAKE_MODEL.md, "wake_sentence.onnx")."""

    def both(self, e: np.ndarray) -> tuple[float, float]:
        """How sure it is that her name is anywhere in it, and that it tells the music to stop ("gaana band kar do")."""
        if self.session is None or len(e) < 20:
            return 0.0, 0.0
        z = self.session.run(None, {"x": e[None, :150].astype(np.float32)})[0].reshape(-1)[:2]
        name, stop = 1.0 / (1.0 + np.exp(-z.astype(float)))
        return float(name), float(stop)


class Spotter:
    """The Whisper model and the wake / stop decision for one segment."""

    def __init__(self, model: str = "tiny.en", threads: int = 2, hotwords: str = "Hey ANVE",
                 max_decode_s: float = 3.0, window_s: float = 10.0, tokens: int = 24,
                 enrolled: "Enrolled | None" = None, stop: "Enrolled | None" = None):
        self.enrolled = enrolled
        # the trained wake model and what it may do (set by main from the config):
        # head_live False = "shadow": its score is only reported, it wakes nothing
        self.head, self.head_limit, self.head_live = None, 0.9, False
        # ...and over the speaker's own music, once somebody near is known to speak: a net that has learnt her name
        # with a song underneath, as the listener hands it over (models/WAKE_MODEL.md). Sure at once at over_limit;
        # over_twice is enough when an earlier piece of the same sentence came to it too (main._over_music).
        self.over_head, self.over_limit, self.over_twice = None, 0.97, 0.85
        self.over_sentence = None                      # ...and a whole sentence (SentenceHead)
        # the owner's recorded "stop": stops the music at once, without a wake and
        # without the cloud (tools/wake_enroll.py --stop). None or empty = off. The
        # owner says "ANVE ... stop" with a pause, so the two words arrive as two clips
        # and it is the "stop" that is matched (23 Nov 2026: 6 recordings, each against
        # the others 0.06 to 0.13; 142 other clips, wake phrases included, 0.20 and up).
        self.stop = stop
        self.model_name, self.threads, self.hotwords = model, threads, hotwords
        # How much text one decode may produce. Fewer is NOT faster: measured 19 Nov on
        # the owner's clips with nothing else running, 24 tokens took a median of 1.4 s,
        # 12 took 2.4 s and 8 took 3.2 s, because a cut-off answer makes Whisper go over
        # the same audio again.
        self.tokens = tokens
        self.max_n = int(max_decode_s * RATE)
        self.window_frames = int(window_s * 100)       # mel frames, 10 ms each
        self._model = None
        self._lock = threading.Lock()

    def load(self):
        with self._lock:
            if self._model is None:
                import faster_whisper.transcribe as fwt
                from faster_whisper import WhisperModel
                # Whisper pads every clip to 30 s before encoding, and on this Pi the
                # encoder then costs about 0.77 s. A shorter pad is much faster (10 s:
                # 0.13 s) but the model was trained on 30 s and hears the name less
                # often: on the owner's recorded wake phrases, 10 of 16 clips were
                # recognised at 30 s, 6 at 10 s and 2 at 6 s. So the main decode keeps
                # 30 s, and only the second "is it another name" decode uses the short
                # window. `fwt._anve_frames` selects the pad length for the next decode.
                if not hasattr(fwt, "_anve_frames"):
                    orig = fwt.pad_or_trim
                    fwt._anve_frames = 3000
                    fwt.pad_or_trim = lambda arr, length=None, **kw: orig(
                        arr, length or fwt._anve_frames, **kw)
                self._fwt = fwt
                self._model = WhisperModel(self.model_name, device="cpu",
                                           compute_type="int8", cpu_threads=self.threads)
        return self._model

    def words(self, pcm16: bytes, *, hotwords: str | None,
              short: bool = False, no_repeat: int = 0) -> tuple[list, float]:
        """([(word, start_s, end_s)], confidence 0..1) for the start of one segment.
        `short` pads to `window_s` instead of 30 s: faster, less accurate.
        `no_repeat`: forbid repeating any run of this many tokens (0 = allow)."""
        audio = np.frombuffer(pcm16, dtype=np.int16).astype(np.float32)[:self.max_n] / 32768.0
        if audio.size < 4000:
            return [], 0.0
        m = self.load()
        with self._lock:
            self._fwt._anve_frames = self.window_frames if short else 3000
            segs, _ = m.transcribe(audio, language="en", beam_size=1, word_timestamps=True,
                                   hotwords=hotwords or None, temperature=0.0,
                                   max_new_tokens=self.tokens, condition_on_previous_text=False,
                                   vad_filter=False, without_timestamps=False,
                                   **({"no_repeat_ngram_size": no_repeat} if no_repeat else {}))
            segs = list(segs)
        words = [(w.word.strip(), float(w.start), float(w.end))
                 for s in segs for w in (s.words or [])]
        conf = float(np.exp(np.mean([s.avg_logprob for s in segs]))) if segs else 0.0
        return words, conf

    # "Gaana band kar do" can only mean the song that plays: this sure, and it needs no name. With her name it needs less.
    # (Her name later in a sentence doesn't act by itself: real singers sound like it too often, models/WAKE_MODEL.md.)
    QUIT, QUIT_NAMED = 0.95, 0.5

    def sentence(self, pcm16: bytes) -> tuple[float, float]:
        """Of a whole sentence that comes from the listener (cutin.py): her name, and a stop order for the music, by
        their sound (0.1 to 0.2 s). Its last 3 s: "main keh raha hoon gaana band kar do, Anvi"."""
        net = self.over_sentence
        if net is None or net.session is None or len(pcm16) < 22400:
            return 0.0, 0.0
        return net.both(self.embed(pcm16[-self.max_n * 2:]))

    def stop_in_sentence(self, pcm16: bytes, named: bool) -> str:
        """After her name was known: does this sentence tell the music to stop? By its sound, or else by its words."""
        if self.sentence(pcm16)[1] >= (self.QUIT_NAMED if named else self.QUIT):
            return "gaana band karo, by its sound"
        return self.says_stop(pcm16, named)

    def says_stop(self, pcm16: bytes, named: bool = False) -> str:
        """The stop word heard in the LAST 3 s of this sound ('' if none; `named`: her name is in it too): what the
        speaker listens for by itself right after it was woken over its own music, when
        the music is turned down and muffled and a short order is readable again."""
        tail = pcm16[-self.max_n * 2:]
        words, _ = self.words(tail, hotwords=STOP_HINT, no_repeat=3)
        return (stop_after_name if named else stop_in)([t for t in (_norm(w) for w, _s, _e in words) if t])

    def ends_recording(self, pcm16: bytes) -> str:
        """Is this, said after the wake word in a meeting, the order to stop recording? What was read, or "". All of the sound is
        looked through, 3 s at a time: the order comes in the same breath as her name, or after the tick."""
        step, heard = self.max_n, []                        # 1.5 s, in bytes: half of what the model reads at once
        for at in range(0, max(1, len(pcm16) - step), step):
            part = pcm16[at:at + self.max_n * 2]
            if np.abs(np.frombuffer(part, np.int16).astype(np.float32)).mean() < 20:
                continue                                    # nobody speaks there
            heard.append([t for t in (_norm(w) for w, _s, _e in self.words(part, hotwords=RECORD_HINT, no_repeat=3)[0]) if t])
        return " | ".join(" ".join(toks) for toks in heard) if ends_recording(heard) else ""

    def named_over_music(self, pcm16: bytes) -> dict:
        """The quick look while they are still speaking (0.1 to 0.2 s): her name, by its sound alone."""
        t0 = time.monotonic()
        head = self.over_head if self.over_head is not None and self.over_head.session is not None else self.head
        able = head is not None and head.session is not None and len(pcm16) >= 22400
        sure = head.score(self.embed(pcm16)) if able else 0.0
        return {"wake": sure >= self.over_limit, "end_s": 0.0, "how": "voice", "stop": "", "text": "", "score": round(sure, 3),
                "model": round(sure, 3), "ms": int((time.monotonic() - t0) * 1000)}

    def over_music(self, pcm16: bytes) -> dict:
        """Somebody near has spoken over the speaker's own music: is it for ANVE? The sound comes from the listener
        (cutin.py), without the music. {"stop": the stop order after her name, or "", "wake", "end_s": where her name
        ends, "how", "text", "score", "model": how much it sounds like her name, "ms"}. An order without her name is
        for somebody else in the room."""
        t0 = time.monotonic()
        d = self.named_over_music(pcm16)
        model = d["model"]
        name, quit_ = self.sentence(pcm16)
        d.update(name=round(name, 3), quit=round(quit_, 3))
        named = max(name, model)
        if quit_ >= self.QUIT or (quit_ >= self.QUIT_NAMED and named >= 0.5):
            return {**d, "wake": named >= 0.5, "stop": "gaana band karo, by its sound", "ms": int((time.monotonic() - t0) * 1000)}
        if d["wake"]:                                              # the cloud hears the sentence: it needn't be written out here
            return {**d, "ms": int((time.monotonic() - t0) * 1000)}
        words, conf = self.words(pcm16, hotwords=STOP_HINT, no_repeat=3)
        toks = [t for t in (_norm(w) for w, _s, _e in words) if t]
        end, how = find_wake(words) or find_wake_anywhere(words), "words"
        stop = stop_in(toks) if end is not None else stop_after_name(toks)
        if end is None and model >= (0.3 if stop else self.over_limit):          # the two together say enough
            end, how = 0.0, "voice"
        # "And we make a total saggy": the owner's "Hey ANVE, thoda sa aage...", 0.85 like her name (27 Dec 2026)
        # What only reads like it has to sound a little like it, too: "anyway, let's go" doesn't.
        if end is None and (name_like(toks) and model >= 0.2 or _NAME_READ & set(toks) or (model >= 0.5 and _NAME_LIKE.match("".join(toks[:5])))):
            end, how = 0.0, "nearly"                         # where it ends isn't known: all of it goes to the cloud
        return {"wake": end is not None, "end_s": end or 0.0, "how": how, "stop": stop if end is not None else "",
                "text": " ".join(toks), "score": round(conf, 3), "model": model, "name": d["name"], "quit": d["quit"],
                "ms": int((time.monotonic() - t0) * 1000)}

    def over_her(self, pcm16: bytes) -> dict:
        """Somebody has spoken over ANVE's own voice, and not the one she is talking with: do they call her, or say
        "ruko"? The sound comes from the listener (cutin.py), without her voice. {"wake", "stop", "text", "ms", "model"}."""
        t0 = time.monotonic()
        d = self.named_over_music(pcm16)
        if d["wake"]:
            return {"wake": True, "stop": "", "text": d.get("text", ""), "model": d["model"], "ms": int((time.monotonic() - t0) * 1000)}
        words, _conf = self.words(pcm16, hotwords=WAIT_HINT, no_repeat=3)
        toks = [t for t in (_norm(w) for w, _s, _e in words) if t]
        return {"wake": (find_wake(words) or find_wake_anywhere(words)) is not None, "stop": asks_her_to_wait(toks), "text": " ".join(toks),
                "model": d["model"], "ms": int((time.monotonic() - t0) * 1000)}

    def embed(self, pcm16: bytes) -> np.ndarray:
        """One unit vector per 20 ms of the first 3 s of a clip, from the Whisper encoder.
        The clip is padded to 5 s only: 62 ms on the Pi against 855 ms for the usual 30 s,
        and the clips told apart just as well (measured 23 Nov 2026)."""
        audio = np.frombuffer(pcm16, dtype=np.int16).astype(np.float32)[:self.max_n] / 32768.0
        m = self.load()
        with self._lock:
            f = m.feature_extractor(audio)[:, :500]
            f = np.pad(f, ((0, 0), (0, 500 - f.shape[1])))
            e = np.array(m.encode(f))[0][:max(8, int(np.ceil(audio.size / 320)))]
        return e / (np.linalg.norm(e, axis=1, keepdims=True) + 1e-9)

    def detect_burst(self, pcm16: bytes, limit: float) -> dict:
        """The same answer as detect(), for a burst cut out of the speaker's own music:
        matched against the owner's recordings only (about 0.2 s; no text is decoded,
        the recogniser writes such a clip as "Yeah, me." or "Hey A")."""
        t0 = time.monotonic()
        e = self.embed(pcm16) if len(pcm16) >= 22400 else None
        m = self.enrolled.match(e, whole_limit=limit) \
            if e is not None and self.enrolled and self.enrolled.templates else None
        s = self.stop.match(e, whole_limit=limit) \
            if e is not None and self.stop and self.stop.templates else None
        return self._by_sound(m, s, t0)

    @staticmethod
    def _by_sound(m: dict | None, s: dict | None, t0: float) -> dict:
        """One answer from the two matches: "ANVE stop" wins when it is the nearer one
        (it begins with the name, so a wake match alone would swallow it)."""
        stop = bool(s and s["hit"] and not (m and m["hit"] and m["whole"] < s["whole"]))
        hit = bool(m and m["hit"]) and not stop
        return {"wake": hit, "end_s": m["end_s"] if hit else 0.0, "barge": False,
                "stop_word": False, "match": m, "stop_match": s, "stop_music": stop,
                "text": "", "score": 0.0, "vetoed": False,
                "ms": int((time.monotonic() - t0) * 1000)}

    def detect_window(self, pcm16: bytes, limit: float) -> dict:
        """The same answer for a 3 s window of the speaker's own music, by sound only.
        It replaces the text decode of such windows: in the test over a song the
        recogniser wrote the owner's ten phrases as "Yeah, me." and "Hey A", none right."""
        t0 = time.monotonic()
        e = self.embed(pcm16)
        m = self.enrolled.inside(e, limit) if self.enrolled and self.enrolled.templates else None
        # "stop" is NOT looked for in these windows: a 0.4 s word matches a song too
        # easily on this scale (it paused the music by itself at 0.234, 23 Nov 2026)
        return self._by_sound(m, None, t0)

    def detect(self, pcm16: bytes, anywhere: bool = False) -> dict:
        """{'wake', 'end_s', 'barge', 'stop_word', 'text', 'score', 'vetoed', 'ms'}.
        `anywhere` looks for the wake phrase in the whole clip, not only at its start."""
        t0 = time.monotonic()
        # Over music the recogniser often gets stuck writing "Hey, hey, hey, hey ..." until
        # its token limit. That took 2.5 to 4 s per window on the Pi (22 Nov 2026), longer
        # than the 2 s between windows, so whole stretches of sound were never looked at.
        # Forbidding a repeated run of 3 tokens ends the loop at once. On 144 test mixes the
        # wake decisions were identical with and without it; the slowest tenth of decodes
        # took half as long. Used for the music windows only: the segment path is unchanged.
        words, conf = self.words(pcm16, hotwords=self.hotwords, no_repeat=3 if anywhere else 0)
        end = find_wake_anywhere(words) if anywhere else find_wake(words)
        vetoed = False
        if end is not None and not anywhere:
            toks = [_norm(w) for w, _s, _e in self.words(pcm16, hotwords=None, short=True)[0]]
            toks = [t for t in toks if t]
            vetoed = any(i > 0 and toks[i - 1] in GREETING and t in VETO
                         for i, t in enumerate(toks[:3]))
            if vetoed:
                end = None
        # the owner's own phrase, by sound (see Enrolled). Not over music, where the clip
        # is 3 s of song with the phrase somewhere in it, and not for a plain "stop".
        match, stop_match, stop_music, model = None, None, False, None
        if not anywhere and self.head and self.head.session is not None and len(pcm16) >= 22400:
            model = self.head.score(self.embed(pcm16))
            if self.head_live and end is None and model >= self.head_limit and not is_barge(words):
                # the clip may go on after the phrase: the text's end if it has one, else all of it
                end, vetoed = min(len(pcm16) / 32000, self.max_n / RATE), False
        if end is None and not anywhere and self.enrolled and self.enrolled.templates \
                and len(pcm16) >= 22400:
            e = self.embed(pcm16)
            match = self.enrolled.match(e)
            stop_match = self.stop.match(e) if self.stop and self.stop.templates else None
            if stop_match and stop_match["hit"] and stop_match["whole"] <= match["whole"]:
                stop_music = True                    # "ANVE stop", not a wake
            elif match["hit"]:
                end, vetoed = match["end_s"], False
        return {"wake": end is not None, "end_s": end or 0.0, "barge": is_barge(words),
                "stop_word": has_stop_word(words), "match": match,
                "stop_match": stop_match, "stop_music": stop_music, "model": model,
                "text": " ".join(w for w, _s, _e in words), "score": round(conf, 3),
                "vetoed": vetoed, "ms": int((time.monotonic() - t0) * 1000)}
