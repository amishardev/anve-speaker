"""The small Linux on this box, kept in its place (part H of docs/box-cloud-agreement.md, M5 of docs/mini-apps-plan.md).

A small virtual machine with a finished Debian in it, for ANVE to work in and for the person to look into. This
starts it when something is to be done there, puts it to sleep when it has been quiet, and carries what the cloud
asks for to the program inside (lab_guest.py), over a line of its own to the cloud:

    python -m anvebox_agent.cloud.lab --cloud https://box.anveai.com --folder DIR --image DIR --run DIR

- **Her voice comes first.** Two cores at the lowest priority, a held-back share of the card, and memory that goes
  back when it's free (measured for ten minutes with a program that misbehaves, D306).
- **Heat and power:** one core from 72 degrees, none from 75 until it's 68 again, none on a supply that is too weak.
- **Nothing gets out**, but to addresses its person allowed. It has no network card, no sound and no USB. The virtual
  machine's own program runs in a fence without network, with its few files in sight and nothing else of this box. A
  connection to an allowed address is made by this service (Net), never to anything inside a network.
- **Its disk is locked** with a key that comes over the line. It's a thin layer over the finished image: starting
  afresh throws that layer away.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import ipaddress
import json
import logging
import os
import random
import re
import shutil
import signal
import socket
import sys
import time
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urlsplit

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidURI

from ..identity import Identity, b64u_decode
from .apps import AGAIN, DEAD_AFTER, NO_OWNER
from .dial import dial

log = logging.getLogger("anvebox.lab")

PROTOCOL = 1
MESSAGE_MAX = 1024 * 1024
MEMORY_MB, DISK_GB = 8192, 16
CORES = (2, 3)
MB = 1024 * 1024
CARD = {"bps-read": 60 * MB, "iops-read": 3000, "bps-write": 20 * MB, "iops-write": 400}  # a second, at the memory card
WARM, HOT, COOL = 72.0, 75.0, 68.0
QUIET = 600.0  # seconds without anything to do; then it sleeps
WAKE_WAIT = 60.0
LOOK_EVERY = 2.0
IN_THERE = ("run", "put", "get", "list", "term")  # it's woken for these
ALONG = ("kill", "type", "size", "ok", "close")  # these only matter while it's awake
IMAGE, KERNEL, INITRD = "anve-lab.qcow2", "vmlinuz", "initrd.img"
INSIDE = Path(__file__).with_name("lab_guest.py")  # our program in there: brought along at each start, so it always fits


NAME = re.compile(r"(?=.{4,253}$)(?:[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]")  # of an address


class LabProblem(Exception):
    """Something that can't be done; its text is the code the cloud gets."""


def heat() -> float:
    try:
        return int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000
    except (OSError, ValueError):
        return 0.0


def weak_supply() -> bool:
    for name in Path("/sys/class/hwmon").glob("hwmon*/name"):
        try:
            if name.read_text().strip() == "rpi_volt":
                return (name.parent / "in0_lcrit_alarm").read_text().strip() == "1"
        except OSError:
            pass
    return False


def outside(address: str) -> bool:
    """Whether an IP address is out on the internet: never this box, its home or office, or a network behind a wall."""
    try:
        found = ipaddress.ip_address(address.partition("%")[0])
    except ValueError:
        return False
    if found.version == 6:
        inner = found.ipv4_mapped or found.sixtofour or (found.teredo and found.teredo[1])
        if inner is None and found in ipaddress.ip_network("64:ff9b::/96"):
            inner = ipaddress.ip_address(int(found) & 0xFFFFFFFF)
        if inner is not None:
            found = inner
    return found.is_global and not found.is_multicast


async def in_a_talk(url: str) -> bool:
    """Whether the speaker is busy with her voice, or plays something, as its own page on this box says (dims)."""
    place = urlsplit(url)
    reader, writer = await asyncio.wait_for(asyncio.open_connection(place.hostname, place.port or 80, limit=1 << 18), 2)
    try:
        writer.write(f"GET {place.path or '/'} HTTP/1.0\r\nHost: {place.hostname}\r\n\r\n".encode())
        said = json.loads((await asyncio.wait_for(reader.read(1 << 18), 2)).split(b"\r\n\r\n", 1)[1])
    finally:
        writer.close()
    dims = said.get("dims") if isinstance(said, dict) else None
    return isinstance(dims, dict) and any(dims.get(name, "idle") not in ("idle", "none", "stopped", "paused")
                                          for name in ("voice", "speech", "processing", "media"))


class Net:
    """The small Linux's way to the addresses its person allowed, and to nothing else. This service makes each
    connection itself: only to names on the list, only for web pages, and never to an address inside a network."""

    PORTS, MOST = (80, 443), 24
    SPEED, SLOW = 2 * MB, 24 * 1024  # bytes a second, all of them together: and while she's in a talk, who shares the line
    PIECE, WINDOW = 16 * 1024, 256 * 1024

    def __init__(self, tell: Callable[[dict], Awaitable[None]], clock: Callable[[], float] = time.monotonic) -> None:
        self.tell, self.clock = tell, clock
        self.hosts: frozenset[str] = frozenset()
        self.calls: dict[str, dict] = {}
        self.wanted: dict[str, float] = {}  # an address that isn't on the list -> when it was last asked for
        self._free, self._slow, self._looks = 0.0, False, None
        self.talking: Callable[[], Awaitable[bool]] | None = None  # whether she's in a talk just now

    async def _look(self) -> None:
        """While something is under way: whether her voice needs the line."""
        while self.calls:
            try:
                self._slow = await self.talking()
            except (OSError, ValueError, IndexError, asyncio.TimeoutError):
                self._slow = False
            await asyncio.sleep(1)

    def allow(self, hosts: object) -> None:
        self.hosts = frozenset(one for one in hosts if isinstance(one, str) and NAME.fullmatch(one)) if isinstance(hosts, list) else frozenset()

    def said(self, message: dict) -> None:
        """From a program in there, about one connection. Never waits: other things come over the same line."""
        number, what = str(message.get("id")), message.get("net")
        if what == "open":
            if number not in self.calls:
                self.calls[number] = {"said": asyncio.Queue(), "way": 0, "room": asyncio.Event()}
                self.calls[number]["task"] = asyncio.create_task(self._call(number, message.get("host"), message.get("port")))
                if self.talking is not None and (self._looks is None or self._looks.done()):
                    self._looks = asyncio.create_task(self._look())
            return
        call = self.calls.get(number)
        if call is None:
            return
        if what == "ok" and isinstance(message.get("bytes"), int):
            call["way"] = max(0, call["way"] - message["bytes"])
            call["room"].set()
        elif what in ("data", "eof", "end"):
            call["said"].put_nowait(message)

    def refused_since(self, when: float) -> list[str]:
        return sorted(host for host, at in self.wanted.items() if at >= when)

    def close(self) -> None:
        for call in self.calls.values():
            call["task"].cancel()
        self.calls = {}

    async def _way(self, host: str, port: int):
        """A connection to it, at an address out on the internet."""
        found = []
        for wait in (6, 6, 12):  # a lost question for a name is asked again, as below for a connection
            try:
                found = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM), wait)
                break
            except (OSError, asyncio.TimeoutError):
                continue
        if not found:
            raise LabProblem("unreachable")
        places = list(dict.fromkeys(one[4][0] for one in found))
        if not all(self._outside(one) for one in places):  # one inside among them is a trick, not an accident
            raise LabProblem("inside")
        for at, place in enumerate((places * 3)[:4]):  # some networks lose a new connection now and then
            line = socket.socket(socket.AF_INET6 if ":" in place else socket.AF_INET, socket.SOCK_STREAM)
            try:
                line.setblocking(False)
                line.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self.WINDOW // 2)  # so little is on its way when she starts to talk
                await asyncio.wait_for(asyncio.get_running_loop().sock_connect(line, (place, port)), 4 if at < 3 else 12)
                return await asyncio.open_connection(sock=line, limit=2 * self.PIECE)
            except (OSError, asyncio.TimeoutError):
                line.close()
        raise LabProblem("unreachable")

    _outside = staticmethod(outside)

    async def _call(self, number: str, host: object, port: object) -> None:
        call, writer, inward = self.calls[number], None, None
        try:
            name = host.lower().rstrip(".") if isinstance(host, str) else ""
            if port not in self.PORTS:
                raise LabProblem("port")
            if name not in self.hosts:
                if NAME.fullmatch(name) and len(self.wanted) < 200:
                    self.wanted[name] = self.clock()
                raise LabProblem("not_allowed")
            if len(self.calls) > self.MOST:
                raise LabProblem("too_many")
            reader, writer = await self._way(name, port)
            await self.tell({"id": number, "do": "net", "net": "yes"})
            inward = asyncio.create_task(self._inward(number, call, reader))
            while (said := await call["said"].get()).get("net") != "end":
                if said["net"] == "eof":
                    if writer.can_write_eof():
                        writer.write_eof()
                    continue
                data = base64.b64decode(said.get("data") or "")
                writer.write(data)
                await writer.drain()
                await self.tell({"id": number, "do": "net", "net": "ok", "bytes": len(data)})
        except (LabProblem, OSError, ValueError, asyncio.TimeoutError) as problem:
            if writer is None:
                await self._quietly({"id": number, "do": "net", "net": "no", "why": str(problem) if isinstance(problem, LabProblem) else "unreachable"})
        finally:
            if inward is not None:
                inward.cancel()
            if writer is not None:
                writer.close()
                await self._quietly({"id": number, "do": "net", "net": "end"})
            self.calls.pop(number, None)

    async def _inward(self, number: str, call: dict, reader) -> None:
        try:
            while data := await reader.read(self.PIECE):
                while call["way"] > self.WINDOW:
                    call["room"].clear()
                    await call["room"].wait()
                call["way"] += len(data)
                self._free = max(self._free, self.clock()) + len(data) / (self.SLOW if self._slow else self.SPEED)
                if (wait := self._free - self.clock()) > 0.02:
                    await asyncio.sleep(wait)
                await self.tell({"id": number, "do": "net", "net": "data", "data": base64.b64encode(data).decode()})
        except (OSError, LabProblem):
            pass
        call["said"].put_nowait({"net": "end"})

    async def _quietly(self, message: dict) -> None:
        try:
            await self.tell(message)
        except (LabProblem, OSError):
            pass  # it has gone to sleep


class Machine:
    """The virtual machine: off, starting, on or paused."""

    def __init__(self, folder: Path, image: Path, run: Path, *, heat: Callable[[], float] = heat,
                 weak: Callable[[], bool] = weak_supply, clock: Callable[[], float] = time.monotonic) -> None:
        self.folder, self.images, self.run = Path(folder), Path(image), Path(run)
        self.heat, self.weak, self.clock = heat, weak, clock
        self.state, self.why, self.key = "off", "", b""
        self.process: asyncio.subprocess.Process | None = None
        self.said: Callable[[dict], Awaitable[None]] | None = None  # what the inside says, message by message
        self.changed: Callable[[], None] = lambda: None
        self.busy: set[str] = set()  # what is being done in there: runs, files, terminals
        self.net = Net(self.tell, clock)
        self._reader = self._writer = None
        self._turn, self._used, self._cores = asyncio.Lock(), clock(), len(CORES)
        self._tasks: list[asyncio.Task] = []

    @property
    def disk(self) -> Path:
        return self.folder / "disk.qcow2"

    @property
    def image(self) -> Path:
        """The finished Debian its disk lies on: the one it was made from, so a newer one takes nothing away. The
        newest for a new disk: IMAGES/current, or the folder itself."""
        kept, newest = self.folder / "image", self.images / "current"
        if self.disk.exists() and kept.exists():
            return Path(kept.read_text())
        return newest.resolve() if newest.exists() else self.images

    def _set(self, state: str, why: str = "") -> None:
        if (state, why) != (self.state, self.why):
            self.state, self.why = state, why
            log.info("the small Linux: %s%s", state, f" ({why})" if why else "")
            self.changed()

    def view(self) -> dict:
        used = self.disk.stat().st_blocks * 512 if self.disk.exists() and hasattr(os.stat_result, "st_blocks") else 0
        return {"state": self.state, "why": self.why, "temp": round(self.heat(), 1), "disk_used": used,
                "disk_max": DISK_GB * 1024 ** 3, "memory_max": MEMORY_MB * 1024 ** 2, "cores": len(CORES)}

    # ------------------------------------------------------------ its disk

    async def unlock(self, key: bytes, mark: str) -> None:
        """key: its disk's. mark: whose it is. Somebody else's goes: the disk, and the machine that runs on it."""
        if len(key) != 32 or not mark:
            raise LabProblem("bad_key")
        if not all((self.image / name).exists() for name in (IMAGE, KERNEL, INITRD)):
            raise LabProblem("no_image")
        whose = self.folder / "whose"
        async with self._turn:
            if not whose.exists() or whose.read_text() != mark:
                log.info("the small Linux belongs to somebody new: it starts afresh")
                await self._gone()
                self.disk.unlink(missing_ok=True)
                whose.write_text(mark)
            self.key = key

    def _secret(self) -> Path:
        path = self.run / "key"
        path.touch(mode=0o600)
        path.write_text(self.key.hex())  # QEMU takes only text
        return path

    async def _make_disk(self) -> None:
        fresh = self.disk.with_suffix(".new")
        fresh.unlink(missing_ok=True)
        (self.folder / "image").write_text(str(self.image))
        # The key is as long as a key can be, so the time LUKS spends on stretching a short one is saved.
        done = await asyncio.create_subprocess_exec(
            "qemu-img", "create", "-q", "-f", "qcow2", "-F", "qcow2", "-b", str(self.image / IMAGE),
            "--object", f"secret,id=key,file={self.run / 'key'}",
            "-o", "encrypt.format=luks,encrypt.key-secret=key,encrypt.iter-time=10", str(fresh), f"{DISK_GB}G",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _, why = await done.communicate()
        if done.returncode:
            log.warning("no disk could be made for the small Linux: %s", why.decode(errors="replace").strip()[:200])
            raise LabProblem("no_disk")
        os.replace(fresh, self.disk)

    # ------------------------------------------------------------ on and off

    def command(self) -> list[str]:
        """The virtual machine's program, in its fence."""
        fence = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--ro-bind", "/usr", "/usr",
                 "--symlink", "usr/lib", "/lib", "--symlink", "usr/bin", "/bin", "--ro-bind-try", "/lib64", "/lib64",
                 "--ro-bind-try", "/etc/ld.so.cache", "/etc/ld.so.cache", "--ro-bind-try", "/etc/qemu", "/etc/qemu",
                 "--proc", "/proc", "--dev", "/dev", "--dev-bind", "/dev/kvm", "/dev/kvm", "--tmpfs", "/tmp", "--setenv", "HOME", "/tmp",
                 "--ro-bind", str(self.images), str(self.images), "--bind", str(self.folder), str(self.folder),
                 "--bind", str(self.run), str(self.run)]
        low = ["taskset", "-c", ",".join(map(str, CORES)), "chrt", "--idle", "0", "ionice", "-c", "3", "nice", "-n", "19"]
        drive = (f"if=none,id=disk,file={self.disk},format=qcow2,encrypt.format=luks,encrypt.key-secret=key,cache=none,aio=threads,"
                 f"discard=unmap,detect-zeroes=unmap," + ",".join(f"throttling.{name}={most}" for name, most in CARD.items()))
        return [*fence, *low, "qemu-system-aarch64", "-name", "anve-lab", "-nodefaults", "-no-user-config", "-no-reboot",
                "-sandbox", "on,obsolete=deny,elevateprivileges=deny,spawn=deny", "-display", "none",
                "-M", "virt,gic-version=2,accel=kvm", "-cpu", "host", "-smp", str(len(CORES)), "-m", str(MEMORY_MB),
                "-kernel", str(self.image / KERNEL), "-initrd", str(self.image / INITRD),
                "-append", "root=/dev/vda1 rw console=ttyAMA0 quiet loglevel=3 panic=1 mitigations=auto systemd.show_status=false",
                "-object", f"secret,id=key,file={self.run / 'key'}", "-drive", drive, "-device", "virtio-blk-pci,drive=disk",
                "-device", "virtio-balloon-pci,free-page-reporting=on", "-device", "virtio-rng-pci",
                "-device", "virtio-serial-pci", "-chardev", f"socket,id=line,path={self.run / 'line'},server=on,wait=off",
                "-device", "virtserialport,chardev=line,name=anve.lab",
                "-fw_cfg", f"name=opt/anve/guest,file={self.run / INSIDE.name}",
                "-chardev", "ringbuf,id=console,size=65536", "-serial", "chardev:console",
                "-qmp", f"unix:{self.run / 'qmp'},server=on,wait=off"]

    async def wake(self) -> None:
        async with self._turn:
            self._used = self.clock()
            if self.state in ("on", "paused") and self.process is not None and self.process.returncode is None:
                return
            if not self.key:
                raise LabProblem("locked")
            if self.weak():
                raise LabProblem("weak_supply")
            if self.heat() >= HOT:
                raise LabProblem("too_hot")
            if shutil.disk_usage(self.folder).free < 2 * 1024 ** 3:
                raise LabProblem("card_full")
            began = self.clock()
            self._set("starting")
            try:
                for name in ("line", "qmp"):
                    (self.run / name).unlink(missing_ok=True)
                self._secret()
                shutil.copyfile(INSIDE, self.run / INSIDE.name)
                if not self.disk.exists():
                    await self._make_disk()
                self.process = await asyncio.create_subprocess_exec(
                    *self.command(), stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
                await asyncio.wait_for(self._greet(), WAKE_WAIT)
            except (OSError, asyncio.TimeoutError, LabProblem) as error:
                why = ""
                if self.process is not None and self.process.returncode is not None:
                    why = (await self.process.stderr.read()).decode(errors="replace").strip()[-300:]
                log.warning("the small Linux didn't start (%s) %s", type(error).__name__, why)
                await self._gone()
                raise error if isinstance(error, LabProblem) else LabProblem("not_started")
            finally:
                (self.run / "key").unlink(missing_ok=True)  # it has been read
            self._cores = len(CORES)
            self._set("on")
            log.info("the small Linux was ready after %.1f s", self.clock() - began)
            self._tasks = [asyncio.create_task(self._listen(self.process)), asyncio.create_task(self._watch())]

    async def _greet(self) -> None:
        """Until the program inside answers."""
        while True:
            if self.process.returncode is not None:
                raise LabProblem("not_started")
            try:
                self._reader, self._writer = await asyncio.open_unix_connection(str(self.run / "line"), limit=MESSAGE_MAX * 2)
                break
            except OSError:
                await asyncio.sleep(0.05)
        while True:
            self._writer.write(b"\n" + json.dumps({"id": "hello", "do": "hello"}).encode() + b"\n")
            await self._writer.drain()
            try:
                text = await asyncio.wait_for(self._reader.readline(), 0.5)
                if json.loads(text or b"null").get("id") == "hello":
                    return
            except (asyncio.TimeoutError, ValueError, AttributeError):
                if self.process.returncode is not None:
                    raise LabProblem("not_started") from None

    async def _listen(self, process) -> None:
        try:
            while text := await self._reader.readline():
                self._used = self.clock()
                try:
                    message = json.loads(text)
                except ValueError:
                    continue
                if isinstance(message, dict) and "net" in message:
                    self.net.said(message)
                elif isinstance(message, dict) and message.get("id") != "hello" and self.said is not None:
                    if "end" in message:
                        self.busy.discard(message.get("id"))
                    await self.said(message)
        except (OSError, ValueError, asyncio.LimitOverrunError):
            pass
        if self.process is process and self.state != "stopping":
            async with self._turn:  # never in the middle of a waking or a falling asleep
                if self.process is process:
                    log.info("the small Linux ended by itself")
                    await self._gone()

    async def tell(self, message: dict) -> None:
        """One message for the program inside."""
        self._used = self.clock()
        if self._writer is None:
            raise LabProblem("asleep")
        if message.get("do") in IN_THERE:
            self.busy.add(message["id"])
        self._writer.write(json.dumps(message, separators=(",", ":")).encode() + b"\n")
        await self._writer.drain()

    async def _qmp(self, *commands: str) -> None:
        reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(str(self.run / "qmp")), 3)
        try:
            await asyncio.wait_for(reader.readline(), 3)
            for one in ("qmp_capabilities", *commands):
                writer.write(json.dumps({"execute": one}).encode() + b"\n")
                await writer.drain()
                while True:
                    said = json.loads(await asyncio.wait_for(reader.readline(), 5) or b'{"error": "gone"}')
                    if "return" in said or "error" in said:
                        break
        finally:
            writer.close()

    def _on_cores(self, count: int) -> None:
        if count == self._cores or self.process is None:
            return
        self._cores = count
        for path in Path("/proc").glob("[0-9]*/task/[0-9]*"):
            try:
                if (path.parent.parent / "comm").read_text().startswith("qemu-system"):
                    os.sched_setaffinity(int(path.name), CORES[-count:])
            except (OSError, ValueError):
                pass

    async def _watch(self) -> None:
        """The heat, the supply, and whether anybody still needs it."""
        while True:
            await asyncio.sleep(LOOK_EVERY)
            now, weak = self.heat(), self.weak()
            try:
                if self.state == "on" and (now >= HOT or weak):
                    await self._qmp("stop")
                    self._set("paused", "power" if weak else "hot")
                elif self.state == "paused" and now <= COOL and not weak:
                    await self._qmp("cont")
                    self._set("on")
                self._on_cores(1 if now >= WARM else len(CORES) if now <= COOL else self._cores)
            except (OSError, ValueError, asyncio.TimeoutError):
                pass
            if self.state == "on" and not self.busy and self.clock() - self._used > QUIET:
                asyncio.get_running_loop().create_task(self.sleep())
                return

    async def sleep(self) -> None:
        async with self._turn:
            if self.process is None:
                return
            self._set("stopping")
            try:
                if self._writer is not None:
                    self._writer.write(b'{"id":"off","do":"off"}\n')
                    await self._writer.drain()
                await asyncio.wait_for(self.process.wait(), 15)
            except (OSError, asyncio.TimeoutError):
                pass
            await self._gone()

    async def afresh(self) -> None:
        """Whatever is in it goes, for good."""
        async with self._turn:
            await self._gone()
            self.disk.unlink(missing_ok=True)

    async def _gone(self) -> None:
        self.net.close()
        for task in self._tasks:
            if task is not asyncio.current_task():
                task.cancel()
        self._tasks = []
        if self._writer is not None:
            self._writer.close()
        self._reader = self._writer = None
        process, self.process = self.process, None
        if process is not None and process.returncode is None:
            process.kill()
            await process.wait()
        lost, self.busy = self.busy, set()
        self._set("off")
        for number in lost:  # nobody waits for something that can't come any more
            if self.said is not None:
                await self.said({"id": number, "end": {"ok": False, "error": "ended"}})


# ---------------------------------------------------------------- its line to the cloud


def lab_url(cloud_url: str) -> str:
    """https://cloud.example -> wss://cloud.example/box/v1/lab"""
    base = cloud_url.strip().rstrip("/")
    if base.startswith("https://"):
        base = "wss://" + base[len("https://"):]
    elif base.startswith("http://"):
        base = "ws://" + base[len("http://"):]
    return base + "/box/v1/lab"


class _Talk:
    """One connection: what the cloud asks for, each on its own, and what comes back."""

    def __init__(self, ws, machine) -> None:
        self.ws, self.machine = ws, machine
        self.tasks: set[asyncio.Task] = set()
        self.mine: dict[str, float] = {}  # what was asked for on this line, and when

    def later(self, work) -> None:
        task = asyncio.create_task(work)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def send(self, message: dict) -> None:
        try:
            await self.ws.send(json.dumps(message, ensure_ascii=False))
        except ConnectionClosed:
            pass  # the line's own loop sees it too

    async def said(self, message: dict) -> None:
        """From inside, to the cloud."""
        number = message.get("id")
        if number not in self.mine:
            return
        if "out" in message:
            await self.send({"type": "out", "id": number, "data": message["out"]})
        elif isinstance(message.get("end"), dict):
            wanted = self.machine.net.refused_since(self.mine.pop(number))
            await self.send({"type": "done", "id": number, **message["end"], **({"wanted": wanted[:10]} if wanted else {})})

    def state(self) -> None:
        self.later(self.send({"type": "state", **self.machine.view()}))

    async def do(self, asked: dict) -> None:
        number, what, machine = asked.get("id"), asked.get("what"), self.machine
        try:
            if not isinstance(number, str):
                return
            if what in ALONG:
                if machine.state in ("on", "paused"):
                    await machine.tell({**{k: v for k, v in asked.items() if k not in ("type", "what")}, "do": what})
                return
            if what in IN_THERE:
                self.mine.setdefault(number, machine.clock())
                await machine.wake()
                await machine.tell({**{k: v for k, v in asked.items() if k not in ("type", "what")}, "do": what, "now": time.time()})
                return
            if what == "open":
                await machine.unlock(b64u_decode(asked["key"]), str(asked.get("mark") or ""))
                machine.net.allow(asked.get("hosts"))
            elif what == "hosts":
                machine.net.allow(asked.get("hosts"))
            elif what == "wake":
                await machine.wake()
            elif what == "sleep":
                await machine.sleep()
            elif what == "afresh":
                await machine.afresh()
            elif what != "state":
                raise LabProblem("unknown_request")
            await self.send({"type": "done", "id": number, "ok": True, **machine.view()})
        except (LabProblem, KeyError, ValueError, TypeError, OSError) as problem:
            self.mine.pop(number, None)
            code = str(problem) if isinstance(problem, LabProblem) else "failed"
            if code == "failed":
                log.warning("the small Linux's %s failed: %s", what if isinstance(what, str) else "request", type(problem).__name__)
            await self.send({"type": "done", "id": number, "ok": False, "error": code})


async def one_line(cloud_url: str, identity: Identity, machine, *, open_timeout: float = 15.0) -> str:
    """One connection, until it ends. Returns why: "closed", "no_owner", "refused" or "unreachable"."""
    url, ready, talk = lab_url(cloud_url), False, None
    try:
        line = await dial(url, open_timeout, DEAD_AFTER)
        async with connect(url, sock=line, open_timeout=open_timeout, ping_interval=20, ping_timeout=20, max_size=MESSAGE_MAX) as ws:
            first = json.loads(await asyncio.wait_for(ws.recv(), open_timeout))
            nonce = first.get("nonce") if isinstance(first, dict) and first.get("type") == "challenge" else None
            if not isinstance(nonce, str):
                return "refused"
            await ws.send(json.dumps({"type": "hello", "protocol": PROTOCOL, "device_id": identity.device_id,
                                      "signature": identity.sign_lab_challenge(nonce)}))
            talk = _Talk(ws, machine)
            machine.said, machine.changed = talk.said, talk.state
            async for text in ws:
                asked = json.loads(text)
                if not isinstance(asked, dict):
                    return "refused"
                if asked.get("type") == "ready":
                    ready = True
                    log.info("the small Linux's line is open")
                elif asked.get("type") == "do":
                    # What goes to something that is under way keeps its order; the rest may take its time.
                    if asked.get("what") in ALONG or (asked.get("what") == "put" and asked.get("id") in talk.mine):
                        await talk.do(asked)
                    elif asked.get("what") == "put":
                        await talk.do(asked)
                    else:
                        talk.later(talk.do(asked))
            return "closed" if ready else "refused"
    except ConnectionClosed as closed:
        code = closed.rcvd.code if closed.rcvd is not None else None
        if code == 4403:
            return "no_owner"
        if code in (4400, 4401):
            log.warning("the cloud refused the small Linux's line (%s: %s)", code, closed.rcvd.reason)
            return "refused"
        return "closed" if ready else "unreachable"
    except (OSError, asyncio.TimeoutError, InvalidHandshake, InvalidURI, ValueError):
        return "unreachable"
    finally:
        if talk is not None:
            for task in list(talk.tasks):
                task.cancel()
        machine.said, machine.changed = None, lambda: None
        machine.key = b""  # the key is only here while the line is; a machine that's on goes on until it's quiet


async def keep_line(cloud_url: str, identity: Identity, machine) -> None:
    """The line, opened again whenever it ends."""
    tries = 0
    while True:
        began = time.monotonic()
        why = await one_line(cloud_url, identity, machine)
        tries = 0 if time.monotonic() - began > 60 else tries + 1
        wait = NO_OWNER if why == "no_owner" else AGAIN[-1] * 5 if why == "refused" else AGAIN[min(tries, len(AGAIN) - 1)]
        log.info("the small Linux's line ended (%s); again in about %d s", why, wait)
        await asyncio.sleep(wait * random.uniform(0.8, 1.2))


def main() -> int:
    from ..redact import Secret

    ask = argparse.ArgumentParser(description="Keeps the small Linux on this box.")
    ask.add_argument("--cloud", required=True)
    ask.add_argument("--identity", type=Path, help="else systemd's credential of that name")
    ask.add_argument("--folder", type=Path, required=True, help="its disk")
    ask.add_argument("--image", type=Path, required=True, help="the finished Debian, its kernel and its first files, or a folder of such with one called current")
    ask.add_argument("--run", type=Path, required=True, help="in memory: its sockets")
    ask.add_argument("--speaker", help="the address on this box that says how the speaker is: downloads creep while she's in a talk")
    given = ask.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s", stream=sys.stdout)
    path = given.identity or Path(os.environ["CREDENTIALS_DIRECTORY"]) / "identity"
    kept = json.loads(path.read_text(encoding="utf-8"))
    identity = Identity(device_id=kept["device_id"], setup_password=Secret(kept["setup_password"]),
                        claim_secret=Secret(kept["claim_secret"]), device_key=Secret(kept["device_key"]))

    async def run() -> None:
        work = asyncio.current_task()
        for one in (signal.SIGINT, signal.SIGTERM):
            asyncio.get_running_loop().add_signal_handler(one, work.cancel)
        machine = Machine(given.folder, given.image, given.run)
        if given.speaker:
            machine.net.talking = lambda: in_a_talk(given.speaker)
        try:
            await keep_line(given.cloud, identity, machine)
        finally:
            await machine.sleep()

    try:
        asyncio.run(run())
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
