"""What a server's public page shows. Its address is made in routing.py.

The hoster draws the map (worldmap.py there). This side only says which servers want
one, and passes the pictures on. A live map also shows the players (livemap.py there).
"""
import json
import re
import threading
import time
from collections import deque

import db
from hosters import HosterError

USUAL = {"show": "info", "address": True, "players": True, "type": True, "pack": True, "text": "",
         # For the live map. Two lists, so that changing `only` never shows who was hidden.
         "only": False, "hidden": [], "shown": [], "delay": 0}
SHOW = ("info", "map", "live", "off")
MAPS = ("map", "live")
DELAYS = {0: "Right away", 60: "1 minute late", 300: "5 minutes late"}
PART = re.compile(r"(.+)/(?:(map\.json|live\.json|modpack\.json|modpack|biomes/-?\d{1,6}_-?\d{1,6}\.json)|tiles/([0-5]/-?\d{1,6}_-?\d{1,6})\.png)")
KEEP = 5                         # seconds an answer about a map is good for, however many ask

_worlds: dict[int, tuple] = {}
LIVE_KEEP = 1.5                  # the same for where players are
_seen: dict[int, deque] = {}     # (when, state, players), as far back as the delay needs
_asking: dict[int, threading.Lock] = {}
_lock = threading.Lock()


def settings(row) -> dict:
    return {**USUAL, **json.loads(row["page_cfg"] or "{}")}


def split(path) -> tuple[str, str | None]:
    """The address of the page, and which part of it is wanted."""
    if m := PART.fullmatch(path):
        return m[1], m[2] or m[3]
    return path, None


def save(srv, remote, form) -> dict:
    from provisioning import ProvisionError
    show = form.get("show")
    if show not in SHOW or show in MAPS and srv["preset"] == "bedrock":
        raise ProvisionError("Choose what the public page should show.")
    old = settings(srv)
    if show == "live" and old["show"] != "live" and (why := no_live(srv)):
        raise ProvisionError(why)
    if show == "off":                               # the rest isn't on screen then: keep it
        new = {**old, "show": show}
    else:
        new = {"show": show, **{k: k in form for k in ("address", "players", "type", "pack")},
               "text": form.get("text", "").replace("\r\n", "\n").strip()[:500],
               **{k: old[k] for k in ("only", "hidden", "shown", "delay")}}
        if show == "live":
            new["only"] = form.get("who") == "only"
            for k in ("hidden", "shown"):
                new[k] = list(dict.fromkeys(re.findall(r"[^\s,;]{1,40}", form.get(k, ""))))[:200]
            new["delay"] = next((d for d in DELAYS if str(d) == form.get("delay")), 0)
    db.run("UPDATE servers SET page_cfg=? WHERE id=?", json.dumps(new), srv["id"])
    _worlds.pop(srv["id"], None)
    _seen.pop(srv["id"], None)
    if show != old["show"] and {show, old["show"]} & set(MAPS):
        try:
            remote.set_map(show in MAPS, show == "live")
        except HosterError:
            pass                                    # sync() will, once it answers
    return new


def sync(hoster, row, live):
    """After each answer of a hoster: does it draw the maps it should? Also covers
    servers that moved to another machine."""
    show = settings(row)["show"]
    want, positions = show in MAPS, show == "live" and not _never_live(row)
    if "map" in live and live["map"] != want or "live_map" in live and live["live_map"] != positions:
        from hosters import Remote
        try:
            Remote(hoster, row["hoster_server_id"]).set_map(want, positions)
        except HosterError:
            pass


def world(server_id, remote) -> dict:
    """Which parts of the map there are."""
    at, found = _worlds.get(server_id, (0, None))
    if time.time() - at > KEEP:
        got = remote.map()
        found = {k: got[k] for k in ("tiles", "spawn", "total", "left")}
        _worlds[server_id] = (time.time(), found)
    return found


def no_live(srv) -> str:
    """Why this server can't have a live map, or ""."""
    import fleet
    snap = fleet.hoster_state(srv["hoster_id"])
    return _never_live(srv) or (f"{srv['hoster']} can't do this yet. Update it first."
                                if snap["ok"] and not snap["capacity"].get("live_map") else "")


def _never_live(srv) -> str:
    if srv["preset"] == "bedrock":
        return "Not available for Bedrock servers."
    if srv["preset"] == "folia":
        return "Not available for Folia, which can't tell where players are."
    version = [int(n) for n in re.findall(r"\d+", srv["version"] or "")]
    if version and version < [1, 13]:
        return "Needs Minecraft 1.13 or newer."
    return ""


def live(srv, remote) -> dict:
    """Where the players are, as far as visitors may know. However many look, the hoster is
    asked once, and only while somebody does. So with a delay, the first one has to wait."""
    page, sid = settings(srv), srv["id"]
    with _lock:
        seen, asking = _seen.setdefault(sid, deque()), _asking.setdefault(sid, threading.Lock())
        due = not seen or time.time() - seen[-1][0] > LIVE_KEEP
    if due and asking.acquire(blocking=False):
        try:
            got = remote.live()
        except HosterError:
            got = {"state": "waiting", "players": []}
        finally:
            asking.release()
        with _lock:
            seen.append((time.time(), got["state"], got["players"]))
    then = time.time() - page["delay"]
    with _lock:
        if not seen:                                # the first visitor's question is on its way
            return {"state": "waiting", "players": []}
        while len(seen) > 1 and seen[1][0] <= then:
            seen.popleft()
        (at, state, players), newest = seen[0] if page["delay"] else seen[-1], seen[-1][1]
        soon = next((when for when, *_ in seen if when > then), then + page["delay"])
    if newest != "live":                            # nothing late about that
        state, players = newest, []
    elif page["delay"] and not then - 20 < at <= then:
        return {"state": "late", "players": [], "left": max(1, round(soon - then))}
    named = {name.lower() for name in page["shown" if page["only"] else "hidden"]}
    return {"state": state, "players": [{k: p[k] for k in ("name", "x", "y", "z", "world")} for p in players
                                        if (p["name"].lower() in named) == page["only"]]}


def now(srv) -> dict:
    """Only what the owner wants to show."""
    if not srv["page"]["players"]:
        return {}
    up = srv["live"]["status"] == "running"
    # A live map has a list of its own. Next to it, this would tell that somebody is hidden.
    who = srv["live"]["players"] if up and srv["page"]["show"] != "live" else None
    return {"online": up, "players": who and {k: who[k] for k in ("online", "max")}}      # never their names


def progress(srv, remote) -> str:
    if not srv["web_page"] or srv["page"]["show"] not in MAPS:
        return ""
    try:
        got = world(srv["id"], remote)
    except HosterError:
        return ""
    if got["total"] is None:
        return "Drawing starts in a moment."
    if not got["total"]:
        return "Nothing has been explored yet."
    if got["left"]:
        return f"Being drawn: {got['total'] - got['left']} of {got['total']} areas are done."
    return "The map is up to date."
