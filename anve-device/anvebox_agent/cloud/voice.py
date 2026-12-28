"""Talking out loud through the box (box voice: part C of
docs/box-cloud-agreement.md, decision D39).

One talk is one WebSocket to the cloud, opened when the person starts talking
to the box (after its wake word, say) and closed when the conversation is over.
The box proves which box it is with its own key, as on the box link, and the
cloud answers as ANVE for the box's owner: the same AI, tools and saved chats
as talking out loud in the web app.

    talk = VoiceTalk(cloud_url, identity, on_sound=play, on_event=show)
    task = asyncio.create_task(talk.run())   # ends with the cloud's "ended" message
    await talk.ready.wait()                  # ANVE is listening
    await talk.send_sound(piece)             # the microphone, as it's recorded
    ...
    await talk.end()                         # hang up; run() then returns "ended"

Sound both ways is raw PCM: mono, 16-bit, little-endian. 16 kHz goes from the
box, 24 kHz comes back. Send the microphone as it is recorded, in pieces of
20 ms to 1 s: the cloud doesn't pass on sound that runs more than 2 s ahead of
the clock.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
from typing import Any, Callable

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidURI

from ..identity import Identity
from . import netlog
from .dial import dial

log = logging.getLogger("anvebox.voice")

PROTOCOL = 1
IN_RATE = 16_000  # the box's microphone, as the cloud takes it
OUT_RATE = 24_000  # ANVE's voice, as the cloud sends it
PIECE_MAX = 32_000  # bytes of sound in one message: one second at 16 kHz
REFUSED = (4400, 4401)  # the cloud turned the box away (the reason says why)
PING_S = 5.0  # how often the box asks whether the line is still there...
PONG_S = 8.0  # ...and how long it waits for the answer
DEAD_S = 4.0  # the system gives the line up sooner, when nothing the box sent is acknowledged for so long (D266)
LOOK_S = 5.0  # how often an open line is measured, when somebody listens (netlog.py)
DROPPED = "The internet connection dropped. Please say Hey ANVE again."  # the box says this out loud


def voice_url(cloud_url: str) -> str:
    """https://cloud.example -> wss://cloud.example/box/v1/voice"""
    base = cloud_url.strip().rstrip("/")
    if base.startswith("https://"):
        base = "wss://" + base[len("https://"):]
    elif base.startswith("http://"):
        base = "ws://" + base[len("http://"):]
    return base + "/box/v1/voice"


def _ended(reason: str, text: str, **extra: Any) -> dict:
    """An "ended" message made by the box itself, shaped like the cloud's."""
    return {"type": "ended", "reason": reason, "text": text, "seconds": 0, "chat": None, **extra}


async def _call(callback: Callable | None, value: Any) -> None:
    if callback is None:
        return
    result = callback(value)
    if inspect.isawaitable(result):
        await result


class VoiceTalk:
    """One talk with ANVE through the box.

    on_sound(bytes): a piece of ANVE's voice, 24 kHz PCM, to play at once.
    on_event(dict): every message from the cloud after the hello: "ready",
    "heard" and "said" (the words of both sides, as they come), "action",
    "rule", "interrupted" (stop playing: the person cut in), "turn", "warning",
    "chat", "cut" (the cloud's answer about a stop of the box's own, D280) and
    finally "ended"."""

    def __init__(
        self,
        cloud_url: str,
        identity: Identity,
        *,
        on_sound: Callable[[bytes], Any] | None = None,
        on_event: Callable[[dict], Any] | None = None,
        open_timeout: float = 15.0,
        notice: str | None = None,
        opening: str | None = None,
        again: str | None = None,
        cut: bool = False,
        pause: bool = False,
        screen: bool = False,
        doing: str = "",
        pictures: bool = False,
    ) -> None:
        """notice: the job the cloud asked this box to tell (notice.show, D101):
        ANVE then says how it ended first, before the person speaks.
        again (D266): this talk takes the place of one whose line has broken.
        "words" when the box sends the person's last, unanswered words once
        more, "listening" when there are none.
        cut (D280): this box decides itself when somebody speaks over ANVE, and
        says so with `tell`. The live AI then never stops her by itself. The
        cloud's `ready` says "cut": 1 when it will listen.
        pause (D315, with cut): it only pauses her and keeps the rest of her
        answer, and the cloud finds out what was said. `ready` says "pause": 1.
        screen (D330): somebody can see her on this box's own screen now.
        doing (D335, with screen): the move of hers that was on it when she was
        called, by the cloud's name for it, so that she knows what she was at.
        pictures (D336, with screen): that screen can show a picture she makes:
        the event `picture` then brings a link to it."""
        self.url = voice_url(cloud_url)
        self.notice = notice
        self.opening = opening  # protocol 2: the token from the cloud's `listen`, so ANVE speaks first
        self.again = again
        self.cut = cut
        self.pause = pause
        self.screen = screen
        self.doing = doing
        self.pictures = pictures
        self.identity = identity
        self.on_sound = on_sound
        self.on_event = on_event
        self.open_timeout = open_timeout
        self.ready = asyncio.Event()  # set once the cloud says ANVE is listening
        self.ended: dict | None = None
        self._ws = None
        self._line = None
        self._sound_at = 0.0  # when the last piece of ANVE's voice came
        self._gap = 0.0  # the longest wait between two pieces of one answer since the last look
        self._looker: asyncio.Task | None = None
        self._why: dict = {}  # how the line ended, for netlog
        self._sent = self._got = 0  # bytes of sound since the last look

    async def run(self) -> dict:
        """The whole talk. Returns the cloud's "ended" message, or one made here
        when the talk couldn't start ("refused", "unreachable", "failed") or
        the connection dropped ("dropped")."""
        steps: dict[str, float] = {"began": time.monotonic()}
        try:
            return await self._run(steps)
        finally:
            now, up = time.monotonic(), steps.get("ready")
            netlog.tell("line_closed", line="voice", was_open=up is not None, up_s=round(now - up, 1) if up else 0.0,
                        took_ms=netlog.ms(now - steps["began"]), why=(self.ended or {}).get("reason") or "cancelled",
                        step=None if up else (list(steps)[-1] if len(steps) > 1 else "dial"), **self._why)

    def _opened(self, steps: dict[str, float]) -> None:
        """The line is open and ANVE is listening: how long each step took, and from now on how the line is doing."""
        steps["ready"] = time.monotonic()
        order = list(steps)
        netlog.tell("line_open", line="voice", took_ms=netlog.ms(steps["ready"] - steps["began"]), again=self.again or "",
                    **{f"{step}_ms": netlog.ms(steps[step] - steps[before]) for before, step in zip(order, order[1:])},
                    **netlog.tcp(self._line))
        if netlog.heard():
            self._looker = asyncio.create_task(self._look())

    async def _look(self) -> None:
        """Every few seconds of an open line: the delay, what was sent again, and the waits in her voice."""
        before = netlog.tcp(self._line).get("resent", 0)
        while self.ended is None and (ws := self._ws) is not None:
            await asyncio.sleep(LOOK_S)
            found = netlog.tcp(self._line)
            resent, before = found.get("resent", before) - before, found.get("resent", before)
            waiting = getattr(getattr(ws, "transport", None), "get_write_buffer_size", lambda: 0)()
            netlog.tell("line_quality", line="voice", **{**found, "resent": resent}, ping_ms=netlog.ms(ws.latency or 0.0),
                        gap_ms=netlog.ms(self._gap), sent_kb=round(self._sent / 1024), got_kb=round(self._got / 1024),
                        waiting_kb=round(waiting / 1024, 1))
            self._gap, self._sent, self._got = 0.0, 0, 0

    async def _run(self, steps: dict[str, float]) -> dict:
        try:
            # The box asks "are you still there?" itself. A Wi-Fi that drops the line without a word (a phone
            # hotspot, a campus sign-in) left a speaker deaf for 2 min 44 s on 22 Dec 2026: it still thought
            # ANVE was speaking, so not even its wake word was heard, until the system gave the line up.
            line = self._line = await dial(self.url, self.open_timeout, DEAD_S)
            steps["dial"] = time.monotonic()
            async with connect(self.url, sock=line, open_timeout=self.open_timeout, ping_interval=PING_S,
                               ping_timeout=PONG_S, close_timeout=1.0, max_size=2**20) as ws:
                self._ws = ws
                steps["secure"] = time.monotonic()  # the locks (TLS) and the cloud's yes to a WebSocket
                first = json.loads(await asyncio.wait_for(ws.recv(), self.open_timeout))
                if not isinstance(first, dict):
                    return self._finish(_ended("failed", "the cloud didn't start with a challenge"))
                if first.get("type") == "ended":  # talking out loud is off on this cloud
                    return self._finish(first)
                nonce = first.get("nonce")
                if first.get("type") != "challenge" or not isinstance(nonce, str):
                    return self._finish(_ended("failed", "the cloud didn't start with a challenge"))
                hello = {
                    "type": "hello",
                    "protocol": PROTOCOL,
                    "device_id": self.identity.device_id,
                    "signature": self.identity.sign_voice_challenge(nonce),
                }
                if self.notice is not None:
                    hello["notice"] = self.notice
                if self.opening is not None:
                    hello["opening"] = self.opening
                if self.again is not None:
                    hello["again"] = self.again
                if self.cut:
                    hello["cut"] = 1
                    if self.pause:
                        hello["pause"] = 1
                if self.screen:
                    hello["screen"] = 1
                    if self.doing:
                        hello["doing"] = self.doing
                    if self.pictures:
                        hello["pictures"] = 1
                await ws.send(json.dumps(hello))
                steps["hello"] = time.monotonic()
                async for message in ws:
                    if isinstance(message, bytes):
                        now = time.monotonic()
                        if self._sound_at and now - self._sound_at > self._gap:
                            self._gap = now - self._sound_at
                        self._sound_at, self._got = now, self._got + len(message)
                        await _call(self.on_sound, message)
                        continue
                    try:
                        event = json.loads(message)
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    if event.get("type") == "ready":
                        log.info("talking to ANVE")
                        self.ready.set()
                        self._opened(steps)
                    elif event.get("type") in ("turn", "interrupted"):
                        self._sound_at = 0.0  # between two answers there is nothing to wait for
                    await _call(self.on_event, event)
                    if event.get("type") == "ended":
                        return self._finish(event)
        except ConnectionClosed as closed:
            code = closed.rcvd.code if closed.rcvd is not None else None
            reason = closed.rcvd.reason if closed.rcvd is not None else ""
            self._why = {"code": code, "said": reason[:120], "error": netlog.how(closed.__cause__) if closed.__cause__ else "",
                         **netlog.tcp(self._line)}
            if code in REFUSED:
                # The cloud says why in plain words (as on the box link): log it, act on the code.
                log.warning("the cloud refused the voice talk (%s: %s)", code, reason)
                return self._finish(_ended("refused", reason, code=code))
            log.warning("the connection of the voice talk was lost (%s)", code)
            return self._finish(_ended("dropped", DROPPED))
        except (OSError, asyncio.TimeoutError, InvalidHandshake, InvalidURI, ValueError) as error:
            self._why = {"error": netlog.how(error)}
            return self._finish(_ended("unreachable", f"can't reach the cloud ({type(error).__name__})"))
        finally:
            self._ws = self._line = None
            if self._looker is not None:
                self._looker.cancel()
        return self._finish(_ended("dropped", DROPPED))

    async def send_sound(self, piece: bytes) -> bool:
        """One piece of the microphone: 16 kHz mono 16-bit PCM, 20 ms to 1 s of
        it. False (and nothing sent) before "ready", after the end, or for a
        piece the cloud wouldn't take."""
        ws = self._ws
        if ws is None or not self.ready.is_set() or self.ended is not None:
            return False
        if not 0 < len(piece) <= PIECE_MAX or len(piece) % 2:
            return False
        try:
            await ws.send(piece)
            self._sent += len(piece)
        except ConnectionClosed:
            return False
        return True

    async def tell(self, message: dict) -> bool:
        """A message of the box's own to the cloud, inside the talk: a `cut`
        (D280). False, and nothing sent, before "ready" or after the end."""
        ws = self._ws
        if ws is None or not self.ready.is_set() or self.ended is not None:
            return False
        try:
            await ws.send(json.dumps(message))
        except ConnectionClosed:
            return False
        return True

    async def end(self) -> None:
        """Hang up. The cloud keeps the words, then sends "ended"."""
        ws = self._ws
        if ws is None:
            return
        try:
            await ws.send(json.dumps({"type": "end"}))
        except ConnectionClosed:
            pass

    def _finish(self, ended: dict) -> dict:
        self.ended = ended
        return ended
