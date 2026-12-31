"""Mods from CurseForge, for the installer and the pack fixer. Needs the site's API key, which
comes along with the site's request and is never stored here.

Many authors only allow downloads from curseforge.com itself. Such a file has no address in the
answers, and that is respected: it is fetched from Modrinth if its author offers the very same
file there, and otherwise a person has to download it (spec["by_hand"], shown under Mods).
"""
import json
import re
import urllib.parse

import presets

API = "https://api.curseforge.com/v1"
MODS_CLASS, MINECRAFT = 6, 432
LOADERS = {"forge": 1, "fabric": 4, "neoforge": 6}
SITE = "https://www.curseforge.com/"


def ask(path, key, body=None):
    return presets._json(API + path, {"x-api-key": key, "Content-Type": "application/json"},
                         json.dumps(body).encode() if body is not None else None)["data"]


def attempt(path, key, body=None):
    """Like ask, for what is only nice to have."""
    try:
        return ask(path, key, body)
    except (presets.InstallError, OSError, ValueError, KeyError):
        return None


def files(ids, key) -> list[dict]:
    out = []
    for i in range(0, len(ids), 200):
        out += ask("/mods/files", key, {"fileIds": ids[i:i + 200]})
    return out


def projects(ids, key) -> list[dict]:
    """In the order of `ids`."""
    found = {p["id"]: p for i in range(0, len(ids), 200) for p in attempt("/mods", key, {"modIds": ids[i:i + 200]}) or []}
    return [found[i] for i in dict.fromkeys(ids) if i in found]


def search(name, key) -> list[dict]:
    """Mods that might be called this, by address first."""
    out = {}
    for query in ({"slug": name}, {"slug": name.replace("_", "-")}, {"searchFilter": re.sub(r"[_-]+", " ", name), "pageSize": 10}):
        q = urllib.parse.urlencode({"gameId": MINECRAFT, "classId": MODS_CLASS, **query})
        for p in attempt(f"/mods/search?{q}", key) or []:
            out.setdefault(p["id"], p)
    return list(out.values())


def newest(project, mc, loader, key) -> list[dict]:
    """A project's files for this Minecraft version and loader, best first: finished ones, then the newest."""
    q = urllib.parse.urlencode({"gameVersion": mc, "modLoaderType": LOADERS.get(loader, 0), "pageSize": 20})
    return sorted((f for f in attempt(f"/mods/{int(project)}/files?{q}", key) or [] if f["fileName"].lower().endswith(".jar")),
                  key=lambda f: (f.get("releaseType") != 1, -f["id"]))


def sha1(file) -> str | None:
    return next((h["value"].lower() for h in file.get("hashes") or [] if h["algo"] == 1), None)


def _plain(text) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text).lower())


def alike(name, *texts) -> bool:
    name = _plain(name)
    return len(name) > 2 and any(name in _plain(t) for t in texts)


def by_hand(file, project) -> dict:
    """What a person needs to know to download this file."""
    page = str(((project or {}).get("links") or {}).get("websiteUrl") or "")
    return {"file": file["fileName"], "name": str((project or {}).get("name") or file["fileName"])[:120], "sha1": sha1(file),
            "page": f"{page}/files/{int(file['id'])}" if page.startswith(SITE) else None}


def on_modrinth(sha1s) -> dict:
    """{sha1: {"url", "hashes"}} for files that are offered there as well, byte for byte."""
    try:
        found = presets._json("https://api.modrinth.com/v2/version_files", {"Content-Type": "application/json"},
                              json.dumps({"hashes": list(sha1s), "algorithm": "sha1"}).encode()) if sha1s else {}
    except (presets.InstallError, OSError, ValueError):
        return {}
    return {f["hashes"]["sha1"]: {"url": f["url"], "hashes": f["hashes"]} for v in found.values() for f in v["files"]
            if f["hashes"].get("sha1") in sha1s}


def locked(found, key) -> tuple[list[tuple], list[dict]]:
    """Of a pack's files, the ones CurseForge gives no address for: ([(file name, url, hashes)] that
    Modrinth has, [what a person has to download])."""
    shut = [f for f in found if not f.get("downloadUrl") and f["fileName"].lower().endswith(".jar")]
    there = on_modrinth({s for f in shut if (s := sha1(f))})
    about = {p["id"]: p for p in projects([f["modId"] for f in shut if sha1(f) not in there], key)}
    return ([(f["fileName"], there[s]["url"], there[s]["hashes"]) for f in shut if (s := sha1(f)) in there],
            [by_hand(f, about.get(f["modId"])) for f in shut if sha1(f) not in there])
