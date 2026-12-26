"""Inside the small Linux: the only program of ours there (docs/mini-apps-plan.md, section 11).

It holds the small Linux's one line to the outside, a virtual serial port, and does what the speaker's own
service (lab.py) asks for over it: run something, take a file, give one out, open a terminal. One JSON object a
line, both ways, bytes in base64. Nothing in here is trusted by anybody: whatever runs inside can break it, and
then the person starts afresh.

- What is run is run as the person `anve`, who may use `sudo`: it's a machine of her own.
- A run gives its output as it comes, the first of it and the last of it: a program that never stops
  talking fills nobody's memory.
- A terminal, and a file on its way out, wait until what was sent has been taken.
- What ANVE runs shows in the terminals that are open.
- There is no network card. Programs that know `https_proxy` find a way out here on 127.0.0.1, which asks the speaker for
  each address; it lets through only those the person allowed.

Only Python's own library, so it runs on any Debian. `python3 lab_guest.py /dev/virtio-ports/anve.lab`
"""

from __future__ import annotations

import base64
import itertools
import json
import os
import queue
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit, urlunsplit

try:
    import pwd
except ImportError:  # only where its tests may run too
    pwd = None

VERSION = 2
PROXY = 3128  # on 127.0.0.1 in there
PIECE = 48 * 1024  # bytes in one message
HEAD = 96 * 1024  # of a run's output, sent as it comes
TAIL = 64 * 1024  # ... and the last of it, once it has ended
WINDOW = 256 * 1024  # bytes of a terminal or a file that may be on their way
GROUPS = os.environ.get("ANVE_LAB_GROUPS", "/sys/fs/cgroup/anve")  # what a run starts can be ended together
WHO = "anve"
MESSAGE_MAX = 1024 * 1024
RUN_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


class Line:
    """The port, a line at a time. Opened again when the other side went away."""

    def __init__(self, path: str) -> None:
        self.path, self.fd, self._lock = path, -1, threading.Lock()
        self._rest = b""

    def open(self) -> None:
        self.fd = os.open(self.path, os.O_RDWR | getattr(os, "O_NOCTTY", 0))

    def send(self, message: dict) -> None:
        data = json.dumps(message, separators=(",", ":")).encode() + b"\n"
        with self._lock:
            while data:
                try:
                    data = data[os.write(self.fd, data):]
                except BlockingIOError:
                    select.select([], [self.fd], [], 1)

    def receive(self):
        """The messages, one by one; what isn't one is left out."""
        while True:
            data = os.read(self.fd, 65536)
            if not data:  # nobody is on the other side just now
                self._rest = b""
                time.sleep(0.1)
                continue
            *whole, self._rest = (self._rest + data).split(b"\n")
            if len(self._rest) > MESSAGE_MAX:
                self._rest = b""
            for one in whole:
                try:
                    message = json.loads(one)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    yield message


class Window:
    """How much may still be sent before the other side has taken some of it."""

    def __init__(self) -> None:
        self._on_its_way, self._turn, self.over = 0, threading.Condition(), False

    def wait(self, size: int) -> bool:
        with self._turn:
            while self._on_its_way > WINDOW and not self.over:
                self._turn.wait(1)
            self._on_its_way += size
            return not self.over

    def full(self) -> bool:
        with self._turn:
            return self._on_its_way > WINDOW

    def taken(self, size: int) -> None:
        with self._turn:
            self._on_its_way = max(0, self._on_its_way - size)
            self._turn.notify_all()

    def close(self) -> None:
        with self._turn:
            self.over = True
            self._turn.notify_all()


class Proxy:
    """The way out to the addresses the person allowed. What a program sends goes over the one line, and the speaker
    makes the connection (lab.py, Net); it says no to every other address, and that no is passed on in plain words."""

    def __init__(self, line, wait: float = 45.0) -> None:
        self.line, self.wait, self.calls, self._count = line, wait, {}, itertools.count(1)

    def listen(self, port: int = PROXY) -> int:
        server = socket.create_server(("127.0.0.1", port))
        threading.Thread(target=self._accept, args=(server,), daemon=True).start()
        return server.getsockname()[1]

    def _accept(self, server) -> None:
        while True:
            conn, _ = server.accept()
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def said(self, message: dict) -> None:
        """From the speaker, about one of the connections."""
        call = self.calls.get(message.get("id"))
        if call is None:
            return
        if message.get("net") == "ok":
            call["window"].taken(message.get("bytes") or 0)
        else:
            call["said"].put(message)
            if message.get("net") in ("no", "end"):
                call["window"].close()

    @staticmethod
    def _asked(conn) -> tuple[bool, str, int, bytes] | None:
        """What the program wants: whether through a tunnel, where to, and what goes there first."""
        head = b""
        while b"\r\n\r\n" not in head:
            data = conn.recv(8192)
            if not data or len(head) > 65536:
                return None
            head += data
        head, body = head.split(b"\r\n\r\n", 1)
        first, *headers = head.split(b"\r\n")
        method, target, version = first.split(b" ", 2)
        if method == b"CONNECT":
            host, _, port = target.decode().rpartition(":")
            return True, host.strip("[]"), int(port), body
        asked = urlsplit(target.decode())
        path = urlunsplit(("", "", asked.path or "/", asked.query, "")).encode()
        kept = [one for one in headers if not one.lower().startswith((b"proxy-", b"connection:"))]  # one address a connection
        return False, asked.hostname or "", asked.port or 80, b"\r\n".join([b" ".join([method, path, version]), *kept,
                                                                          b"Connection: close", b"", body])

    def _serve(self, conn) -> None:
        number, call = f"net-{next(self._count)}", {"said": queue.Queue(), "window": Window()}
        try:
            conn.settimeout(60)
            asked = self._asked(conn)
            if asked is None:
                return
            tunnel, host, port, first = asked
            self.calls[number] = call
            self.line.send({"id": number, "net": "open", "host": host, "port": port})
            said = call["said"].get(timeout=self.wait)
            if said.get("net") != "yes":
                why = {"not_allowed": f"{host} is not open to this Linux. ANVE can ask for it", "port": "only web addresses can be opened",
                       "inside": f"{host} is an address inside a network"}.get(said.get("why"), f"{host} could not be reached")
                status = "403" if said.get("why") in ("not_allowed", "port", "inside") else "502"
                conn.sendall(f"HTTP/1.1 {status} {why}\r\nContent-Type: text/plain\r\nConnection: close\r\n\r\n{why}\n".encode())
                return
            if tunnel:
                conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            conn.settimeout(None)
            inward = threading.Thread(target=self._inward, args=(number, conn, call), daemon=True)
            inward.start()
            data, on = first, True
            while on:
                for at in range(0, len(data), PIECE):
                    piece = data[at:at + PIECE]
                    on = on and call["window"].wait(len(piece))  # not when the other side has ended it
                    if on:
                        self.line.send({"id": number, "net": "data", "data": base64.b64encode(piece).decode()})
                data = conn.recv(PIECE) if on else b""
                on = bool(data)
            self.line.send({"id": number, "net": "eof"})  # it has said all it has to; the answer may still be coming
            inward.join()
        except (OSError, ValueError, queue.Empty):
            pass
        finally:
            if self.calls.pop(number, None) is not None:
                self.line.send({"id": number, "net": "end"})
            conn.close()

    def _inward(self, number: str, conn, call: dict) -> None:
        try:
            while True:
                said = call["said"].get()
                if said.get("net") != "data":
                    break
                data = base64.b64decode(said.get("data") or "")
                conn.sendall(data)
                self.line.send({"id": number, "net": "ok", "bytes": len(data)})
        except OSError:
            pass
        try:
            conn.shutdown(socket.SHUT_RDWR)  # also ends the reading of it
        except OSError:
            pass


class Agent:
    def __init__(self, line: Line, home: str | None = None) -> None:
        self.line, self.proxy = line, Proxy(line)
        try:
            self.person = pwd.getpwnam(WHO)
        except KeyError:
            self.person = pwd.getpwuid(os.getuid())
        self.home = home or self.person.pw_dir
        self.runs: dict[str, dict] = {}
        self.terminals: dict[str, dict] = {}
        self.windows: dict[str, Window] = {}
        self.arriving: dict[str, tuple] = {}

    # ------------------------------------------------------------ small things

    def end(self, number: str, **what) -> None:
        self.line.send({"id": number, "end": what})

    def out(self, number: str, data: bytes) -> None:
        self.line.send({"id": number, "out": base64.b64encode(data).decode()})

    def place(self, path: object) -> str:
        """A path as they say it: from her home unless it's a whole one."""
        text = str(path or "").replace("\0", "")
        return os.path.normpath(os.path.join(self.home, os.path.expanduser(text) if not text.startswith("~") else
                                             os.path.join(self.home, text[1:].lstrip("/"))))

    def as_her(self) -> dict:
        """For subprocess: started as the person, in a session of its own."""
        way = f"http://127.0.0.1:{PROXY}"
        env = {"http_proxy": way, "https_proxy": way, "HTTP_PROXY": way, "HTTPS_PROXY": way, "no_proxy": "localhost,127.0.0.1",
               "NO_PROXY": "localhost,127.0.0.1", "PIP_BREAK_SYSTEM_PACKAGES": "1", "PIP_RETRIES": "2", "PIP_TIMEOUT": "30",
               "PIP_DISABLE_PIP_VERSION_CHECK": "1", "HOME": self.home, "USER": self.person.pw_name, "LOGNAME": self.person.pw_name, "SHELL": "/bin/bash",
               "PATH": "/home/anve/.local/bin:/usr/local/bin:/usr/bin:/bin:/usr/local/sbin:/usr/sbin:/sbin", "LANG": "C.UTF-8",
               "TERM": "dumb", "PYTHONUNBUFFERED": "1", "MPLBACKEND": "Agg", "DEBIAN_FRONTEND": "noninteractive"}
        who = {}
        if os.getuid() == 0:
            groups = os.getgrouplist(self.person.pw_name, self.person.pw_gid)
            who = {"user": self.person.pw_uid, "group": self.person.pw_gid, "extra_groups": groups}
        return {"env": env, "start_new_session": True, **who}

    @staticmethod
    def group_of(number: str) -> str | None:
        """A group of its own for a run, so all that it started can be ended together."""
        path = os.path.join(GROUPS, number)
        try:
            os.makedirs(path, exist_ok=True)
            return path
        except OSError:
            return None

    def kill(self, run: dict) -> None:
        try:
            with open(os.path.join(run["group"], "cgroup.kill"), "w") as every:
                every.write("1")
        except (OSError, TypeError):
            pass
        try:
            os.killpg(run["process"].pid, signal.SIGKILL)
        except (OSError, KeyError):
            pass

    def show(self, data: bytes) -> None:
        """What ANVE does, in the terminals that are open; one that can't keep up misses it."""
        text = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        for number, one in list(self.terminals.items()):
            window = self.windows.get(number)
            if window is not None and not window.full():
                window.wait(len(text))
                self.out(number, text)

    # ------------------------------------------------------------ what is asked for

    def do(self, asked: dict) -> None:
        number, what = asked.get("id"), asked.get("do")
        if not isinstance(number, str) or not RUN_ID.fullmatch(number):
            return
        try:
            if what == "hello":
                disk, memory = shutil.disk_usage("/"), self._memory()
                self.end(number, ok=True, version=VERSION, disk_used=disk.used, disk_free=disk.free, memory_free=memory)
            elif what == "net":
                self.proxy.said(asked)
            elif what == "run":
                self._clock(asked.get("now"))
                threading.Thread(target=self._run, args=(number, asked), daemon=True).start()
            elif what == "kill":
                run = self.runs.get(str(asked.get("run")))
                if run is not None:
                    run["stopped"] = True
                    self.kill(run)
                self.end(number, ok=run is not None)
            elif what == "put":
                self._put(number, asked)
            elif what == "get":
                self.windows[number] = Window()
                threading.Thread(target=self._get, args=(number, asked), daemon=True).start()
            elif what == "list":
                self.end(number, ok=True, files=self._list(asked.get("path")))
            elif what == "term":
                self._clock(asked.get("now"))
                self._open(number, asked)
            elif what == "type":
                one = self.terminals.get(number)
                if one is not None:
                    os.write(one["fd"], base64.b64decode(asked.get("data") or ""))
            elif what == "size":
                one = self.terminals.get(number)
                if one is not None:
                    self._size(one["fd"], asked)
            elif what == "close":
                one = self.terminals.get(number)
                if one is not None:
                    os.killpg(one["process"].pid, signal.SIGHUP)
                if number in self.windows:
                    self.windows[number].close()
            elif what == "off":
                subprocess.Popen(["systemctl", "poweroff"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            elif what == "ok":
                if number in self.windows and isinstance(asked.get("bytes"), int):
                    self.windows[number].taken(asked["bytes"])
            else:
                self.end(number, ok=False, error="unknown_request")
        except (OSError, ValueError, TypeError, KeyError) as error:
            self.end(number, ok=False, error=str(error)[:200] or type(error).__name__)

    @staticmethod
    def _memory() -> int:
        try:
            with open("/proc/meminfo") as lines:
                return next(int(line.split()[1]) * 1024 for line in lines if line.startswith("MemAvailable"))
        except (OSError, StopIteration, ValueError):
            return 0

    @staticmethod
    def _clock(now: object) -> None:
        """It has no way to a time server, and stands still when the speaker is hot."""
        if isinstance(now, (int, float)) and abs(time.time() - now) > 1.5:
            try:
                time.clock_settime(time.CLOCK_REALTIME, float(now))
            except (OSError, AttributeError):
                pass

    # ------------------------------------------------------------ running something

    def _run(self, number: str, asked: dict) -> None:
        began, command = time.monotonic(), str(asked.get("cmd") or "")
        limit = asked.get("timeout") if isinstance(asked.get("timeout"), (int, float)) else 300
        folder = "/run/anve" if os.getuid() == 0 else os.environ.get("TMPDIR", "/tmp")
        script, group = os.path.join(folder, f"{number}.sh"), self.group_of(number)
        run = self.runs[number] = {"group": group, "stopped": False}
        try:
            os.makedirs(folder, mode=0o755, exist_ok=True)
            with open(script, "w", encoding="utf-8") as text:
                text.write(command)
            os.chmod(script, 0o644)
            cwd = self.place(asked.get("cwd"))
            os.makedirs(cwd, exist_ok=True)
            quiet, say = asked.get("say") == "", str(asked.get("say") or command)  # "": it's the cloud's own, shown in no terminal
            self.show(b"\n\x1b[33mANVE $\x1b[0m " + say.encode("utf-8", "replace") + b"\n") if not quiet else None
            given = base64.b64decode(asked["stdin"]) if asked.get("stdin") else None
            # First into its own group, as root, then as the person: nothing it starts is outside that group.
            start = ["bash", "-l", script]
            if shutil.which("choom"):
                start = ["choom", "-n", "300", "--", *start]
            process = run["process"] = subprocess.Popen(
                start, cwd=cwd, stdin=subprocess.PIPE if given is not None else subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, **self.as_her())
            if group is not None:
                try:
                    with open(os.path.join(group, "cgroup.procs"), "w") as inside:
                        inside.write(str(process.pid))
                except OSError:
                    run["group"] = None
            if given is not None:
                threading.Thread(target=self._feed, args=(process.stdin, given), daemon=True).start()
            head, tail, cut, late = 0, b"", 0, False
            fd = process.stdout.fileno()
            while True:
                there = select.select([fd], [], [], 0.2)[0]
                if there:
                    data = os.read(fd, PIECE)
                    if not data:
                        break
                    self.show(data) if head < HEAD and not quiet else None
                    now, data = data[:HEAD - head], data[max(0, HEAD - head):]
                    if now:
                        head += len(now)
                        self.out(number, now)
                    if data:
                        tail += data
                        cut += max(0, len(tail) - TAIL)
                        tail = tail[-TAIL:]
                elif process.poll() is not None:
                    break  # it has ended; what it left running keeps the pipe open
                if time.monotonic() - began > limit and not late:
                    late = True
                    self.kill(run)
            if cut:
                self.out(number, f"\n[... {cut} bytes left out ...]\n".encode())
            for at in range(0, len(tail), PIECE):
                self.out(number, tail[at:at + PIECE])
            code = process.wait()
            if not quiet:
                self.show(f"\x1b[2m[{'ended' if code == 0 else 'stopped' if run['stopped'] or late else f'ended with {code}'}]\x1b[0m\n".encode())
            self.end(number, ok=True, code=code, seconds=round(time.monotonic() - began, 2), cut=cut, late=late, stopped=run["stopped"])
        except (OSError, ValueError) as error:
            self.end(number, ok=False, error=str(error)[:200])
        finally:
            self.runs.pop(number, None)
            for left in (lambda: os.unlink(script), lambda: group and os.rmdir(group)):
                try:
                    left()
                except OSError:
                    pass  # something it started goes on: its group stays

    @staticmethod
    def _feed(pipe, given: bytes) -> None:
        try:
            pipe.write(given)
            pipe.close()
        except OSError:
            pass

    # ------------------------------------------------------------ files

    def _put(self, number: str, asked: dict) -> None:
        """A file, in pieces one after another; it has its name only once it's whole."""
        path = self.place(asked.get("path"))
        kept = self.arriving.get(number)
        if kept is None:
            self._folder(os.path.dirname(path))
            kept = self.arriving[number] = (path, open(f"{path}.arriving", "wb"))
        try:
            kept[1].write(base64.b64decode(asked.get("data") or ""))
            if asked.get("more"):
                return
            size = kept[1].tell()
            kept[1].close()
            os.replace(f"{path}.arriving", path)
            self._hers(path)
        except OSError:
            self.arriving.pop(number, None)
            raise
        self.arriving.pop(number, None)
        self.end(number, ok=True, size=size)

    def _folder(self, path: str) -> None:
        missing = []
        while path and not os.path.isdir(path):
            missing.append(path)
            path = os.path.dirname(path)
        for one in reversed(missing):
            os.mkdir(one)
            self._hers(one)

    def _hers(self, path: str) -> None:
        if os.getuid() == 0:
            os.chown(path, self.person.pw_uid, self.person.pw_gid)

    def _get(self, number: str, asked: dict) -> None:
        window, sent = self.windows[number], 0
        try:
            with open(self.place(asked.get("path")), "rb") as file:
                most = asked.get("most") if isinstance(asked.get("most"), int) else 1 << 40
                if os.fstat(file.fileno()).st_size > most:
                    self.end(number, ok=False, error="too_big")
                    return
                while data := file.read(PIECE):
                    if not window.wait(len(data)):
                        break
                    self.out(number, data)
                    sent += len(data)
            self.end(number, ok=not window.over, size=sent)
        except OSError as error:
            self.end(number, ok=False, error=error.strerror or "failed")
        finally:
            self.windows.pop(number, None)

    def _list(self, path: object) -> list[dict]:
        found, root = [], self.place(path)
        for folder, folders, files in os.walk(root):
            folders[:] = sorted(one for one in folders if not one.startswith("."))
            for name in sorted(files):
                whole = os.path.join(folder, name)
                if name.startswith(".") or os.path.islink(whole) or not os.path.isfile(whole):
                    continue
                about = os.stat(whole)
                found.append({"name": os.path.relpath(whole, root), "size": about.st_size, "at": int(about.st_mtime)})
                if len(found) >= 200:
                    return found
        return found

    # ------------------------------------------------------------ a terminal

    def _open(self, number: str, asked: dict) -> None:
        import pty

        if number in self.terminals:
            return
        fd, theirs = pty.openpty()
        self._size(fd, asked)
        given = self.as_her()
        given["env"] = {**given["env"], "TERM": "xterm-256color"}
        if os.getuid() == 0:
            os.fchown(theirs, self.person.pw_uid, self.person.pw_gid)
        # setsid's -c makes the terminal the shell's own, so Ctrl-C reaches what runs in it.
        given.pop("start_new_session")
        process = subprocess.Popen(["setsid", "-c", "-w", "bash", "-l"], cwd=self.home, stdin=theirs, stdout=theirs, stderr=theirs,
                                   start_new_session=True, **given)
        os.close(theirs)
        self.windows[number] = Window()
        self.terminals[number] = {"fd": fd, "process": process}
        threading.Thread(target=self._terminal, args=(number, fd, process), daemon=True).start()

    def _terminal(self, number: str, fd: int, process) -> None:
        window = self.windows[number]
        try:
            while not window.over:
                if not select.select([fd], [], [], 1)[0]:
                    if process.poll() is not None:
                        break
                    continue
                data = os.read(fd, 16384)
                if not data or not window.wait(len(data)):
                    break
                self.out(number, data)
        except OSError:
            pass  # the shell has ended
        finally:
            self.terminals.pop(number, None)
            self.windows.pop(number, None)
            try:
                os.killpg(process.pid, signal.SIGHUP)
            except OSError:
                pass
            os.close(fd)
            self.end(number, ok=True, code=process.wait())

    @staticmethod
    def _size(fd: int, asked: dict) -> None:
        import fcntl
        import struct
        import termios

        rows, cols = (max(1, min(500, asked.get(name) if isinstance(asked.get(name), int) else usual))
                      for name, usual in (("rows", 24), ("cols", 80)))
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def main() -> None:
    line = Line(sys.argv[1])
    line.open()
    agent = Agent(line, os.environ.get("ANVE_LAB_HOME"))  # elsewhere only for trying it out
    agent.proxy.listen()
    for asked in line.receive():
        agent.do(asked)


if __name__ == "__main__":
    main()
