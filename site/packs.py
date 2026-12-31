"""Newer versions of a server's modpack and mods, and the pack its players install.

Mods are recognised by what is in the file, never by name: Modrinth knows a file by its
SHA-1, CurseForge by a number the hoster works out (fingerprint.py there). Nothing here
changes a server by itself. A person presses the button, and the hoster does the rest
(packs.py there).
"""
import json
import re
import threading
import time
from urllib.parse import quote, urlencode

import config as site_cfg
import modpacks
from hosters import HosterError
from modpacks import MODRINTH, PackError, _cf, _get

CF_LOADER = {"forge": 1, "fabric": 4, "neoforge": 6}
STEADY = {"release": 1, "beta": 2, "alpha": 3}
JAR = re.compile(r"[^/\\\0]{1,200}\.jar", re.I)
MOST_NEEDED = 20                 # mods one update may bring along


def loaders(loader, mc) -> list[str]:
    """NeoForge began as Forge, and on 1.20.1 still runs its mods."""
    return ["neoforge", "forge"] if (loader, mc) == ("neoforge", "1.20.1") else [loader]


def loader_of(srv) -> str:
    return srv["loader"] or srv["preset"]


def _chunks(rows, n):
    return [rows[i:i + n] for i in range(0, len(rows), n)]


# --------------------------------------------------------- which mods these are

def recognise(files: list[dict], prints: dict) -> dict:
    """{sha1: {"modrinth": {...}, "curseforge": {...}}}, with the site's own rows in `raw`."""
    out = {f["sha1"]: {} for f in files}
    for part in _chunks(sorted(out), 500):
        for sha1, v in _get(f"{MODRINTH}/version_files", body={"hashes": part, "algorithm": "sha1"}).items():
            f = next((f for f in v["files"] if f["hashes"].get("sha1") == sha1), None)
            if sha1 in out and f:
                out[sha1]["modrinth"] = {"project": v["project_id"], "url": f["url"], "hashes": f["hashes"], "size": f["size"], "raw": v}
    ids = sorted({k["modrinth"]["project"] for k in out.values() if "modrinth" in k})
    about = {}
    for part in _chunks(ids, 100):
        about.update({p["id"]: p for p in _get(f"{MODRINTH}/projects?" + urlencode({"ids": json.dumps(part)}))})
    for k in out.values():
        if p := about.get(k.get("modrinth", {}).get("project")):
            k["modrinth"].update(client=p.get("client_side"), title=p.get("title") or "", slug=p.get("slug") or "", page=f"https://modrinth.com/mod/{quote(p['slug'], safe='')}")
    if modpacks.curseforge_enabled() and prints:
        by_print = {}
        for sha1, n in prints.items():
            by_print.setdefault(n, []).append(sha1)
        for part in _chunks(sorted(by_print), 500):
            for m in _cf("/fingerprints/432", {"fingerprints": part})["exactMatches"]:
                f = m["file"]
                for sha1 in by_print.get(f["fileFingerprint"], ()):
                    out[sha1]["curseforge"] = {"project": f["modId"], "file": f["id"], "raw": f}
    return out


# ------------------------------------------------------------- is there a newer one

def _from_modrinth(rows, mc, loader) -> dict:
    """rows: {sha1: what recognise() said}. {sha1: update}"""
    out = {}
    for steady in STEADY:
        mine = [s for s, k in rows.items() if k["raw"]["version_type"] == steady]
        allowed = [t for t in STEADY if STEADY[t] <= STEADY[steady]]
        for part in _chunks(sorted(mine), 500):
            found = _get(f"{MODRINTH}/version_files/update", body={
                "hashes": part, "algorithm": "sha1", "loaders": loaders(loader, mc), "game_versions": [mc], "version_types": allowed})
            for sha1, v in found.items():
                old = rows.get(sha1, {}).get("raw")
                if not old or v["id"] == old["id"] or v["project_id"] != old["project_id"] or v["date_published"] <= old["date_published"]:
                    continue
                f = next((f for f in v["files"] if f["primary"]), v["files"][0])
                was = next(f for f in old["files"] if f["hashes"].get("sha1") == sha1)
                if len(old["files"]) > 1 and not was["primary"] or not JAR.fullmatch(f["filename"]):
                    continue                        # an extra file of that version, not the mod itself
                out[sha1] = {"on": "modrinth", "project": v["project_id"], "to": v["version_number"], "file": f["filename"],
                             "url": f["url"], "hashes": f["hashes"], "needs": [d["project_id"] for d in v["dependencies"]
                                                                              if d["dependency_type"] == "required" and d.get("project_id")]}
    return out


def _newest_index(mod, mc, loader, steady) -> int | None:
    fine = {CF_LOADER[x] for x in loaders(loader, mc)} | ({None, 0} if loader == "forge" else set())
    return max((i["fileId"] for i in mod.get("latestFilesIndexes") or [] if i["gameVersion"] == mc
                and i.get("modLoader") in fine and i["releaseType"] <= steady), default=None)


def _cf_file(f) -> dict | None:
    sha1 = next((h["value"] for h in f.get("hashes") or [] if h["algo"] == 1), None)
    if not f.get("isAvailable", True) or not sha1 or not JAR.fullmatch(f["fileName"]):
        return None
    return {"on": "curseforge", "project": f["modId"], "to": f["displayName"].removesuffix(".jar"), "file": f["fileName"],
            "url": f.get("downloadUrl"), "hashes": {"sha1": sha1},
            "needs": [d["modId"] for d in f.get("dependencies") or [] if d["relationType"] == 3]}


def _from_curseforge(rows, mc, loader) -> dict:
    mods, files = {}, {}
    for part in _chunks(sorted({k["project"] for k in rows.values()}), 500):
        mods.update({m["id"]: m for m in _cf("/mods", {"modIds": part})})
    want = {}
    for sha1, k in rows.items():
        mod = mods.get(k["project"])
        new = mod and _newest_index(mod, mc, loader, k["raw"]["releaseType"])
        if new and new > k["file"]:
            want[sha1] = new
    for part in _chunks(sorted(set(want.values())), 500):
        files.update({f["id"]: f for f in _cf("/mods/files", {"fileIds": part})})
    out = {}
    for sha1, new in want.items():
        f = files.get(new)
        if f and f["fileDate"] > rows[sha1]["raw"]["fileDate"] and (row := _cf_file(f)):
            page = (mods[f["modId"]].get("links") or {}).get("websiteUrl") or ""
            out[sha1] = {**row, "page": page if page.startswith("https://www.curseforge.com/") else None}
    return out


def newer_mods(srv, files, known) -> list[dict]:
    """One row for each switched-on mod with a newer version for this Minecraft version."""
    mc, loader = srv["version"], loader_of(srv)
    on = {f["sha1"] for f in files if f["on"]}
    got = {}
    if modpacks.curseforge_enabled():
        got["curseforge"] = _from_curseforge({s: k["curseforge"] for s, k in known.items() if s in on and "curseforge" in k}, mc, loader)
    got["modrinth"] = _from_modrinth({s: k["modrinth"] for s, k in known.items() if s in on and "modrinth" in k}, mc, loader)
    # Where the pack is from comes first: its players' pack can then name the file.
    order = sorted(got, key=lambda on: on != home_of(srv))
    out = []
    for f in files:
        if not f["on"]:
            continue
        k = known[f["sha1"]]
        place = next((p for p in order if p in k), None)          # one place decides, or two would disagree
        up = place and got[place].get(f["sha1"])
        if not up or up["file"] == f["file"] and up["hashes"].get("sha1") == f["sha1"]:
            continue
        if not up["url"]:                                         # only from curseforge.com, or from the other place
            other = got["modrinth"].get(f["sha1"])
            up = {**other, "page": k["modrinth"].get("page")} if other else up
        out.append({**up, "page": up.get("page") or (k.get("modrinth") or {}).get("page"), "replaces": f["file"],
                    "name": f["name"], "from": _tidy(f["version"]) or f["file"]})
    return sorted(out, key=lambda r: r["name"].lower())


def _tidy(version) -> str:
    return "" if version.startswith("$") else version[:60]


def home_of(srv) -> str:
    """Where a server's mods come from first."""
    import mods                  # which needs this module
    return mods.source_of(srv)


def origin(srv) -> str:
    return "curseforge" if json.loads(srv["modpack"] or "{}").get("source") == "curseforge" else "modrinth"


def needed(srv, wanted, known, left=None) -> list[dict]:
    """Mods the new versions can't do without and the server doesn't have. The hoster
    leaves out what turns out to be there already, from another place. `left` collects what
    can't be had: {"project", "name", "page", "shut": only by hand}"""
    left = [] if left is None else left
    mc, loader = srv["version"], loader_of(srv)
    have = {(on, str(k[on]["project"])) for k in known.values() for on in k}
    queue = [(w["on"], str(p), w["name"]) for w in wanted for p in w["needs"]]
    out = []
    while queue and len(out) < MOST_NEEDED:
        on, project, _ = queue.pop(0)
        if (on, project) in have:
            continue
        have.add((on, project))
        try:
            if on == "modrinth":
                versions = _get(f"{MODRINTH}/project/{quote(project, safe='')}/version?" + urlencode(
                    {"loaders": json.dumps(loaders(loader, mc)), "game_versions": json.dumps([mc])}))
                v = next((v for v in versions if v["version_type"] == "release"), versions[0] if versions else None)
                if not v:
                    p = _get(f"{MODRINTH}/project/{quote(project, safe='')}")
                    left.append({"project": project, "name": p["title"], "page": f"https://modrinth.com/mod/{quote(p['slug'], safe='')}", "shut": False})
                    continue
                f = next((f for f in v["files"] if f["primary"]), v["files"][0])
                row = {"on": on, "to": v["version_number"], "file": f["filename"], "url": f["url"], "hashes": f["hashes"],
                       "needs": [d["project_id"] for d in v["dependencies"] if d["dependency_type"] == "required" and d.get("project_id")]}
                name = _get(f"{MODRINTH}/project/{quote(project, safe='')}")["title"]
            else:
                mod = _cf(f"/mods/{int(project)}")
                new = _newest_index(mod, mc, loader, 1) or _newest_index(mod, mc, loader, 3)
                row, name = new and _cf_file(_cf(f"/mods/{int(project)}/files/{new}")), mod["name"]
                if not row or not row["url"]:
                    page = (mod.get("links") or {}).get("websiteUrl") or ""
                    left.append({"project": project, "name": name, "shut": bool(row),
                                 "page": page if page.startswith("https://www.curseforge.com/") else None})
        except (PackError, KeyError, IndexError):
            continue                                # the test start will tell if it matters
        if row and row["url"] and JAR.fullmatch(row["file"]):
            out.append({**row, "project": project, "name": name, "from": "", "replaces": None})
            queue += [(on, str(p), name) for p in row["needs"]]
    return out


def change(row) -> dict:
    """What the hoster needs to know about one."""
    return {**{k: row[k] for k in ("url", "file", "hashes", "name", "from", "to")}, "replaces": [row["replaces"]] if row["replaces"] else []}


# ------------------------------------------------------------ versions of the pack

def newer_packs(srv) -> dict:
    """{"versions": [{"id", "name", "steady"}] newest first, "other": Minecraft versions that newer ones are for}"""
    pack = json.loads(srv["modpack"] or "{}")
    mc, loader, source = srv["version"], loader_of(srv), pack.get("source")
    out, other = [], set()
    if source not in ("modrinth", "curseforge") or not pack.get("project"):
        return {"versions": [], "other": []}
    if source == "curseforge":
        for f in _cf(f"/mods/{int(pack['project'])}/files", pageSize=50):
            if f.get("isServerPack") or f["id"] <= int(pack["version"]):
                continue
            games = [t for t in f.get("gameVersions", []) if re.match(r"\d", t)]
            named = {t.lower() for t in f.get("gameVersions", []) if t in modpacks.CF_LOADERS}
            if mc in games and (not named or loader in named):
                out.append((f["id"], {"id": str(f["id"]), "name": f["displayName"], "steady": f["releaseType"] == 1}))
            else:
                other |= set(games)
    else:
        rows = _get(f"{MODRINTH}/project/{quote(pack['project'], safe='')}/version")
        since = next((v["date_published"] for v in rows if v["id"] == pack["version"]), None)
        if since is None:                            # taken down, so nothing says which ones are newer
            return {"versions": [], "other": []}
        for v in rows:
            if v["date_published"] <= since or not any(f["filename"].endswith(".mrpack") for f in v["files"]):
                continue
            if mc in v["game_versions"] and loader in v["loaders"]:
                out.append((v["date_published"], {"id": v["id"], "name": v["version_number"], "steady": v["version_type"] == "release"}))
            else:
                other |= set(v["game_versions"])
    versions = [v for _, v in sorted(out, key=lambda x: x[0], reverse=True)]
    return {"versions": versions, "other": sorted(other - {mc}, key=lambda v: [int(n) for n in re.findall(r"\d+", v)])}


def overview(srv, remote) -> dict:
    """Everything the Updates card shows. `left`: mods still being recognised."""
    got = remote.mod_files(prints=modpacks.curseforge_enabled())
    if "refused" not in got:
        raise HosterError(f"{srv['hoster']} runs an older version of mchoster that can't update mods. Update it first.", 409)
    pack = json.loads(srv["modpack"] or "{}")
    out = {"left": got.get("left", 0), "last": got["last"], "versions": [], "other": [], "mods": [], "unknown": [], "problem": None,
           "source": pack.get("source"), "curseforge": modpacks.curseforge_enabled()}
    if out["left"]:
        return out
    try:
        known = recognise(got["mods"], got.get("prints") or {})
        out["mods"] = [{**{k: r[k] for k in ("name", "from", "to", "page", "replaces")}, "manual": not r["url"],
                        "refused": got["refused"].get(r["file"])} for r in newer_mods(srv, got["mods"], known)]
        out["unknown"] = sorted({f["name"] for f in got["mods"] if f["on"] and not known[f["sha1"]]}, key=str.lower)
    except (PackError, KeyError, TypeError) as exc:
        out["problem"] = f"Newer mods can't be looked up right now: {exc}" if isinstance(exc, PackError) else \
            "Newer mods can't be looked up right now."
    try:
        out.update(newer_packs(srv))
    except (PackError, KeyError, ValueError, TypeError):
        out["problem"] = out["problem"] or "Newer versions of the pack can't be looked up right now."
    return out


def chosen_mods(srv, remote, files: set) -> list[dict]:
    """The changes for the mods somebody ticked, looked up again: a browser only names files."""
    got = remote.mod_files(prints=modpacks.curseforge_enabled())
    if got.get("left"):
        raise PackError("the mods are still being checked, try again in a moment")
    known = recognise(got["mods"], got.get("prints") or {})
    wanted = [r for r in newer_mods(srv, got["mods"], known) if r["url"] and r["replaces"] in files]
    return [change(r) for r in wanted + needed(srv, wanted, known)] if wanted else []


# --------------------------------------------------------------- the players' pack

_making: dict[tuple, dict] = {}       # (server, kind): {"thread", "error", "at"}
_states: dict[int, tuple] = {}
_lock = threading.Lock()


def _state(srv, remote) -> dict:
    at, got = _states.get(srv["id"], (0, None))
    if time.time() - at > 4:
        got = remote.players_pack()
        _states[srv["id"]] = (time.time(), got)
    return got


def players(srv, remote, kind=None) -> dict:
    """Where the players' pack stands. Asking for it is what gets it made, in the background,
    and once made it is kept until the server's mods change."""
    state = _state(srv, remote)
    kind = kind if kind in ("modrinth", "curseforge") and not state["full"] else state["kind"]
    out = {"kind": kind, "full": state["full"], "sign": state["sign"], "size": state["ready"].get(kind), "error": None}
    if out["size"]:
        return {**out, "state": "ready"}
    key = (srv["id"], kind)
    with _lock:
        job = _making.get(key)
        if job and job["thread"].is_alive():
            return {**out, "state": "working"}
        if job and job["error"] and time.time() - job["at"] < 30:
            return {**out, "state": "error", "error": job["error"]}
        job = _making[key] = {"error": None, "at": time.time()}
        job["thread"] = threading.Thread(target=_make, args=(srv, remote, kind, job), daemon=True)
        job["thread"].start()
    return {**out, "state": "working"}


def _make(srv, remote, kind, job):
    try:
        for _ in range(600):
            got = remote.mod_files(prints=modpacks.curseforge_enabled())
            if not got.get("left"):
                break
            time.sleep(2)
        known = recognise(got["mods"], got.get("prints") or {})
        bare = {sha1: {on: {k: v for k, v in row.items() if k != "raw"} for on, row in rows.items()} for sha1, rows in known.items()}
        pack = json.loads(srv["modpack"] or "{}")
        remote.build_players_pack(kind=kind, known=bare, name=srv["name"], version=f"{pack.get('version_name') or srv['version']}"
                                  f" ({time.strftime('%Y-%m-%d')})", curseforge_key=site_cfg.get("curseforge_key") or None)
    except (HosterError, PackError) as exc:
        job["error"] = str(exc)
    except Exception as exc:
        print(f"[site] players' pack of #{srv['id']}: {exc!r}", flush=True)
        job["error"] = "The pack could not be made."
    finally:
        job["at"] = time.time()
        _states.pop(srv["id"], None)


def file_name(srv, kind) -> str:
    name = re.sub(r"[^\w\- ]+", "", srv["name"], flags=re.ASCII).strip()[:60] or "modpack"
    return f"{name}.{'mrpack' if kind == 'modrinth' else 'zip'}"


# ------------------------------------------------------ which pack it is, and others

def runs(srv) -> dict:
    """What is known for sure: {"source", "project", "version", "name", "version_name"}, or {}."""
    pack = json.loads(srv["modpack"] or "{}") if srv["preset"] == "modpack" else {}
    return pack or {}


def guess(srv, remote) -> dict | None:
    """Which public pack a server seems to run that was uploaded or imported. `sure`: by the file
    itself. `version` is None if that can't be told."""
    hints = remote.pack_hints()
    tries = [lambda: _by_file(hints), lambda: _by_marks(srv, hints.get("marks") or {}), lambda: _by_name(srv, hints)]
    for one in tries:
        try:
            if found := one():
                return found
        except (PackError, KeyError, ValueError, TypeError, StopIteration):
            continue                                 # the next one may know
    return None


def _by_file(hints):
    if hints.get("sha1"):
        for v in _get(f"{MODRINTH}/version_files", body={"hashes": [hints["sha1"]], "algorithm": "sha1"}).values():
            return {**modpacks.about("modrinth", v["project_id"]), "version": v["id"], "version_name": v["version_number"], "sure": True}
    if hints.get("print") and modpacks.curseforge_enabled():
        for m in _cf("/fingerprints/432", {"fingerprints": [hints["print"]]})["exactMatches"]:
            f = m["file"]
            return {**modpacks.about("curseforge", str(f["modId"])), "version": str(f.get("parentProjectFileId") or f["id"]),
                    "version_name": f["displayName"], "sure": True}
    return None


def _which(srv, about, said) -> dict:
    """The version somebody wrote down as `said`, if exactly one for this Minecraft version fits."""
    said = str(said or "").strip().lower().lstrip("v")
    pattern = re.compile(rf"(?<![\d.]){re.escape(said)}(?![\d]|\.\d)")
    fits = [v for v in modpacks.versions(about["source"], about["project"], every=True)
            if said and pattern.search(v["name"].lower()) and (not v["games"] or srv["version"] in v["games"])]
    one = fits[0] if len(fits) == 1 else None
    return {**about, "version": one and one["id"], "version_name": one["name"] if one else str(said), "sure": False}


def _by_marks(srv, marks):
    if marks.get("project") and modpacks.curseforge_enabled():
        return _which(srv, modpacks.about("curseforge", marks["project"]), marks.get("version_name"))
    return _named_like(srv, marks.get("name"), marks.get("version_name"))


def _by_name(srv, hints):
    named, now = hints.get("named") or {}, runs(srv)
    return _named_like(srv, named.get("name") or now.get("name"), named.get("version_name") or now.get("version_name"))


def _named_like(srv, name, version):
    plain = lambda text: re.sub(r"[^a-z0-9]+", "", (text or "").lower())
    if len(plain(name)) < 4:                         # too little to go by
        return None
    for source in ("modrinth", *(["curseforge"] if modpacks.curseforge_enabled() else [])):
        for p in modpacks.search(source, name)["packs"]:
            if plain(p["name"]) == plain(name):
                return _which(srv, modpacks.about(source, p["id"]), version)
    return None


_guessed: dict[tuple, tuple] = {}


def standing(srv, remote) -> dict:
    """What the Modpack card shows: the pack with all its versions, or a guess."""
    now, out = runs(srv), {"now": None, "guess": None, "versions": [], "problem": None}
    if now:
        out["now"] = {**{k: now.get(k) for k in ("source", "project", "version", "name", "version_name")}, "icon": None, "page": None}
    if now.get("source") in ("modrinth", "curseforge") and now.get("project"):
        try:
            out["now"].update({k: v for k, v in modpacks.about(now["source"], str(now["project"])).items() if k in ("icon", "page")})
            out["versions"] = modpacks.versions(now["source"], str(now["project"]), every=True)
        except (PackError, KeyError, ValueError, TypeError) as exc:
            out["problem"] = f"Its versions can't be looked up right now: {exc}" if isinstance(exc, PackError) else "Its versions can't be looked up right now."
        return out
    key = (srv["id"], srv["modpack"], srv["version"])
    at, found = _guessed.get(key, (0, None))
    if time.time() - at > 600:
        found = guess(srv, remote)
        _guessed[key] = (time.time(), found)
    out["guess"] = found
    return out


def fits(srv, version: dict) -> bool:
    """Whether a server can be running this version."""
    return (not version["games"] or srv["version"] in version["games"]) and (
        not version["loaders"] or bool(set(version["loaders"]) & set(loaders(loader_of(srv), srv["version"]))))
