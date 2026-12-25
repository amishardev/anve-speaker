"""The person's small apps, kept on this box (part G of docs/box-cloud-agreement.md, M1 of docs/mini-apps-plan.md).

A light app has no program here: only its rows. This keeps them, one SQLite file an app, and
opens its own line to the cloud, over which the person's pages and ANVE read and change them:

    python -m anvebox_agent.cloud.apps --cloud https://box.anveai.com --identity FILE --folder DIR

- **Nothing is lost when the plug is pulled.** A change is answered only once it's on the card
  (`synchronous=FULL`), and a change sent twice is made once: each carries its own number.
- **What is on the card is locked.** Every row is sealed with the app's own key, which the cloud
  gives over the line and which is only ever held in memory here.
- **It runs apart from the speaker**, as a user of its own, so ANVE's voice never waits for it.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import random
import re
import signal
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidURI

from ..identity import Identity, b64u_decode
from .dial import dial

log = logging.getLogger("anvebox.apps")

PROTOCOL = 1
APP_ID = re.compile(r"[0-9a-f]{32}")
NUMBER = re.compile(r"[A-Za-z0-9_-]{1,64}")  # of a change, and of a row
MESSAGE_MAX = 4 * 1024 * 1024
ROWS_MAX = 5000  # rows in one app
APPS_MAX = 200
DONE_KEPT = 1000  # the numbers of the latest changes, so that one sent twice is made once
AGAIN = (2.0, 5.0, 15.0, 30.0, 60.0)  # seconds before calling again
NO_OWNER = 300.0  # a box nobody has added asks again this often
DEAD_AFTER = 45.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS about (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rows (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, sealed BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS done (seq INTEGER PRIMARY KEY AUTOINCREMENT, number TEXT NOT NULL UNIQUE);
"""


class AppProblem(Exception):
    """Something that can't be done; its text is the code the cloud gets."""


class AppFiles:
    """The apps' files in one folder. Every call opens, changes and closes: there are few, and a file that is
    closed can't be left half open by a pulled plug."""

    def __init__(self, folder: Path) -> None:
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.keys: dict[str, AESGCM] = {}

    def unlock(self, app: str, key: bytes) -> None:
        self.keys[app] = AESGCM(key)

    def lock_all(self) -> None:
        self.keys.clear()

    # ------------------------------------------------------------ files

    def _path(self, app: str) -> Path:
        if not isinstance(app, str) or not APP_ID.fullmatch(app):
            raise AppProblem("bad_app")
        return self.folder / f"{app}.db"

    def _open(self, app: str, make: bool = False) -> sqlite3.Connection:
        path = self._path(app)
        if app not in self.keys:
            raise AppProblem("locked")
        if not path.exists():
            if not make:
                raise AppProblem("unknown_app")
            if len(list(self.folder.glob("*.db"))) >= APPS_MAX:
                raise AppProblem("too_many")
        db = sqlite3.connect(path, isolation_level=None, timeout=10)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")  # on the card before it's answered
            db.executescript(SCHEMA)
        except sqlite3.DatabaseError:
            db.close()
            raise
        return db

    def _seal(self, app: str, row: str, what: dict) -> bytes:
        nonce = os.urandom(12)
        return nonce + self.keys[app].encrypt(nonce, json.dumps(what, ensure_ascii=False).encode(), f"{app}/{row}".encode())

    def _unseal(self, app: str, row: str, sealed: bytes) -> dict:
        try:
            return json.loads(self.keys[app].decrypt(sealed[:12], sealed[12:], f"{app}/{row}".encode()))
        except (InvalidTag, ValueError) as error:
            raise AppProblem("damaged") from error

    @staticmethod
    def _rev(db: sqlite3.Connection) -> int:
        found = db.execute("SELECT value FROM about WHERE name = 'rev'").fetchone()
        return int(found[0]) if found else 0

    @staticmethod
    def _set_rev(db: sqlite3.Connection, rev: int) -> None:
        db.execute("INSERT INTO about VALUES ('rev', ?) ON CONFLICT (name) DO UPDATE SET value = excluded.value", (str(rev),))

    # ------------------------------------------------------------ what the cloud asks for

    def rev(self, app: str) -> int | None:
        """How many changes the app has seen, or None when it isn't here (or can't be read: it's then put afresh)."""
        try:
            with closing(self._open(app)) as db:
                first = db.execute("SELECT id, sealed FROM rows ORDER BY seq LIMIT 1").fetchone()
                if first:
                    self._unseal(app, first[0], first[1])
                return self._rev(db)
        except AppProblem as problem:
            if str(problem) in ("unknown_app", "damaged"):
                return None
            raise
        except sqlite3.DatabaseError:
            return None

    def everything(self, app: str) -> dict:
        with closing(self._open(app)) as db:
            db.execute("BEGIN")
            lists: dict[str, list] = {}
            for row, sealed in db.execute("SELECT id, sealed FROM rows ORDER BY seq"):
                kept = self._unseal(app, row, sealed)
                lists.setdefault(kept["list"], []).append({**kept["row"], "id": row})
            return {"rev": self._rev(db), "rows": lists}

    def put(self, app: str, rows: dict, rev: int) -> int:
        """The whole app, as the cloud has it: a new app, or one given back after a new card. The old file goes
        only once the new one is whole."""
        path, fresh = self._path(app), self._path(app).with_suffix(".new")
        if not isinstance(rows, dict) or not isinstance(rev, int) or sum(len(one) for one in rows.values()) > ROWS_MAX:
            raise AppProblem("bad_rows")
        if app not in self.keys:
            raise AppProblem("locked")
        if not path.exists() and len(list(self.folder.glob("*.db"))) >= APPS_MAX:
            raise AppProblem("too_many")
        self._away(fresh)
        with closing(sqlite3.connect(fresh, isolation_level=None)) as db:
            db.execute("PRAGMA synchronous=FULL")
            db.executescript(SCHEMA)
            db.execute("BEGIN")
            for name, every in rows.items():
                for row in every:
                    number = self._number(row.get("id"))
                    what = {key: value for key, value in row.items() if key != "id"}
                    db.execute("INSERT INTO rows (id, sealed) VALUES (?, ?)",
                               (number, self._seal(app, number, {"list": name, "row": what})))
            self._set_rev(db, rev)
            db.execute("COMMIT")
        for leftover in (Path(f"{path}-wal"), Path(f"{path}-shm")):
            leftover.unlink(missing_ok=True)
        os.replace(fresh, path)
        self._settle()
        return rev

    def change(self, app: str, number: str, op: dict) -> int:
        """One change, made once. Returns the app's new count."""
        number = self._number(number)
        row, what = self._number(op.get("row")), op.get("what")
        with closing(self._open(app)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                if db.execute("SELECT 1 FROM done WHERE number = ?", (number,)).fetchone():
                    db.execute("ROLLBACK")
                    return self._rev(db)
                was = db.execute("SELECT sealed FROM rows WHERE id = ?", (row,)).fetchone()
                if what == "add":
                    if was is not None or not isinstance(op.get("given"), dict) or not isinstance(op.get("list"), str):
                        raise AppProblem("bad_change")
                    if db.execute("SELECT count(*) FROM rows").fetchone()[0] >= ROWS_MAX:
                        raise AppProblem("too_many_rows")
                    db.execute("INSERT INTO rows (id, sealed) VALUES (?, ?)",
                               (row, self._seal(app, row, {"list": op["list"], "row": op["given"]})))
                elif what == "change":
                    if not isinstance(op.get("given"), dict):
                        raise AppProblem("bad_change")
                    if was is not None:  # one taken out meanwhile stays out
                        kept = self._unseal(app, row, was[0])
                        kept["row"].update(op["given"])
                        db.execute("UPDATE rows SET sealed = ? WHERE id = ?", (self._seal(app, row, kept), row))
                elif what == "remove":
                    db.execute("DELETE FROM rows WHERE id = ?", (row,))
                else:
                    raise AppProblem("bad_change")
                rev = self._rev(db) + 1
                self._set_rev(db, rev)
                db.execute("INSERT INTO done (number) VALUES (?)", (number,))
                db.execute("DELETE FROM done WHERE seq <= (SELECT max(seq) FROM done) - ?", (DONE_KEPT,))
                db.execute("COMMIT")
                return rev
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise

    def drop(self, app: str) -> None:
        """The app is deleted, for good."""
        path = self._path(app)
        self._away(path)
        self._away(path.with_suffix(".new"))
        self.keys.pop(app, None)
        self._settle()

    @staticmethod
    def _away(path: Path) -> None:
        for one in (path, Path(f"{path}-wal"), Path(f"{path}-shm"), Path(f"{path}-journal")):
            one.unlink(missing_ok=True)

    def _settle(self) -> None:
        """A renamed or deleted file is only sure once its folder is on the card too."""
        if os.name == "nt":
            return
        folder = os.open(self.folder, os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)

    @staticmethod
    def _number(value: object) -> str:
        if not isinstance(value, str) or not NUMBER.fullmatch(value):
            raise AppProblem("bad_number")
        return value

    def do(self, asked: dict) -> dict:
        """One of the cloud's requests; its answer."""
        what, app = asked.get("what"), asked.get("app")
        try:
            if what == "open":
                self._path(app)
                try:
                    key = b64u_decode(asked["key"])
                except (KeyError, ValueError, TypeError, AttributeError) as error:
                    raise AppProblem("bad_key") from error
                if len(key) != 32:
                    raise AppProblem("bad_key")
                self.unlock(app, key)
                return {"ok": True, "rev": self.rev(app)}
            if what == "all":
                return {"ok": True, **self.everything(app)}
            if what == "put":
                return {"ok": True, "rev": self.put(app, asked.get("rows"), asked.get("rev"))}
            if what == "change":
                op = asked.get("op")
                return {"ok": True, "rev": self.change(app, asked.get("number"), op if isinstance(op, dict) else {})}
            if what == "drop":
                self.drop(app)
                return {"ok": True}
            return {"ok": False, "error": "unknown_request"}
        except AppProblem as problem:
            return {"ok": False, "error": str(problem)}
        except (sqlite3.Error, OSError, ValueError, AttributeError, TypeError) as error:
            log.warning("an app's %s failed: %s", what if isinstance(what, str) else "request", type(error).__name__)
            return {"ok": False, "error": "failed"}


def apps_url(cloud_url: str) -> str:
    """https://cloud.example -> wss://cloud.example/box/v1/apps"""
    base = cloud_url.strip().rstrip("/")
    if base.startswith("https://"):
        base = "wss://" + base[len("https://"):]
    elif base.startswith("http://"):
        base = "ws://" + base[len("http://"):]
    return base + "/box/v1/apps"


async def one_line(cloud_url: str, identity: Identity, files: AppFiles, *, open_timeout: float = 15.0) -> str:
    """One connection, until it ends. Returns why: "closed", "no_owner", "refused" or "unreachable"."""
    url, ready = apps_url(cloud_url), False
    try:
        line = await dial(url, open_timeout, DEAD_AFTER)
        async with connect(url, sock=line, open_timeout=open_timeout, ping_interval=20, ping_timeout=20,
                           max_size=MESSAGE_MAX) as ws:
            first = json.loads(await asyncio.wait_for(ws.recv(), open_timeout))
            nonce = first.get("nonce") if isinstance(first, dict) and first.get("type") == "challenge" else None
            if not isinstance(nonce, str):
                return "refused"
            await ws.send(json.dumps({"type": "hello", "protocol": PROTOCOL, "device_id": identity.device_id,
                                      "signature": identity.sign_apps_challenge(nonce)}))
            async for text in ws:
                asked = json.loads(text)
                if not isinstance(asked, dict):
                    return "refused"
                if asked.get("type") == "ready":
                    ready = True
                    log.info("the apps' line is open")
                elif asked.get("type") == "do":  # one after another, in the order they came
                    done = await asyncio.to_thread(files.do, asked)
                    await ws.send(json.dumps({"type": "done", "id": asked.get("id"), **done}, ensure_ascii=False))
            return "closed" if ready else "refused"
    except ConnectionClosed as closed:
        code = closed.rcvd.code if closed.rcvd is not None else None
        if code == 4403:
            return "no_owner"
        if code in (4400, 4401):
            log.warning("the cloud refused the apps' line (%s: %s)", code, closed.rcvd.reason)
            return "refused"
        return "closed" if ready else "unreachable"
    except (OSError, asyncio.TimeoutError, InvalidHandshake, InvalidURI, ValueError):
        return "unreachable"
    finally:
        files.lock_all()  # the keys are only here while the line is


async def keep_line(cloud_url: str, identity: Identity, files: AppFiles) -> None:
    """The line, opened again whenever it ends."""
    tries = 0
    while True:
        began = time.monotonic()
        why = await one_line(cloud_url, identity, files)
        tries = 0 if time.monotonic() - began > 60 else tries + 1
        wait = NO_OWNER if why == "no_owner" else AGAIN[-1] * 5 if why == "refused" else AGAIN[min(tries, len(AGAIN) - 1)]
        log.info("the apps' line ended (%s); again in about %d s", why, wait)
        await asyncio.sleep(wait * random.uniform(0.8, 1.2))


def main() -> int:
    from ..redact import Secret

    ask = argparse.ArgumentParser(description="Keeps the person's small apps on this box.")
    ask.add_argument("--cloud", required=True)
    ask.add_argument("--identity", type=Path, help="else systemd's credential of that name")
    ask.add_argument("--folder", type=Path, required=True)
    given = ask.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s", stream=sys.stdout)
    path = given.identity or Path(os.environ["CREDENTIALS_DIRECTORY"]) / "identity"
    kept = json.loads(path.read_text(encoding="utf-8"))
    identity = Identity(device_id=kept["device_id"], setup_password=Secret(kept["setup_password"]),
                        claim_secret=Secret(kept["claim_secret"]), device_key=Secret(kept["device_key"]))

    async def run() -> None:
        work = asyncio.current_task()
        for one in (signal.SIGINT, signal.SIGTERM):
            try:
                asyncio.get_running_loop().add_signal_handler(one, work.cancel)
            except (NotImplementedError, RuntimeError):
                pass
        await keep_line(given.cloud, identity, AppFiles(given.folder))

    try:
        asyncio.run(run())
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
