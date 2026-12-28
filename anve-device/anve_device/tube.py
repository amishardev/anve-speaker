"""What ANVE finds on YouTube, played by this speaker (the ANVE Box cloud's D313, part E of the agreement).

ANVE works out what the person wants to hear and the cloud finds it; the speaker only plays it: in
YouTube's own player, on a page of that cloud (/player?box=1), in a tab of the speaker's own browser.
The page stays open, so a song begins in one to two seconds instead of eight. It has to come from the
cloud's address: from this machine's own, YouTube refuses most labels' songs.

    do({"do": "play", "one": {"id", "title", "by"}, "others": [...], "similar": true, "from": 0})
    do({"do": "pause" | "resume" | "stop" | "next" | "previous" | "another" | "seek" | "repeat" | "speed" | "sleep"})
    now         what plays or is paused, as the page says it, or None
    on_change   told (now, why) each time that changes: started, paused, resumed, moved, ended, stopped, failed

How loud it is and how muffled is set in YouTube's frame itself, by a filter and a gain of our own
between its sound and the loudspeaker: smooth, and fine enough for the low levels a speaker close to
its microphone needs (YouTube's own volume has whole percents only). Where that can't be set up, its
own volume does it, without the muffling.
"""
import asyncio
import json
import logging
import time
import urllib.parse
import urllib.request

import websockets

from .screen import session

log = logging.getLogger("anve.tube")
OWN_LEVEL = 35                     # YouTube's own volume: quiet enough to be talked over
READY_S = 25.0                     # the page and YouTube's player in it, on a slow line
AGAIN_S = 60.0                     # between tries to have the page open while nothing plays
START_S = 15.0                     # after the speaker starts, before the first
FRESH_S = 6 * 3600.0               # a page older than this is loaded anew once nothing plays
RESTARTS = 3                       # times an hour a song goes on by itself after its browser or page stopped
FRAME_S = 12.0                     # until the box's own screen has put the player into its page
FADE_S = 6.0                       # "off in 20 minutes" fades out
ORDERS = ("play", "add", "pause", "resume", "stop", "next", "previous", "another", "seek", "repeat", "speed", "sleep")

# In YouTube's frame: its <video> through a low-pass filter (wide open, or 500 Hz: "from the next
# room", see skills._DUCK_JS) and a gain. Set up once for each <video>, and only if the page's audio
# engine really runs; YouTube keeps the same <video> from song to song.
_LEVEL_JS = """(async (gain, muffled, over) => {
  try { const m = document.getElementById('movie_player'); m?.setPlaybackQualityRange?.('tiny', 'tiny') } catch (e) {}   // nobody watches
  const v = document.querySelector('video');
  if (!v) return 'no video';
  if (!v._anve && !v._anveNo) {
    let c = null;
    try {
      c = new AudioContext();
      await Promise.race([c.resume(), new Promise((r) => setTimeout(r, 500))]);
      if (c.state !== 'running') throw new Error(c.state);
      const f = c.createBiquadFilter(), g = c.createGain();
      f.type = 'lowpass'; f.frequency.value = 20000; f.Q.value = 0.5; g.gain.value = 0;
      f.connect(g); g.connect(c.destination);
      c.createMediaElementSource(v).connect(f);
      v._anve = { c, f, g };
    } catch (e) { v._anveNo = String(e); try { c.close() } catch (e2) {} }
  }
  if (!v._anve) return 'no: ' + v._anveNo;
  const { c, f, g } = v._anve, t = c.currentTime;
  if (c.state !== 'running') c.resume();
  for (const [p, to, how] of [[g.gain, gain, over / 3], [f.frequency, muffled ? 500 : 20000, 0.06]]) {
    p.cancelScheduledValues(t); p.setTargetAtTime(to, t, how);
  }
  return 'ok';
})(%s, %s, %s)"""


class _Line:
    """One DevTools connection to a page: calls by number, everything else to `on_event`."""

    def __init__(self, ws, on_event):
        self.ws, self.on_event = ws, on_event
        self.n, self.waiting = 0, {}

    async def run(self):
        try:
            async for raw in self.ws:
                m = json.loads(raw)
                if "id" in m:
                    waiting = self.waiting.pop(m["id"], None)
                    if waiting and not waiting.done():
                        waiting.set_result(m)
                else:
                    self.on_event(m.get("method"), m.get("params") or {})
        except (websockets.WebSocketException, OSError):
            pass
        finally:
            for waiting in self.waiting.values():
                if not waiting.done():
                    waiting.set_exception(ConnectionError("the page is gone"))

    async def call(self, method: str, session: str | None = None, timeout: float = 10.0, **params) -> dict:
        self.n += 1
        n, answer = self.n, asyncio.get_running_loop().create_future()
        self.waiting[n] = answer
        try:
            await self.ws.send(json.dumps({"id": n, "method": method, "params": params,
                                           **({"sessionId": session} if session else {})}))
            m = await asyncio.wait_for(answer, timeout)
        except websockets.WebSocketException as e:
            raise ConnectionError("the page is gone") from e
        finally:
            self.waiting.pop(n, None)
        if "error" in m:
            raise RuntimeError(m["error"].get("message", "refused"))
        return m.get("result", {})


class Tube:
    def __init__(self, browser, page: str, on_change=None):
        self.browser, self.page = browser, page        # skills.Browser; .../player?box=1
        self.on_change = on_change or (lambda now, why: None)
        self.now: dict | None = None
        self.heard_at = 0.0                            # when the page said so (time.monotonic)
        self.gain, self.muffled = 1.0, False
        self._line: _Line | None = None
        self._run = self._sleeper = None
        self._frame = ""                               # YouTube's frame, as a DevTools session of its own
        self.framed = False                            # the player is part of the box's own screen (screen.py)
        self._opened = 0.0
        self._tried = time.monotonic() - AGAIN_S + START_S
        self._loading = False                          # asked for, and not begun yet
        self._opening, self._doing = asyncio.Lock(), asyncio.Lock()
        self._mixes = self._repeats = False            # of what plays, to go on with after a restart
        self._restarts: list = []
        self._tasks: set = set()

    # ---------- what plays ----------

    @property
    def playing(self) -> bool:
        return self._loading or self.now is not None and not self.now["paused"]

    @property
    def paused(self) -> bool:
        return not self._loading and self.now is not None and self.now["paused"]

    def told(self) -> dict | None:
        """What plays, with where it is by now."""
        if self.now is None:
            return None
        moved = 0 if self.now["paused"] or self.now.get("live") else time.monotonic() - self.heard_at
        at = self.now.get("position", 0) + moved
        return {**self.now, "position": int(min(at, self.now.get("length") or at))}

    def _said(self, message: dict):
        now = message.get("now")
        if not isinstance(now, dict):
            return
        why = now.get("why")
        if why not in ("paused", "resumed", "moved"):
            self._loading = False
        if why in ("ended", "stopped", "failed"):
            if self._sleeper and why != "failed":
                self._sleeper.cancel()
            self.now = None
        else:
            if why == "tap":                           # this browser is started so that sound needs no tap
                log.warning("YouTube's player waits for a tap that nobody can give")
            self.now, self.heard_at = {**now, "paused": bool(now.get("paused"))}, time.monotonic()
        log.info("%s%s", why, " (%s)" % now["id"] if now.get("id") else "")     # its id, never its name
        if why == "started":
            self._spawn(self._set_level(0.9))
        self._tell(why, now)

    def _tell(self, why: str, now: dict | None = None):
        try:
            self.on_change(self.told() if self.now else {**now, "why": "failed"} if why == "failed" and now else None, why)
        except Exception:                              # noqa: BLE001
            log.exception("what plays could not be told")

    # ---------- the page ----------

    def _spawn(self, coro):
        task = asyncio.create_task(self._quietly(coro))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _quietly(coro):
        try:
            await coro
        except (ConnectionError, RuntimeError, asyncio.TimeoutError) as e:
            log.info("the player's page didn't answer (%s)", type(e).__name__)

    @property
    def open(self) -> bool:
        return self._line is not None

    async def _js(self, code: str, frame: bool = False, timeout: float = 10.0):
        if self._line is None:
            raise ConnectionError("no page")
        r = await self._line.call("Runtime.evaluate", self._frame if frame else None, timeout, expression=code,
                                  returnByValue=True, awaitPromise=True, userGesture=True)
        if "exceptionDetails" in r:
            raise RuntimeError(r["exceptionDetails"].get("text", "a script failed"))
        return (r.get("result") or {}).get("value")

    def _tab(self) -> dict | None:
        """The player's page: a tab of its own, or a frame in the page of the box's own screen."""
        want = self.page.split("://", 1)[-1]
        there = [t for t in self.browser._targets() if want in t.get("url", "")]
        frame = next((t for t in there if t.get("type") == "iframe"), None)
        self.framed = frame is not None
        return frame or next((t for t in there if t.get("type") == "page"), None)

    async def _framed_tab(self) -> dict | None:
        """The screen's page makes the frame by itself, a moment after it has opened."""
        end = time.monotonic() + FRAME_S
        while (tab := await asyncio.to_thread(self._tab)) is None and time.monotonic() < end:
            await asyncio.sleep(0.5)
        return tab

    def _new_tab(self) -> dict:
        address = f"http://127.0.0.1:{self.browser.port}/json/new?{urllib.parse.quote(self.page, safe=':/?=&')}"
        with urllib.request.urlopen(urllib.request.Request(address, method="PUT"), timeout=5) as r:
            return json.load(r)

    async def _hears(self, seconds: float) -> bool:
        end = time.monotonic() + seconds
        while not await self._js("window.anve?.now().ready === true"):
            if time.monotonic() > end:
                return False
            await asyncio.sleep(0.2)
        return True

    async def ready(self) -> bool:
        """The page is open and YouTube's player in it can hear. Opens the browser and the page if need be."""
        async with self._opening:
            if self._line is not None and await self._hears(READY_S):
                return True
            await self._drop()
            self._tried = time.monotonic()
            if not await self.browser.ensure():
                return False
            try:
                tab = await (self._framed_tab() if session() else asyncio.to_thread(self._tab))
                found = tab is not None
                if tab is None and session():
                    raise OSError("the screen has no player")
                tab = tab or await asyncio.to_thread(self._new_tab)
                ws = await websockets.connect(tab["webSocketDebuggerUrl"], max_size=4 * 1024 * 1024, open_timeout=5,
                                              ping_interval=None)
            except (OSError, ValueError, KeyError, websockets.WebSocketException, asyncio.TimeoutError) as e:
                log.warning("the player's page could not be opened (%s)", type(e).__name__)
                return False
            self._frame = ""
            line = self._line = _Line(ws, self._event)
            self._run = asyncio.create_task(self._watch(line))
            try:
                await line.call("Runtime.enable")      # without it the binding below stays silent
                await line.call("Runtime.addBinding", name="anveSays")
                await line.call("Target.setAutoAttach", autoAttach=True, waitForDebuggerOnStart=False, flatten=True)
                if found:                              # left by an earlier run of this program: begin anew
                    await self._load(line)
                if await self._hears(READY_S):
                    self._opened = time.monotonic()
                    log.info("the player's page is ready (%.1f s)", self._opened - self._tried)
                    return True
                log.warning("YouTube's player did not get ready in %.0f s", READY_S)
            except (ConnectionError, RuntimeError, asyncio.TimeoutError) as e:
                log.warning("the player's page did not get ready (%s)", type(e).__name__)
            await self._drop()
            return False

    async def _load(self, line: _Line):
        """The player's page once more. A frame goes there by itself: DevTools' own ways are for whole tabs."""
        if self.framed:
            await line.call("Runtime.evaluate", expression="location.replace(%s)" % json.dumps(self.page))
            await asyncio.sleep(0.5)
        else:
            await line.call("Page.navigate", url=self.page)

    async def _drop(self):
        line, self._line = self._line, None
        if line is not None:
            try:
                if not self.framed:
                    await line.call("Page.close", timeout=2)
            except (ConnectionError, RuntimeError, asyncio.TimeoutError):
                pass
            await line.ws.close()

    def _event(self, method: str, params: dict):
        if method == "Runtime.bindingCalled" and params.get("name") == "anveSays":
            try:
                self._said(json.loads(params.get("payload") or "{}"))
            except ValueError:
                pass
        elif method == "Target.attachedToTarget" and (params.get("targetInfo") or {}).get("type") == "iframe":
            self._frame = params.get("sessionId") or ""
        elif method == "Target.detachedFromTarget" and params.get("sessionId") == self._frame:
            self._frame = ""

    async def _watch(self, line: _Line):
        """Reads the page until it is gone. What played then goes on from its place, in a new one."""
        await line.run()
        if self._line is not line:
            return                                     # closed here
        self._line, self._loading = None, False
        was = self.told()
        self.now = None
        if was is None:
            log.info("the player's page is gone")
            return
        now = time.monotonic()
        self._restarts = [t for t in self._restarts if now - t < 3600]
        if was["paused"] or len(self._restarts) >= RESTARTS:
            self._tell("stopped")
            return
        self._restarts.append(now)
        log.warning("the browser stopped in the middle of a song: starting it again")
        one = {key: was.get(key) for key in ("id", "title", "by")}
        again = {"do": "play", "one": one, "similar": self._mixes, "repeat": self._repeats,
                 "from": 0 if was.get("live") else was["position"]}
        if not await self.do(again):
            self._tell("failed", was)

    async def check(self):
        """Every few seconds, from the speaker (main.media_watch): the page is open before it is needed,
        and loaded anew now and then, so that the cloud's newer one is taken."""
        now = time.monotonic()
        if self._line is None and self.now is None and now - self._tried >= AGAIN_S and not self._opening.locked():
            await self.ready()
        elif self._line is not None and self.now is None and now - self._opened > FRESH_S:
            self._opened = now
            await self._quietly(self._load(self._line))

    # ---------- how loud ----------

    async def level(self, gain: float, muffled: bool = False, over: float = 0.25):
        """1.0: as loud as it gets; muffled: as if from the next room."""
        if (gain, muffled) == (self.gain, self.muffled):
            return
        self.gain, self.muffled = gain, muffled
        if self.now is not None:
            await self._quietly(self._set_level(over))

    async def _set_level(self, over: float):
        if self._line is None:
            return
        done = "no frame of its own"
        if self._frame:
            level = _LEVEL_JS.replace("'tiny', 'tiny'", "'small', 'small'") if self.framed else _LEVEL_JS       # somebody watches
            done = await self._js(level % (round(self.gain, 5), "true" if self.muffled else "false", over), frame=True)
        whole = OWN_LEVEL if done == "ok" else max(1, round(OWN_LEVEL * self.gain))
        if done != "ok":
            log.info("the music's level goes through YouTube's own volume (%s)", done)
        await self._js("anve.volume({level: %d})" % whole)

    # ---------- what it is told ----------

    async def do(self, order: dict) -> bool:
        """One of ORDERS. False: it could not be done."""
        async with self._doing:                        # in the order they came
            try:
                return await self._do(dict(order))
            except (ConnectionError, RuntimeError, asyncio.TimeoutError) as e:
                log.warning("%s did not reach the player (%s)", order.get("do"), type(e).__name__)
                return False

    async def _do(self, order: dict) -> bool:
        do = order.pop("do", "")
        if do not in ORDERS:
            return False
        if do == "sleep":
            return self._sleep_in(float(order.get("minutes") or 0))
        if do == "play":
            if not await self.ready():
                return False
            await self._js("anve.volume({level: %d})" % max(1, round(OWN_LEVEL * self.gain)))   # until the finer one is set
            if not self.framed:
                await self._line.call("Page.bringToFront")   # a video in a hidden page may never begin
            self._mixes, self._repeats = bool(order.get("similar")), bool(order.pop("repeat", False))
            self._loading = True
            given = {key: order[key] for key in ("one", "others", "similar", "from") if key in order}
            await self._js("anve.play(%s)" % json.dumps(given))
            if self._repeats:
                await self._js("anve.repeat({on: true})")
            return True
        if self._loading and do == "pause":
            do = "stop"                                # not begun yet: it never will
        if self._line is None or (self.now is None and do != "stop"):
            return False
        if do == "stop" and self._sleeper:
            self._sleeper.cancel()
        if do == "repeat":
            self._repeats = order.get("on") is not False
        return await self._js("(%s) !== false" % f"anve.{do}({json.dumps(order)})") is not False

    def _sleep_in(self, minutes: float) -> bool:
        if self._sleeper:
            self._sleeper.cancel()
            self._sleeper = None
        if minutes > 0:
            self._sleeper = asyncio.create_task(self._sleep(minutes * 60))
        return True

    async def _sleep(self, seconds: float):
        await asyncio.sleep(max(0.0, seconds - FADE_S))
        gain, muffled = self.gain, self.muffled
        await self.level(0.0, muffled, over=FADE_S / 2)
        await asyncio.sleep(FADE_S)
        self._sleeper = None                           # or the stop below would cancel this
        await self.do({"do": "stop"})
        self.gain, self.muffled = gain, muffled

    async def close(self):
        for task in (self._sleeper, *self._tasks):
            if task:
                task.cancel()
        await self._drop()
