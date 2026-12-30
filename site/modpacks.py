"""Find modpacks (and, for packs.py, mods) on Modrinth (no key needed) and CurseForge (API key needed).

The browser only ever sends back ids; download links are looked up here, so a
visitor can't point a hoster at a file of their own.
"""
import json
import re
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import quote, urlencode

import config as site_cfg

MODRINTH = "https://api.modrinth.com/v2"
CURSEFORGE = "https://api.curseforge.com/v1"
CF_LOADERS = {"Forge", "NeoForge", "Fabric"}


class PackError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


_cache: dict = {}
_lock = threading.Lock()


def _get(url: str, headers=None, body=None, ttl=300):
    key = (url, json.dumps(body))
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    headers = {"User-Agent": "mchoster/0.2 (self-hosted Minecraft hosting)", **(headers or {})}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, json.dumps(body).encode() if body is not None else None, headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        text = {401: "CurseForge did not accept the API key - check it in Settings",
                403: "CurseForge did not accept the API key - check it in Settings",
                404: "no such modpack"}.get(exc.code, f"the modpack site answered with an error ({exc.code})")
        raise PackError(text, exc.code) from exc
    except (OSError, ValueError) as exc:
        raise PackError("the modpack site can't be reached right now") from exc
    with _lock:
        if len(_cache) > 500:
            _cache.clear()
        _cache[key] = (time.time(), data)
    return data


def curseforge_enabled() -> bool:
    return bool(site_cfg.get("curseforge_key"))


def key_problem(key: str) -> str | None:
    """Try a key against CurseForge. Returns why it was refused, or None.

    Tested on a plain lookup, not on search: CurseForge has spells of answering
    every search with 403 "API Key missing or invalid" while the same key works
    for everything else.
    """
    try:
        _get(f"{CURSEFORGE}/games/432", {"x-api-key": key}, ttl=0)
        return None
    except PackError as exc:
        if exc.status not in (401, 403):
            raise
    if key.startswith("cfc_pat_"):
        return ("That is a CurseForge personal access token (cfc_pat_). Its modpack API doesn't "
                "accept those - it needs an API key from console.curseforge.com.")
    return "CurseForge did not accept that key. Copy the API key from console.curseforge.com."


def _cf(path, body=None, **query):
    key = site_cfg.get("curseforge_key")
    if not key:
        raise PackError("CurseForge needs an API key - an admin can add one in Settings")
    return _get(f"{CURSEFORGE}{path}" + (f"?{urlencode(query)}" if query else ""),
                {"x-api-key": key}, body)["data"]


MODPACKS = 4471     # CurseForge's class id for Minecraft modpacks
NO_SEARCH = ("CurseForge is refusing searches right now. You can still paste a pack's Project ID "
             "(on the right of its CurseForge page) or a link to one of its files.")


def _cf_row(m) -> dict:
    return {"id": str(m["id"]), "name": m["name"], "summary": m["summary"],
            "icon": (m.get("logo") or {}).get("thumbnailUrl"), "downloads": int(m["downloadCount"])}


def _cf_reference(text: str) -> tuple[int | None, int | None]:
    """(project id, file id) from a pasted id or link, where it names them."""
    if re.fullmatch(r"\d{1,9}", text):
        return int(text), None
    project = re.search(r"(?:addonId=|/projects/)(\d{1,9})", text)
    file = re.search(r"(?:fileId=|/files/|/download/)(\d{1,10})(?!\d*/\d)", text)
    return (int(project[1]) if project else None), (int(file[1]) if file else None)


def _search_curseforge(text: str) -> dict:
    project, file = _cf_reference(text)
    if file and not project:
        found = _cf("/mods/files", {"fileIds": [file]})
        if not found:
            return {"packs": [], "note": "CurseForge has no file with that number."}
        project = found[0]["modId"]
    if project:
        try:
            mod = _cf(f"/mods/{project}")
        except PackError as exc:
            if exc.status != 404:
                raise
            return {"packs": [], "note": "CurseForge has no project with that ID."}
        if mod.get("classId") != MODPACKS:
            return {"packs": [], "note": f"{mod['name']} is not a Minecraft modpack."}
        return {"packs": [{**_cf_row(mod), "version": str(file) if file else None}]}
    slug = re.search(r"curseforge\.com/minecraft/modpacks/([\w-]+)", text)
    query = {"slug": slug[1]} if slug else {"searchFilter": text}
    for wait in (0, 0.7):
        time.sleep(wait)
        try:
            return {"packs": [_cf_row(m) for m in _cf(
                "/mods/search", gameId=432, classId=MODPACKS, sortField=2, sortOrder="desc",
                pageSize=20, **query)]}
        except PackError as exc:
            if exc.status != 403:
                raise
    if text:
        # If the key itself is bad this raises, with the right message.
        _cf("/games/432")
        return {"packs": [], "note": NO_SEARCH}
    groups = _cf("/mods/featured", {"gameId": 432, "excludedModIds": []})
    mods = {m["id"]: m for g in groups.values() for m in g if m.get("classId") == MODPACKS}
    return {"packs": [_cf_row(m) for m in mods.values()], "note": NO_SEARCH}


def search(source: str, text: str) -> dict:
    """{"packs": [...], "note": something the person should know, or absent}"""
    if source == "curseforge":
        return _search_curseforge(text)
    facets = [["project_type:modpack"], ["server_side:required", "server_side:optional"],
              ["categories:fabric", "categories:forge", "categories:neoforge"]]
    rows = _get(f"{MODRINTH}/search?" + urlencode({
        "query": text, "limit": 20, "facets": json.dumps(facets),
        "index": "relevance" if text else "downloads"}))["hits"]
    return {"packs": [{"id": m["project_id"], "name": m["title"], "summary": m["description"],
                       "icon": m.get("icon_url"), "downloads": m["downloads"]} for m in rows]}


def _all_files(project) -> list:
    """Big packs have a hundred versions and more, and somebody may be on an old one."""
    out = []
    for at in range(0, 400, 50):
        out += (rows := _cf(f"/mods/{int(project)}/files", pageSize=50, index=at))
        if len(rows) < 50:
            break
    return out


def versions(source: str, project: str, every=False) -> list[dict]:
    """Newest first. `games` and `loaders` are for programs, `mc` and `loader` for people."""
    if source == "curseforge":
        out = []
        for f in _all_files(project) if every else _cf(f"/mods/{int(project)}/files", pageSize=50):
            if f.get("isServerPack"):
                continue
            tags = f.get("gameVersions", [])
            out.append({"id": str(f["id"]), "name": f["displayName"],
                        "client_only": not f.get("serverPackFileId"),
                        "mc": ", ".join(t for t in tags if re.match(r"\d", t)),
                        "loader": ", ".join(t for t in tags if t in CF_LOADERS), "steady": f.get("releaseType", 1) == 1,
                        "at": f.get("fileDate") or "", "games": [t for t in tags if re.fullmatch(r"\d+(\.\d+)+", t)],
                        "loaders": [t.lower() for t in tags if t in CF_LOADERS]})
        return sorted(out, key=lambda v: v["at"], reverse=True)
    rows = _get(f"{MODRINTH}/project/{quote(project, safe='')}/version")
    return [{"id": v["id"], "name": v["version_number"], "mc": ", ".join(v["game_versions"][-3:]),
             "loader": ", ".join(v["loaders"]), "steady": v.get("version_type", "release") == "release", "at": v.get("date_published") or "",
             "games": v["game_versions"], "loaders": [x for x in v["loaders"] if x in ("fabric", "forge", "neoforge")]}
            for v in rows if set(v["loaders"]) & {"fabric", "forge", "neoforge"}][:None if every else 60]


def about(source: str, project: str) -> dict:
    """What a pack is called, its picture and its page."""
    if source == "curseforge":
        m = _cf(f"/mods/{int(project)}")
        if m.get("classId") != MODPACKS:
            raise PackError("that is not a modpack", 404)
        page = (m.get("links") or {}).get("websiteUrl") or ""
        return {"source": source, "project": str(m["id"]), "name": m["name"], "icon": (m.get("logo") or {}).get("thumbnailUrl"),
                "page": page if page.startswith("https://www.curseforge.com/") else None}
    p = _get(f"{MODRINTH}/project/{quote(project, safe='')}")
    if p.get("project_type") != "modpack":
        raise PackError("that is not a modpack", 404)
    return {"source": source, "project": p["id"], "name": p["title"], "icon": p.get("icon_url"), "page": f"https://modrinth.com/modpack/{p['slug']}"}


def resolve(source: str, project: str, version: str) -> dict:
    """Everything the hoster needs to install one version of a pack."""
    try:
        if source == "curseforge":
            mod = _cf(f"/mods/{int(project)}")
            client = _cf(f"/mods/{int(project)}/files/{int(version)}")
            pack = {"source": source, "project": project, "version": version,
                    "name": mod["name"], "version_name": client["displayName"]}
            chosen = client
            if client.get("serverPackFileId"):
                chosen = _cf(f"/mods/{int(project)}/files/{client['serverPackFileId']}")
                if client.get("downloadUrl"):
                    pack["manifest_url"] = client["downloadUrl"]
            if not chosen.get("downloadUrl"):
                raise PackError("this pack's author only allows downloads from curseforge.com - "
                                "download its server pack there and upload it instead")
            pack["url"] = chosen["downloadUrl"]
            pack["hashes"] = {"sha1": h["value"] for h in chosen.get("hashes", []) if h["algo"] == 1}
            return pack
        project = quote(project, safe="")
        info = _get(f"{MODRINTH}/project/{project}")
        v = next(v for v in _get(f"{MODRINTH}/project/{project}/version") if v["id"] == version)
        packs = [f for f in v["files"] if f["filename"].endswith(".mrpack")]
        f = next((f for f in packs if f["primary"]), packs[0])
        return {"source": "modrinth", "project": info["id"], "version": version,
                "name": info["title"], "version_name": v["version_number"],
                "url": f["url"], "hashes": f["hashes"]}
    except (StopIteration, IndexError, KeyError, ValueError) as exc:
        raise PackError("that modpack version is no longer available") from exc
