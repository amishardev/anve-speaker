"""The programs that play and record sound go first.

A sound program has about 5 ms to do its part, over and over. Started like any other program it waits for its turn,
and while the wake word is being looked for that takes too long now and then: 5 ms of sound are missing, a crackle in
ANVE's voice. Measured on the owner's box on 23 Dec 2026: 8 to 15 holes a minute with all four cores busy, and none
with real-time priority. (PipeWire's own part has it already; `pw-play` and `pw-record` do not ask for it.)"""
import shutil

PRIORITY = 40                                   # below PipeWire's own, 83 to 88


def first(*command: str) -> list[str]:
    """`command`, started with real-time priority where that is allowed (LimitRTPRIO in the service), else as it is."""
    try:
        import resource
        allowed = resource.getrlimit(resource.RLIMIT_RTPRIO)[0]
        if shutil.which("chrt") and (allowed == resource.RLIM_INFINITY or allowed >= PRIORITY):
            return ["chrt", "-f", str(PRIORITY), *command]
    except (ImportError, AttributeError, OSError, ValueError):
        pass
    return list(command)
