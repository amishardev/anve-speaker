"""Handing over a test box's side of the talk log (part F of
docs/box-cloud-agreement.md, decision D282).

Only on boxes the cloud keeps a detailed log of: its `ready` in box voice then
carries "log", the talk's id. The box notes what happens on its side under that
id, keeps clips of sound around the moments that matter, and hands them over
later, when nobody is talking to it:

    sent = await send_log(cloud_url, identity, items, busy=lambda: talking)

Each item is a file in the box's folder. An item the cloud has answered for is
given to `done`; what is left goes another time.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidURI

from ..identity import Identity
from .dial import dial

log = logging.getLogger("anvebox.talklog")

PROTOCOL = 1
PIECE = 256 * 1024  # bytes of a clip in one message
CLIP_MAX = 8 * 1024 * 1024
WAIT = 30.0  # seconds for each answer


@dataclass
class Item:
    """One thing to hand over. kind: "events" (a JSON list in the file), "clip" (sound) or
    "state" (what the listener knew just before a clip)."""

    path: Path
    kind: str
    talk: str = ""
    at: float = 0.0
    seconds: float = 0.0
    format: str = ""
    about: dict = field(default_factory=dict)


def log_url(cloud_url: str) -> str:
    """https://cloud.example -> wss://cloud.example/box/v1/log"""
    base = cloud_url.strip().rstrip("/")
    if base.startswith("https://"):
        base = "wss://" + base[len("https://"):]
    elif base.startswith("http://"):
        base = "ws://" + base[len("http://"):]
    return base + "/box/v1/log"


async def send_log(cloud_url: str, identity: Identity, items: Iterable[Item], *, done: Callable[[Item], None],
                   busy: Callable[[], bool] = lambda: False, open_timeout: float = 15.0,
                   clock: Callable[[], float] = time.time) -> str:
    """Hands the items over, one by one, until all are gone or the box is `busy`. Returns "sent", "busy",
    "off" (the cloud keeps no log of this box: throw the items away), "refused" or "unreachable"."""
    url = log_url(cloud_url)
    try:
        line = await dial(url, open_timeout, 10)
        async with connect(url, sock=line, open_timeout=open_timeout, ping_interval=20, max_size=2**20) as ws:
            async def answer() -> dict:
                said = json.loads(await asyncio.wait_for(ws.recv(), WAIT))
                return said if isinstance(said, dict) else {}

            first = await answer()
            if first.get("type") == "off":
                return "off"
            nonce = first.get("nonce")
            if first.get("type") != "challenge" or not isinstance(nonce, str):
                return "refused"
            await ws.send(json.dumps({"type": "hello", "protocol": PROTOCOL, "device_id": identity.device_id,
                                      "signature": identity.sign_log_challenge(nonce)}))
            welcome = await answer()
            if welcome.get("type") == "off":
                return "off"
            if welcome.get("type") != "ready":
                return "refused"
            # The two clocks side by side: the quickest of five questions says how far apart they are.
            best = None
            for _ in range(5):
                asked = clock()
                await ws.send(json.dumps({"type": "clock", "t0": asked}))
                said = await answer()
                back = clock()
                if isinstance(said.get("now"), (int, float)) and (best is None or back - asked < best[0]):
                    best = (back - asked, said["now"] - (asked + back) / 2)
            await ws.send(json.dumps({"type": "offset", "seconds": round(best[1], 4) if best else 0.0}))
            for number, item in enumerate(items):
                if busy():
                    return "busy"
                data = await asyncio.to_thread(item.path.read_bytes)
                if item.kind == "events":
                    try:
                        events = json.loads(data)
                    except ValueError:
                        # The power went while it was being written. Nothing can be made of it, and the rest goes on:
                        # two such files, empty, held up all that came after them for two days (24 to 26 Dec 2026).
                        log.warning("a file of the talk log is damaged (%d bytes), and is thrown away", len(data))
                        done(item)
                        continue
                    await ws.send(json.dumps({"type": "events", "batch": str(number), "events": events}))
                    wanted = ("batch", str(number))
                elif 0 < len(data) <= CLIP_MAX:
                    await ws.send(json.dumps({
                        "type": "clip", "id": str(number), "talk": item.talk, "kind": item.kind, "at": item.at,
                        "seconds": item.seconds, "format": item.format, "bytes": len(data), "about": item.about,
                        "sha256": hashlib.sha256(data).hexdigest()}))
                    for start in range(0, len(data), PIECE):
                        await ws.send(data[start:start + PIECE])
                    wanted = ("clip", str(number))
                else:
                    done(item)  # nothing in it, or more than the cloud takes
                    continue
                got = await answer()
                if got.get("type") != "got" or got.get(wanted[0]) != wanted[1]:
                    return "refused"
                done(item)
            await ws.send(json.dumps({"type": "bye"}))
            return "sent"
    except ConnectionClosed as closed:
        code = closed.rcvd.code if closed.rcvd is not None else None
        if code in (4400, 4401):
            log.warning("the cloud refused the talk log (%s: %s)", code, closed.rcvd.reason)
            return "refused"
        return "unreachable"
    except (OSError, asyncio.TimeoutError, InvalidHandshake, InvalidURI, ValueError):
        return "unreachable"
