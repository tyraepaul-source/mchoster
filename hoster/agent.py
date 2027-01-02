#!/usr/bin/env python3
"""mchoster hoster agent - stdlib-only HTTP API.

Run by ./mchoster-hoster. The site is the only client; everything except
GET /v1/health needs ``Authorization: Bearer <token>``.

The agent is the authority on two things:

* capacity - every create and start is checked against what is free after the
  OS reserve (never below 2 threads / 8 GiB), whatever the site asks for;
* status   - a monitor compares each server with its real container every few
  seconds, so "running" means Minecraft answered, not that it was once started.

Slow work (installing, starting, stopping) runs in the background: requests
return at once and the caller watches ``status``:

  provisioning -> eula -> starting -> running -> stopping -> stopped
        |                   \\__________|________________-> crashed
        +-> error (install failed; ``retry`` runs it again)
  eula: waits for a person to accept Minecraft's EULA. Nothing else accepts it.
  crashed: a server that had been running is started again, see crash().
  fixing: test starts of a modpack, removing what breaks it (packfix.py)
          or test starts of an updated pack (packs.py)
  copying: files are arriving from another server (mirror.py)

Backups, exports and restoring are *jobs* (backup.py): the game keeps running and
the status stays what it is.

A *standby* is a live copy of a server that runs elsewhere. It keeps its share of
the machine free but refuses to start until the site says it is no longer one.
"""
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.append(str(Path(__file__).resolve().parent.parent))
import backends
import backup
import bring
import config as cfg
import datapacks
import livemap
import mirror
import packfix
import packs
import paper
import pieces
import presets
import safefs
import software
import unzip
import whole
import updater
import worldmap
from backends import BackendError, is_bedrock

VERSION = updater.installed()    # read once: what runs, not what is on disk by now
ACTIVE = ("provisioning", "fixing", "starting", "running", "stopping")
MONITOR_INTERVAL = 4
DISK_INTERVAL = 60
MAX_FILE = 1 << 30
UPLOAD_TTL = 24 * 3600
STARTED_AT = time.time()

SERVER_ID = re.compile(r"srv_[0-9a-f]{12}")
SPEC_KEYS = ("preset", "version", "loader", "loader_version", "vcpus", "ram_gb",
             "disk_gb", "online_mode", "motd", "modpack", "autofix", "ask")
SIZE = ("vcpus", "ram_gb", "disk_gb")
BIG_BODY = 64 << 20              # lists of every file on a server
FREEZE_LIMIT = 900               # saving never stays off longer than this, except for a backup
BACKUP_LIMIT = 3600
CRASHES, CRASH_SPAN = 3, 600     # this many crashes in this many seconds: stop trying


class ApiError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def log(msg):
    sys.stderr.write(f"[hoster] {datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")
    sys.stderr.flush()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# -------------------------------------------------------------------- state
# One in-memory copy guarded by LOCK; the file is only read at startup.

LOCK = threading.RLock()
USAGE: dict = {}                 # of the whole machine, see look_at_machine
SERVERS: dict[str, dict] = {}
HOLDS: dict[str, dict] = {}      # room the site wants kept free: {name: {vcpus, ram_gb, disk_gb}}
LIVE: dict[str, dict] = {}       # volatile numbers: cpu, memory, players, disk
OP_LOCKS: dict[str, threading.Lock] = {}
OP_COUNT: dict[str, int] = {}     # bumped after each operation, see monitor()
CANCEL: set[str] = set()         # servers whose repair should stop
JOBS: dict[str, backup.Job] = {}
BACKEND: backends.Backend | None = None


def load_state():
    path = cfg.state_path()
    if path.exists():
        # A damaged file must stop the agent, not silently become "no servers".
        data = json.loads(path.read_text())
        SERVERS.update(data["servers"])
        HOLDS.update(data.get("holds", {}))


def save_state():
    path = cfg.state_path()
    with LOCK:
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w") as fh:
            json.dump({"servers": SERVERS, "holds": HOLDS}, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)


def update(rec, **changes):
    with LOCK:
        if changes.get("status") == "stopping" and rec.get("status") != "stopping":
            rec["stopping_at"] = time.time()
            rec.pop("forced", None)
        rec.update(changes)
        save_state()


def ending(rec) -> bool:
    """Whether it was told to stop and hasn't yet. That goes for the pack fixer too."""
    return rec["status"] == "stopping" or rec["status"] == "fixing" and rec["id"] in CANCEL


def public(rec) -> dict:
    out = {k: rec.get(k) for k in ("id", "owner", "listing_id", "status", "error", "phase",
                                   "host_port", "created_at", "started_at", "installed")}
    out["sleep"] = rec.get("sleep") or ""
    out["standby"], out["map"] = bool(rec.get("standby")), bool(rec.get("map"))
    out["live_map"] = bool(rec.get("live_map"))
    out["spec"] = {**{k: rec["spec"].get(k) for k in SPEC_KEYS}, **(rec.get("resize") or {})}
    out["live"] = LIVE.get(rec["id"], {})
    job, last = JOBS.get(rec["id"]), rec.get("backup") or {}
    out["job"] = job.public() if job else None
    out["backup"] = {k: last.get(k) for k in ("at", "ok", "error", "result")} if last else None
    out["crash"] = rec.get("crash")
    out["stopping"] = max(0, round(time.time() - rec.get("stopping_at", 0))) if ending(rec) else None      # seconds
    # The last fix didn't get to the end, and the server hasn't run since.
    out["unfixed"] = bool(rec.get("unfixed", (rec.get("packfix") or {}).get("state") == "stuck"))
    out["question"] = rec.get("question")              # the pack fixer waits for an answer to it
    out["waiting"] = {k: new for k, (_, new) in (rec.get("waiting") or {}).items()}
    return out


# ----------------------------------------------------------------- capacity

def total_ram_gb() -> int:
    with open("/proc/meminfo") as fh:
        for line in fh:
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) // (1024 * 1024)
    return 0


def busy_time() -> tuple[int, int]:
    """(busy, all) since the machine was turned on, over all of its threads."""
    with open("/proc/stat") as fh:
        t = [int(n) for n in fh.readline().split()[1:9]]
    return sum(t) - t[3] - t[4], sum(t)                    # idle, and waiting for the disk


def look_at_machine(before: list):
    """What the machine really uses, by anything on it. The CPU since the last look."""
    now, mem = busy_time(), {}
    with open("/proc/meminfo") as fh:
        for line in fh:
            key, n = line.split()[:2]
            mem[key] = int(n) * 1024
    if before and now[1] > before[1]:
        du, gb = shutil.disk_usage(cfg.data_root()), 1024 ** 3
        USAGE.update(cpu=round(100 * (now[0] - before[0]) / (now[1] - before[1])),
                     ram_gb=round((mem["MemTotal:"] - mem["MemAvailable:"]) / gb, 1), ram_total_gb=max(1, mem["MemTotal:"] // gb),
                     disk_gb=round(du.used / gb), disk_total_gb=max(1, du.total // gb))
    before[:] = now


def holds_capacity(rec) -> bool:
    """Sold servers keep their share while stopped, so a customer can always
    start again, and so does a standby, or it couldn't take over. Others that
    an admin created only count while active, and so do ones in deep sleep."""
    return rec["status"] in ACTIVE or bool(rec.get("listing_id") or rec.get("standby")) and not rec.get("sleep")


def set_holds(wanted):
    """Room for customers who deleted their server but paid for the whole month. The
    site sends the full list; creating a server with a hold's name uses it up. In deep sleep
    only its disk is kept, and the rest is 0."""
    try:
        new = {str(name): {k: int(size[k]) for k in SIZE}
               for name, size in wanted.items()}
        if any(size["disk_gb"] < 1 or min(size.values()) < 0 for size in new.values()):
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ApiError("invalid holds") from exc
    with LOCK:
        HOLDS.clear()
        HOLDS.update(new)
        save_state()


def capacity(excluding=None, hold=None) -> dict:
    with LOCK:
        recs = [r for r in SERVERS.values() if r["id"] != excluding]
        kept = [size for name, size in HOLDS.items() if name != hold]
        # While a server changes size, what it still has and what it will get both count.
        held = [{k: max(int(r["spec"][k]), (r.get("resize") or {}).get(k, 0)) for k in SIZE}
                for r in recs if holds_capacity(r)] + kept
        running = sum(r["status"] == "running" for r in recs)
        # Disk is promised to every server, including the part not yet used.
        promised = sum(max(0, int(r["spec"]["disk_gb"])
                           - LIVE.get(r["id"], {}).get("disk_bytes", 0) // 1024 ** 3)
                       for r in recs) + sum(size["disk_gb"] for size in kept)
        holds = {name: dict(size) for name, size in HOLDS.items()}
    threads = sum(int(s["vcpus"]) for s in held)
    ram = sum(int(s["ram_gb"]) for s in held)
    tt, tr = os.cpu_count() or 1, total_ram_gb()
    du = shutil.disk_usage(cfg.data_root())
    return {
        "total_threads": tt, "total_ram_gb": tr, "total_disk_gb": du.total // 1024 ** 3,
        "reserve_threads": cfg.reserve_threads(), "reserve_ram_gb": cfg.reserve_ram_gb(),
        "allocated_threads": threads, "allocated_ram_gb": ram,
        "available_threads": max(0, tt - cfg.reserve_threads() - threads),
        "available_ram_gb": max(0, tr - cfg.reserve_ram_gb() - ram),
        "available_disk_gb": max(0, du.free // 1024 ** 3 - 5 - promised),
        "usage": dict(USAGE) or None, "backend": BACKEND.name, "isolated": BACKEND.isolated,
        "update": updater.status("hoster"),
        "imports": True, "resize": True, "folders": True, "picking": True, "unzip": True, "pieces": True, "switch": True, "add_mods": True, "ask": True, "sleep": True, "datapacks": True, "live_map": hasattr(BACKEND, "wire"), "holds": holds, "reserve_least": [cfg.MIN_RESERVE_THREADS, cfg.MIN_RESERVE_RAM_GB], "running": running, "servers": len(recs), "startup": cfg.startup(),
        "version": VERSION, "uptime_s": int(time.time() - STARTED_AT),
    }


def require_room(spec, excluding=None, disk=True, hold=None):
    cap = capacity(excluding, hold)
    for need, have, unit in ((spec["vcpus"], cap["available_threads"], "threads"),
                             (spec["ram_gb"], cap["available_ram_gb"], "GiB of RAM"),
                             (spec["disk_gb"] if disk else 0, cap["available_disk_gb"],
                              "GiB of disk")):
        if need > have:
            raise ApiError(f"not enough room: needs {need} {unit}, {have} available", 409)


def alloc_port() -> int:
    used = {r["host_port"] for r in SERVERS.values()}
    for port in range(*cfg.MC_PORT_RANGE):
        if port in used:
            continue
        with socket.socket() as s, socket.socket(type=socket.SOCK_DGRAM) as u:    # Bedrock needs both
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("0.0.0.0", port))
                u.bind(("0.0.0.0", port))
                return port
            except OSError:
                continue
    raise ApiError("no free Minecraft ports", 409)


# ---------------------------------------------------------------- lifecycle

def in_background(rec, fn, *args):
    """Run fn holding the server's operation lock; refuse if one is running."""
    lock = OP_LOCKS.setdefault(rec["id"], threading.Lock())
    if not lock.acquire(blocking=False):
        raise ApiError(f"the server is busy ({rec['status']}) - try again in a moment", 409)

    def run():
        try:
            fn(rec, *args)
        except Exception as exc:
            if not isinstance(exc, (BackendError, presets.InstallError, safefs.FsError)):
                log(traceback.format_exc())
            log(f"{rec['id']}: {exc}")
            if rec["id"] in SERVERS:
                update(rec, status="stopped" if rec.get("installed") else "error",
                       error=str(exc)[:800], phase=None)
        finally:
            OP_COUNT[rec["id"]] = OP_COUNT.get(rec["id"], 0) + 1
            lock.release()
    threading.Thread(target=run, daemon=True).start()


def do_install(rec, curseforge_key=None):
    datadir = Path(rec["datadir"])
    path = backends.log_path(rec["id"])
    path.write_text("")

    def say(msg):
        rec["phase"] = msg
        with open(path, "a") as fh:
            fh.write(f"[mchoster] {msg}\n")

    try:
        shutil.rmtree(datadir, ignore_errors=True)
        packs.discard(rec["id"])
        pack = rec["spec"]["preset"] == "modpack"
        if pack:
            packs.client_file(rec).parent.mkdir(parents=True)
        brought, about = rec.get("incoming"), None
        if brought:
            say("Unpacking the files")
            about = bring.unpack(rec, lambda pct: rec.update(phase=f"Unpacking the files, {pct}%"))
        placed = presets.install(rec["spec"], datadir, say,
                                 lambda java, args, cwd: BACKEND.run_java(java, args, cwd, say),
                                 cfg.data_root() / ".uploads", curseforge_key, packs.client_file(rec) if pack else None,
                                 level=brought["level"] if brought else None, there=about["spec"] if about and about["software"] else None)
        if about:                                        # the same server again, not only one like it
            how = {k: rec["spec"].get(k) or about["spec"][k] for k in ("java", "launch", "flags", "version", "loader_version")}
            whole.adopt(rec, {**about, "spec": {**about["spec"], **how}}, bring.client(rec["id"]))
            rec["adopted"] = True
        if pack:
            packs.remember(rec, packs.tree(datadir, placed))
    except Exception as exc:
        say(f"Installation failed: {exc}")
        raise
    rec.pop("incoming", None)
    update(rec, installed=True, phase=None)
    bring.discard(rec["id"])
    if rec.get("eula"):
        first_start(rec, curseforge_key)
    else:
        update(rec, status="eula")


def files_arrived(rec):
    """Everything the site had to send is here."""
    with LOCK:
        if not bring.waiting(rec):
            return                                       # told before
        if bring.got(rec) != rec["incoming"]["size"]:
            raise ApiError("the file isn't complete yet", 409)
        rec["incoming"]["ready"] = True
        if is_bedrock(rec["spec"]):                      # installed once somebody agreed, see accept_eula
            return update(rec, status="eula", phase=None)
        in_background(rec, do_install)
        update(rec, phase="Preparing")


def accept_eula(rec, curseforge_key=None):
    """Someone pressed the button. A Bedrock server is only downloaded after that,
    because Mojang asks for it before the download."""
    with LOCK:
        require_room(rec["spec"], excluding=rec["id"])
        if rec.get("installed"):
            in_background(rec, first_start, curseforge_key)
            update(rec, status="starting", eula=True, error=None)
        else:
            in_background(rec, do_install, curseforge_key)
            update(rec, status="provisioning", eula=True, error=None, phase="Preparing")


def first_start(rec, curseforge_key=None):
    if not is_bedrock(rec["spec"]):
        presets.set_eula(Path(rec["datadir"]), True)
    if rec["spec"]["preset"] == "modpack" and rec["spec"].get("autofix"):
        # An author's own server pack is only touched if it fails to start.
        official = bool((rec["spec"].get("modpack") or {}).get("manifest_url"))
        do_fix(rec, client_only=not official and not rec.get("adopted"), curseforge_key=curseforge_key)
    else:
        do_start(rec)


def do_fix(rec, client_only=True, curseforge_key=None):
    CANCEL.discard(rec["id"])
    update(rec, status="fixing", error=None, started_at=now_iso())
    path = backends.log_path(rec["id"])
    path.write_text("")

    def say(msg):
        rec["phase"] = msg
        with open(path, "a") as fh:
            fh.write(f"[mchoster] {msg}\n")
        log(f"{rec['id']}: fix: {msg}")

    fixer = packfix.Fixer(rec, BACKEND, ping, say, save_state, lambda: rec["id"] in CANCEL, curseforge_key, packs.client_file(rec))
    try:
        fixer.complete()
        if client_only:
            fixer.check_list()
            fixer.remove_client_only()
        ok = fixer.repair()
    except packfix.Stopped:
        BACKEND.kill(rec)
        fixer.finish(False, "Stopped before it was done. Changes made so far are kept.")
        update(rec, status="stopped", phase=None)
        return
    except Exception as exc:
        BACKEND.kill(rec)
        known = isinstance(exc, (BackendError, presets.InstallError, safefs.FsError))
        fixer.finish(False, str(exc) if known else "Something went wrong while fixing.")
        raise
    if ok:
        update(rec, status="starting", phase=None, started_at=now_iso())
    else:
        update(rec, status="crashed", phase=None, error=rec["packfix"]["summary"])


def public_address(rec) -> str:
    """Bedrock tells players which address to play on, as a number. Whatever name the
    site gives out, or else this machine's address on the network."""
    try:
        if rec.get("public_host"):
            return socket.getaddrinfo(rec["public_host"], None, socket.AF_INET)[0][4][0]
    except OSError:
        log(f"{rec['id']}: {rec['public_host']} can't be looked up")
    with socket.socket(type=socket.SOCK_DGRAM) as s:
        try:
            s.connect(("1.1.1.1", 9))         # sends nothing, only picks the way out
            return s.getsockname()[0]
        except OSError:
            return ""


def do_start(rec):
    port = BACKEND.server_port(rec)
    # The owner may have edited these; the port mapping depends on them.
    must = {"server-port": port, "server-ip": ""}
    # Set before launching: the monitor skips servers whose op lock is held.
    update(rec, status="starting", error=None, phase=None, started_at=now_iso(), waiting={})
    if is_bedrock(rec["spec"]):
        try:
            presets.update_bedrock(rec["spec"], Path(rec["datadir"]), lambda text: rec.update(phase=text))
        except (presets.InstallError, safefs.FsError, OSError, KeyError, ValueError) as exc:
            log(f"{rec['id']}: not updated: {exc}")     # the version it has still works
        safefs.make_runnable(rec["datadir"], "bedrock_server")    # copies don't carry that along
        # LAN visibility is what makes it answer when asked for its status.
        must |= {"server-public-ip": public_address(rec), "enable-lan-visibility": "true",
                 "server-udp-ports": f"{rec['host_port']}:{port}"}
        update(rec, phase=None)
    presets.set_properties(Path(rec["datadir"]), must, plain=is_bedrock(rec["spec"]))
    if is_paper(rec):
        if rec["spec"]["preset"] == "folia":
            software.before_start(rec)
        update(rec, throttle=paper.before_start(rec))
    if not is_bedrock(rec["spec"]):
        more, rcon = livemap.before_start(rec, BACKEND)
        if more:
            presets.set_properties(Path(rec["datadir"]), more)
        update(rec, rcon=rcon)
    BACKEND.launch(rec)


def do_stop(rec, error=None):
    update(rec, status="stopping", error=None)
    BACKEND.stop(rec)
    LIVE.get(rec["id"], {}).pop("players", None)
    update(rec, status="stopped", error=error)


def do_restart(rec):
    do_stop(rec)
    if not rec.pop("forced", None):                  # else somebody wanted it to be off
        do_start(rec)


def force_stop(rec):
    """End a server that doesn't stop. The thread that is stopping it notices, and finishes."""
    if not ending(rec):
        raise ApiError("press Stop first", 409)
    log(f"{rec['id']}: forced to stop")
    rec["forced"] = True
    BACKEND.kill(rec)
    if (BACKEND.states().get(rec["id"]) or {}).get("running"):
        raise ApiError("the server could not be killed. Restart its machine", 502)
    lock = OP_LOCKS.setdefault(rec["id"], threading.Lock())
    if lock.acquire(timeout=5):                      # nobody is waiting for it any more
        try:
            if ending(rec):
                CANCEL.discard(rec["id"])
                update(rec, status="stopped", phase=None, error=None)
        finally:
            lock.release()


def resize(rec, body):
    """Other CPU, RAM or disk. CPU and RAM are fixed while a server runs, so changing those
    restarts it."""
    try:
        new = {k: int(body[k]) for k in SIZE}
    except (KeyError, TypeError, ValueError) as exc:
        raise ApiError("vcpus, ram_gb and disk_gb must be whole numbers of 1 or more") from exc
    if min(new.values()) < 1:
        raise ApiError("vcpus, ram_gb and disk_gb must be whole numbers of 1 or more")
    if rec.get("standby"):
        raise ApiError("this is a live copy of another server - unlink it first", 409)
    if job := JOBS.get(rec["id"]):
        raise ApiError(f"the server is busy ({job.text.lower()}) - try again in a moment", 409)
    used = safefs.usage_bytes(rec["datadir"]) if rec.get("installed") else 0
    with LOCK:
        if rec["status"] not in ("running", "stopped", "crashed", "eula") or bring.waiting(rec):
            raise ApiError(f"the server is busy ({rec['status']}) - try again in a moment", 409)
        old = {k: int(rec["spec"][k]) for k in SIZE}
        if new == old:
            return
        if new["disk_gb"] < old["disk_gb"] and used > new["disk_gb"] * 1024 ** 3:
            raise ApiError(f"its files take {used / 1024 ** 3:.1f} GB, so the disk can't be smaller than that", 409)
        cap = capacity(rec["id"])
        for k, unit in (("vcpus", "threads"), ("ram_gb", "GB of RAM")):
            whole = "threads" if k == "vcpus" else k
            most = cap[f"available_{whole}"] if holds_capacity(rec) else cap[f"total_{whole}"] - cap[f"reserve_{whole}"]
            if new[k] > old[k] and new[k] > most:
                raise ApiError(f"not enough room: it can have at most {max(0, most)} {unit} on this machine right now", 409)
        # What it already uses is not free any more, but it is its own.
        most = cap["available_disk_gb"] + used // 1024 ** 3
        if new["disk_gb"] > old["disk_gb"] and new["disk_gb"] > most:
            raise ApiError(f"not enough room: it can have at most {most} GB of disk on this machine right now", 409)
        if rec["status"] == "running" and any(new[k] != old[k] for k in ("vcpus", "ram_gb")):
            in_background(rec, do_resize)
            update(rec, status="stopping", resize=new)
        else:
            if not idle(rec):
                raise ApiError(f"the server is busy ({rec['status']}) - try again in a moment", 409)
            rec["spec"].update(new)
            save_state()


def do_resize(rec):
    try:
        do_stop(rec)
        with LOCK:
            rec["spec"].update(rec["resize"])
    finally:
        update(rec, resize=None)
    if not rec.pop("forced", None):
        do_start(rec)


def action(rec, name, body):
    """Waking up a server in deep sleep takes the room it gave away, if that is still there."""
    if name == "kill":
        return force_stop(rec)
    if (asleep := rec.get("sleep")) and name != "stop":
        if asleep == "admin":
            raise ApiError("an admin put this server into deep sleep, so only an admin can wake it", 409)
        with LOCK:
            try:
                act(rec, name, body)
            except ApiError as exc:
                if str(exc).startswith("not enough room"):
                    raise ApiError("it is in deep sleep, and this machine doesn't have enough room to wake it right now. Try again later", 409) from exc
                raise
            update(rec, sleep=None)
        return
    act(rec, name, body)


def set_sleep(rec, mode):
    """Deep sleep: a server that is stopped and gives its CPU and RAM to others. `mode` is who can
    wake it by starting it: "owner" (anybody who may), or "admin" (nobody, before this is undone). None wakes it."""
    if mode not in ("owner", "admin", None):
        raise ApiError("choose who can wake it")
    with LOCK:
        if rec.get("standby"):
            raise ApiError("this is a live copy of another server - unlink it first", 409)
        if rec["id"] in JOBS or rec["status"] in ("provisioning", "fixing", "copying", "stopping") or bring.waiting(rec):
            raise ApiError(f"the server is busy ({rec['status']}) - try again in a moment", 409)
        if mode is None:
            if rec.get("sleep") and rec.get("listing_id"):     # it keeps its share again from now on
                require_room(rec["spec"], excluding=rec["id"], disk=False)
        elif rec["status"] in ("starting", "running"):
            act(rec, "stop", {})
        rec.update(again=False)
        update(rec, sleep=mode)


def act(rec, name, body):
    status = rec["status"]
    if rec.get("standby"):
        raise ApiError("this is a live copy of another server - unlink it first", 409)
    if status == "copying":
        raise ApiError("the server is still being copied", 409)
    if body.get("public_host"):
        rec["public_host"] = str(body["public_host"])[:253]
    if name == "eula" or status == "eula":
        if name != status:
            raise ApiError("Minecraft's EULA has to be accepted first" if status == "eula" else
                           "Minecraft's EULA is already accepted", 409)
        return accept_eula(rec, body.get("curseforge_key"))
    if bring.waiting(rec):
        raise ApiError("its files are still on their way", 409)
    if name in ("start", "stop", "restart", "retry"):
        rec.pop("crashes", None)              # a person takes over
    if name == "retry":
        if rec.get("installed"):
            raise ApiError("the server is already installed", 409)
        with LOCK:
            require_room(rec["spec"], excluding=rec["id"])
            in_background(rec, do_install, body.get("curseforge_key"))
            update(rec, status="provisioning", error=None)
        return
    if not rec.get("installed"):
        raise ApiError("the server is not installed yet", 409)
    if status == "fixing":
        if name != "stop":
            raise ApiError("the pack is being fixed - stop that first", 409)
        CANCEL.add(rec["id"])
        rec.update(phase="Stopping", stopping_at=time.time())
        return
    if name == "fix":
        if rec["spec"]["preset"] in presets.WITHOUT_MODS:
            raise ApiError("this server has no mods", 409)
        if status in ACTIVE:
            raise ApiError("stop the server first", 409)
        with LOCK:
            require_room(rec["spec"], excluding=rec["id"], disk=False)
            in_background(rec, do_fix, True, body.get("curseforge_key"))
            update(rec, status="fixing", phase="Preparing", error=None)
    elif name == "start":
        if status in ("starting", "running"):
            raise ApiError("the server is already running", 409)
        with LOCK:
            require_room(rec["spec"], excluding=rec["id"], disk=False)
            in_background(rec, do_start)
            update(rec, status="starting", error=None)
    elif name == "stop":
        if status not in ("starting", "running"):
            raise ApiError("the server is not running", 409)
        with LOCK:  # holding LOCK keeps the thread's own updates after ours
            in_background(rec, do_stop)
            update(rec, status="stopping")
    elif name == "restart":
        with LOCK:
            require_room(rec["spec"], excluding=rec["id"], disk=False)
            in_background(rec, do_restart)
            update(rec, status="stopping")


def create(body) -> dict:
    sid = body.get("id") or "srv_" + secrets.token_hex(6)
    if not SERVER_ID.fullmatch(sid):
        raise ApiError("invalid server id")
    raw = body.get("spec") or {}
    spec = {k: raw.get(k) for k in SPEC_KEYS}
    try:
        for k in SIZE:
            spec[k] = int(spec[k])
            if spec[k] < 1:
                raise ValueError
    except (TypeError, ValueError):
        raise ApiError("vcpus, ram_gb and disk_gb must be whole numbers of 1 or more")
    if spec["preset"] not in presets.PRESETS:
        raise ApiError(f"unknown preset {spec['preset']!r}")
    for k in ("version", "loader_version"):
        if spec[k] and not re.fullmatch(r"[\w.+\-]{1,64}", str(spec[k])):
            raise ApiError(f"invalid {k}")
    if spec["preset"] not in ("modpack", "bedrock") and not spec["version"]:
        raise ApiError("a Minecraft version is required")
    try:
        incoming = bring.read(body["import"]) if body.get("import") else None
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ApiError("invalid import") from exc
    with LOCK:
        if sid in SERVERS:
            return SERVERS[sid]     # the site retried a request we already took
        require_room(spec, hold=body.get("hold"))
        rec = {"id": sid, "owner": body.get("owner"), "listing_id": body.get("listing_id"),
               "spec": spec, "status": "provisioning", "phase": "Preparing", "eula": False,
               "public_host": str(body.get("public_host") or "")[:253],
               "host_port": alloc_port(), "datadir": str(cfg.data_root() / sid),
               "created_at": now_iso(), "started_at": None, "error": None, "installed": False}
        packfix.note_broken(rec, body)
        if incoming:
            rec.update(incoming=incoming, phase="Waiting for the files")
        elif spec["preset"] == "bedrock":
            rec.update(status="eula", phase=None)
        SERVERS[sid] = rec
        HOLDS.pop(str(body.get("hold")), None)
        save_state()
    if rec["status"] == "provisioning" and not incoming:
        in_background(rec, do_install, body.get("curseforge_key"))
    return rec


# ------------------------------------------------------------------- copies

def create_copy(body) -> dict:
    """A server whose files will come from another one."""
    sid, spec = body.get("id") or "", body.get("spec") or {}
    if not SERVER_ID.fullmatch(sid):
        raise ApiError("invalid server id")
    try:
        spec = {**{k: spec.get(k) for k in SPEC_KEYS}, "java": int(spec["java"]),
                "launch": [str(a) for a in spec["launch"]], "flags": [str(a) for a in spec["flags"]],
                **{k: int(spec[k]) for k in ("vcpus", "ram_gb", "disk_gb")}}
        if min(spec["vcpus"], spec["ram_gb"], spec["disk_gb"]) < 1 or spec["preset"] not in presets.PRESETS:
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise ApiError("invalid server details") from exc
    standby = bool(body.get("standby"))
    with LOCK:
        if sid in SERVERS:
            return SERVERS[sid]
        cap = capacity()
        if spec["vcpus"] > cap["total_threads"] - cap["reserve_threads"] \
                or spec["ram_gb"] > cap["total_ram_gb"] - cap["reserve_ram_gb"]:
            raise ApiError("this machine is too small to ever run a server of this size", 409)
        # A plain copy is not started, so for now it only needs disk.
        require_room(spec if standby else {**spec, "vcpus": 0, "ram_gb": 0})
        rec = {"id": sid, "owner": body.get("owner"), "listing_id": body.get("listing_id"),
               "spec": spec, "status": "copying", "phase": None, "standby": standby, "eula": True,
               "public_host": str(body.get("public_host") or "")[:253],
               "host_port": alloc_port(), "datadir": str(cfg.data_root() / sid),
               "created_at": now_iso(), "started_at": None, "error": None, "installed": False}
        SERVERS[sid] = rec
        save_state()
    return rec


def receiving(rec, fn, *args):
    """Run fn, which changes the files of a copy that is not running."""
    lock = OP_LOCKS.setdefault(rec["id"], threading.Lock())
    if not lock.acquire(timeout=10):
        raise ApiError(f"the server is busy ({rec['status']}) - try again in a moment", 409)
    try:
        if not (rec["status"] == "copying" or rec.get("standby")) or rec["status"] in ACTIVE \
                or rec["id"] not in SERVERS:
            raise ApiError("this server is not a copy that can be updated", 409)
        return fn(rec, *args)
    finally:
        lock.release()


def finish_copy(rec, fix_report, loose):
    mirror.apply(rec, loose)
    # Whatever ended its last run, these are new files.
    changes = {"installed": True, "phase": None, "status": "stopped", "error": None, "touched": time.time_ns()}
    if isinstance(fix_report, dict):
        changes["packfix"] = fix_report
    update(rec, **changes)


def set_standby(rec, on, listing_id=None):
    update(rec, standby=on, listing_id=listing_id)
    if on and rec["status"] in ("starting", "running"):
        with LOCK:
            in_background(rec, do_stop)
            update(rec, status="stopping")
    elif on and rec["status"] == "fixing":
        CANCEL.add(rec["id"])


# Newer Paper versions put "System chat: " before the answer. Players can't write
# such a line: theirs begin with their name.
SAVE_OFF = re.compile(r"\]: (System chat: )?(Automatic saving is now disabled|Saving is already turned off"
                      r"|Turned off world auto-saving)")
SAVED = re.compile(r"\]: (System chat: )?Saved the (game|world)\b")


BEDROCK_READY = "Files are now ready to be copied"


def freeze(rec, on, limit=FREEZE_LIMIT) -> dict:
    """Have a running server write everything out and then leave its files alone
    while they are copied. Undone by the monitor if nobody does. Bedrock also says
    how much of each file counts: {"lengths": {path: bytes}}."""
    if rec["status"] in ("starting", "stopping", "provisioning", "fixing"):
        raise ApiError(f"the server is busy ({rec['status']})", 409)
    if rec["status"] != "running":
        rec.pop("frozen", None)
        return {"running": False}
    if not on:
        BACKEND.command(rec, "save resume" if is_bedrock(rec["spec"]) else "save-on")
        rec.pop("frozen", None)
        save_state()
        return {"running": True}
    update(rec, frozen=time.time() + limit)
    if BACKEND.name == "simulated":
        return {"running": True}
    if is_bedrock(rec["spec"]):
        lengths = freeze_bedrock(rec)
        if lengths:
            return {"running": True, "lengths": lengths}
        freeze(rec, False)
        raise ApiError("the server didn't confirm that it saved its world", 409)

    def last_off():
        lines = BACKEND.tail(rec, 2000)
        return next((lines[i:] for i in reversed(range(len(lines))) if SAVE_OFF.search(lines[i])), [])
    before = last_off()[:1]
    BACKEND.command(rec, "save-off")
    if rec["spec"]["preset"] == "folia":
        # It has no command to save now, but this one does make it leave the files alone.
        # They hold what it saved by itself, which is at most a few minutes old.
        deadline = time.time() + 30
        while time.time() < deadline and rec["status"] == "running":
            time.sleep(0.5)
            if last_off()[:1] != before:
                time.sleep(3)               # for what was on its way to the disk
                return {"running": True}
        freeze(rec, False)
        raise ApiError("the server didn't confirm that it holds its files still", 409)
    # Not "save-all flush": that halts the game until the disk is done. This way
    # the last files land a moment later, which the caller's next pass notices.
    BACKEND.command(rec, "save-all")
    deadline = time.time() + 90
    while time.time() < deadline:
        time.sleep(0.5)
        # Our own "saving is off" line, and a "saved" after it.
        since = last_off()
        if since[:1] != before and any(SAVED.search(ln) for ln in since):
            return {"running": True}
        if rec["status"] != "running":
            break
    freeze(rec, False)
    raise ApiError("the server didn't confirm that it saved its world", 409)


def freeze_bedrock(rec) -> dict | None:
    def answers():
        lines = BACKEND.tail(rec, 2000)
        return [lines[i + 1] for i in range(len(lines) - 1) if BEDROCK_READY in lines[i]], len(lines)
    before = len(answers()[0])
    BACKEND.command(rec, "save hold")
    deadline = time.time() + 90
    while time.time() < deadline and rec["status"] == "running":
        time.sleep(1)
        BACKEND.command(rec, "save query")
        time.sleep(1)
        found = answers()[0]
        # The log is cut at 2000 lines, so the count may also have gone down.
        if found and len(found) != before:
            return {f"worlds/{path}": int(size) for path, _, size in
                    (part.strip().rpartition(":") for part in found[-1].split(", ")) if size.isdigit()}
    return None


def is_paper(rec) -> bool:
    """Folia is one, too."""
    return rec["spec"]["preset"] in ("paper", "folia")


def settings_of(rec) -> dict:
    """server.properties, and for Paper and Folia what matters here from other files."""
    found = presets.parse_properties(safefs.read_text(rec["datadir"], "server.properties"),
                                     plain=is_bedrock(rec["spec"]))
    if is_paper(rec) and found:
        found[paper.THROTTLE] = paper.throttle(rec["datadir"]) or rec.get("throttle") or "0"
        if rec["spec"]["preset"] == "folia":
            found[software.THREADS] = software.threads(rec)
    return found


def note_plugins(rec, what="plugins"):
    if rec["status"] in ("starting", "running"):
        update(rec, waiting={**(rec.get("waiting") or {}), what: [None, "changed"]})


@contextlib.contextmanager
def noting_settings(rec, path="server.properties"):
    """Minecraft reads its settings when it starts. Remember what is changed while it
    runs, {key: [what it runs with, what it says now]}, until the next start."""
    def read():
        return settings_of(rec)
    if safefs.split(path) != ["server.properties"] or rec["status"] not in ("starting", "running"):
        yield
        return
    before = read()
    yield
    after, waiting = read(), dict(rec.get("waiting") or {})
    for key in before.keys() | after.keys():
        if before.get(key) != after.get(key):
            runs = waiting[key][0] if key in waiting else before.get(key)
            waiting[key] = [runs, after.get(key)]
            if runs == after.get(key):               # changed back
                del waiting[key]
    update(rec, waiting=waiting)


def touch(rec):
    """Somebody did something: played, sent a command, changed a file. A server's files
    change all the time by themselves, so this is what decides if a backup is due."""
    update(rec, touched=time.time_ns())


def activity(rec) -> str:
    """The same as at the last backup if nobody did anything since."""
    players = LIVE.get(rec["id"], {}).get("players")
    if rec["status"] == "running" and (players is None or players["online"]):
        return f"playing {time.time_ns()}"      # or it doesn't say how many are playing
    return str(rec.get("touched", 0))


# --------------------------------------------------------------------- jobs

def begin_job(rec, kind, text, fn, first=None):
    """Run fn(job) in the background, one job per server. `first` runs once nothing is in the way."""
    still = ("running", "stopped", "crashed", *(["eula"] if kind in ("server-pack", "folder", "unzip") else []))
    if not rec.get("installed") or rec.get("standby") or rec["status"] not in still:
        raise ApiError(f"the server is busy ({rec['status']}) - try again in a moment", 409)

    def run(job):
        try:
            fn(job)
        except backup.Cancelled:
            pass
        except Exception as exc:
            known = isinstance(exc, (ApiError, BackendError, presets.InstallError, safefs.FsError))
            if not known:
                log(traceback.format_exc())
            text = str(exc) if known else \
                f"something went wrong ({exc})"
            log(f"{rec['id']}: {kind}: {text}")
            if rec["id"] in SERVERS:
                if kind == "backup":
                    update(rec, backup={**(rec.get("backup") or {}), "at": int(time.time()), "ok": False,
                                        "result": None, "error": text[:500]})
                elif kind == "folder":                 # only the one who asked is waiting for it
                    update(rec, folder_error=text[:300])
                elif kind == "unzip":
                    update(rec, unzip_error=text[:300])
                else:
                    what = {"export": "The export failed", "move": "Not moved", "pack": "Not updated",
                            "server-pack": "The modpack was not exported"}.get(kind, "Not restored")
                    update(rec, error=f"{what}: {text}"[:800])
                    if kind == "move":
                        update(rec, move={"at": int(time.time()), "error": text[:500]})
                    if kind == "pack":
                        update(rec, packupdate={"at": int(time.time()), "ok": False, "text": text[:500], "notes": []})
        finally:
            JOBS.pop(rec["id"], None)
    with LOCK:
        if rec["id"] in JOBS:
            raise ApiError(f"the server is busy ({JOBS[rec['id']].text.lower()}) - try again in a moment", 409)
        if kind != "restore" and rec.get("frozen"):
            raise ApiError("the server is busy (it is being copied) - try again in a moment", 409)
        if first:
            first()
        job = JOBS[rec["id"]] = backup.Job(rec, kind, text, run)
    job.start()


def snapshot(rec, job, what, use):
    """use(contents, lengths) while the server's files hold still. `what(folder)`: which of them."""
    moment = lambda: (rec["status"], rec.get("started_at"))
    before = moment()
    held = freeze(rec, True, BACKUP_LIMIT)
    try:
        found = what(rec["datadir"])
        lengths = held.get("lengths") or {}
        if lengths:                            # of its worlds, only what Bedrock named
            found["files"] = {p: m for p, m in found["files"].items()
                              if p in lengths or not p.startswith("worlds/")
                              or "/".join(p.split("/")[:2]) not in {"/".join(q.split("/")[:2]) for q in lengths}}
        result = use(found, lengths)
        if moment() != before:
            raise ApiError("the server was started or stopped in the middle of it", 409)
        return result
    finally:
        if held["running"]:
            if moment() == before:
                freeze(rec, False)
            else:                              # a new run saves by itself again
                update(rec, frozen=None)


def start_backup(rec, body):
    kind = "manual" if body.get("kind") == "manual" else "auto"
    server, out = bool(body.get("server")), bool(body.get("outside"))
    keep, unless = int(body.get("keep", 2)), body.get("unless")
    if not server and not out:
        raise ApiError("choose where the backup should go")

    def run(job):
        last = rec.get("backup") or {}

        def use(found, lengths):
            now, files = activity(rec), backup.mark(found)
            quiet = now == unless and (not server or backup.on_server(rec))
            # Once a day, go by the files: something may have been changed on the machine itself.
            if quiet and (files == last.get("files") or time.time() - last.get("made", 0) < 24 * 3600):
                return {"result": "same"}
            made = backup.make(rec, found, kind, server, out, keep, last.get("ratio", 1), lengths,
                               job.progress, job.stop.is_set)
            return {"result": "made", "mark": now, "files": files, "made": int(time.time()), "name": made["name"], "size": made["size"],
                    "ratio": round(made["size"] / max(1, made["raw"]), 3)}
        try:
            done = snapshot(rec, job, backup.everything, use)
        except ApiError:
            newest = next(iter(backup.on_server(rec)), None)
            if newest and server and newest["at"] >= job.began:
                backup.remove(rec, newest["name"])           # half of one moment, half of another
                backup.remove(rec, newest["name"], True)
            raise
        if server:
            backup.prune(rec, keep)
        LIVE.setdefault(rec["id"], {})["disk_bytes"] = safefs.usage_bytes(rec["datadir"])
        update(rec, backup={**last, **done, "at": int(time.time()), "ok": True, "error": None})
    begin_job(rec, "backup", "Making a backup", run)


def start_export(rec, body):
    def run(job):
        again = rec["status"] == "running" and body.get("stop")
        if again:
            holding(rec, do_stop)
        try:
            snapshot(rec, job, lambda base: backup.contents(base, backup.NOT_EXPORTED), lambda found, lengths: backup.export(
                rec, found, lengths, job.progress, job.stop.is_set, keep=whole.Keep(rec)))
        finally:
            if again and rec["status"] == "stopped" and rec["id"] in SERVERS:
                holding(rec, do_start)
    begin_job(rec, "export", "Exporting the server", run)


FOLDER_ZIP = "folder.zip"


def start_folder(rec, path, names=None) -> str:
    """One folder, such as a world, as a .zip to download, or only what is called `names` in
    it. The game keeps running. Returns what to ask for afterwards."""
    parts = safefs.split(path)
    if not parts and not names:
        raise ApiError("choose a folder")
    there = {e["name"] for e in safefs.listdir(rec["datadir"], path)}      # says so if it isn't there
    result, title, base = path, parts[-1] if parts else "", "/".join(parts) + "/" if parts else ""
    if names:
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise ApiError("choose files")
        if gone := [n for n in names if n not in there]:
            raise ApiError(f"{gone[0][:200]} isn't there any more. Reload the page.", 409)
        wanted = {base + n for n in names}
        # Not a path: the same names somewhere else, or others here, are another download.
        result = "picked:" + hashlib.sha256(json.dumps([base, sorted(set(names))]).encode()).hexdigest()[:24]
        title, above = f"{len(wanted)} item{'s' if len(wanted) > 1 else ''}", len(base)
        chosen = lambda p: "/".join(p.split("/")[:len(parts) + 1]) in wanted
    else:
        above = len("/".join(parts[:-1])) + bool(parts[:-1])
        chosen = lambda p: f"{p}/".startswith(base)

    def run(job):
        def use(found, lengths):
            found = {"files": {p: m for p, m in found["files"].items() if chosen(p)},
                     "dirs": [d for d in found["dirs"] if chosen(d)]}
            backup.export(rec, found, lengths, job.progress, job.stop.is_set, FOLDER_ZIP, called=lambda p: p[above:])
        try:
            snapshot(rec, job, lambda base: backup.contents(base, ()), use)
        except BaseException:
            (backup.outside(rec["id"]) / FOLDER_ZIP).unlink(missing_ok=True)
            raise

    def start():
        # An old one must not look like the result if this fails.
        (backup.outside(rec["id"]) / FOLDER_ZIP).unlink(missing_ok=True)
        rec.update(folder_zip=result, folder_error=None)
    begin_job(rec, "folder", f"Zipping {title}", run, start)
    return result


def start_unzip(rec, body, allowed):
    """Unpack a .zip that is among the server's files, next to it."""
    path, folder, replace = str(body.get("path", "")), str(body.get("folder") or "").strip(), bool(body.get("replace"))
    if not body.get("here") and not folder:
        raise ApiError("a folder name is required")

    def swap(fn, replacing):
        def now(_):
            if replacing and rec["status"] not in ("stopped", "crashed", "eula"):
                raise ApiError("the server was started meanwhile, so nothing was replaced", 409)
            fn()
        holding(rec, now)

    def run(job):
        unzip.unpack(rec, path, "" if body.get("here") else folder, replace, allowed, job.progress, job.stop.is_set, swap)
        if body.get("remove"):
            safefs.delete(rec["datadir"], path)
    if replace and rec["status"] not in ("stopped", "crashed", "eula"):
        raise ApiError("stop the server first, because it is using the files that would be replaced", 409)
    begin_job(rec, "unzip", f"Unzipping {path.rpartition('/')[2][:100]}", run, lambda: rec.update(unzip_error=None))


def start_server_pack(rec):
    def run(job):
        # An old one must not look like the result if this fails.
        (backup.outside(rec["id"]) / packs.SERVER_PACK).unlink(missing_ok=True)
        found, how = packs.server_pack(rec)
        backup.export(rec, found, {}, job.progress, job.stop.is_set, **how)
    begin_job(rec, "server-pack", "Exporting the modpack", run)


def start_move(rec, body):
    """To Folia or back. The server is only down while the files are traded and, if one
    is wanted, a backup is made."""
    to, version = software.other(rec), str(body.get("version"))
    if not to or body.get("to") != to:
        raise ApiError("the server already runs that, or can't", 409)
    can = software.options(rec)
    if can["problem"]:
        raise ApiError(can["problem"], 409)
    if version not in can["versions"]:
        raise ApiError(f"{software.NAMES[to]} {version} can't be used for this world", 409)
    keep, wanted = int(body.get("keep", 2)), bool(body.get("backup"))
    if wanted:
        backup.require_place(rec, keep)

    def run(job):
        jar = cfg.data_root() / ".uploads" / f"{secrets.token_hex(12)}.jar"
        jar.parent.mkdir(exist_ok=True)
        try:
            presets.papermc(to, version, jar, lambda text: log(f"{rec['id']}: {text}"))
            again = rec["status"] in ("starting", "running")
            if again:
                holding(rec, do_stop)
            try:
                if wanted:
                    safety_backup(rec, job, keep)

                def trade(rec):
                    if rec["status"] not in ("stopped", "crashed"):
                        raise ApiError("the server was started in the middle of it", 409)
                    software.trade(rec, to, version, jar)
                    update(rec, error=None, crash=None, waiting={}, move={"at": int(time.time()), "error": None})
                holding(rec, trade)
            finally:
                if again and rec["status"] == "stopped" and rec["id"] in SERVERS:
                    holding(rec, do_start)
        finally:
            jar.unlink(missing_ok=True)
    begin_job(rec, "move", f"Moving to {software.NAMES[to]}", run)


def safety_backup(rec, job, keep):
    job.text = "Making a backup first"
    ratio = (rec.get("backup") or {}).get("ratio", 1)
    snapshot(rec, job, backup.everything, lambda found, lengths: backup.make(
        rec, found, "manual", True, False, keep, ratio, lengths, job.progress, job.stop.is_set))
    backup.prune(rec, keep)


def start_pack(rec, body):
    """A newer version of the pack ("modpack"), or of single mods ("mods"). Everything is
    downloaded while the server runs. It is down while the files are traded and tested.
    With "switch" it may be another pack altogether, see packs.prepare_pack."""
    pack, changes, switch = body.get("modpack"), body.get("mods"), body.get("switch")
    if switch and (not pack or not isinstance(switch, dict) or switch.get("world") not in ("keep", "new")):
        raise ApiError("choose what happens to the world")
    if rec["spec"]["preset"] in presets.WITHOUT_MODS or pack and not switch and rec["spec"]["preset"] != "modpack":
        raise ApiError("this server has no modpack" if pack else "this server has no mods", 409)
    if not (isinstance(pack, dict) or isinstance(changes, list) and changes):
        raise ApiError("nothing to update")
    if rec.get("sleep"):                             # the test start needs room
        raise ApiError("the server is in deep sleep. Start it first", 409)
    keep, wanted, key = int(body.get("keep", 2)), bool(body.get("backup")), body.get("curseforge_key")
    if wanted:
        backup.require_place(rec, keep)
    packfix.note_broken(rec, body)
    uploads, upload = cfg.data_root() / ".uploads", str((pack or {}).get("upload_id") or "")

    def run(job):
        def say(text):
            if job.stop.is_set():
                raise backup.Cancelled
            job.text = text
            log(f"{rec['id']}: update: {text}")
        update(rec, error=None)                      # of an earlier try
        work = packs.stage(rec)
        try:
            if pack:
                plan = packs.prepare_pack(rec, pack, work, say, lambda java, args, cwd: BACKEND.run_java(java, args, cwd, say),
                                          uploads, key, switch)
            else:
                plan = packs.prepare_mods(rec, changes, work, say, key)
                if not plan["put"]:
                    raise ApiError("there was nothing to update. " + " ".join(f"{n}." for n in plan["notes"]))
            packs.require_room(rec, work)
            again = rec["status"] in ("starting", "running")
            if not again:
                with LOCK:
                    require_room(rec["spec"], excluding=rec["id"], disk=False)       # for the test start
            say("Stopping the server" if again else "Getting ready")
            if again:
                holding(rec, do_stop)
            try:
                if wanted:
                    safety_backup(rec, job, keep)
                job.text = "Updating the mods" if not pack else "Updating the modpack"
                holding(rec, lambda rec: trade_pack(rec, plan, work, bool(pack), again, key))
            finally:
                if again and rec["status"] == "stopped" and rec["id"] in SERVERS and not job.stop.is_set() \
                        and rec["id"] not in CANCEL:
                    holding(rec, do_start)
        finally:
            CANCEL.discard(rec["id"])
            shutil.rmtree(work, ignore_errors=True)
            if re.fullmatch(r"[0-9a-f]{24}", upload):
                (uploads / f"{upload}.zip").unlink(missing_ok=True)
    begin_job(rec, "pack", "Downloading the new version", run)


def trade_pack(rec, plan, work, whole, again, key=None):
    """Put an update in place and see if the server starts with it. If not, undo it."""
    if rec["status"] not in ("stopped", "crashed"):
        raise ApiError("the server was started in the middle of it", 409)
    CANCEL.discard(rec["id"])
    path = backends.log_path(rec["id"])
    path.write_text("")

    def say(msg):
        rec["phase"] = msg
        with open(path, "a") as fh:
            fh.write(f"[mchoster] {msg}\n")
        log(f"{rec['id']}: update: {msg}")
    save = lambda rec, **changes: update(rec, **changes)
    kept, unfixed = [], public(rec)["unfixed"]
    try:
        update(rec, status="fixing", error=None, phase="Putting the new files in place", started_at=now_iso())
        packs.apply(rec, plan, work, save, again)
        fixer = packfix.Fixer(rec, BACKEND, ping, say, save_state, lambda: rec["id"] in CANCEL, key)
        if whole:
            pack = rec["spec"].get("modpack") or {}
            if rec["spec"].get("autofix") and not pack.get("manifest_url"):
                fixer.check_list()
                fixer.remove_client_only(set(plan["fresh"]))
            if not fixer.repair(leave_running=False):
                raise ApiError(f"the server didn't start with the new version, so the old one is back. {rec['packfix']['summary']}")
        else:
            kept = settle(fixer, plan["swaps"], say)
        packs.commit(rec, plan, save)
    except BaseException as exc:
        BACKEND.kill(rec)
        update(rec, phase="Putting the old version back")
        packs.roll_back(rec, save)
        update(rec, status="stopped", phase=None, unfixed=unfixed)
        if isinstance(exc, packfix.Stopped):
            raise ApiError("it was stopped before it was done, so the old version is back") from exc
        raise
    n = plan["count"]
    n["updated"] -= len(kept)
    if whole:
        name = rec["spec"]["modpack"]
        text = f"Now on {name.get('name', 'the new version')} {name.get('version_name', '')}".strip()
        text += f": {n['updated']} mods updated, {n['added']} added, {n['removed']} removed" + (f", {n['off']} turned off." if n.get("off") else ".")
        if plan.get("world"):
            text += f" It has a new world. The old one is in the folder {plan['world'][1]}."
        if plan["theirs"]:
            text += (f" {len(plan['theirs'])} {'file' if len(plan['theirs']) == 1 else 'files'} you had changed got replaced by the pack's. "
                     f"Yours are in the {packs.THEIRS} folder.")
    else:
        text = f"{n['updated']} {'mod' if n['updated'] == 1 else 'mods'} updated" + (f", {n['added']} added because they need it" if n["added"] else "") + "."
    refused = {s["new"]: why for s, why in kept}
    update(rec, status="stopped", phase=None, error=None, crash=None, crashes=[],
           refused={**({} if whole else rec.get("refused") or {}), **refused},
           packupdate={"at": int(time.time()), "ok": True, "text": text, "notes": plan["notes"] + [
               f"{s['name']} stays on {s['from'] or 'its old version'}: {why}" for s, why in kept]})


def settle(fixer, swaps, say) -> list:
    """Test-start with the updated mods. One that breaks the start goes back to its old
    version. Returns those, or raises if the rest can't be told apart."""
    kept, left = [], list(swaps)
    try:
        for n in range(1, 13):
            say(f"Test start {n}" + (" (this can take several minutes)" if n == 1 else ""))
            up, text = fixer.start_once(True)
            if up:
                BACKEND.stop(fixer.rec)
                return kept
            fixer._drop(packfix.SCRATCH)
            if packfix.Evidence(text, {}).tangled() and fixer.one_thread(back=False):
                continue
            bad = packs.suspects(text, packfix.scan(fixer.dir), left)
            if not bad:
                break
            for s in bad:
                say(f"{s['name']} {s['to']} keeps the server from starting, going back to {s['from'] or 'the old version'}")
                packs.put_back(fixer.rec, s)
                left.remove(s)
                kept.append((s, f"the server didn't start with {s['to'] or 'the new one'}"))
            if not any(s["old"] for s in left):
                break
        if kept and not any(s["old"] for s in left):
            one = kept[0][0]
            raise ApiError("none of the updates work together with the rest of the mods, so nothing was changed" if len(kept) > 1 else
                           f"{one['name']} {one['to']} doesn't work together with the other mods, so the old version is back. "
                           "It may need newer versions of those too: try updating them together")
    finally:
        fixer._drop(packfix.SCRATCH)
    raise ApiError("the server didn't start with the new mods, and the crash doesn't show which one is to blame. "
                   "All the old ones are back. Try updating a few at a time")


def start_restore(rec, body):
    name, out = str(body.get("name")), bool(body.get("outside"))
    backup.open_backup(rec, name, out)[0].close()

    def run(job):
        about = backup.unpack(rec, name, out, job.progress, job.stop.is_set)
        # The mods in the backup may belong to an earlier version of the pack.
        then = None if about else packs.at_time(rec, backup.made_at(name))
        work, loader = packs.stage(rec), []
        if about and not about["software"] and any(
                about["spec"][k] != (rec["spec"].get(k) or "") for k in ("preset", "version", "loader", "loader_version")) \
                and about["spec"]["preset"] != "bedrock":
            spec = about["spec"]
            loader = packs.stage_loader(spec, work, lambda _: None,
                                        lambda java, args, cwd: BACKEND.run_java(java, args, cwd, lambda _: None))
        elif then and then["at"] != rec["packs"][-1]["at"] and any(
                k in then and then[k] != rec["spec"].get(k) for k in ("loader_version", "loader", "version")):
            loader = packs.stage_loader({**rec["spec"], **{k: then[k] for k in ("loader_version", "loader", "version") if k in then}}, work, lambda _: None,
                                        lambda java, args, cwd: BACKEND.run_java(java, args, cwd, lambda _: None))

        def trade(rec):
            again = rec["status"] in ("starting", "running")
            if again:
                do_stop(rec)
            backup.swap(rec, bool(about and about["software"]))
            touch(rec)
            for src, to in loader:
                packs._gone(rec["datadir"], to)
                os.rename(work / src, Path(rec["datadir"], to))
            if about:
                whole.adopt(rec, about, backup._restoring(rec["id"]) / "client.zip")
            backup.swapped(rec)
            if then:
                packs.go_back(rec["spec"], {k: v for k, v in then.items() if k != "at"})
                rec["packs"] = [p for p in rec["packs"] if p["at"] <= then["at"]]
            update(rec, error=None, crash=None)
            if again:
                do_start(rec)
        try:
            holding(rec, trade)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        if out:
            backup.remove(rec, name, True)
    begin_job(rec, "restore", "Restoring a backup", run)


def holding(rec, fn):
    """Run fn as the one operation on this server, from a job."""
    lock = OP_LOCKS.setdefault(rec["id"], threading.Lock())
    if not lock.acquire(timeout=120):
        raise ApiError(f"the server is busy ({rec['status']})", 409)
    try:
        if rec["id"] not in SERVERS:
            raise backup.Cancelled
        fn(rec)
    except BackendError:
        update(rec, status="stopped")
        raise
    finally:
        OP_COUNT[rec["id"]] = OP_COUNT.get(rec["id"], 0) + 1
        lock.release()


def thaw_forgotten():
    for rec in list(SERVERS.values()):
        if rec.get("frozen") and time.time() > rec["frozen"] and idle(rec) and rec["id"] not in JOBS:
            log(f"{rec['id']}: saving was left off, turning it back on")
            try:
                freeze(rec, False)
            except (ApiError, BackendError):
                pass


def delete(rec):
    CANCEL.add(rec["id"])
    if job := JOBS.get(rec["id"]):
        job.stop.set()
        job.join(20)
        if job.is_alive():
            raise ApiError(f"the server is busy ({job.text.lower()}) - try again in a moment", 409)
    lock = OP_LOCKS.setdefault(rec["id"], threading.Lock())
    if not lock.acquire(timeout=20):
        raise ApiError(f"the server is busy ({rec['status']}) - try again in a moment", 409)
    try:
        BACKEND.destroy(rec)
        shutil.rmtree(rec["datadir"], ignore_errors=True)
        mirror.discard(rec["id"])
        backup.discard(rec["id"])
        worldmap.discard(rec["id"])
        packs.discard(rec["id"])
        bring.discard(rec["id"])
        unzip.discard(rec["id"])
        pieces.discard(rec["id"])
        with LOCK:
            SERVERS.pop(rec["id"], None)
            LIVE.pop(rec["id"], None)
            save_state()
    except BackendError as exc:
        raise ApiError(str(exc), 500)
    finally:
        lock.release()


# ------------------------------------------------------------------ monitor

def _varint(n):
    out = b""
    while True:
        b, n = n & 0x7F, n >> 7
        out += bytes([b | (0x80 if n else 0)])
        if not n:
            return out


def ping(port: int, timeout=2.0) -> dict | None:
    """Minecraft server-list ping; returns the status document or None."""
    def packet(data):
        return _varint(len(data)) + data
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
            s.sendall(packet(b"\x00" + _varint(47) + _varint(9) + b"localhost"
                             + struct.pack(">H", port) + b"\x01") + packet(b"\x00"))
            fh = s.makefile("rb")

            def read_varint():
                value = 0
                for shift in range(0, 35, 7):
                    b = fh.read(1)[0]
                    value |= (b & 0x7F) << shift
                    if not b & 0x80:
                        return value
                raise ValueError
            read_varint(), read_varint()
            size = read_varint()
            return json.loads(fh.read(size)) if 0 < size < 1 << 20 else None
    except (OSError, ValueError, IndexError):
        return None


def probe(rec) -> dict | None:
    """What the server says about itself, or None if it doesn't answer."""
    if not is_bedrock(rec["spec"]):
        return ping(rec["host_port"])
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{rec['host_port']}/v1/join", timeout=2) as resp:
            data = json.loads(resp.read(1 << 16) or b"{}")
        return {"players": {"online": int(data["players"]), "max": int(data["maxPlayers"])}}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def shutting_down() -> bool:
    """Servers that stop because the machine goes down still count as running,
    so that they start again with it."""
    try:
        out = subprocess.run(["systemctl", "is-system-running"], capture_output=True, text=True, timeout=5)
        return out.stdout.strip() == "stopping"
    except (OSError, subprocess.TimeoutExpired):
        return False


def check(rec, state):
    """Bring one record in line with reality."""
    sid, status = rec["id"], rec["status"]
    live = LIVE.setdefault(sid, {})
    up = bool(state and state["running"])
    if up:
        if BACKEND.name == "simulated":
            info = {"players": {"online": 0, "max": 20}}
        else:
            info = probe(rec)
        if info:
            p = info.get("players") or {}
            was = (live.get("players") or {}).get("online")
            if p.get("online") or was:
                if not p.get("online") or time.time_ns() - rec.get("touched", 0) > 60 * 10 ** 9:
                    touch(rec)
            live["players"] = {"online": p.get("online", 0), "max": p.get("max", 0),
                               "names": [x.get("name", "") for x in (p.get("sample") or [])][:20]}
        if status == "running":
            return
        # Owners can disable status replies, so accept the log line as well.
        # A ping alone may be answered before the world has loaded.
        ready = (info and (info.get("players") or {}).get("max")) \
            or any(packfix.DONE.search(ln) or "] Server started." in ln for ln in BACKEND.tail(rec, 400))
        if ready:
            update(rec, status="running", error=None, unfixed=False)
        elif status != "starting":
            update(rec, status="starting", error=None)
        elif packfix.FATAL.search("\n".join(BACKEND.tail(rec, 400))):
            # Forge reports a fatal error and then sits there. Give it time to
            # exit or recover, then say what happened instead of "Starting".
            if time.time() - live.setdefault("fatal_at", time.time()) > 60:
                live.pop("fatal_at")
                BACKEND.kill(rec)
                update(rec, status="crashed", error="The server failed while starting up. "
                       "The console shows why.")
    else:
        for k in ("players", "cpu_pct", "mem_bytes"):
            live.pop(k, None)
        if status not in ("starting", "running", "stopping"):
            return
        if status != "stopping" and shutting_down():
            return
        if state and (state["oom"] or state["exit"] == 3
                      and any("OutOfMemoryError" in ln for ln in BACKEND.tail(rec, 400))):
            crash(rec, "The server ran out of memory. Try fewer plugins or mods, or more RAM.")
        elif state and status == "starting" and datapacks.to_blame(BACKEND.tail(rec, 400)):
            update(rec, status="crashed", error="A data pack keeps the server from starting. Turn off the one you "
                   "added last, under Data packs. The console shows what is wrong with it.")
        elif state and state["exit"] not in (0, 143):
            crash(rec, f"The server stopped unexpectedly (exit code {state['exit']}). "
                       "The console shows its last output.")
        elif status == "starting":
            update(rec, status="crashed", error="The server exited while starting up. "
                   "The console shows its last output.")
        else:
            update(rec, status="stopped", error=None)


def crash(rec, why):
    """Start a server again that was running, unless it keeps crashing. One that never
    came up has a problem that another try won't solve."""
    now = time.time()
    recent = [t for t in rec.get("crashes") or [] if now - t < CRASH_SPAN] + [now]
    was_up = rec["status"] == "running" or len(recent) > 1
    again = was_up and len(recent) < CRASHES
    log(f"{rec['id']}: crashed ({len(recent)} in a row): {why}")
    if was_up and not again:
        why += f" It crashed {len(recent)} times within {CRASH_SPAN // 60} minutes, so it was not started again."
    update(rec, status="crashed", error=why, crashes=recent, again=again,
           crash={"at": int(now), "why": why} if again else None)


def start_crashed():
    for rec in list(SERVERS.values()):
        if rec.get("again") and rec["status"] == "crashed" and idle(rec) and not rec.get("standby") and not rec.get("sleep"):
            rec["again"] = False
            try:
                with LOCK:
                    require_room(rec["spec"], excluding=rec["id"], disk=False)
                    in_background(rec, do_start)
                    update(rec, status="starting", error=None)
            except ApiError as exc:
                update(rec, crash=None, error=f"{rec['error']} It could not be started again: {exc}")


def idle(rec) -> bool:
    lock = OP_LOCKS.get(rec["id"])
    return not (lock and lock.locked())


def monitor():
    last_disk, machine = 0.0, []
    pool = ThreadPoolExecutor(8)
    while True:
        try:
            look_at_machine(machine)
            before = [(r, OP_COUNT.get(r["id"], 0)) for r in list(SERVERS.values()) if idle(r)]
            states = BACKEND.states()

            def visit(item):
                rec, count = item
                lock = OP_LOCKS.setdefault(rec["id"], threading.Lock())
                if rec["id"] not in SERVERS or not lock.acquire(blocking=False):
                    return
                try:
                    # Skip if something was started or stopped since `states`
                    # was taken: the snapshot no longer describes this server.
                    if OP_COUNT.get(rec["id"], 0) == count:
                        check(rec, states.get(rec["id"]))
                finally:
                    lock.release()
            list(pool.map(visit, before))
            thaw_forgotten()
            start_crashed()
            up = [sid for sid, s in states.items() if s["running"] and sid in SERVERS]
            for sid, numbers in BACKEND.stats(up).items():
                LIVE.setdefault(sid, {}).update(numbers)
            if time.time() - last_disk > DISK_INTERVAL:
                last_disk = time.time()
                check_disks()
        except Exception:
            log("monitor: " + traceback.format_exc())
        time.sleep(MONITOR_INTERVAL)


def check_disks():
    for rec in list(SERVERS.values()):
        used, allowed = safefs.usage_bytes(rec["datadir"]), rec["spec"]["disk_gb"] * 1024 ** 3
        # Backups may be in the way of the server, but must never stop it.
        while used > allowed and rec["id"] not in JOBS and backup.drop_oldest_automatic(rec):
            log(f"{rec['id']}: out of disk, removed its oldest automatic backup")
            used = safefs.usage_bytes(rec["datadir"])
        if rec["id"] not in SERVERS:
            continue
        LIVE.setdefault(rec["id"], {})["disk_bytes"] = used
        if used > allowed and rec["status"] == "running":
            log(f"{rec['id']}: over its disk allowance, stopping")
            try:
                in_background(rec, do_stop, "Stopped: the server used more than its "
                              f"{rec['spec']['disk_gb']} GiB of disk. Delete some files "
                              "and start it again.")
            except ApiError:
                pass
    mirror.leftovers(SERVERS)
    backup.tidy(SERVERS)
    packs.tidy(SERVERS)
    bring.tidy(SERVERS)
    unzip.tidy(SERVERS)
    pieces.tidy(SERVERS)
    uploads = cfg.data_root() / ".uploads"
    for f in uploads.glob("*") if uploads.exists() else ():
        if time.time() - f.stat().st_mtime > UPLOAD_TTL:
            f.unlink(missing_ok=True)


def resume():
    """After an agent or machine restart: containers that survived are simply
    picked up; servers that were up but whose container is gone start again."""
    states = BACKEND.states()
    for rec in list(SERVERS.values()):
        rec.pop("resize", None)                    # cut short, so it still has its old size
        if rec.get("frozen"):                      # by something this restart has ended
            rec["frozen"] = min(rec["frozen"], time.time() + 30)
        if (backup._restoring(rec["id"]) / "swapping").exists():
            log(f"{rec['id']}: a restore was cut short, putting the files back")
            backup.swap_back(rec)
        if unzip.put_back(rec):
            log(f"{rec['id']}: unzipping was cut short, putting the files back")
        if rec.get("trade"):
            log(f"{rec['id']}: an update was cut short, putting the old version back")
            BACKEND.kill(rec)
            again = rec["trade"]["again"]
            packs.roll_back(rec, update)
            update(rec, status="stopped", phase=None, error="The hoster restarted during an update, so the old version is back.")
            if again:
                in_background(rec, do_start)
            continue
        if rec["status"] == "provisioning" and not bring.waiting(rec):
            update(rec, status="error", phase=None,
                   error="The hoster restarted during installation. Use Retry to run it again.")
        elif rec["status"] == "fixing":
            BACKEND.kill(rec)
            if rec.get("packfix"):
                packfix.put_back_tried(rec)
            if rec.pop("question", None):                # it only waited for somebody: go on until it asks again
                rec["resumed"] = True
                in_background(rec, do_fix)
                continue
            if rec.get("packfix"):
                rec["packfix"].update(state="stuck", summary="The hoster restarted during the fix.")
            update(rec, status="stopped", phase=None,
                   error="The hoster restarted while fixing the pack. Run it again from Mods.")
        elif rec["status"] == "stopping" and states.get(rec["id"], {}).get("running"):
            in_background(rec, do_stop)                  # or nobody would ever finish that
        elif rec["status"] in ("starting", "running") and not rec.get("standby") \
                and not states.get(rec["id"], {}).get("running"):
            log(f"{rec['id']}: was running before the restart, starting it again")
            in_background(rec, do_start)


def machine_restarted() -> bool:
    """Whether the machine itself was restarted since the agent last ran."""
    try:
        now = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return False
    path = cfg.data_root() / ".boot"
    before = path.read_text().strip() if path.exists() else now
    path.write_text(now)
    return now != before


def start_everything():
    """The "start every server" choice for when the machine comes on."""
    for rec in list(SERVERS.values()):
        if rec.get("installed") and not rec.get("standby") and not rec.get("sleep") and rec["status"] in ("stopped", "crashed"):
            try:
                action(rec, "start", {})
            except ApiError as exc:
                log(f"{rec['id']}: not started with the machine: {exc}")
                update(rec, error=f"Not started when the machine came on: {exc}")


def refuse_while_updating():
    """For requests only. A restarted agent has to be able to start servers while
    the updater is still watching it."""
    if (updater.status("hoster") or {}).get("state") == "working":
        raise ApiError("this hoster is being updated - try again in a minute", 409)


def update_self(version):
    """Move this hoster to a release. The site only names it: the files come from
    mchoster's own releases, so a control token can't be used to run other code."""
    if not isinstance(version, str) or not updater.VERSION_RE.fullmatch(version):
        raise ApiError("invalid version")
    if updater.number(version) <= updater.number(VERSION):
        raise ApiError(f"this hoster already runs {VERSION}", 409)
    with LOCK:
        # A pack fixer that waits for an answer may wait for days, and asks again afterwards.
        busy = [r for r in SERVERS.values() if (r["status"] in ("provisioning", "fixing", "stopping")
                or not idle(r)) and not (r["status"] == "fixing" and r.get("question")) or r["id"] in JOBS]
        if busy:
            job = JOBS.get(busy[0]["id"])
            raise ApiError(f"a server is busy ({job.text.lower() if job else busy[0]['status']}) - "
                           "try again when that is done", 409)
        try:
            updater.begin("hoster", version)
        except updater.UpdateError as exc:
            raise ApiError(str(exc), 409) from exc


def set_startup(mode):
    """off: nothing starts by itself. running: whatever ran when the machine went
    down. all: every server."""
    if mode not in cfg.STARTUP:
        raise ApiError("unknown startup choice")
    try:
        r = subprocess.run([str(cfg.PROJECT_DIR / "mchoster-hoster"), "autostart", "off" if mode == "off" else "on"],
                           capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ApiError("mchoster-hoster could not be run on this machine", 409) from exc
    if r.returncode:
        raise ApiError(re.sub(r"\x1b\[[\d;]*m|^\[hoster\] ", "", r.stderr).strip()[-300:]
                       or "this could not be set up", 409)
    cfg.save({**cfg.load(), "startup": mode})


def set_reserve(body):
    """How much always stays free for the machine itself. Not more than servers leave: one that
    was promised its share has to be able to start again."""
    with LOCK:
        cap, new = capacity(), {}
        for k, least, unit in (("threads", cfg.MIN_RESERVE_THREADS, "threads"), ("ram_gb", cfg.MIN_RESERVE_RAM_GB, "GB of RAM")):
            n = body.get(k)
            if type(n) is not int or n < least:
                raise ApiError(f"at least {least} {unit} have to stay free for the machine")
            most = cap[f"total_{k}"] - cap[f"allocated_{k}"]
            if n > cap[f"reserve_{k}"] and n > most:
                raise ApiError(f"its servers need {cap[f'allocated_{k}']} of the {cap[f'total_{k}']} {unit}, "
                               f"so at most {max(0, most)} can stay free. Stop or delete servers first", 409)
            new[f"reserve_{k}"] = n
        cfg.save({**cfg.load(), **new})
    log(f"keeping {new['reserve_threads']} threads / {new['reserve_ram_gb']} GiB RAM free for the machine")


# --------------------------------------------------------------------- http

def is_protected(rel: str) -> bool:
    parts = safefs.split(rel)
    return bool(parts) and (parts[0] in ("libraries", "versions") or (len(parts) == 1 and parts[0] in (
        "server.jar", "fabric-server-launch.jar", "eula.txt", "bedrock_server")))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "mchoster-hoster"
    sys_version = ""
    timeout = 120

    def log_message(self, fmt, *args):
        pass

    def reply(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def body(self, limit=1 << 20) -> dict:
        length = self.length(limit)
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            raise ApiError("invalid JSON")
        if not isinstance(data, dict):
            raise ApiError("invalid JSON")
        return data

    def length(self, limit) -> int:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError("invalid Content-Length")
        if not 0 <= n <= limit:
            raise ApiError("too large", 413)
        self.body_read = True
        return n

    def drain(self):
        """Closing with an unread body resets the connection, and the caller
        would never see our error message."""
        n = self.headers.get("Content-Length") or "0"
        if not self.body_read and n.isdigit() and int(n) <= 1 << 20:
            self.rfile.read(int(n))

    def handle_method(self):
        self.close_connection = True
        self.body_read = False
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        self.unlocked = q.get("unlocked") == "1"         # the owner wants to change managed files too
        parts = [p for p in url.path.split("/") if p]
        try:
            if (self.command, url.path) == ("GET", "/v1/health"):
                return self.reply(200, {"ok": True, "version": VERSION})
            auth = self.headers.get("Authorization", "")
            if not cfg.verify_token(auth[7:].strip() if auth[:7].lower() == "bearer " else ""):
                raise ApiError("the control token was not accepted", 401)
            if parts[:1] != ["v1"]:
                raise ApiError("unknown endpoint", 404)
            self.route(self.command, parts[1:], q)
        except (ApiError, safefs.FsError) as exc:
            self.drain()
            self.reply(exc.status, {"error": str(exc)})
        except (BackendError, presets.InstallError) as exc:
            self.reply(400, {"error": str(exc)})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except Exception:
            log(traceback.format_exc())
            self.reply(500, {"error": "internal hoster error - see the hoster log"})

    do_GET = do_POST = do_PUT = do_DELETE = handle_method

    def route(self, method, parts, q):
        if (method, parts) == ("GET", ["overview"]):
            with LOCK:
                servers = [public(r) for r in SERVERS.values()]
            return self.reply(200, {"capacity": capacity(), "servers": servers})
        if (method, parts) == ("GET", ["versions"]):
            return self.reply(200, {"versions": presets.list_versions(q.get("kind", ""),
                                                                      q.get("mc"))})
        if (method, parts) == ("POST", ["servers"]):
            body = self.body()
            refuse_while_updating()
            return self.reply(202, public(create_copy(body) if body.get("copy") else create(body)))
        if (method, parts) == ("POST", ["update"]):
            update_self(self.body().get("version"))
            return self.reply(202, {"ok": True})
        if (method, parts) == ("POST", ["startup"]):
            set_startup(self.body().get("mode"))
            return self.reply(200, {"ok": True})
        if (method, parts) == ("POST", ["reserve"]):
            set_reserve(self.body())
            return self.reply(200, {"ok": True})
        if (method, parts) == ("POST", ["holds"]):
            set_holds(self.body().get("holds"))
            return self.reply(200, {"ok": True})
        if (method, parts) == ("PUT", ["uploads"]):
            uploads = cfg.data_root() / ".uploads"
            uploads.mkdir(exist_ok=True)
            uid = secrets.token_hex(12)
            safefs.write(uploads, f"{uid}.zip", self.rfile, self.length(MAX_FILE))
            return self.reply(201, {"upload_id": uid})
        if len(parts) >= 2 and parts[0] == "servers":
            rec = SERVERS.get(parts[1])
            if not rec:
                raise ApiError("this hoster has no such server", 404)
            return self.server_route(method, rec, parts[2:], q)
        raise ApiError("unknown endpoint", 404)

    def server_route(self, method, rec, rest, q):
        if not rest:
            if method == "GET":
                return self.reply(200, public(rec))
            if method == "DELETE":
                delete(rec)
                return self.reply(200, {"ok": True})
        elif rest == ["console"]:
            if method == "GET":
                try:
                    n = min(2000, max(1, int(q.get("tail", 200))))
                except ValueError:
                    n = 200
                installing = not rec.get("installed")
                lines = (backends.tail_file(backends.log_path(rec["id"]), n) if installing
                         else BACKEND.tail(rec, n))
                return self.reply(200, {"lines": lines})
            if method == "POST":
                cmd = " ".join(str(self.body().get("command", "")).split())[:1000]
                if not cmd:
                    raise ApiError("empty command")
                if rec["status"] not in ("starting", "running"):
                    raise ApiError("the server is not running", 409)
                BACKEND.command(rec, cmd)
                touch(rec)
                return self.reply(200, {"ok": True})
        elif rest == ["files"] and method == "GET":
            return self.reply(200, {"entries": [
                {**e, "managed": (ours := is_protected(f"{q.get('path', '')}/{e['name']}")),
                 "protected": ours and not self.unlocked} for e in safefs.listdir(rec["datadir"], q.get("path", ""))]})
        elif rest == ["file"]:
            return self.file_route(method, rec, q.get("path", ""))
        elif rest == ["folder"] and method == "POST":
            self.writable(rec, q.get("path", ""))
            safefs.mkdir(rec["datadir"], q.get("path", ""))
            return self.reply(200, {"ok": True})
        elif rest in (["rename"], ["copy"]) and method == "POST":
            data = self.body()
            src, dst = str(data.get("from", "")), str(data.get("to", ""))
            self.writable(rec, src if rest == ["rename"] else "")
            self.writable(rec, dst)
            if rest == ["rename"]:
                safefs.rename(rec["datadir"], src, dst)
            else:
                safefs.copy(rec["datadir"], src, dst,
                            rec["spec"]["disk_gb"] * 1024 ** 3 - safefs.usage_bytes(rec["datadir"]))
            return self.reply(200, {"ok": True})
        elif rest == ["mods"]:
            if method == "GET":
                report = rec.get("packfix") or {}
                if q.get("files"):                    # for the site, which looks them up
                    return self.reply(200, {"mods": [{
                        "file": f, "on": folder == packfix.MODS, "sha1": d["sha1"], "name": packfix.title(f, d), "ids": sorted(packs.ids(d)),
                        "version": d["mods"][0]["version"] if d["mods"] else ""} for folder, f, d in packs.jars(rec)],
                        "refused": rec.get("refused") or {}, "last": rec.get("packupdate"),
                        **(packs.prints(rec) if q.get("prints") else {})})
                return self.reply(200, {"mods": packfix.listing(rec), "by_hand": packfix.by_hand(rec), "report": {
                    k: report.get(k) for k in ("state", "steps", "summary")} if report else None})
            if method == "POST":
                self.writable(rec, "mods")
                if rec["status"] == "fixing":
                    raise ApiError("the pack is being fixed right now", 409)
                data = self.body()
                file, on = str(data.get("file", "")), bool(data.get("enabled"))
                if len(safefs.split(file)) != 1 or not file.lower().endswith(".jar"):
                    raise ApiError("invalid mod")
                a, b = (packfix.OFF, packfix.MODS) if on else (packfix.MODS, packfix.OFF)
                safefs.move(rec["datadir"], f"{a}/{file}", f"{b}/{file}")
                packfix.switched(rec, file, on)
                save_state()
                return self.reply(200, {"ok": True})
        elif rest == ["mods", "install"] and method == "POST":
            if rec["spec"]["preset"] in presets.WITHOUT_MODS:
                raise ApiError("this server has no mods", 409)
            self.writable(rec, "mods")
            if rec["status"] in ("fixing", "provisioning", "copying") or rec["id"] in JOBS:
                raise ApiError("the server is busy, try again in a moment", 409)
            try:
                twin = packs.add_mod(rec, self.body())
                return self.reply(200, {"there": True, **twin} if twin else {"ok": True})
            except presets.InstallError as exc:
                raise ApiError(str(exc), 502) from exc
        elif rest[:1] == ["plugins"] and is_paper(rec):
            if method == "GET":
                return self.reply(200, {"plugins": paper.listing(rec["datadir"])})
            data = self.body()
            self.writable(rec, "plugins")
            if rest == ["plugins"]:
                if data.get("remove"):
                    paper.remove(rec["datadir"], data.get("file"))
                else:
                    paper.switch(rec["datadir"], data.get("file"), bool(data.get("enabled")))
            elif rest == ["plugins", "install"]:
                try:
                    paper.install(rec["datadir"], data,
                                  rec["spec"]["disk_gb"] * 1024 ** 3 - safefs.usage_bytes(rec["datadir"]))
                except presets.InstallError as exc:
                    raise ApiError(str(exc), 502) from exc
            else:
                raise ApiError("unknown endpoint", 404)
            note_plugins(rec)
            return self.reply(200, {"ok": True})
        elif rest[:1] == ["datapacks"] and not is_bedrock(rec["spec"]):
            base = rec["datadir"]
            if rest == ["datapacks"] and method == "GET":
                return self.reply(200, {"datapacks": datapacks.listing(base)})
            self.writable(rec, datapacks.folder(base))
            room = rec["spec"]["disk_gb"] * 1024 ** 3 - safefs.usage_bytes(base)
            if rest == ["datapacks"] and method == "PUT":
                datapacks.upload(base, q.get("file"), self.rfile, self.length(datapacks.MAX_ZIP), room)
            elif rest == ["datapacks"] and method == "POST":
                data = self.body()
                if data.get("remove"):
                    datapacks.remove(base, data.get("file"))
                elif data.get("top"):
                    if rec["status"] != "running":
                        raise ApiError("start the server first", 409)
                    datapacks.to_top(datapacks._name(base, data.get("file")), lambda c: BACKEND.command(rec, c), lambda: BACKEND.tail(rec, 2000))
                    return self.reply(200, {"ok": True})
                else:
                    datapacks.switch(base, data.get("file"), bool(data.get("enabled")))
            elif rest == ["datapacks", "install"] and method == "POST":
                try:
                    datapacks.install(base, self.body(), room)
                except presets.InstallError as exc:
                    raise ApiError(str(exc), 502) from exc
            else:
                raise ApiError("unknown endpoint", 404)
            note_plugins(rec, "data-packs")
            return self.reply(200, {"ok": True})
        elif rest == ["properties"]:
            if method == "GET":
                return self.reply(200, {"properties": settings_of(rec)})
            if method == "POST":
                self.writable(rec, "server.properties")
                changes = self.body()
                if any(not re.fullmatch(r"[a-z0-9.\-]{1,64}", k) for k in changes):
                    raise ApiError("invalid property name")
                many = changes.pop(software.THREADS, None) if rec["spec"]["preset"] == "folia" else None
                if many is not None and not re.fullmatch(r"\d{1,4}", str(many)):
                    raise ApiError("invalid number")
                wait = changes.pop(paper.THROTTLE, None) if is_paper(rec) else None
                if wait is not None and not re.fullmatch(r"-?\d{1,9}", str(wait)):
                    raise ApiError("invalid number")
                with noting_settings(rec):
                    if many is not None:
                        software.set_threads(rec, str(int(many)))
                    if wait is not None:
                        paper.set_throttle(rec["datadir"], str(wait))
                        rec["throttle"] = str(wait)
                    presets.set_properties(Path(rec["datadir"]), changes, plain=is_bedrock(rec["spec"]))
                return self.reply(200, {"ok": True})
        elif rest == ["pack-hints"] and method == "GET":
            return self.reply(200, packs.hints(rec))
        elif rest == ["pack-is"] and method == "POST":
            pack = self.body().get("modpack")
            self.writable(rec, "mods")
            if rec["spec"]["preset"] in presets.WITHOUT_MODS or not isinstance(pack, dict) or not pack.get("url"):
                raise ApiError("this server has no modpack", 409)
            with LOCK:
                if rec["id"] in JOBS or rec["status"] not in ("running", "starting", "stopped", "crashed", "eula"):
                    raise ApiError("the server is busy - try again in a moment", 409)
                packs.declare(rec, pack, update)
            return self.reply(200, {"ok": True})
        elif rest == ["pack-update"] and method == "POST":
            body = self.body(BIG_BODY)
            refuse_while_updating()
            start_pack(rec, body)
            return self.reply(202, {"ok": True})
        elif rest == ["players-pack"] and rec["spec"]["preset"] not in presets.WITHOUT_MODS and rec.get("installed"):
            if method == "GET" and q.get("sign"):
                return self.send_file(*packs.open_client(rec, q["sign"], q.get("kind", "")))
            if method == "POST":
                if rec["id"] in JOBS or rec["status"] == "fixing":
                    raise ApiError("the server's mods are being changed right now", 409)
                return self.reply(200, packs.build_client(rec, self.body(BIG_BODY)))
            return self.reply(200, packs.client_state(rec))
        elif rest == ["server-pack"] and rec["spec"]["preset"] not in presets.WITHOUT_MODS and rec.get("installed"):
            if method == "GET" and q.get("get"):
                return self.send_file(*safefs.open_read(backup.outside(rec["id"]), packs.SERVER_PACK))
            if method == "POST":
                refuse_while_updating()
                start_server_pack(rec)
                return self.reply(202, {"ok": True})
            job = JOBS.get(rec["id"])
            made = backup.exported(rec, packs.SERVER_PACK)
            return self.reply(200, {"state": "working" if job and job.kind == "server-pack" else "ready" if made else "none",
                                    "size": made["size"] if made else None})
        elif rest == ["size"] and method == "POST":
            body = self.body()
            refuse_while_updating()
            resize(rec, body)
            return self.reply(202, public(rec))
        elif rest == ["folder"] and method == "GET":           # one folder as a .zip
            if q.get("get"):
                return self.send_file(*safefs.open_read(backup.outside(rec["id"]), FOLDER_ZIP))
            job, made = JOBS.get(rec["id"]), backup.exported(rec, FOLDER_ZIP)
            if job and job.kind == "folder":
                return self.reply(200, {"state": "working", "pct": job.pct})
            if made and rec.get("folder_zip") == q.get("path", ""):
                return self.reply(200, {"state": "ready", "size": made["size"]})
            return self.reply(200, {"state": "none", "error": rec.get("folder_error")})
        elif rest == ["sleep"] and method == "POST":
            body = self.body()
            refuse_while_updating()
            set_sleep(rec, body.get("mode"))
            return self.reply(200, public(rec))
        elif rest == ["piece"]:                          # a large file, see pieces.py
            path, uid = q.get("path", ""), q.get("id", "")
            if method == "PUT":
                return self.reply(200, pieces.receive(rec, path, uid, int(q["at"]) if q.get("at", "").isdigit() else -1, self.rfile,
                                                      self.length(pieces.LARGEST), lambda path, fn: self.place(rec, path, fn)))
            if method == "POST":
                size = self.body().get("size")
                self.writable(rec, path)
                return self.reply(201, {"id": pieces.begin(rec, path, size if type(size) is int else 0)})
            if method == "DELETE":
                pieces.drop(rec, uid)
                return self.reply(200, {"ok": True})
        elif rest == ["unzip"] and method == "GET":
            if path := q.get("path"):
                return self.reply(200, unzip.look(rec["datadir"], path, software.level(rec["datadir"])))
            job = JOBS.get(rec["id"])
            return self.reply(200, {"working": bool(job and job.kind == "unzip"), "error": rec.get("unzip_error")})
        elif rest == ["unzip"] and method == "POST":
            body = self.body()
            refuse_while_updating()
            start_unzip(rec, body, lambda target: self.writable(rec, target))
            return self.reply(202, {"ok": True})
        elif rest == ["folder-zip"] and method == "POST":
            body = self.body()
            refuse_while_updating()
            return self.reply(202, {"ok": True, "result": start_folder(rec, str(body.get("path", "")), body.get("names"))})
        elif rest == ["incoming"]:                       # a server brought along, see bring.py
            if method == "PUT" and bring.waiting(rec):
                n = bring.receive(rec, int(q["at"]) if q.get("at", "").isdigit() else -1, self.rfile, self.length(bring.PIECE), save_state)
                rec["phase"] = f"Receiving the files, {100 * n // rec['incoming']['size']}%"
            elif method == "POST":
                why = str(self.body().get("error") or "")[:300]
                if why and bring.waiting(rec):
                    update(rec, status="error", phase=None, error=why)
                elif not why:
                    files_arrived(rec)
            return self.reply(200, {"waiting": bring.waiting(rec), "got": bring.got(rec)})
        elif rest == ["software"]:
            if method == "GET":
                return self.reply(200, software.options(rec))
            if method == "POST":
                body = self.body()
                refuse_while_updating()
                start_move(rec, body)
                return self.reply(202, {"ok": True})
        elif rest == ["map"]:
            if method == "POST":
                body = self.body()
                on, live = bool(body.get("on")), bool(body.get("on") and body.get("live"))
                if live and not livemap.able(rec, BACKEND):
                    raise ApiError("this server can't tell where its players are", 409)
                if on and not worldmap.able(rec):
                    raise ApiError("there are no maps of Bedrock servers", 409)
                if on != bool(rec.get("map")):
                    update(rec, map=on)
                    worldmap.look_soon(rec["id"])
                if live != bool(rec.get("live_map")):
                    waiting = {k: v for k, v in (rec.get("waiting") or {}).items() if k != "live-map"}
                    if live and rec["status"] in ("starting", "running") and not rec.get("rcon"):
                        waiting["live-map"] = [None, "changed"]
                    update(rec, live_map=live, waiting=waiting)
            return self.reply(200, worldmap.status(rec))
        elif rest == ["tile"] and method == "GET" and rec.get("map"):
            return self.send_file(*worldmap.tile(rec["id"], q.get("name", "")))
        elif rest == ["biomes"] and method == "GET" and rec.get("map"):
            return self.send_file(*worldmap.biomes(rec["id"], q.get("name", "")))
        elif rest == ["live"] and method == "GET" and rec.get("live_map"):
            return self.reply(200, livemap.now(rec, BACKEND))
        elif rest == ["export"] and method == "GET":
            if not rec.get("installed"):
                raise ApiError("the server is not installed yet", 409)
            return self.reply(200, {"spec": rec["spec"], "packfix": rec.get("packfix")})
        elif rest == ["listing"] and method == "GET":
            found = mirror.listing(rec["datadir"])
            return self.reply(200, {"files": found["files"], "dirs": found["dirs"]})
        elif rest == ["pack"] and method == "POST":
            paths = self.body(BIG_BODY).get("paths")
            length, send = mirror.pack(rec["datadir"], paths if isinstance(paths, list) else [])
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(length))
            self.send_header("Connection", "close")
            self.end_headers()
            return send(self.wfile.write)
        elif rest == ["plan"] and method == "POST":
            return self.reply(200, {"need": receiving(rec, mirror.plan, self.body(BIG_BODY))})
        elif rest == ["unpack"] and method == "PUT":
            n = self.length(rec["spec"]["disk_gb"] * 1024 ** 3 + BIG_BODY)
            receiving(rec, mirror.unpack, self.rfile, n)
            return self.reply(200, {"ok": True})
        elif rest == ["apply"] and method == "POST":
            data = self.body(BIG_BODY)
            receiving(rec, finish_copy, data.get("packfix"), bool(data.get("loose")))
            return self.reply(200, public(rec))
        elif rest == ["freeze"] and method == "POST":
            if job := JOBS.get(rec["id"]):
                raise ApiError(f"the server is busy ({job.text.lower()}) - try again in a moment", 409)
            return self.reply(200, freeze(rec, bool(self.body().get("on"))))
        elif rest == ["backups"]:
            if method == "GET":
                return self.reply(200, {"backups": backup.on_server(rec), "export": backup.exported(rec),
                                        "last": rec.get("backup")})
            if method == "POST":
                body = self.body()
                refuse_while_updating()
                start_backup(rec, body)
                return self.reply(202, {"ok": True})
        elif rest == ["backup"]:
            name, out = q.get("name", ""), bool(q.get("outside"))
            if method == "GET":
                return self.send_file(*backup.open_backup(rec, name, out))
            if method == "DELETE":
                backup.remove(rec, name, out)
                return self.reply(200, {"ok": True})
            if method == "PUT":                    # one the site kept, on its way back
                if not backup.NAME.fullmatch(name):
                    raise ApiError("invalid name")
                n = self.length(1 << 50)
                if n > backup.machine_room():
                    raise ApiError("the hoster's disk is too full for this backup", 413)
                backup.outside(rec["id"]).mkdir(parents=True, exist_ok=True)
                safefs.write(backup.outside(rec["id"]), name, self.rfile, n)
                return self.reply(200, {"ok": True})
        elif rest == ["restore"] and method == "POST":
            body = self.body()
            refuse_while_updating()
            start_restore(rec, body)
            return self.reply(202, {"ok": True})
        elif rest == ["exported"]:
            if method == "GET":
                return self.send_file(*safefs.open_read(backup.outside(rec["id"]), "export.zip"))
            if method == "POST":
                body = self.body()
                refuse_while_updating()
                start_export(rec, body)
                return self.reply(202, {"ok": True})
        elif rest == ["standby"] and method == "POST":
            data = self.body()
            set_standby(rec, bool(data.get("on")), data.get("listing_id"))
            return self.reply(200, public(rec))
        elif rest == ["answer"] and method == "POST":
            data = self.body()
            with LOCK:
                if (rec.get("question") or {}).get("id") != data.get("id"):
                    raise ApiError("this was answered already", 409)
                packfix.ANSWERS[rec["id"]] = {"id": data["id"], "accept": [str(k) for k in data.get("accept") or []][:2000],
                                 "key": data.get("curseforge_key")}
            return self.reply(200, {"ok": True})
        elif rest == ["fixing"] and method == "POST":
            rec["spec"]["ask"] = bool(self.body().get("ask"))
            save_state()
            return self.reply(200, public(rec))
        elif len(rest) == 1 and method == "POST" and rest[0] in ("start", "stop", "kill", "restart", "retry", "fix", "eula"):
            body = self.body()
            refuse_while_updating()
            packfix.note_broken(rec, body)
            action(rec, rest[0], body)
            return self.reply(202, public(rec))
        raise ApiError("unknown endpoint", 404)

    def writable(self, rec, path):
        if not rec.get("installed"):
            raise ApiError("the server is still being installed", 409)
        if rec.get("standby"):
            raise ApiError("this is a live copy, so changes belong on the original", 409)
        if is_protected(path) and not self.unlocked:
            raise ApiError("this file is managed by mchoster and can't be changed", 403)
        touch(rec)

    def send_file(self, fh, size):
        with fh:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.send_header("Connection", "close")
            self.end_headers()
            # The file may grow or shrink meanwhile: send exactly `size`.
            left = size
            while left and (chunk := fh.read(min(safefs.CHUNK, left))):
                self.wfile.write(chunk)
                left -= len(chunk)

    def place(self, rec, path, fn):
        """Have fn put a file somebody uploaded among the server's."""
        self.writable(rec, path)
        with noting_settings(rec, path):
            fn()
        if is_paper(rec) and safefs.split(path)[0] == paper.ON and paper.JAR.fullmatch(safefs.split(path)[-1]):
            note_plugins(rec)

    def file_route(self, method, rec, path):
        base = rec["datadir"]
        if method == "GET":
            return self.send_file(*safefs.open_read(base, path))
        self.writable(rec, path)
        if method == "PUT":
            n = self.length(MAX_FILE)
            used = safefs.usage_bytes(base)
            if used + n > rec["spec"]["disk_gb"] * 1024 ** 3:
                raise ApiError("not enough disk left on this server", 413)
            self.place(rec, path, lambda: safefs.write(base, path, self.rfile, n))
            return self.reply(200, {"ok": True})
        if method == "DELETE":
            safefs.delete(base, path)
            return self.reply(200, {"ok": True})
        raise ApiError("unknown endpoint", 404)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64


def main():
    global BACKEND
    cfg.data_root().mkdir(parents=True, exist_ok=True)
    if not cfg.token_hash():
        log("FATAL: no token configured. Run ./mchoster-hoster first.")
        return 1
    try:
        load_state()
        BACKEND = backends.select_backend()
        BACKEND.prepare()
    except (BackendError, ValueError, KeyError) as exc:
        log(f"FATAL: {exc}")
        return 1
    server = Server(("0.0.0.0", cfg.port()), Handler)
    came_on = machine_restarted()
    resume()
    if came_on and cfg.startup() == "all":
        start_everything()
    threading.Thread(target=monitor, daemon=True).start()
    threading.Thread(target=worldmap.run, args=(SERVERS, log), daemon=True).start()
    threading.Thread(target=livemap.run, args=(SERVERS, log), daemon=True).start()
    log(f"v{VERSION} listening on :{cfg.port()} (backend={BACKEND.name}, reserve "
        f"{cfg.reserve_threads()} threads / {cfg.reserve_ram_gb()} GiB RAM, "
        f"{len(SERVERS)} server(s))")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
