"""When backups are made, and the ones kept on the site's machine.

A backup can go to two places, and to both at once:

* on the server itself, in its ``backups`` folder and out of its own disk space. The
  hoster keeps those (hoster/backup.py);
* on this machine, in a folder an admin chooses. The hoster makes the same .zip, this
  module fetches it and keeps a list of them in the database.

How many of each a server may have is decided by its plan, or an admin: 0 is none and
-1 is no limit. Its owner decides whether and how often they are made. The newest
automatic backup replaces the oldest; ones made by hand stay until someone deletes them.

One hoster works on one backup at a time, so a machine full of servers isn't busy with
all of them at once.
"""
import json
import os
import re
import shutil
import threading
import time
import zipfile
from calendar import timegm
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import config as site_cfg
import copies
import db
import fleet
from hosters import HosterError, Remote

NEEDS = (0, 6, 0)
DEFAULTS = {"auto": True, "every": 30, "server": True, "site": True}
EVERY = ((15, "15 minutes"), (30, "30 minutes"), (60, "hour"), (120, "2 hours"), (360, "6 hours"),
         (720, "12 hours"), (1440, "day"))
READY = ("running", "stopped", "crashed")
MARKER = ".mchoster-backups"          # in a folder an admin chose: tells it from an unmounted drive
SPARE = 5 * 1024 ** 3

_pool = ThreadPoolExecutor(6)
_working: dict[int, dict] = {}        # server id -> {"hoster", "text", "pct"}
_not_before: dict[int, float] = {}
_lock = threading.Lock()


class BackupError(RuntimeError):
    pass


def settings(server) -> dict:
    return {**DEFAULTS, **json.loads(server["backup_cfg"] or "{}")}


def places(server) -> tuple[bool, bool]:
    """(on the server, on this machine)"""
    s = settings(server)
    return s["server"] and server["backups"] != 0, s["site"] and server["site_backups"] != 0


def able(hoster_id) -> bool:
    version = fleet.hoster_state(hoster_id)["capacity"].get("version", "0")
    return tuple(int(n) for n in version.split(".") if n.isdigit()) >= NEEDS


def _get(server_id):
    return db.one("SELECT * FROM servers WHERE id=?", server_id)


def _remote(server) -> Remote:
    return Remote(db.one("SELECT * FROM hosters WHERE id=?", server["hoster_id"]), server["hoster_server_id"])


# ------------------------------------------------------- folders on this machine

def standard_folder() -> Path:
    return site_cfg.DATA_DIR / "backups"


def clean_folder(text: str) -> str:
    """Check and prepare a folder an admin entered. '' stands for the usual one."""
    text = text.strip()
    if not text:
        return ""
    path = Path(text)
    if not path.is_absolute() or ".." in path.parts or "\0" in text:
        raise BackupError("Enter the full path of a folder, starting with /.")
    path = Path(os.path.realpath(path))
    if path == standard_folder():
        return ""
    if path == Path("/"):
        raise BackupError("Choose a folder, not the whole disk.")
    if path.is_relative_to(site_cfg.PROJECT_DIR):
        raise BackupError("Backups can't go into mchoster's own folder. Choose another one.")
    if not path.is_dir():
        if path.exists() or not path.parent.is_dir():
            raise BackupError(f"There is no folder {path} on this machine.")
        try:
            path.mkdir()
        except OSError as exc:
            raise BackupError(f"{path} can't be created ({exc.strerror}).") from exc
    try:
        (path / MARKER).write_text("mchoster keeps backups here. If this file is missing, it takes the "
                                   "drive for disconnected and makes none.\n")
    except OSError as exc:
        raise BackupError(f"The site can't write to {path} ({exc.strerror}).") from exc
    return str(path)


def folder(server) -> Path:
    chosen = server["backup_dir"] or site_cfg.get("backup_dir") or ""
    if chosen and not (Path(chosen) / MARKER).is_file():
        raise BackupError(f"The backup folder {chosen} isn't there. Is its drive connected?")
    name = re.sub(r"[^a-z0-9]+", "-", server["name"].lower()).strip("-")[:40]
    path = Path(chosen or standard_folder()) / f"{server['id']}-{name or 'server'}"
    old = db.one("SELECT path FROM backups WHERE server_id=? ORDER BY id DESC LIMIT 1", server["id"])
    if old and Path(old["path"]).parent.parent == path.parent:
        path = Path(old["path"]).parent       # it was renamed since
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def on_site(server_id) -> list:
    return db.all("SELECT * FROM backups WHERE server_id=? ORDER BY at DESC, id DESC", server_id)


def find(server_id, name):
    row = db.one("SELECT * FROM backups WHERE server_id=? AND name=?", server_id, name)
    if not row:
        raise BackupError("There is no such backup.")
    return row


def _drop(row):
    try:
        Path(row["path"]).unlink(missing_ok=True)
    except OSError as exc:
        raise BackupError(f"The backup can't be deleted ({exc.strerror}).") from exc
    db.run("DELETE FROM backups WHERE id=?", row["id"])


def remove(server, place, name):
    if place == "site":
        _drop(find(server["id"], name))
    else:
        _remote(server).remove_backup(name)
    forget(server["id"])


def remove_all(server_id):
    """The server is gone."""
    for row in on_site(server_id):
        parent = Path(row["path"]).parent
        try:
            _drop(row)
            parent.rmdir()                    # only works once it is empty
        except (BackupError, OSError):
            db.run("DELETE FROM backups WHERE id=?", row["id"])


def forget(server_id):
    """The next backup is made even if nobody did anything since the last one."""
    db.run("UPDATE servers SET backup_mark='' WHERE id=?", server_id)
    _not_before.pop(server_id, None)


# ------------------------------------------------------------------- making one

def _full(have, keep) -> bool:
    return 0 <= keep <= sum(b["kind"] == "manual" for b in have)


def _fetch(server, remote, name):
    size = 0
    target = folder(server) / name
    part = target.with_name(f".{name}.part")
    try:
        with remote.open_backup(name, outside=True) as resp:
            size = int(resp.headers["Content-Length"])
            if shutil.disk_usage(target.parent).free < size + SPARE:
                raise BackupError("The disk for backups on the site's machine is full.")
            with open(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as fh:
                shutil.copyfileobj(resp, fh, 1 << 20)
                fh.flush()
                os.fsync(fh.fileno())
        if part.stat().st_size != size or not zipfile.is_zipfile(part):
            raise BackupError("The backup didn't arrive complete.")
        os.replace(part, target)
    except OSError as exc:
        raise BackupError(f"The backup can't be saved on the site's machine ({exc.strerror or exc}).") from exc
    finally:
        part.unlink(missing_ok=True)
    kind, _, when = name.removesuffix(".zip").partition("_")
    db.run("INSERT INTO backups (server_id, name, path, size, at, kind) VALUES (?,?,?,?,?,?)", server["id"], name,
           str(target), size, timegm(time.strptime(when, "%Y-%m-%d_%H-%M-%S")), kind)


def _prune(server):
    keep = server["site_backups"]
    while keep >= 0 and len(rows := on_site(server["id"])) > keep:
        autos = [r for r in rows if r["kind"] == "auto"]
        if not autos or len(rows) == 1:
            break
        _drop(autos[-1])


def _follow(remote, progress):
    """Wait for the hoster's job, passing on how far it is."""
    while job := remote.info().get("job"):
        progress.update(text=job["text"], pct=job["pct"])
        time.sleep(1)


def _make(server, kind, progress):
    here, away = places(server)
    remote = _remote(server)
    full = []
    if here and _full(remote.backups()["backups"], server["backups"]):
        here = False
        full.append("on the server")
    if away and _full(on_site(server["id"]), server["site_backups"]):
        away = False
        full.append("on the site's machine")
    problem = f"Every place for a backup {' and '.join(full)} holds one made by hand, and those are never " \
              "replaced. Delete one to make room." if full else ""
    if not here and not away:
        raise BackupError(problem or "Backups are turned off for this server.")
    if away:
        folder(server)                        # complain before the work, not after
    unless = server["backup_mark"] if kind == "auto" and not (away and not on_site(server["id"])) else None
    remote.backup(kind=kind, server=here, outside=away, keep=server["backups"], unless=unless)
    _follow(remote, progress)
    last = remote.backups()["last"] or {}
    if not last.get("ok"):
        raise BackupError(f"No backup was made: {last.get('error') or 'the hoster was interrupted'}.")
    if last["result"] == "made" and away:
        progress.update(text="Saving the backup on the site's machine", pct=None)
        _fetch(server, remote, last["name"])
        remote.remove_backup(last["name"], outside=True)
        _prune(server)
    db.run("UPDATE servers SET backup_at=?, backup_mark=?, backup_error=? WHERE id=?", time.time(),
           "" if full else last.get("mark") or "", problem, server["id"])


def _restore(server, name, progress):
    row, remote = find(server["id"], name), _remote(server)
    progress.update(text="Sending the backup to the hoster")
    try:
        with open(row["path"], "rb") as fh:
            remote.send_backup(name, fh, os.fstat(fh.fileno()).st_size)
    except OSError as exc:
        raise BackupError(f"Not restored: the backup can't be read ({exc.strerror}).") from exc
    try:
        remote.restore(name, outside=True)
    except HosterError as exc:
        raise BackupError(f"Not restored: {exc}.") from exc
    _follow(remote, progress)
    fleet.poll(remote.hoster)


def _run(server_id, fn, *args):
    progress = _working[server_id]
    try:
        server = _get(server_id)
        if server:
            fn(server, *args, progress)
            _not_before.pop(server_id, None)
    except Exception as exc:
        known = isinstance(exc, (HosterError, BackupError))
        busy = "server is busy" in str(exc) or "in the middle of it" in str(exc)
        _not_before[server_id] = time.time() + (60 if busy else 1800)
        if not known:
            print(f"[site] backup of {server_id}: {exc!r}", flush=True)
        if not (busy and args[:1] == ("auto",)):       # it simply tries again in a minute
            text = str(exc) if known else "Something went wrong while making a backup."
            db.run("UPDATE servers SET backup_error=? WHERE id=?", text[:500], server_id)
    finally:
        _working.pop(server_id, None)


def _begin(server, text, fn, *args):
    with _lock:
        if server["id"] in _working:
            raise BackupError("This server is already busy with a backup. Give it a moment.")
        _working[server["id"]] = {"hoster": server["hoster_id"], "text": text, "pct": None}
    db.run("UPDATE servers SET backup_error='' WHERE id=?", server["id"])
    _pool.submit(_run, server["id"], fn, *args)


def now(server):
    if not any(places(server)):
        raise BackupError("Backups are turned off for this server.")
    _begin(server, "Making a backup", _make, "manual")


def restore(server, place, name):
    if place == "site":
        find(server["id"], name)
        _begin(server, "Preparing the backup", _restore, name)
    else:
        remote = _remote(server)
        remote.restore(name)
        fleet.poll(remote.hoster)
    forget(server["id"])


# -------------------------------------------------------------------- deciding

def _due(server) -> bool:
    s = settings(server)
    if not s["auto"] or not any(places(server)) or server["copy_kind"] or time.time() < _not_before.get(server["id"], 0):
        return False
    since = max(server["backup_at"], timegm(time.strptime(server["created_at"], "%Y-%m-%d %H:%M:%S")))
    return time.time() - since >= s["every"] * 60


def tick():
    busy = {w["hoster"] for w in list(_working.values())}
    for server in db.all("SELECT * FROM servers ORDER BY backup_at, id"):
        if server["hoster_id"] in busy or server["id"] in _working or not _due(server):
            continue
        live = fleet.hoster_state(server["hoster_id"])["servers"].get(server["hoster_server_id"])
        if not live or live["status"] not in READY or live.get("job") or live.get("standby") \
                or not able(server["hoster_id"]) or copies.moving(server["id"]):
            continue
        busy.add(server["hoster_id"])
        try:
            _begin(server, "Making a backup", _make, "auto")
        except BackupError:
            pass


def _loop():
    while True:
        try:
            tick()
        except Exception as exc:
            print(f"[site] backups: {exc!r}", flush=True)
        time.sleep(5)


def start():
    threading.Thread(target=_loop, daemon=True).start()


# ------------------------------------------------------------------ for the pages

def overlay(server, live) -> dict:
    """Add what is going on with backups to what `live` says."""
    if mine := _working.get(server["id"]):
        live["job"] = {"kind": "backup", "text": mine["text"], "pct": mine["pct"]}
    live["backup_error"] = server["backup_error"] or None
    live["can"]["backup"] = live["status"] in READY and not live["held"] and not live["job"] \
        and able(server["hoster_id"])
    return live


def describe(server) -> str:
    """One line on what happens by itself."""
    s = settings(server)
    here, away = places(server)

    def many(n):
        return "every one" if n < 0 else "the newest one" if n == 1 else f"the newest {n}"
    if not here and not away:
        return "Backups are off for this server."
    kept = " and ".join([f"{many(n)} {where}" for on, n, where in (
        (here, server["backups"], "on the server"), (away, server["site_backups"], "on the site's machine")) if on])
    if not s["auto"]:
        return f"Backups are only made when you press the button. Keeps {kept}."
    return f"Made every {dict(EVERY).get(s['every'], str(s['every']) + ' minutes')} if anything happened. Keeps {kept}."


def advertise(plan) -> list[str]:
    """What a plan's card says. Nothing for what it doesn't include."""
    def line(n, one, more, all_):
        return [] if not n else [all_ if n < 0 else one if n == 1 else f"{n} {more}"]
    return line(plan["backups"], "1 automatic backup", "automatic backups", "Unlimited automatic backups") + \
        line(plan["site_backups"], "1 extra backup, stored separately", "extra backups, stored separately",
             "Unlimited extra backups, stored separately")
