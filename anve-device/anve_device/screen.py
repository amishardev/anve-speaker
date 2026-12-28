"""The speaker's side of its screen, if it has one (a separate program; the ANVE Box team's anve_screen).

The speaker tells that program what it is doing, the same way it tells LUMINA, the light: small UDP
messages to this machine, that are simply lost when nobody listens. Nothing here waits or fails.

    state   everything at once, at each change and every second: the look (main.Device.look), whether a
            talk is on, muted, what plays, a meeting, the volume, a long job, her language
    wake    her name was heard, or the screen was tapped
    level   how loud it is: the microphone, or her own voice
    hearing         the words so far of a request that is still being spoken
    heard, said     words, as they come; "in": how many seconds until hers are heard
    stop, turn      she was stopped; her answer is complete
    tools, about, move      what the cloud says she is doing, why it opened a talk, what she shows
    picture one she made for them: where the screen fetches it, its title, width and height

It answers each state with whether somebody can see her ("here"): then this box tells the cloud that it
has a screen (boxvoice.py), and she may use it. And with what she was doing there before somebody turned
to her ("doing": having tea, say), so that she knows it herself when she is asked.

`Both` lets the light and the screen be told in one go, where the speaker's code speaks of `ring`.
"""
from __future__ import annotations

import json
import logging
import socket
import threading
import time
from pathlib import Path

log = logging.getLogger("anve.screen")
STARTING_S = 45.0
SESSION = Path("/run/anve-screen/session")   # there while the screen's own session runs, instead of a desktop
PASSED_ON = {"heard": "transcript.in", "said": "transcript.out", "stop": "stop_audio", "turn": "turn.done"}


def session() -> bool:
    """Is Anve's own session on, in place of a desktop? Then its browser is the screen's: nobody else starts one."""
    return SESSION.exists()


class Screen:
    def __init__(self, dev, port: int = 8745, every: float = 1.0):
        self.dev, self.addr = dev, ("127.0.0.1", port)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setblocking(False)
        self._born = time.monotonic()
        self._seen_at = 0.0                       # when a page last showed her
        self._meeting_at: float | None = None
        self._last: dict | None = None
        self._level_at = 0.0
        self.language, self.making, self.doing = "", "", ""
        self._stop = threading.Event()
        threading.Thread(target=self._beat, args=(every,), name="anve-screen", daemon=True).start()

    @property
    def on(self) -> bool:
        """Can somebody see her right now?"""
        return time.monotonic() - self._seen_at < 5.0

    # ---------- what is said ----------

    def tell(self, kind: str, **more):
        try:
            self.sock.sendto(json.dumps({"t": kind, **more}, ensure_ascii=False).encode(), self.addr)
        except OSError:
            pass                                  # nobody listens, or the line is full: the next one says it

    def status(self) -> dict:
        d, now = self.dev, time.monotonic()
        meeting = getattr(d, "meeting", None)
        if not meeting:
            self._meeting_at = None
        elif self._meeting_at is None:
            self._meeting_at = now
        s = d.srv.get("s", "idle")
        return {
            "look": getattr(d, "_look", "idle"), "talk": bool(d.srv.get("cloud")) or bool(d.ptt),
            "held": bool(d.cut and d.cut.get("held")), "muted": bool(d.muted or s == "muted"), "online": bool(d.link),
            "halted": bool(d.client.halted), "mic": bool(d.mic_ok), "speaker": bool(d.speaker_ok),
            "starting": now - self._born < STARTING_S, "busy": bool(d.tool_pending or d.thinking),
            "job": bool(getattr(d, "job_running", False)), "making": self.making,
            "meeting": None if self._meeting_at is None else int(now - self._meeting_at), "media": self._media(),
            "volume": round(float(d.cfg["audio"]["speaker_volume"]) * 100), "language": self.language,
        }

    def _media(self) -> dict | None:
        media = self.dev.media
        playing = media.now() if media else None
        if not playing:
            return None
        told = media.tube.told() if media.tube and playing.get("source") == "youtube" else None
        return {"source": playing.get("source"), "title": (told or playing).get("title") or "", "by": (told or {}).get("by") or "",
                "paused": bool(playing.get("paused"))}

    # ---------- the calls the light gets too (see lights.py) ----------

    def set(self, look: str = "", cloud: bool = False):
        self._report()

    def level(self, v: float):
        now = time.monotonic()
        if now - self._level_at >= 0.08 and self.on:
            self._level_at = now
            self.tell("level", v=round(float(v), 2))

    def flash(self, rgb=(255, 255, 255), seconds: float = 0.15):
        if tuple(rgb) == (255, 255, 255):
            self.tell("wake")

    def close(self):
        self._stop.set()
        self.sock.close()

    # ---------- what comes from the cloud ----------

    def on_server(self, m: dict):
        """Every event of a talk passes by here (main.Device.on_json); what the screen can use goes on to it."""
        kind = m.get("type")
        if kind == "transcript.in" and not m.get("typed"):
            self.tell("heard", text=str(m.get("text") or ""))
        elif kind == "hearing":
            self.tell("hearing", text=str(m.get("text") or ""))
        elif kind == "transcript.out":
            self.tell("said", text=str(m.get("text") or ""), **{"in": round(max(0.0, self.dev.playback.remaining()), 2)})
        elif kind == "stop_audio":
            self.tell("stop")
        elif kind == "turn.done":
            self.tell("turn")
        elif kind == "tool.call" and isinstance(m.get("tools"), list):
            self.tell("tools", names=[str(name)[:60] for name in m["tools"][:8]])
        elif kind == "job":
            self.making = str(m.get("what") or "")[:20] if m.get("running") is True else ""
        elif kind == "about":
            self.tell("about", what=str(m.get("what") or "")[:20])
        elif kind == "move":
            self.tell("move", move=str(m.get("move") or "")[:20])
        elif kind == "picture" and str(m.get("url") or "").startswith("https://"):
            self.tell("picture", url=str(m["url"])[:400], title=str(m.get("title") or "")[:90], w=m.get("width"), h=m.get("height"))
        elif kind == "language":
            self.language = str(m.get("language") or "")[:12]

    # ---------- inside ----------

    def _report(self, force: bool = False):
        try:
            st = self.status()
        except Exception:                         # noqa: BLE001  (never let the screen hurt the speaker)
            log.exception("could not read the speaker's state for the screen")
            return
        if force or st != self._last:
            self._last = st
            self.tell("state", **st)

    def _beat(self, every: float):
        while not self._stop.wait(every):
            self._report(force=True)
            try:
                while True:
                    here = json.loads(self.sock.recv(2000))
                    if isinstance(here, dict) and here.get("t") == "here" and here.get("page") is True:
                        self._seen_at = time.monotonic()
                        self.doing = str(here.get("doing") or "")[:20]
            except (OSError, ValueError):
                pass


class Both:
    """The light and the screen, told as one."""

    def __init__(self, *each):
        self.each = [one for one in each if one]

    def set(self, *a, **k):
        for one in self.each:
            one.set(*a, **k)

    def level(self, v: float):
        for one in self.each:
            one.level(v)

    def flash(self, *a, **k):
        for one in self.each:
            one.flash(*a, **k)

    def close(self):
        for one in self.each:
            one.close()
