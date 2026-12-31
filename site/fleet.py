"""What is actually happening on the hosters.

A background thread asks every hoster for an overview every few seconds and
keeps the answers here. Pages read from this, so they are fast even when a
hoster is down, and never show a status nobody has confirmed: if the hoster is
silent the server is "unreachable", and if the hoster does not know the server
it is "missing" - regardless of what the database last said.
"""
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import db
import holds
import hosters as hoster_api
import pages
import properties
import webhooks
from hosters import HosterError

INTERVAL = 4
STALE = 30          # seconds without an answer before a snapshot is ignored
NEW_GRACE = 30      # a server this young may not be on the hoster's list yet

WITHOUT_MODS = ("vanilla", "paper", "folia", "bedrock")
PLUGINS = ("paper", "folia")
PATIENCE = 10            # seconds a server gets to stop before the page offers to kill it
MODDED = {"modpack", "fabric", "forge", "neoforge"}      # a server can become another one of these, see packs.py

# status: (label, tone, is it changing right now)
STATUS = {
    "running": ("Running", "ok", False),
    "starting": ("Starting", "busy", True),
    "provisioning": ("Installing", "busy", True),
    "eula": ("Waiting for you", "busy", False),
    "fixing": ("Testing pack", "busy", True),
    "copying": ("Copying", "busy", True),
    "stopping": ("Stopping", "busy", True),
    "stopped": ("Stopped", "off", False),
    "crashed": ("Crashed", "bad", False),
    "error": ("Install failed", "bad", False),
    "unreachable": ("Hoster unreachable", "bad", False),
    "missing": ("Missing", "bad", False),
}

_snap: dict[int, dict] = {}
_pool = ThreadPoolExecutor(16)
_ready = threading.Event()


def poll(hoster) -> dict:
    asked = time.time()
    try:
        data = hoster_api.overview(hoster)
        snap = {"ok": True, "error": None, "silent": False, "at": time.time(), "asked": asked,
                "capacity": data["capacity"], "servers": {s["id"]: s for s in data["servers"]}}
    except (HosterError, KeyError, TypeError) as exc:
        old = _snap.get(hoster["id"], {})
        snap = {"ok": False, "error": str(exc), "silent": getattr(exc, "unreachable", False), "at": time.time(), "asked": asked,
                "capacity": old.get("capacity") or json.loads(hoster["last_capacity"] or "{}"),
                "servers": {}}
    current = _snap.get(hoster["id"])
    if current and current["asked"] > asked:
        return current           # a newer answer arrived while we waited
    _snap[hoster["id"]] = snap
    webhooks.look(hoster, snap)
    if snap["ok"]:
        db.run("UPDATE hosters SET last_seen=datetime('now'), last_capacity=? WHERE id=?",
               json.dumps(snap["capacity"]), hoster["id"])
        for row in db.all("SELECT * FROM servers WHERE hoster_id=?", hoster["id"]):
            live = snap["servers"].get(row["hoster_server_id"])
            if not live:
                continue
            pages.sync(hoster, row, live)
            spec = live["spec"]
            if spec.get("preset") != row["preset"] and {spec.get("preset"), row["preset"]} == set(PLUGINS):
                db.run("UPDATE servers SET preset=? WHERE id=? AND hoster_server_id=?", spec["preset"], row["id"],
                       row["hoster_server_id"])         # it was moved, see software.py there
            elif spec.get("preset") != row["preset"] and {spec.get("preset"), row["preset"]} <= MODDED:
                db.run("UPDATE servers SET preset=?, modpack=? WHERE id=? AND hoster_server_id=?", spec["preset"],
                       json.dumps(spec["modpack"]) if spec["preset"] == "modpack" else "", row["id"], row["hoster_server_id"])
            if (pack := spec.get("modpack")) and row["preset"] == "modpack" and pack != json.loads(row["modpack"] or "null"):
                db.run("UPDATE servers SET modpack=? WHERE id=? AND hoster_server_id=?", json.dumps(pack), row["id"],
                       row["hoster_server_id"])         # it was updated, see packs.py there
            if live.get("sleep", row["asleep"]) != row["asleep"]:
                db.run("UPDATE servers SET asleep=? WHERE id=? AND hoster_server_id=?", live["sleep"], row["id"], row["hoster_server_id"])
            size = tuple(spec.get(k) or row[k] for k in ("vcpus", "ram_gb", "disk_gb"))
            if size != (row["vcpus"], row["ram_gb"], row["disk_gb"]):
                db.run("UPDATE servers SET vcpus=?, ram_gb=?, disk_gb=? WHERE id=? AND hoster_server_id=?", *size, row["id"],
                       row["hoster_server_id"])
            new = (live["status"], live["error"], live["host_port"], spec.get("version") or "",
                   spec.get("loader") or "", spec.get("loader_version") or "")
            if new != tuple(row[k] for k in ("status", "error", "host_port", "version",
                                              "loader", "loader_version")):
                db.run("UPDATE servers SET status=?, error=?, host_port=?, version=?, loader=?, "
                       "loader_version=? WHERE id=? AND hoster_server_id=?", *new, row["id"],
                       row["hoster_server_id"])       # it may have moved while we asked
        holds.sync(hoster, snap["capacity"])
    return snap


def poll_all():
    rows = db.all("SELECT * FROM hosters")
    list(_pool.map(poll, rows))
    for gone in set(_snap) - {r["id"] for r in rows}:
        _snap.pop(gone, None)
    _ready.set()


def _loop():
    while True:
        try:
            poll_all()
        except Exception as exc:  # keep polling whatever happens
            print(f"[site] poller: {exc!r}", flush=True)
        time.sleep(INTERVAL)


def start():
    threading.Thread(target=_loop, daemon=True).start()


def hoster_state(hoster_id) -> dict:
    _ready.wait(8)
    snap = _snap.get(hoster_id)
    if not snap or time.time() - snap["at"] > STALE:
        return {"ok": False, "error": "no answer yet", "capacity": {}, "servers": {}}
    return snap


def waiting(srv, live) -> dict | None:
    """Settings that were changed since the server started."""
    if not (new := live.get("waiting")):
        return None
    names = sorted(properties.label(k, srv["preset"]) for k in new)
    return {"max_players": new.get("max-players"),
            "text": ", ".join(names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")}


def describe(srv) -> dict:
    """Confirmed state of a server row, ready for templates and the JSON API."""
    snap = hoster_state(srv["hoster_id"])
    live = snap["servers"].get(srv["hoster_server_id"])
    numbers, phase, error, started = {}, None, None, None
    if live:
        status, error, phase = live["status"], live["error"], live["phase"]
        numbers, started = live["live"], live["started_at"]
    elif not snap["ok"]:
        status, error = "unreachable", snap["error"]
    elif db.one("SELECT created_at > datetime('now', ?) new FROM servers WHERE id=?",
                f"-{NEW_GRACE} seconds", srv["id"])["new"]:
        status = "provisioning"
    else:
        status = "missing"
        error = "The hoster has no record of this server, so there is nothing to start. " \
                "You can remove the entry."
    label, tone, busy = STATUS.get(status, (status, "off", False))
    since = live.get("stopping") if live else None
    if since is not None:
        since += round(time.time() - snap["at"])
    if ending := status == "fixing" and (since is not None or phase == "Stopping"):      # the pack fixer was told to stop
        label, phase = "Stopping", None
    question = live.get("question") if live and status == "fixing" and not ending else None
    if question:
        label, tone, busy, phase = "Waiting for you", "busy", False, None
    asleep = (live.get("sleep") or "") if live and status in ("stopped", "crashed", "eula", "error") else ""
    if asleep:
        label, tone, busy = "Deep sleep", "off", False
    wakes = asleep != "admin"
    players = numbers.get("players")
    ram = srv["ram_gb"] * 1024 ** 3
    disk = srv["disk_gb"] * 1024 ** 3
    return {
        "id": srv["id"], "status": status, "asleep": asleep, "label": label, "tone": tone, "busy": busy,
        "error": error, "phase": phase, "started_at": started,
        "patience": max(0, PATIENCE - since) if since is not None else None,       # until it can be forced
        "players": players, "job": live.get("job") if live else None,
        "waiting": waiting(srv, live) if live and status == "running" else None,
        "question": question, "ask": bool(live and (live.get("spec") or {}).get("ask")),
        "crash": live.get("crash") if live and status in ("starting", "running") else None,
        # Percent of what the server was given, not of one thread.
        "cpu": round(numbers["cpu_pct"] / srv["vcpus"]) if "cpu_pct" in numbers else None,
        "mem": round(100 * numbers["mem_bytes"] / ram) if "mem_bytes" in numbers else None,
        "mem_bytes": numbers.get("mem_bytes"),
        "disk": round(100 * numbers["disk_bytes"] / disk) if "disk_bytes" in numbers else None,
        "disk_bytes": numbers.get("disk_bytes"),
        "can": {
            "start": status in ("stopped", "crashed") and wakes,
            "stop": status in ("starting", "running", "fixing") and not ending,
            "kill": since is not None and since >= PATIENCE,
            "restart": status == "running",
            "retry": status == "error" and wakes, "eula": status == "eula" and wakes,
            "fix": (status == "crashed" or status == "stopped" and bool(live.get("unfixed"))) and wakes and srv["preset"] not in WITHOUT_MODS,
            "command": status in ("starting", "running"),
            "duplicate": status in ("starting", "running", "stopped", "crashed"),
        },
    }


def fits(cap: dict, vcpus, ram_gb, disk_gb) -> bool:
    return (vcpus <= cap.get("available_threads", 0) and ram_gb <= cap.get("available_ram_gb", 0)
            and disk_gb <= cap.get("available_disk_gb", 0))


def usable(listing) -> list:
    """(hoster, its capacity) of those that orders for this plan can be placed on, whether
    or not there is room. Only live, reachable, isolated and selected ones."""
    chosen = json.loads(listing["hoster_ids"] or "[]")
    states = [(h, hoster_state(h["id"])) for h in db.all("SELECT * FROM hosters WHERE status='live'") if h["id"] in chosen]
    return [(h, snap["capacity"]) for h, snap in states if snap["ok"] and snap["capacity"].get("isolated")]


def candidates(listing) -> list:
    """The ones with room for it right now, emptiest first."""
    out = [(cap["available_ram_gb"], h) for h, cap in usable(listing)
           if fits(cap, listing["vcpus"], listing["ram_gb"], listing["disk_gb"])]
    return [h for _, h in sorted(out, key=lambda x: -x[0])]
