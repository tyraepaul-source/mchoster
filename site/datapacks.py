"""Data packs from Modrinth, and having players download their textures.

As with plugins, a visitor only sends a project's id. What is downloaded is looked up
here, with its checksum.

A data pack with new items or blocks has textures for them, which every player's game
needs. Minecraft offers players one resource pack when they join: an address and a
checksum in server.properties. For a pack from Modrinth, that is Modrinth's own address,
for an uploaded one it is this site's (/textures/...).
"""
import ipaddress
import json
import re
from urllib.parse import quote, urlencode, urlsplit

from modpacks import MODRINTH, PackError
from plugins import MOST, _get, pick

FILE = re.compile(r"[^/\\\0]{1,200}\.zip", re.I)
LOADER = json.dumps(["datapack"])
TEXTURES = ("required-resource-pack", "optional-resource-pack")      # Modrinth's names for a file next to the pack


def search(text: str, mc: str, any_version: bool) -> list[dict]:
    facets = [["project_type:datapack"]] + ([] if any_version else [[f"versions:{mc}"]])
    rows = _get(f"{MODRINTH}/search?" + urlencode({
        "query": text, "limit": 20, "facets": json.dumps(facets), "index": "relevance" if text else "downloads"}))["hits"]
    return [{"id": p["project_id"], "name": p["title"], "summary": p["description"], "icon": p.get("icon_url"),
             "downloads": p["downloads"], "page": f"https://modrinth.com/datapack/{quote(p['slug'], safe='')}",
             "fits": mc in p["versions"]} for p in rows]


def _file(v) -> dict | None:
    zips = [f for f in v["files"] if FILE.fullmatch(f["filename"]) and f.get("file_type") not in TEXTURES]
    return next((f for f in zips if f["primary"]), zips[0] if zips else None)


def resolve(project: str, mc: str, have: set) -> tuple[list[dict], list[str]]:
    """(the data pack and others it can't do without, in the order to install them; what
    it also asks for but can't be had as a data pack)"""
    out, missing, queue, seen = [], [], [project], set(have)
    try:
        while queue:
            wanted = queue.pop(0)
            try:
                info = _get(f"{MODRINTH}/project/{quote(wanted, safe='')}")
            except PackError as exc:
                if exc.status != 404 or not out:
                    raise
                missing.append("a pack that Modrinth doesn't have any more")
                continue
            if info["id"] in seen and out:                # the first one is wanted in any case
                continue
            seen.add(info["id"])
            if len(out) >= MOST:
                raise PackError("that data pack needs too many others")
            v = pick(_get(f"{MODRINTH}/project/{info['id']}/version?" + urlencode({"loaders": LOADER})), mc)
            f = v and _file(v)
            if not f:
                if not out:
                    raise PackError(f"{info['title']} isn't offered as a data pack for Minecraft {mc}")
                missing.append(info["title"])
                continue
            out.append({"project": info["id"], "name": info["title"], "version": v["version_number"], "fits": mc in v["game_versions"],
                        "url": f["url"], "file": f["filename"], "hashes": f["hashes"]})
            for d in v["dependencies"]:
                if d["dependency_type"] == "required" and d.get("project_id") and d["project_id"] not in seen | set(queue):
                    queue.append(d["project_id"])
    except (KeyError, IndexError, TypeError) as exc:
        raise PackError("Modrinth sent something unexpected") from exc
    return out[::-1], missing


def annotate(rows: list[dict], mc: str) -> list[dict]:
    """What Modrinth knows about each: its name, its version, its textures, and whether there is a newer one."""
    hashes = sorted({r["sha1"] for r in rows if r["sha1"]})
    known, newer, titles = {}, {}, {}
    if hashes:
        try:
            known = _get(f"{MODRINTH}/version_files", {"hashes": hashes, "algorithm": "sha1"})
            newer = _get(f"{MODRINTH}/version_files/update", {"hashes": hashes, "algorithm": "sha1", "loaders": ["datapack"], "game_versions": [mc]})
            if known:
                titles = {p["id"]: p["title"] for p in _get(f"{MODRINTH}/projects?" + urlencode(
                    {"ids": json.dumps(sorted({v["project_id"] for v in known.values()}))}))}
        except PackError:
            pass                                          # the list works without
    for r in rows:
        mine, new = known.get(r["sha1"]), newer.get(r["sha1"])
        r["project"], r["version"] = (mine["project_id"], mine["version_number"]) if mine else (None, "")
        r["name"] = titles.get(r["project"]) or (r["file"] if r["folder"] else r["file"][:-4])
        r["update"] = new["version_number"] if mine and new and new["version_type"] == "release" and _file(new) \
            and new["id"] != mine["id"] and new["date_published"] > mine["date_published"] else None
        files = mine["files"] if mine else []
        beside = next((f for f in files if f.get("file_type") in TEXTURES), None)
        itself = next((f for f in files if f["hashes"].get("sha1") == r["sha1"]), None)
        f = beside or (itself if r["assets"] else None)
        r["textures"] = {"url": f["url"], "sha1": f["hashes"]["sha1"]} if f else \
            {"url": None, "sha1": r["sha1"]} if r["assets"] and r["sha1"] else None
    return rows


# ------------------------------------------------------------ textures for players

def address(textures, server_id, site) -> str:
    return textures["url"] or f"{site.rstrip('/')}/textures/{server_id}/{textures['sha1']}.zip"


def sent(rows, server_id, now: str) -> dict | None:
    """The data pack whose textures players are offered, going by the address in server.properties."""
    path = urlsplit(now).path if now else ""
    return next((r for r in rows if r["textures"] and now and (
        r["textures"]["url"] == now or not r["textures"]["url"]
        and path == f"/textures/{server_id}/{r['textures']['sha1']}.zip")), None)


def at_home(url: str) -> bool:
    """Whether an address only works in the local network."""
    host = urlsplit(url).hostname or ""
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return "." not in host or host.endswith((".local", ".lan", ".home", ".internal"))
