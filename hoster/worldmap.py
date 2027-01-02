"""Keeps the maps of servers up to date. mapper.py does the drawing.

A map is only made for servers whose owner asked for one. It is drawn from the files the
game saves by itself, so the server notices nothing. One map is drawn at a time, for a
few minutes at most before the next server gets a turn, and at the lowest priority:
game servers always go first.

Maps live in .maps next to the servers and don't count as a server's disk use.
"""
import json
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import config as cfg
import safefs

TURN = 180                       # seconds of drawing before it is another server's turn
PAUSE = 300                      # between looking at the same server again; Minecraft saves about as often
STUCK = 900
SPARE = 5 * 1024 ** 3            # always left free on the machine
TILE = re.compile(r"[0-5]/-?\d{1,6}_-?\d{1,6}")

_lock = threading.Lock()
_next: dict[str, float] = {}     # when to look at a server again
_wake = threading.Event()


def folder(sid) -> Path:
    return cfg.data_root() / ".maps" / sid


def able(rec) -> bool:
    return rec["spec"]["preset"] != "bedrock"         # keeps its world in a database instead


def wanted(rec) -> bool:
    return bool(rec.get("map") and rec.get("installed") and not rec.get("standby") and able(rec))


def look_soon(sid):
    _next[sid] = 0
    _wake.set()


def discard(sid):
    _next.pop(sid, None)
    shutil.rmtree(folder(sid), ignore_errors=True)


def status(rec) -> dict:
    """What there is to see. `tiles`: {level: {"x,z": when it was drawn}}."""
    out = {"on": bool(rec.get("map")), "able": able(rec), "total": None, "left": None, "tiles": {}, "spawn": [0, 0]}
    if out["on"]:
        try:
            index = json.loads((folder(rec["id"]) / "index.json").read_text())
            out |= {k: index.get(k, out[k]) for k in ("total", "left", "tiles", "spawn")}
        except (OSError, ValueError):
            pass
    return out


def tile(sid, name):
    """(file, size) of a picture."""
    if not TILE.fullmatch(name):
        raise safefs.FsError("no such tile", 404)
    return safefs.open_read(folder(sid), f"{name}.png")


def biomes(sid, name):
    """(file, size) of which biomes there are in a region, see mapper.py."""
    if not re.fullmatch(r"-?\d{1,6}_-?\d{1,6}", name):
        raise safefs.FsError("no such region", 404)
    return safefs.open_read(folder(sid), f"0/{name}.json")


def draw(rec, log) -> bool:
    """One turn. True if there is more to do."""
    if shutil.disk_usage(cfg.data_root()).free < SPARE:
        log(f"{rec['id']}: the disk is too full to draw its map")
        return False
    done = subprocess.run([sys.executable, str(Path(__file__).with_name("mapper.py")), str(rec["datadir"]),
                           str(folder(rec["id"])), str(TURN)], stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, timeout=STUCK)
    if done.returncode:
        log(f"{rec['id']}: map: {(done.stderr.strip().splitlines() or ['stopped'])[-1][:300]}")
    return done.stdout.strip() == "more"


def turn(servers, log):
    """Look at every server that is due, once."""
    for rec in list(servers.values()):
        sid = rec["id"]
        if not wanted(rec) or time.time() < _next.get(sid, 0):
            continue
        _next[sid] = time.time() + PAUSE
        try:
            if draw(rec, log):
                _next[sid] = 0
        except (OSError, subprocess.SubprocessError) as exc:
            log(f"{sid}: map: {str(exc)[:300]}")
        if servers.get(sid) is not rec or not wanted(rec):       # deleted or switched off meanwhile
            discard(sid)


def tidy(servers):
    for path in (cfg.data_root() / ".maps").glob("*"):
        if path.name not in servers or not wanted(servers[path.name]):
            shutil.rmtree(path, ignore_errors=True)


def run(servers, log):
    while True:
        try:
            tidy(servers)
            turn(servers, log)
        except Exception as exc:                # never the end of it
            log(f"maps: {exc!r}")
        _wake.wait(20)
        _wake.clear()
