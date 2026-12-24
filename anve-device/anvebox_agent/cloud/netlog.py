"""What the network did to this box's lines, for whoever listens (D283).

    netlog.listen(lambda kind, fields: ...)

The lines to the cloud tell it here: every call that was opened and what came of it
(`dial`), every line that opened with the time each step took (`line_open`), how an
open one is doing (`line_quality`), and how it ended (`line_closed`). Nobody listens
on an ordinary box, and then nothing is measured beyond a few clock readings. Telling
can never harm a line: a listener's mistake is logged and forgotten."""

from __future__ import annotations

import logging
import socket
import struct
from typing import Any, Callable

log = logging.getLogger("anvebox.netlog")

_listeners: list[Callable[[str, dict], None]] = []


def listen(listener: Callable[[str, dict], None]) -> Callable[[], None]:
    """listener(kind, fields) hears everything from now on. Returns what ends it."""
    _listeners.append(listener)
    return lambda: _listeners.remove(listener) if listener in _listeners else None


def heard() -> bool:
    return bool(_listeners)


def tell(kind: str, **fields: Any) -> None:
    for listener in list(_listeners):
        try:
            listener(kind, fields)
        except Exception:
            log.exception("what the network did couldn't be noted")


def ms(seconds: float) -> int:
    return round(seconds * 1000)


def tcp(line: socket.socket | None) -> dict:
    """What the system knows of an open line (Linux only; {} elsewhere): the round trip and how much it
    varies, how often something had to be sent again, and what is still waiting for its answer."""
    if line is None or not hasattr(socket, "TCP_INFO"):
        return {}
    try:
        numbers = struct.unpack_from("=24I", line.getsockopt(socket.IPPROTO_TCP, socket.TCP_INFO, 104), 8)
    except (OSError, struct.error, ValueError):
        return {}
    return {"rtt_ms": round(numbers[15] / 1000, 1), "varies_ms": round(numbers[16] / 1000, 1), "unanswered": numbers[4],
            "resent": numbers[23], "heard_ms_ago": numbers[11]}


def how(error: BaseException) -> str:
    """An error in a word or two, with the system's own name for it."""
    number = getattr(error, "errno", None)
    return f"{type(error).__name__}{f' {number}' if isinstance(number, int) else ''}"
