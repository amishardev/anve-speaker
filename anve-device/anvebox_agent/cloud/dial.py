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


async def dial(url: str, timeout: float, dead_after: float | None = None) -> socket.socket:
    """A connected socket to the url's host, for websockets' `sock`. Raises OSError as soon
    as every address has said no and no call is still silent, and TimeoutError when nobody
    answered in `timeout` s. `dead_after`: how long the line may stay without any answer
    from the other end before the system gives it up (see _watch_over)."""
    parts = urlsplit(url)
    port = parts.port or (443 if parts.scheme in ("wss", "https") else 80)
    loop = asyncio.get_running_loop()
    began = loop.time()
    end = began + timeout
    async with asyncio.timeout_at(end):
        places = await loop.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM)
    waiting: dict[asyncio.Task, tuple] = {}
    said_no: set[tuple] = set()
    no: Exception | None = None
    opened, next_at = 0, began
    try:
        while places and (now := loop.time()) < end:
            if now >= next_at:
                fresh = [place for place in places if place not in said_no] or places
                place = fresh[opened % len(fresh)]
                said_no.discard(place)
                waiting[asyncio.create_task(_call(place))] = place
                next_at = now + GAPS[min(opened, len(GAPS) - 1)]
                opened += 1
            done, _ = await asyncio.wait(
                waiting, timeout=max(0.0, min(next_at, end) - loop.time()), return_when=asyncio.FIRST_COMPLETED
            )
            answered = [call for call in done if call.exception() is None]
            if answered:
                if opened > 1:
                    log.info("the cloud answered after %.1f s, with %d calls opened", loop.time() - began, opened)
                del waiting[answered[0]]
                line = answered[0].result()
                if dead_after:
                    _watch_over(line, dead_after)
                return line
            for call in done:
                no = call.exception()
                said_no.add(waiting.pop(call))
            if done and not said_no.issuperset(places):
                next_at = loop.time()  # the next address at once
            elif not waiting:
                break  # every address has said no, and nobody is still silent
            # else: a call is still silent. A new one may get through, at the usual gaps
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


def _watch_over(line: socket.socket, dead_after: float) -> None:
    """The network that loses calls also breaks open lines, for good and without a word (several
    an hour on 22 Dec 2026). The system knows it first: what it sent is no longer acknowledged.
    So it asks a quiet line now and then, and closes one that stays silent for `dead_after`
    seconds. Where a setting is missing (Windows has no such limit), the caller's own pings
    find out later."""
    for level, name, value in (
        (socket.SOL_SOCKET, "SO_KEEPALIVE", 1),
        (socket.IPPROTO_TCP, "TCP_KEEPIDLE", max(1, round(dead_after / 3))),
        (socket.IPPROTO_TCP, "TCP_KEEPINTVL", max(1, round(dead_after / 6))),
        (socket.IPPROTO_TCP, "TCP_USER_TIMEOUT", round(dead_after * 1000)),
    ):
        if hasattr(socket, name):
            try:
                line.setsockopt(level, getattr(socket, name), value)
            except OSError:
                log.debug("this system doesn't take %s", name)


def _hang_up(call: asyncio.Task) -> None:
    """A call nobody needs any more; it may have been answered in the last moment."""
    if not call.cancelled() and call.exception() is None:
        call.result().close()
