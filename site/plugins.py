"""Plugins for Paper and Folia servers, from Modrinth.

As with modpacks, a visitor only sends a project's id. What is downloaded is looked
up here, with its checksum.
"""
import json
import re
from urllib.parse import quote, urlencode

import modpacks
from modpacks import MODRINTH, PackError

LOADERS = {"paper": ["paper", "spigot", "bukkit"], "folia": ["folia"]}      # what runs on each
MOST = 15                                     # plugins one click may bring along


def _get(url, body=None):
    try:
        return modpacks._get(url, body=body)
    except PackError as exc:
        raise PackError("Modrinth doesn't have that plugin any more" if exc.status == 404 else
                        f"Modrinth can't be reached right now{f' ({exc.status})' if exc.status else ''}. "
                        "Try again in a moment, or upload the .jar", exc.status) from exc


def search(text: str, mc: str, any_version: bool, preset="paper") -> list[dict]:
    facets = [["project_type:plugin"], [f"categories:{x}" for x in LOADERS[preset]]]
    if not any_version:
        facets.append([f"versions:{mc}"])
    rows = _get(f"{MODRINTH}/search?" + urlencode({
        "query": text, "limit": 20, "facets": json.dumps(facets),
        "index": "relevance" if text else "downloads"}))["hits"]
    return [{"id": p["project_id"], "name": p["title"], "summary": p["description"], "icon": p.get("icon_url"),
             "downloads": p["downloads"], "page": f"https://modrinth.com/plugin/{quote(p['slug'], safe='')}",
             "fits": mc in p["versions"]} for p in rows]


def _key(version: str) -> tuple:
    return tuple(int(n) for n in version.split(".")) if re.fullmatch(r"\d+(\.\d+)*", version) else ()


def pick(versions: list[dict], mc: str) -> dict | None:
    """The newest release for this Minecraft version. Many plugins work long before
    their page says so, hence else the one for the closest earlier version."""
    versions = sorted(versions, key=lambda v: v["date_published"], reverse=True)
    fitting = [v for v in versions if mc in v["game_versions"]]
    if not fitting:
        def reach(v):
            return max((k for g in v["game_versions"] if (k := _key(g)) and k <= _key(mc)), default=())
        best = max(map(reach, versions), default=())
        fitting = [v for v in versions if best and reach(v) == best]
    return next((v for v in fitting if v["version_type"] == "release"), fitting[0] if fitting else None)


def resolve(project: str, mc: str, have: set, preset="paper") -> list[dict]:
    """The plugin and everything it can't do without, in the order to install them."""
    out, queue, seen = [], [project], set(have)
    try:
        while queue:
            info = _get(f"{MODRINTH}/project/{quote(queue.pop(0), safe='')}")
            if info["id"] in seen and out:            # the first one is wanted in any case
                continue
            seen.add(info["id"])
            if len(out) >= MOST:
                raise PackError("that plugin needs too many others")
            v = pick(_get(f"{MODRINTH}/project/{info['id']}/version?" + urlencode({"loaders": json.dumps(LOADERS[preset])})), mc)
            if not v:
                raise PackError(f"{info['title']} has no version for {preset.capitalize()} {mc}")
            f = next((f for f in v["files"] if f["primary"]), v["files"][0])
            if not re.fullmatch(r"[^/\\\0]{1,200}\.jar", f["filename"]):
                raise PackError(f"{info['title']} isn't offered as a .jar")
            out.append({"project": info["id"], "name": info["title"], "version": v["version_number"],
                        "fits": mc in v["game_versions"], "url": f["url"], "file": f["filename"], "hashes": f["hashes"]})
            for d in v["dependencies"]:
                if d["dependency_type"] != "required":
                    continue
                other = d.get("project_id") or (d.get("version_id") and _get(
                    f"{MODRINTH}/version/{quote(d['version_id'], safe='')}")["project_id"])
                if other and other not in seen:
                    queue.append(other)
    except (KeyError, IndexError, TypeError) as exc:
        raise PackError("Modrinth sent something unexpected") from exc
    return out[::-1]


def annotate(rows: list[dict], mc: str, preset="paper") -> list[dict]:
    """Which Modrinth project each installed file is, and whether there is a newer one."""
    hashes = sorted({r["sha1"] for r in rows})
    known, newer = {}, {}
    if hashes:
        try:
            known = _get(f"{MODRINTH}/version_files", {"hashes": hashes, "algorithm": "sha1"})
            newer = _get(f"{MODRINTH}/version_files/update", {
                "hashes": hashes, "algorithm": "sha1", "loaders": LOADERS[preset], "game_versions": [mc]})
        except PackError:
            pass                                      # the list works without
    for r in rows:
        mine, new = known.get(r["sha1"]), newer.get(r["sha1"])
        r["project"] = mine and mine["project_id"]
        r["update"] = new["version_number"] if mine and new and new["version_type"] == "release" \
            and new["id"] != mine["id"] and new["date_published"] > mine["date_published"] else None
    return rows
