"""What a server's public page shows. Its address is made in routing.py.

The hoster draws the map (worldmap.py there). This side only says which servers want
one, and passes the pictures on.
"""
import json
import re
import time

import db
from hosters import HosterError

USUAL = {"show": "info", "address": True, "players": True, "type": True, "pack": False, "text": ""}
SHOW = ("info", "map", "off")
PART = re.compile(r"(.+)/(?:(map\.json|modpack\.json|modpack)|tiles/([0-5]/-?\d{1,6}_-?\d{1,6})\.png)")
KEEP = 5                         # seconds an answer about a map is good for, however many ask

_worlds: dict[int, tuple] = {}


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
    if show not in SHOW or show == "map" and srv["preset"] == "bedrock":
        raise ProvisionError("Choose what the public page should show.")
    old = settings(srv)
    if show == "off":                               # the rest isn't on screen then: keep it
        new = {**old, "show": show}
    else:
        new = {"show": show, **{k: k in form for k in ("address", "players", "type", "pack")},
               "text": form.get("text", "").replace("\r\n", "\n").strip()[:500]}
    db.run("UPDATE servers SET page_cfg=? WHERE id=?", json.dumps(new), srv["id"])
    _worlds.pop(srv["id"], None)
    if (show == "map") != (old["show"] == "map"):
        try:
            remote.set_map(show == "map")
        except HosterError:
            pass                                    # sync() will, once it answers
    return new


def sync(hoster, row, live):
    """After each answer of a hoster: does it draw the maps it should? Also covers
    servers that moved to another machine."""
    want = settings(row)["show"] == "map"
    if "map" in live and live["map"] != want:
        from hosters import Remote
        try:
            Remote(hoster, row["hoster_server_id"]).set_map(want)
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


def now(srv) -> dict:
    """Only what the owner wants to show."""
    if not srv["page"]["players"]:
        return {}
    up = srv["live"]["status"] == "running"
    who = srv["live"]["players"] if up else None
    return {"online": up, "players": who and {k: who[k] for k in ("online", "max")}}      # never their names


def progress(srv, remote) -> str:
    if not srv["web_page"] or srv["page"]["show"] != "map":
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
