"""How the network is doing, on a box whose talks are logged (ANVE Box D283).

Every few seconds: is the Wi-Fi still there, and is it the same one? Once a minute, a look at each part of
the way: how strong the Wi-Fi is, whether the router answers, whether new calls to ANVE get through (three
at once; the campus network loses some of them), and how long finding her address takes. While somebody is
talking to her only what costs nothing is looked at: the talk's own line is measured by itself (netlog.py)."""
import asyncio
import logging
import re
import socket
import time
from pathlib import Path
from urllib.parse import urlsplit

log = logging.getLogger("anve.netwatch")

LOOK_S, SAMPLE_S = 5.0, 60.0
PROBES, PROBE_S = 3, 3.0


def fields(line: str) -> list[str]:
    """One line of `nmcli -t`: its fields; a colon inside one is written \\:"""
    return [f.replace("\\:", ":").replace("\\\\", "\\") for f in re.split(r"(?<!\\):", line)]


def wireless(text: str, iface: str) -> dict:
    """/proc/net/wireless: the signal, and what had to be thrown away or sent again."""
    for line in text.splitlines():
        name, _, rest = line.strip().partition(":")
        if name == iface:
            n = rest.replace(".", " ").split()
            try:
                return {"signal_dbm": int(n[2]), "wifi_retries": int(n[7]), "wifi_missed": int(n[9])}
            except (IndexError, ValueError):
                return {}
    return {}


def pinged(text: str) -> dict:
    lost = re.search(r"([\d.]+)% packet loss", text)
    took = re.search(r"= [\d.]+/([\d.]+)/([\d.]+)/", text)
    return {"router_loss": round(float(lost.group(1))) if lost else None, "router_ms": round(float(took.group(1)), 1) if took else None,
            "router_worst_ms": round(float(took.group(2)), 1) if took else None}


class NetWatch:
    def __init__(self, tell, cloud: str, *, wanted=lambda: True, busy=lambda: False, iface: str = "wlan0", root: Path = Path("/")):
        """tell(kind, fields): where it goes (talklog.Trail.net). wanted(): is this box logged? busy(): is somebody
        talking to her?"""
        parts = urlsplit(cloud)
        self.host, self.port = parts.hostname or "", parts.port or (80 if parts.scheme == "http" else 443)
        self.tell, self.wanted, self.busy, self.iface, self.root = tell, wanted, busy, iface, root
        self.was: dict | None = None
        self.gone_at = 0.0
        self.counts: dict = {}

    def _read(self, path: str) -> str:
        try:
            return (self.root / path).read_text().strip()
        except OSError:
            return ""

    async def _run(self, *words: str, wait: float = 6.0) -> str:
        try:
            p = await asyncio.create_subprocess_exec(*words, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        except OSError:
            return ""
        try:
            return (await asyncio.wait_for(p.communicate(), wait))[0].decode(errors="replace")
        except asyncio.TimeoutError:
            p.kill()
            return ""

    # ---------- is it there? ----------

    async def link(self) -> dict:
        """Whether there is a way out, through which router, under which address."""
        route = await self._run("ip", "-4", "route", "show", "default")
        found = re.search(r"default via (\S+) dev (\S+)(?:.* src (\S+))?", route)
        return {"up": found is not None, "router": found.group(1) if found else "", "through": found.group(2) if found else "",
                "address": (found.group(3) or "") if found else "",
                "changes": int(self._read(f"sys/class/net/{self.iface}/carrier_changes") or 0)}

    async def look(self):
        now, is_ = time.monotonic(), await self.link()
        was, self.was = self.was, is_
        if was is None or was == is_:
            return
        if was["up"] and not is_["up"]:
            self.gone_at = now
            self.tell("wifi", {"what": "lost", **wireless(self._read("proc/net/wireless"), self.iface)})
        elif is_["up"] and not was["up"]:
            self.tell("wifi", {"what": "back", "away_s": round(now - self.gone_at, 1) if self.gone_at else None,
                               **await self.wifi()})
        elif is_["changes"] != was["changes"]:
            # gone and back between two looks
            self.tell("wifi", {"what": "blinked", "times": is_["changes"] - was["changes"], **await self.wifi()})
        else:
            self.tell("wifi", {"what": "moved", "new_router": is_["router"] != was["router"], "new_address": is_["address"] != was["address"],
                               **await self.wifi()})

    # ---------- how good is it? ----------

    async def wifi(self) -> dict:
        said = wireless(self._read("proc/net/wireless"), self.iface)
        for line in (await self._run("nmcli", "-t", "-f", "IN-USE,BSSID,CHAN,RATE,SIGNAL,SSID", "dev", "wifi", "list", "ifname",
                                     self.iface, "--rescan", "no")).splitlines():
            f = fields(line)
            if len(f) >= 6 and f[0] == "*":
                said |= {"point": f[1], "channel": f[2], "rate": f[3], "strength": f[4], "network": f[5]}
        return said

    async def probe(self) -> dict:
        """Do new calls to ANVE get through? Several at once, each let go as soon as it is answered."""
        loop, t = asyncio.get_running_loop(), time.monotonic()
        try:
            places = await asyncio.wait_for(loop.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM), PROBE_S)
        except (OSError, asyncio.TimeoutError):
            return {"name_ms": None, "tried": 0, "answered": 0}
        named = round((time.monotonic() - t) * 1000)

        async def call(place) -> float | None:
            sock, began = socket.socket(place[0], place[1]), time.monotonic()
            try:
                sock.setblocking(False)
                await asyncio.wait_for(loop.sock_connect(sock, place[4]), PROBE_S)
                return (time.monotonic() - began) * 1000
            except (OSError, asyncio.TimeoutError):
                return None
            finally:
                sock.close()
        took = await asyncio.gather(*(call(places[n % len(places)]) for n in range(PROBES)))
        answered = sorted(x for x in took if x is not None)
        return {"name_ms": named, "tried": PROBES, "answered": len(answered),
                "cloud_ms": round(answered[len(answered) // 2]) if answered else None}

    async def sample(self):
        said = await self.wifi()
        for name in ("rx_errors", "tx_errors", "rx_dropped", "tx_dropped"):
            said[name] = int(self._read(f"sys/class/net/{self.iface}/statistics/{name}") or 0)
        for name in ("wifi_retries", "wifi_missed", "rx_errors", "tx_errors", "rx_dropped", "tx_dropped"):
            if name in said:                                 # counted since the start: what is new since the last look
                new, self.counts[name] = said[name] - self.counts.get(name, said[name]), said[name]
                said[name] = max(0, new)
        if not self.busy():
            router = (self.was or {}).get("router")
            told, way = await asyncio.gather(
                self._run("ping", "-n", "-c", "4", "-i", "0.3", "-W", "1", router) if router else asyncio.sleep(0, ""), self.probe())
            said |= {**pinged(told), **way}
        self.tell("net", said)

    async def run(self):
        next_at = 0.0
        while True:
            if self.wanted():
                try:
                    await self.look()
                    if time.monotonic() >= next_at:
                        next_at = time.monotonic() + SAMPLE_S
                        await self.sample()
                except Exception:                            # noqa: BLE001
                    log.exception("the network could not be looked at")
            await asyncio.sleep(LOOK_S)
