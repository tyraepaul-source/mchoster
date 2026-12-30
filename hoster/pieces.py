"""Large files for a server, uploaded in pieces.

One request can't carry a world of many GB: proxies refuse it, and a short break in the
connection would mean starting over. So a file is put together to one side, and takes its place
among the server's files once all of it is here.
"""
import contextlib
import json
import os
import re
import secrets
import shutil
import threading
import time
from pathlib import Path

import backup
import config as cfg
import safefs
from safefs import FsError

LARGEST = 1 << 28                # one piece
KEEP = 24 * 3600
_lock = threading.Lock()
_busy: dict[str, threading.Lock] = {}


def folder(sid) -> Path:
    return cfg.data_root() / ".pieces" / sid


def _about(sid, uid) -> dict:
    if not re.fullmatch(r"[0-9a-f]{32}", uid):
        raise FsError("no such upload", 404)
    try:
        return json.loads((folder(sid) / f"{uid}.json").read_text())
    except (OSError, ValueError) as exc:
        raise FsError("this upload is gone. Start it again", 404) from exc


def _note(sid, uid, about):
    tmp = folder(sid) / f"{uid}.tmp"
    tmp.write_text(json.dumps(about))
    os.replace(tmp, folder(sid) / f"{uid}.json")


def room(rec, size, but=""):
    """Raises if the server has no room for that much more, next to what is still being uploaded."""
    waiting = 0
    for f in folder(rec["id"]).glob("*.json"):
        with contextlib.suppress(OSError, ValueError):
            about = json.loads(f.read_text())
            waiting += about["size"] if f.stem != but and not about["done"] else 0
    left = int(rec["spec"]["disk_gb"]) * backup.GB - safefs.usage_bytes(rec["datadir"]) - waiting
    if size > left:
        raise FsError(f"not enough disk left on this server: the file has {backup._size(size)}, and there is room for "
                      f"{backup._size(max(0, left))}", 413)


def begin(rec, path, size: int) -> str:
    parts = safefs.split(path)
    if not parts or size < 1 or len(parts[-1].encode()) > 255 or parts[-1].startswith(".mchoster-"):
        raise FsError("this file can't be uploaded")
    path, here = "/".join(parts), folder(rec["id"])
    with _lock:
        for f in here.glob("*.json"):                    # an earlier try
            with contextlib.suppress(FsError):
                if _about(rec["id"], f.stem)["path"] == path:
                    drop(rec, f.stem)
        room(rec, size)
        if size > backup.machine_room():
            raise FsError("the hoster's disk is too full for this file", 413)
        here.mkdir(parents=True, exist_ok=True)
        uid = secrets.token_hex(16)
        os.close(os.open(here / uid, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644))
        _note(rec["id"], uid, {"path": path, "size": size, "done": False})
    return uid


def receive(rec, path, uid, at: int, reader, length: int, place) -> dict:
    """Add a piece. {"got", "done"} is also the answer to a wrong `at`, for example because the answer
    to the last piece got lost. `place(path, fn)` runs fn, which puts the finished file where it belongs."""
    left = length
    try:
        with _busy.setdefault(uid, threading.Lock()):
            about = _about(rec["id"], uid)
            if about["path"] != "/".join(safefs.split(path)):
                raise FsError("no such upload", 404)
            if about["done"]:
                return {"got": about["size"], "done": True}
            file = folder(rec["id"]) / uid
            got = file.stat().st_size
            if at == got and got + length <= about["size"]:
                with open(file, "r+b") as fh:
                    fh.seek(got)
                    try:
                        while left:
                            chunk = reader.read(min(safefs.CHUNK, left))
                            if not chunk:
                                raise FsError("the piece was cut short")
                            left -= len(chunk)
                            fh.write(chunk)
                        fh.flush()
                    except BaseException:
                        with contextlib.suppress(OSError):
                            fh.flush()
                        os.ftruncate(fh.fileno(), got)
                        raise
                got += length
            if got == about["size"]:
                room(rec, got, but=uid)
                if any(e["name"] == safefs.split(path)[-1] and e["dir"] for e in _beside(rec, path)):
                    raise FsError("a folder with that name already exists")
                place(path, lambda: safefs.move(folder(rec["id"]), uid, path, to=rec["datadir"]))
                _note(rec["id"], uid, {**about, "done": True})
                return {"got": got, "done": True}
            return {"got": got, "done": False}
    except OSError as exc:
        raise FsError("the hoster's disk is full" if exc.errno == 28 else exc.strerror or "file error") from exc
    finally:
        with contextlib.suppress(OSError):
            while left > 0 and (chunk := reader.read(min(safefs.CHUNK, left))):      # or the answer gets lost
                left -= len(chunk)


def _beside(rec, path) -> list:
    try:
        return safefs.listdir(rec["datadir"], "/".join(safefs.split(path)[:-1]))
    except FsError as exc:
        if exc.status == 404:
            return []
        raise


def drop(rec, uid):
    _about(rec["id"], uid)
    for name in (uid, f"{uid}.json"):
        (folder(rec["id"]) / name).unlink(missing_ok=True)
    _busy.pop(uid, None)


def discard(sid):
    shutil.rmtree(folder(sid), ignore_errors=True)


def tidy(known):
    for one in (cfg.data_root() / ".pieces").glob("*"):
        if one.name not in known:
            shutil.rmtree(one, ignore_errors=True)
            continue
        for about in one.glob("*.json"):
            file = about.with_suffix("")
            try:
                last = max(f.stat().st_mtime for f in (about, file) if f.exists())
            except (OSError, ValueError):
                continue
            if time.time() - last > KEEP:
                file.unlink(missing_ok=True)
                about.unlink(missing_ok=True)
