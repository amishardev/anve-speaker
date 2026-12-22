"""Opening the line to the cloud on a network that loses calls.

Some networks lose a share of all new connections: every packet of one call goes the
same way, and one of the ways is broken. Measured on 22 Dec 2026 on a campus network:
of 40 calls to the cloud all arrived and all were answered, and the answers to 6 never
came back; GitHub lost 6 of 24, a Debian mirror 22 of 24. Trying longer doesn't help
such a call. The box used to wait 15 s on one, and "Hey ANVE" went unanswered.

A new call takes a new way. So the box opens a second one beside the first after
0.7 s, then a third, and the first to be answered is the line. The others are closed
before anything is said on them, so the cloud never sees them as boxes."""

from __future__ import annotations

import asyncio
import logging
import socket
from urllib.parse import urlsplit

log = logging.getLogger("anvebox.dial")

GAPS = (0.7, 0.8, 1.0, 1.5, 2.0, 3.0)  # seconds until one more call is opened; the last one repeats


async def dial(url: str, timeout: float) -> socket.socket:
    """A connected socket to the url's host, for websockets' `sock`. Raises OSError as soon
    as every address has said no, and TimeoutError when nobody answered in `timeout` s."""
    parts = urlsplit(url)
    port = parts.port or (443 if parts.scheme in ("wss", "https") else 80)
    loop = asyncio.get_running_loop()
    began = loop.time()
    end = began + timeout
    async with asyncio.timeout_at(end):
        places = await loop.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM)
    waiting: dict[asyncio.Task, tuple] = {}
    no: Exception | None = None
    opened = 0
    try:
        while places or waiting:
            now = loop.time()
            if now >= end:
                break
            if places:
                place = places[opened % len(places)]
                waiting[asyncio.create_task(_call(place))] = place
                opened += 1
            until = min(end, now + GAPS[min(max(opened, 1), len(GAPS)) - 1]) if places else end
            while waiting and loop.time() < until:
                done, _ = await asyncio.wait(waiting, timeout=until - loop.time(), return_when=asyncio.FIRST_COMPLETED)
                refused = False
                for call in done:
                    place = waiting.pop(call)
                    if call.exception() is None:
                        waiting = {**waiting, **{other: place for other in done if other is not call}}
                        if opened > 1:
                            log.info("the cloud answered after %.1f s, with %d calls opened", loop.time() - began, opened)
                        return call.result()
                    no, refused = call.exception(), True
                    places = [p for p in places if p != place]
                if refused:
                    break  # the next address at once, if there is one
    finally:
        for call in waiting:
            call.add_done_callback(_hang_up)
            call.cancel()
    raise no or TimeoutError(f"no answer to {opened} calls in {timeout:g} s")


async def _call(place: tuple) -> socket.socket:
    family, kind, protocol, _, address = place
    sock = socket.socket(family, kind, protocol)
    try:
        sock.setblocking(False)
        await asyncio.get_running_loop().sock_connect(sock, address)
        return sock
    except BaseException:
        sock.close()
        raise


def _hang_up(call: asyncio.Task) -> None:
    """A call nobody needs any more; it may have been answered in the last moment."""
    if not call.cancelled() and call.exception() is None:
        call.result().close()
