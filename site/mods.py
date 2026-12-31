"""Adding single mods to a server, from Modrinth or CurseForge.

As with plugins, a visitor only sends a project's id. What is downloaded is looked up here,
with its checksum. Where a server gets its mods from is chosen when a pack is uploaded, and
can be changed under Mods.
"""
import json
import re
from urllib.parse import quote, urlencode

import db
import modpacks
import packs
from modpacks import MODRINTH, PackError, _cf, _get

SOURCES = {"modrinth": "Modrinth", "curseforge": "CurseForge"}
CF_MODS = 6                      # CurseForge's class id for Minecraft mods
PROJECT = {"modrinth": r"[A-Za-z0-9]{4,20}", "curseforge": r"\d{1,9}"}


class There(Exception):
    """The server has that mod already."""


def source_of(srv) -> str:
    place = srv["mods_from"] or json.loads(srv["modpack"] or "{}").get("mods_from") or packs.origin(srv)
    return place if place == "modrinth" or modpacks.curseforge_enabled() else "modrinth"


def chosen(value) -> str:
    """What a form says about it."""
    return value if value in SOURCES and (value == "modrinth" or modpacks.curseforge_enabled()) else ""


OTHER = {"modrinth": "curseforge", "curseforge": "modrinth"}


def plain(text) -> str:
    """A name without what differs between the two sites: "Waystones (Forge)" is "waystones"."""
    text = str(text).lower()
    short = re.sub(r"[^a-z0-9]", "", re.sub(r"\(.*?\)|\[.*?\]|\b(?:neoforge|forge|fabric|quilt|mod)\b", "", text))
    return short if len(short) > 2 else re.sub(r"[^a-z0-9]", "", text)


class Installed:
    """The mods a server has. `known` says what each is, see packs.recognise. The same mod is often a
    different file on the other site, so pairs that were seen once are remembered, and names count too."""

    def __init__(self, srv, remote):
        got = remote.mod_files(prints=modpacks.curseforge_enabled())
        self.known = packs.recognise(got["mods"], got.get("prints") or {})
        pairs = {(r["modrinth"], r["curseforge"]) for r in db.all("SELECT * FROM mod_pairs")}
        for k in self.known.values():
            if len(k) == 2:                          # one file that both sites have
                pair(k["modrinth"]["project"], k["curseforge"]["project"], pairs)
        self.names = {plain(n) for f in got["mods"] for n in (f["name"], *f.get("ids", ()))}
        for k in self.known.values():
            if "title" in k.get("modrinth", {}):
                self.names |= {plain(k["modrinth"]["title"]), plain(k["modrinth"]["slug"])}
            for m, c in pairs if len(k) == 1 else ():
                if k.get("modrinth", {}).get("project") == m:
                    k["curseforge"] = {"project": c}
                elif str(k.get("curseforge", {}).get("project")) == c:
                    k["modrinth"] = {"project": m}
        self.names.discard("")

    def has(self, source, project, *names) -> bool:
        return any(source in k and str(k[source]["project"]) == project for k in self.known.values()) \
            or any(plain(n) in self.names for n in names if n)

    def is_really(self, source, project, sha1):
        """The hoster found that this project is the mod it has with this checksum."""
        other = self.known.get(sha1, {}).get(OTHER[source])
        if other:
            pair(*(project, other["project"]) if source == "modrinth" else (other["project"], project))


def pair(modrinth, curseforge, seen=()):
    if (str(modrinth), str(curseforge)) not in seen:
        db.run("INSERT OR IGNORE INTO mod_pairs VALUES (?,?)", str(modrinth), str(curseforge))


def search(srv, source, text) -> list[dict]:
    """`shut`: its author only allows downloads from curseforge.com."""
    mc, loader = srv["version"], packs.loader_of(srv)
    if source == "curseforge":
        slug = re.search(r"curseforge\.com/minecraft/mc-mods/([\w-]+)", text)
        rows = _cf("/mods/search", gameId=432, classId=CF_MODS, gameVersion=mc, modLoaderType=packs.CF_LOADER[loader],
                   sortField=2, sortOrder="desc", pageSize=20, **({"slug": slug[1]} if slug else {"searchFilter": text}))
        out = []
        for m in rows:
            page = (m.get("links") or {}).get("websiteUrl") or ""
            out.append({**modpacks._cf_row(m), "slug": m.get("slug"), "page": page if page.startswith("https://www.curseforge.com/") else None,
                        "shut": m.get("allowModDistribution") is False})
        return out
    slug = re.search(r"modrinth\.com/mod/([\w-]+)", text)
    rows = _get(f"{MODRINTH}/search?" + urlencode({
        "query": slug[1].replace("-", " ") if slug else text, "limit": 20, "index": "relevance" if text else "downloads", "facets": json.dumps(
            [["project_type:mod"], [f"categories:{x}" for x in packs.loaders(loader, mc)], [f"versions:{mc}"], ["server_side!=unsupported"]])}))["hits"]
    return [{"id": p["project_id"], "slug": p["slug"], "name": p["title"], "summary": p["description"], "icon": p.get("icon_url"), "downloads": p["downloads"],
             "page": f"https://modrinth.com/mod/{quote(p['slug'], safe='')}", "shut": False} for p in rows]


def resolve(srv, have, source, project) -> tuple[list[dict], list[dict]]:
    """(the mod and what it can't do without, in the order to install them; what a person has to add
    themselves: {"name", "page"})"""
    if have.has(source, project):
        raise There
    left = []
    rows = packs.needed(srv, [{"on": source, "needs": [project], "name": ""}], have.known, left)
    if not rows or rows[0]["project"] != project:
        shut = next((m for m in left if m["project"] == project), None)
        raise PackError(f"{shut['name']} can only be downloaded from curseforge.com by hand. Upload the file here then" if shut and shut["shut"] else
                        f"it has no version for {packs.loader_of(srv).capitalize()} {srv['version']} there")
    return rows[::-1], [{k: m[k] for k in ("name", "page")} for m in left if not have.has(source, m["project"], m["name"])]
