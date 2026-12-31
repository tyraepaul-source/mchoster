"""Newer versions of a modpack and its mods, and the pack that players install.

An update is put together to one side while the server runs. Then, with the server
stopped (agent.start_pack), the files are traded by renaming, and the server is test-started
with a scratch world. If it doesn't start, everything goes back: what an update changes is
written to the server's record first ("trade"), so even a power cut can be undone.

Whose file is it? What came with the installed version of the pack is remembered in
.packs/<server>/<version>/files.json. That tells the pack's files from the owner's:

* a mod the owner added stays, one they switched off or deleted stays that way;
* a settings file only the pack changed is replaced, one only the owner changed stays;
* if both did, the pack's is used, and the owner's goes to the folder "before-update".

A server can also switch to another pack, or to a version for another Minecraft version. The rules
are simpler then: the new pack's files win (what somebody had changed goes to "before-update" too),
the old pack's mods go, and mods of the owner are switched off, because nobody knows whether they
fit. The world stays, or is set aside in a folder of its own and a new one is made.

Servers from before this was remembered: the installed version is downloaded once more to
find out. If that is not possible, nothing is taken for the pack's, so no mod is removed.

The players' pack is the one the server's pack was made for, with its mods brought in line
with the server's.
"""
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import zipfile
from pathlib import Path

import config as cfg
import mirror
import packfix
import presets
import safefs
from packfix import MODS, OFF
from presets import InstallError
from safefs import FsError

ASIDE, FRESH, SETTINGS = ".mchoster-old", ".mchoster-new", ".mchoster-config"     # in the server's folder
THEIRS = "before-update"
SERVER_PACK = "server-pack.mrpack"
# What makes a pack, besides the folders that came with this one.
PACK_FOLDERS = {MODS, "config", "defaultconfigs", "kubejs", "scripts", "resources", "resourcepacks", "datapacks", "global_packs",
                "openloader", "paxi", "patchouli_books"}
KEPT = 5                         # versions of a pack that are remembered, for going back to a backup
MAX_JAR = 300 << 20
JAR = re.compile(r"[^/\\\0]{1,200}\.jar", re.I)
# Never the pack's business once a server exists.
OWN = {"server.properties", "eula.txt", "ops.json", "whitelist.json", "banned-players.json", "banned-ips.json",
       "usercache.json", "user_jvm_args.txt", "logs", "crash-reports", "backups", "libraries", "versions", "server.jar",
       "fabric-server-launch.jar", "installer.jar", THEIRS}
CLIENT_REASON = re.compile(r"client-only|game client")


# ------------------------------------------------------------- what is remembered

def home(sid) -> Path:
    return cfg.data_root() / ".packs" / sid


def discard(sid):
    shutil.rmtree(home(sid), ignore_errors=True)


def tidy(known):
    for folder in (cfg.data_root() / ".packs").glob("*"):
        if folder.name not in known:
            shutil.rmtree(folder, ignore_errors=True)


def _current(rec) -> Path:
    """The folder about the installed version of the pack."""
    return home(rec["id"]) / str((rec.get("packs") or [{"at": 0}])[-1]["at"])


def client_file(rec) -> Path:
    return _current(rec) / "client.zip"


def tree(root: Path, placed) -> dict:
    """{"mods": {file: {"sha1", "ids"}}, "other": {path: sha1}}"""
    mods, other = packfix.scan(root), {}
    paths = {p.relative_to(root).as_posix() for p in placed}
    for path in paths:
        if not is_mod(path):
            with open(root / path, "rb") as fh:
                other[path] = hashlib.file_digest(fh, "sha1").hexdigest()
    return {"mods": {f: {"sha1": d.get("sha1"), "ids": sorted(ids(d, f))} for f, d in mods.items() if f"{MODS}/{f}" in paths},
            "other": other}


def remember(rec, found: dict):
    folder = _current(rec)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "files.json").write_text(json.dumps(found))


def forget_old(rec):
    keep = {str(p["at"]) for p in rec.get("packs") or []} | {"0", "prints.json"}
    for path in home(rec["id"]).glob("*"):
        if path.name not in keep and path.is_dir():
            shutil.rmtree(path, ignore_errors=True)


ABOUT = ("preset", "modpack", "version", "loader", "loader_version", "java", "launch", "flags", "autofix", "by_hand")      # in the spec


def version_of(rec) -> dict:
    return {k: rec["spec"][k] for k in ABOUT if k in rec["spec"]}


def go_back(spec, then: dict):
    """Make a spec what version_of() said about it once."""
    if "preset" in then:                             # else from before a server could switch packs
        for k in set(ABOUT) - set(then):
            spec.pop(k, None)
    spec.update(then)


def at_time(rec, when) -> dict | None:
    """Which version of the pack a backup made then belongs to."""
    all_ = rec.get("packs") or []
    return next((p for p in reversed(all_) if p["at"] <= when), all_[0] if all_ else None)


def known_files(rec, say, uploads, key) -> dict | None:
    path = _current(rec) / "files.json"
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        pass
    if rec["spec"]["preset"] != "modpack":
        return None
    say("Looking up which files came with the installed version")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=home(rec["id"])) as tmp:
        try:
            placed = presets.modpack(json.loads(json.dumps(rec["spec"])), Path(tmp), lambda _: None, None, uploads, key, client_file(rec))
            found = tree(Path(tmp), placed)
        except (InstallError, OSError, ValueError, KeyError, StopIteration):
            return None
    remember(rec, found)
    return found


# ------------------------------------------------------------------- small things

def is_mod(path: str) -> bool:
    return path.count("/") == 1 and path.startswith(MODS + "/") and path.lower().endswith(".jar")


def ids(d, file=None) -> set:
    """What makes two files versions of the same mod. Some, mostly libraries, don't say what
    they are: with `file`, those go by their name up to the version."""
    if d["mods"] or not file:
        return {m["id"].lower() for m in d["mods"]}
    return {"file:" + re.split(r"[-_ +.]+v?\d|\.jar$", file.lower())[0]}


def _version(d, file) -> list:
    return presets._vkey(d["mods"][0]["version"] if d["mods"] else file)


def _sha1(base, path) -> str | None:
    try:
        fh, _ = safefs.open_read(base, path)
    except FsError as exc:
        if exc.status == 404 or not safefs.exists(base, path):
            return None
        return "odd"                       # a link or a folder: not what the pack put there
    with fh:
        return hashlib.file_digest(fh, "sha1").hexdigest()


def _gone(base, path):
    try:
        safefs.delete(base, path)
    except FileNotFoundError:
        pass
    except FsError as exc:
        if exc.status != 404:
            raise


def stage(rec) -> Path:
    path = home(rec["id"]) / "stage"
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True)
    return path


# ----------------------------------------------------- getting a new version ready

def same_pack(a, b) -> bool:
    """Whether two versions are of one pack."""
    a, b = a or {}, b or {}
    if a.get("project") or b.get("project"):
        return (a.get("source"), str(a.get("project"))) == (b.get("source"), str(b.get("project")))
    return bool(a.get("name")) and str(a["name"]).casefold() == str(b.get("name")).casefold()


def prepare_pack(rec, pack, work: Path, say, run_java, uploads, key, switch=None) -> dict:
    """Download a version of the pack and work out what it changes. `switch` allows another pack, loader
    and Minecraft version: {"world": "keep" | "new", "version", "loader"}, the last two for
    packs that don't say."""
    spec = json.loads(json.dumps(rec["spec"]))
    spec["loader"] = spec.get("loader") or spec["preset"]
    old = known_files(rec, say, uploads, key)
    new = {**spec, "modpack": pack}
    if switch:
        new.update(preset="modpack", version=switch.get("version") or "", loader=switch.get("loader") or "", loader_version="", autofix=True)
    (work / "pack").mkdir()
    placed = presets.modpack(new, work / "pack", say, None, uploads, key, work / "client.zip")
    moved = (new["version"], new["loader"]) != (spec["version"], spec["loader"])
    if not switch and new["version"] != spec["version"]:
        raise InstallError(f"that version is for Minecraft {new['version']}, and this server's world is on {spec['version']}. "
                           "Make a new server for it instead")
    if not switch and new["loader"] != spec["loader"]:
        raise InstallError(f"that version runs on {new['loader']}, and this server on {spec['loader']}. Make a new server for it instead")
    if pack.get("upload_id") and (named := _named(work / "client.zip")):
        pack.update(named)
    pack.pop("upload_id", None)                      # the file itself is thrown away
    found = tree(work / "pack", placed)
    level = _level(rec["datadir"])
    has_world = safefs.exists(rec["datadir"], level)
    fresh = bool(switch) and switch["world"] == "new"
    if has_world and not fresh and presets._vkey(new["version"]) < presets._vkey(spec["version"]):
        raise InstallError(f"it is for Minecraft {new['version']}, and a world that was played on {spec['version']} can't go back. "
                           "Choose a new world for it")
    clean = bool(switch) and not same_pack(spec.get("modpack"), pack)
    plan = compare(rec, work / "pack", found, old, clean, clean or moved, fresh)
    if fresh:
        plan["put"] += _new_world(rec, work, new["version"])
        if has_world:
            plan["world"] = [level, _free_name(rec["datadir"], f"{level}-old")]
    if not new.get("loader_version") and not moved:  # a server pack that doesn't say: what it has is fine
        new["loader_version"] = spec["loader_version"]
    if moved or new["loader_version"] != spec["loader_version"]:
        plan["put"] += stage_loader(new, work, say, run_java)
    plan["spec"] = {**{k: new.get(k) for k in ABOUT if k in new}, "modpack": pack}
    plan["found"] = found
    return plan


def _level(base) -> str:
    return (presets.parse_properties(safefs.read_text(base, "server.properties")).get("level-name") or "world").strip("/")


def _free_name(base, name) -> str:
    return next(n for n in (name, *(f"{name}-{i}" for i in range(2, 10_000))) if not safefs.exists(base, n))


def _new_world(rec, work: Path, mc) -> list:
    """What the pack says about how its worlds are made, in the server's own server.properties."""
    theirs = presets.parse_properties(safefs.read_text(work / "pack", "server.properties"))
    mine = presets.parse_properties(safefs.read_text(rec["datadir"], "server.properties"))
    change = {k: theirs[k] for k in ("level-type", "generator-settings", "allow-flight") if k in theirs}
    if "level-type" not in change and not re.fullmatch(r"(minecraft:)?(normal|default|flat)?", mine.get("level-type", ""), re.I):
        change |= {"level-type": "minecraft:normal" if presets._vkey(mc) >= [1, 19] else "default", "generator-settings": ""}
    if not {k: v for k, v in change.items() if mine.get(k) != v}:
        return []
    folder = work / "world"
    folder.mkdir()
    safefs.write_text(folder, "server.properties", safefs.read_text(rec["datadir"], "server.properties"))
    presets.set_properties(folder, change)
    return [["world/server.properties", "server.properties"]]


def stage_loader(spec, work: Path, say, run_java) -> list:
    """Install the loader a spec asks for in the work folder. Returns what to put in place."""
    folder = work / "loader"
    folder.mkdir()
    presets.put_loader(spec if spec.get("loader") else {**spec, "loader": spec["preset"]}, folder, say, run_java)
    return [[f"loader/{p.name}", p.name] for p in sorted(folder.iterdir()) if p.name not in ("user_jvm_args.txt", "installer.jar.log")]


def _named(path) -> dict | None:
    """What an uploaded pack calls itself."""
    try:
        with zipfile.ZipFile(path) as zf:
            inside = zf.namelist()
            d = json.loads(zf.read("modrinth.index.json" if "modrinth.index.json" in inside else "manifest.json"))
        name, version = str(d.get("name") or "")[:80], str(d.get("versionId") or d.get("version") or "")[:40]
        return {"name": name, "version_name": version} if name else None
    except (OSError, ValueError, KeyError, AttributeError, zipfile.BadZipFile):
        return None


def compare(rec, new: Path, found: dict, old: dict | None, clean=False, strangers=False, fresh=False) -> dict:
    """What to put in place and what to take away, see the top of this file. Changes nothing.
    `put`: [from (in the work folder), to]. `clean`: it is another pack, so nothing done to the old
    one counts. `strangers`: the owner's mods are switched off. `fresh`: there will be a new world."""
    base = rec["datadir"]
    on, off, coming = packfix.scan(base), packfix.scan(base, OFF), packfix.scan(new)
    coming = {f: d for f, d in coming.items() if f in found["mods"]}
    was = (old or {}).get("mods") or {}
    old_shas, old_ids = {m["sha1"] for m in was.values()}, {i for m in was.values() for i in m["ids"]}
    out = {"put": [], "drop": [], "theirs": [], "notes": [], "fresh": [], "reasons": {}, "off": [],
           "count": {"added": 0, "updated": 0, "removed": 0, "off": 0}}
    settled, newer, absent = set(), [], []

    def same(d, f, among):
        return [g for g, e in among.items() if g == f or e.get("sha1") == d["sha1"] or ids(e, g) & ids(d, f)]

    for f, d in coming.items():
        here, resting = same(d, f, on), same(d, f, off)
        settled |= {f"{MODS}/{g}" for g in here} | {f"{OFF}/{g}" for g in resting}
        if any(on[g].get("sha1") == d["sha1"] for g in here):
            continue
        if here:
            g = here[0]
            if not strangers and old and on[g].get("sha1") not in old_shas and _version(on[g], g) > _version(d, f):
                newer.append(packfix.title(g, on[g]))
                continue
            out["drop"] += [f"{MODS}/{g}" for g in here]
            out["put"].append([f"pack/{MODS}/{f}", f"{MODS}/{f}"])
            out["fresh"].append(f)
            out["count"]["updated"] += 1
        elif resting and not clean:
            if not any(off[g].get("sha1") == d["sha1"] for g in resting):
                out["drop"] += [f"{OFF}/{g}" for g in resting]
                out["put"].append([f"pack/{MODS}/{f}", f"{OFF}/{f}"])
                out["reasons"][f] = resting[0]
        elif not clean and old and (d["sha1"] in old_shas or ids(d, f) <= old_ids):
            absent.append(packfix.title(f, d))
        else:
            out["drop"] += [f"{OFF}/{g}" for g in resting]
            out["put"].append([f"pack/{MODS}/{f}", f"{MODS}/{f}"])
            out["fresh"].append(f)
            out["count"]["added"] += 1
    for folder, have in ((MODS, on), (OFF, off)):
        for f, d in have.items():
            if f"{folder}/{f}" in settled:
                continue
            if d.get("sha1") in old_shas or ids(d, f) & old_ids:
                out["drop"].append(f"{folder}/{f}")
                out["count"]["removed"] += folder == MODS
            elif strangers and folder == MODS:
                out["count"]["off"] += 1
                if f in off:
                    out["drop"].append(f"{MODS}/{f}")            # there is one with this name already
                else:
                    out["off"].append(f)

    if out["off"]:
        names = [packfix.title(f, on[f]) for f in out["off"]]
        out["notes"].append("Turned off, because they aren't in the pack and may not fit: " + ", ".join(names[:20])
                            + (f" and {len(names) - 20} more" if len(names) > 20 else ""))
    if newer:
        out["notes"].append("Kept, because they are newer than the pack's: " + ", ".join(newer))
    if absent:
        out["notes"].append("Left out, because they were deleted from this server: " + ", ".join(absent))

    level = _level(base)
    has_world = safefs.exists(base, level) and not fresh
    before = (old or {}).get("other") or {}
    for path in sorted(found["other"].keys() | before.keys()):
        top = path.split("/")[0]
        if top in OWN or top.startswith(".mchoster-") or has_world and top == level.split("/")[0]:
            continue
        mine, theirs, prior = found["other"].get(path), _sha1(base, path), before.get(path)
        if theirs == mine or theirs == "odd":
            continue
        if mine is None:
            if fresh and top == level.split("/")[0]:
                continue
            out["drop"].append(path)
        elif fresh and top == level.split("/")[0]:   # the old one is moved away as a whole
            out["put"].append([f"pack/{path}", path])
            continue
        elif theirs is None:
            if prior == mine and not clean:
                continue                             # deleted by the owner, and nothing new about it
            out["put"].append([f"pack/{path}", path])
            continue
        elif prior == mine and not clean:
            continue                                 # only the owner changed it
        else:
            out["put"].append([f"pack/{path}", path])
        if theirs != prior:
            out["theirs"].append(path)
    return out


def prepare_mods(rec, changes, work: Path, say, key) -> dict:
    """Download newer versions of single mods. `changes` come from the site, which looked
    them up: {"url", "file", "hashes", "replaces": [files], "name", "from", "to"}."""
    base = rec["datadir"]
    folder = work / "pack" / MODS
    folder.mkdir(parents=True)
    on = packfix.scan(base)
    jobs, wanted = [], {}
    for c in changes:
        file, hashes = str(c.get("file", "")), c.get("hashes")
        if not JAR.fullmatch(file) or file.startswith("."):
            raise InstallError("invalid mod")
        if not isinstance(hashes, dict) or not any(hashes.get(k) for k in ("sha512", "sha1")):
            raise InstallError(f"{file} has no checksum")
        if any(f not in on for f in c.get("replaces") or []):
            raise InstallError("the mods changed in the meantime. Try again")
        if file in wanted or file in on and file not in c["replaces"]:
            continue
        wanted[file] = c
        jobs.append((presets._pack_url(str(c["url"])), folder / file, hashes, key))
    say(f"Downloading {len(jobs)} mods")
    presets._fetch_all(jobs, say)
    found = packfix.scan(work / "pack")
    plan = {"put": [], "drop": [], "theirs": [], "notes": [], "fresh": [], "reasons": {}, "swaps": [],
            "count": {"added": 0, "updated": 0, "removed": 0}}
    supplied = {i for d in on.values() for i in ids(d) | {x.lower() for x in d["provides"]}}
    for file, c in wanted.items():
        d, old = found[file], c.get("replaces") or []
        if d["broken"] or d["size"] > MAX_JAR:
            plan["notes"].append(f"{c['name']} was left as it is: the new file can't be used")
        elif not old and ids(d) & supplied:
            continue                                 # a needed mod that is there already, from elsewhere
        elif old and ids(d) and (had := {i for f in old for i in ids(on[f])}) and not ids(d) & had:
            plan["notes"].append(f"{c['name']} was left as it is: the new file is a different mod")
        else:
            plan["put"].append([f"pack/{MODS}/{file}", f"{MODS}/{file}"])
            plan["drop"] += [f"{MODS}/{f}" for f in old]
            plan["fresh"].append(file)
            plan["swaps"].append({"new": file, "old": old, "name": str(c["name"])[:100], "ids": sorted(ids(d)),
                                  "from": str(c.get("from") or "")[:60], "to": str(c.get("to") or "")[:60]})
            plan["count"]["updated" if old else "added"] += 1
    return plan


def add_mod(rec, wanted: dict):
    """Put a single mod in place: {"url", "file", "hashes", "needed", "curseforge_key"}, looked up by the site.
    Returns the one that is there already, if any, and leaves that alone."""
    base, file, hashes = rec["datadir"], str(wanted.get("file", "")), wanted.get("hashes")
    if not JAR.fullmatch(file) or file.startswith("."):
        raise InstallError("invalid mod")
    if not isinstance(hashes, dict) or not any(hashes.get(k) for k in ("sha512", "sha1")):
        raise InstallError(f"{file} has no checksum")
    with tempfile.TemporaryDirectory() as tmp:           # not in the server's folder: its owner controls that
        path = Path(tmp, MODS, file)
        path.parent.mkdir()
        presets._download(presets._pack_url(str(wanted.get("url", ""))), path, hashes, wanted.get("curseforge_key"))
        new, on, size = packfix.scan(tmp)[file], packfix.scan(base), path.stat().st_size
        if new["broken"]:
            raise InstallError(f"{file} can't be used")
        if twin := next((d for d in on.values() if ids(d) & ids(new)), None):
            return {"name": packfix.title(file, twin), "sha1": twin["sha1"]}
        if size > min(MAX_JAR, int(rec["spec"]["disk_gb"]) * 1024 ** 3 - safefs.usage_bytes(base)):
            raise FsError("not enough disk left on this server", 413)
        with open(path, "rb") as fh:
            safefs.write(base, f"{MODS}/{file}", fh, size)
    return None


# -------------------------------------------------------------- trading the files

def require_room(rec, work: Path):
    need, allowed = safefs.usage_bytes(work), int(rec["spec"]["disk_gb"]) * 1024 ** 3
    if safefs.usage_bytes(rec["datadir"]) + need > allowed:
        raise FsError(f"there isn't enough disk space on this server. The new files take {need / 1024 ** 3:.1f} GB "
                      "next to the old ones", 413)


def apply(rec, plan, work: Path, update, again=False):
    """Trade the files. The server is stopped. `update` saves the record."""
    base = rec["datadir"]
    for name in (ASIDE, FRESH, SETTINGS):
        _gone(base, name)
    files = mirror.listing(base)["files"]
    settings = [p for p in files if p.startswith("config/")]
    if sum(files[p][0] for p in settings) > 1 << 30:
        settings = []                                # somebody keeps more than settings there
    for path in settings:
        fh, size = safefs.open_read(base, path)
        with fh:
            safefs.write(base, f"{SETTINGS}/{path}", fh, size)
    update(rec, trade={
        "put": plan["put"], "drop": plan["drop"], "world": plan.get("world"), "settings": bool(settings), "again": again,
        "had": [to for _, to in plan["put"] if safefs.exists(base, to)],
        "mods": [f"{folder}/{f}" for folder in (MODS, OFF) for f in packfix.scan(base, folder)],
        "spec": version_of(rec), "packfix": json.loads(json.dumps(rec.get("packfix")))})
    if plan["theirs"]:
        _gone(base, THEIRS)
        for path in plan["theirs"]:
            fh, size = safefs.open_read(base, path)
            with fh:
                safefs.write(base, f"{THEIRS}/{path}", fh, size)
    os.rename(work, Path(base) / FRESH)
    if plan.get("world"):
        safefs.move(base, *plan["world"])
    for path in dict.fromkeys([*plan["drop"], *(to for _, to in plan["put"])]):
        if safefs.exists(base, path):
            safefs.move(base, path, f"{ASIDE}/{path}")
    for src, to in plan["put"]:
        safefs.move(base, f"{FRESH}/{src}", to)
    for f in plan.get("off", ()):
        safefs.move(base, f"{MODS}/{f}", f"{OFF}/{f}")
        rec.setdefault("packfix", {}).setdefault("reasons", {})[f] = "not part of the modpack"
    if plan["reasons"]:
        reasons = rec.setdefault("packfix", {}).setdefault("reasons", {})
        for new, old in plan["reasons"].items():
            reasons[new] = reasons.get(old, "switched off in the version before")
    if plan.get("spec"):
        go_back(rec["spec"], plan["spec"])
    update(rec)


def put_back(rec, swap):
    """Undo one of several updated mods."""
    base = rec["datadir"]
    safefs.move(base, f"{MODS}/{swap['new']}", f"{FRESH}/pack/{MODS}/{swap['new']}")
    for f in swap["old"]:
        safefs.move(base, f"{ASIDE}/{MODS}/{f}", f"{MODS}/{f}")


def roll_back(rec, update):
    """Everything as it was. Can be cut short and done again."""
    base, trade = rec["datadir"], rec.get("trade")
    if not trade:
        return
    mods, world = set(trade["mods"]), trade.get("world")
    if world:                                        # comes back as a whole, below
        trade = {**trade, "put": [p for p in trade["put"] if not p[1].startswith(f"{world[0]}/")]}
    if safefs.exists(base, FRESH):                   # else no file was moved yet
        for src, to in trade["put"]:
            if safefs.exists(base, f"{FRESH}/{src}"):
                continue
            if to not in trade["had"] or safefs.exists(base, f"{ASIDE}/{to}"):      # else it is back already
                _gone(base, to)
    for path in dict.fromkeys([*trade["drop"], *(to for _, to in trade["put"])]):
        if safefs.exists(base, f"{ASIDE}/{path}"):
            _gone(base, path)
            safefs.move(base, f"{ASIDE}/{path}", path)
    other = {MODS: OFF, OFF: MODS}
    for path in mods:                                # the pack fixer moves mods as well
        folder, f = path.split("/", 1)
        if not safefs.exists(base, path) and safefs.exists(base, f"{other[folder]}/{f}"):
            safefs.move(base, f"{other[folder]}/{f}", path)
    for folder in (MODS, OFF):
        for f in packfix.scan(base, folder):
            if f"{folder}/{f}" not in mods:
                _gone(base, f"{folder}/{f}")
    if trade["settings"] and safefs.exists(base, f"{SETTINGS}/config"):
        _gone(base, "config")
        safefs.move(base, f"{SETTINGS}/config", "config")
    if world and safefs.exists(base, world[1]):
        _gone(base, world[0])                        # one that was made for the test start
        safefs.move(base, world[1], world[0])
    go_back(rec["spec"], trade["spec"])
    rec["packfix"] = trade["packfix"] or {}
    update(rec, trade=None)
    _clean(base)


def _clean(base):
    for name in (ASIDE, FRESH, SETTINGS, packfix.SCRATCH):
        try:
            _gone(base, name)
        except (FsError, OSError):
            pass


def commit(rec, plan, update):
    """It starts, so it stays."""
    base = rec["datadir"]
    if plan.get("found") is not None:
        was = {"modpack": None, **rec["trade"]["spec"]}
        # Older entries only say what could change then.
        history = [{**{k: was[k] for k in ("preset", "version", "loader") if k in was}, **p} for p in rec.get("packs") or [{"at": 0, **was}]]
        at = max(int(time.time()), history[-1]["at"] + 1)
        rec["packs"] = [*history, {"at": at, **version_of(rec)}][-KEPT:]
        remember(rec, plan["found"])
        try:
            fh, size = safefs.open_read(base, f"{FRESH}/client.zip")
            with fh, open(client_file(rec), "wb") as out:
                shutil.copyfileobj(fh, out)
        except FsError:
            pass
        forget_old(rec)
    update(rec, trade=None)
    _clean(base)


def suspects(text, mods, swaps) -> list[dict]:
    """Which updated mods a failed start points at."""
    ev, out = packfix.Evidence(text, mods), []

    def blame(file=None, need=None):
        for s in swaps:
            if s not in out and s["old"] and (s["new"] == file or need and need.lower() in s["ids"]):
                out.append(s)
                return True
        return False
    for file, need, _ in ev.missing():
        blame(file) or blame(need=need)
    if out:
        return out
    for pair in ev.conflicts():
        any(blame(f) for f in pair)
    for file, _ in ev.unusable():
        blame(file)
    if out:
        return out
    named = [f for f, _ in ev.named() + ev.traced() if f in mods]
    for file in named:
        if blame(file):
            return out
    for file in named:                               # it broke because what it builds on changed
        for need in mods[file]["requires"]:
            blame(need=need)
        if out:
            return out
    return out


# ------------------------------------------------------------- CurseForge's numbers

_counting: dict[str, threading.Thread] = {}
_prints_lock = threading.Lock()


def jars(rec) -> list[tuple]:
    return [(folder, f, d) for folder in (MODS, OFF) for f, d in packfix.scan(rec["datadir"], folder).items() if d.get("sha1")]


def prints(rec) -> dict:
    """{"prints": {sha1: number}, "left": how many are still being worked on}"""
    sid, path = rec["id"], home(rec["id"]) / "prints.json"
    want = {d["sha1"]: f"{folder}/{f}" for folder, f, d in jars(rec)}
    with _prints_lock:
        try:
            known = json.loads(path.read_text())
        except (OSError, ValueError):
            known = {}
        todo = {s: p for s, p in want.items() if s not in known}
        if todo and not (sid in _counting and _counting[sid].is_alive()):
            _counting[sid] = threading.Thread(target=_count, args=(rec["datadir"], path, todo), daemon=True)
            _counting[sid].start()
    return {"prints": {s: known[s] for s in want if known.get(s)}, "left": len(todo)}


def _count(base, path: Path, todo):
    run = subprocess.Popen([sys.executable, str(Path(__file__).with_name("fingerprint.py")), str(base)],
                           stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    threading.Thread(target=lambda: (run.stdin.write("".join(f"{s} {p}\n" for s, p in todo.items() if "\n" not in p)),
                                     run.stdin.close()), daemon=True).start()
    fresh, saved = {}, time.time()

    def save():
        with _prints_lock:
            try:
                old = json.loads(path.read_text())
            except (OSError, ValueError):
                old = {}
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({**old, **fresh}))
            os.replace(tmp, path)
    for line in run.stdout:
        sha1, number = line.split()
        fresh[sha1] = int(number)
        if time.time() - saved > 3:
            save()
            saved = time.time()
    if run.wait() == 0:                              # what could not be read isn't tried forever
        fresh.update({s: 0 for s in todo if s not in fresh})
    save()


# --------------------------------------------------- the server's own pack, to upload elsewhere

def server_pack(rec) -> tuple[dict, dict]:
    """(what backup.export needs to know, its keyword arguments). A .mrpack that holds every file
    itself, because only that also works for mods that can't be downloaded any more."""
    base, spec = rec["datadir"], rec["spec"]
    try:
        came = json.loads((_current(rec) / "files.json").read_text())["other"]
    except (OSError, ValueError, KeyError):
        came = {}
    level = presets.parse_properties(safefs.read_text(base, "server.properties")).get("level-name") or "world"
    never = OWN | {OFF, level.split("/")[0]}
    folders = (PACK_FOLDERS | {p.split("/")[0] for p in came if "/" in p}) - never
    files = {p: m for p, m in mirror.listing(base)["files"].items() if not p.startswith(".")
             and (p.split("/")[0] in folders if "/" in p else p in came and p not in never)}
    if not any(is_mod(p) for p in files):
        raise FsError("this server has no mods to export", 409)
    pack, loader = spec.get("modpack") or {}, spec.get("loader") or spec["preset"]
    index = {"formatVersion": 1, "game": "minecraft", "name": str(pack.get("name") or spec.get("motd") or "Modpack")[:80],
             "versionId": str(pack.get("version_name") or spec["version"])[:40], "files": [], "dependencies": {
                 "minecraft": spec["version"], {"fabric": "fabric-loader"}.get(loader, loader): spec["loader_version"]}}
    # Mods are marked as the server's: players have a pack of their own.
    return {"files": files, "dirs": []}, {
        "name": SERVER_PACK, "first": [("modrinth.index.json", json.dumps(index, indent=1))],
        "called": lambda path: ("server-overrides/" if path.startswith(MODS + "/") else "overrides/") + path}


# -------------------------------------------------------------- the players' pack

_building = threading.Lock()


def _base_pack(rec, key) -> Path | None:
    """The pack as players would get it from its author."""
    path, pack = client_file(rec), rec["spec"].get("modpack") or {}
    if path.exists():
        return path
    url = pack.get("manifest_url") or pack.get("url")
    if rec["spec"]["preset"] != "modpack" or not url:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("client.tmp")
    presets._download(presets._pack_url(url), tmp, None if pack.get("manifest_url") else pack.get("hashes"), key)
    if not presets.is_client_pack(tmp):
        tmp.unlink()
        return None
    os.replace(tmp, path)
    return path


def client_state(rec) -> dict:
    """`sign` changes whenever the players' pack would come out differently."""
    reasons = (rec.get("packfix") or {}).get("reasons", {})
    text = json.dumps([2, rec["spec"]["version"], rec["spec"].get("loader_version"), str(client_file(rec)),
                       sorted((folder, f, d["sha1"], reasons.get(f) if folder == OFF else None) for folder, f, d in jars(rec))])
    sign = hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()[:16]
    pack = rec["spec"].get("modpack") or {}
    kind = "curseforge" if pack.get("source") == "curseforge" else "modrinth"
    if client_file(rec).exists():
        with zipfile.ZipFile(client_file(rec)) as zf:
            kind = "modrinth" if "modrinth.index.json" in zf.namelist() else "curseforge"
    ready = {}
    for path in home(rec["id"]).glob("players-*.zip"):
        _, made, how = path.stem.split("-")
        if made == sign:
            ready[how] = path.stat().st_size
    return {"sign": sign, "kind": kind, "full": client_file(rec).exists() or bool(pack.get("url")) and not ready, "ready": ready}


def open_client(rec, sign, kind):
    if not re.fullmatch(r"[0-9a-f]{16}", sign) or kind not in ("modrinth", "curseforge"):
        raise FsError("no such pack", 404)
    return safefs.open_read(home(rec["id"]), f"players-{sign}-{kind}.zip")


def build_client(rec, body) -> dict:
    """`known`: {sha1: {"modrinth": {"project", "url", "hashes", "size", "client"},
    "curseforge": {"project", "file"}}}, looked up by the site."""
    with _building:
        try:
            base = _base_pack(rec, body.get("curseforge_key"))
        except (InstallError, OSError) as exc:
            raise FsError(f"the pack's own files can't be downloaded right now ({exc})", 502) from exc
        state = client_state(rec)
        kind = state["kind"] if base else body.get("kind")
        if kind not in ("modrinth", "curseforge"):
            kind = state["kind"]
        if kind not in state["ready"]:
            home(rec["id"]).mkdir(parents=True, exist_ok=True)
            tmp = home(rec["id"]) / "players.tmp"
            try:
                _write_client(rec, base, kind, body, tmp)
            except (InstallError, zipfile.BadZipFile, KeyError, TypeError) as exc:
                raise FsError(f"the pack for players could not be made ({exc})", 502) from exc
            for path in home(rec["id"]).glob("players-*.zip"):
                if path.stem.split("-")[1] != state["sign"]:
                    path.unlink()
            os.replace(tmp, home(rec["id"]) / f"players-{state['sign']}-{kind}.zip")
        return client_state(rec)


def _project(url) -> str | None:
    m = re.match(r"https://cdn\.modrinth\.com/data/([A-Za-z0-9]+)/", url)
    return m[1] if m else None


def players_mods(rec, entries, known, remembered, needs=lambda entries: {}) -> tuple[list, list]:
    """Bring a pack's mods in line with the server's.
    entries: [{"file", "sha1", "project", ...}] of the original pack.
    What is off because it broke the server is left out, and so is what can't load without it.
    Returns (the entries that stay as they are, the server's jars to add as [(folder, file, d)])."""
    reasons = (rec.get("packfix") or {}).get("reasons", {})
    have = jars(rec)
    came = {m["sha1"]: set(m["ids"]) for m in ((remembered or {}).get("mods") or {}).values()}
    names = {f: m["sha1"] for f, m in ((remembered or {}).get("mods") or {}).items()}

    def match(e, folder):
        its = came.get(e.get("sha1")) or came.get(names.get(e["file"])) or set()
        rows = [(f, d) for where, f, d in have if where == folder]
        for same in (lambda f, d: e.get("sha1") and d["sha1"] == e["sha1"], lambda f, d: its & ids(d, f),
                     lambda f, d: e.get("project") and str((known.get(d["sha1"], {}).get(e["on"]) or {}).get("project")) == str(e["project"]),
                     lambda f, d: f == e["file"]):
            if hit := next(((f, d) for f, d in rows if same(f, d)), None):
                return hit
    stay, covered, extras, gone = [], set(), [], []
    for e in entries:
        if hit := match(e, MODS):
            if hit[1]["sha1"] == e.get("sha1"):
                stay.append(e)
                covered.add(hit[0])
            continue                                 # else the server's version takes its place below
        if hit := match(e, OFF):
            if hit[1]["client"] or CLIENT_REASON.search(reasons.get(hit[0], "")):
                extras.append((e, hit[1]))
            else:
                gone.append((e, hit[1]))
            continue
        if e.get("sha1") in came or e["file"] in names:
            continue                                 # was installed, and somebody deleted it since
        extras.append((e, None))                     # never was on the server: for players only
    add = [(folder, f, d) for folder, f, d in have if folder == MODS and f not in covered and not d["server"]
           and (known.get(d["sha1"], {}).get("modrinth") or {}).get("client") != "unsupported"]
    if gone:
        files = covered | {f for _, f, _ in add}
        extras = _loadable(extras, gone, [d for folder, f, d in have if folder == MODS and f in files], known, needs)
    return stay + [e for e, _ in extras], add


def _loadable(extras, gone, there, known, needs) -> list:
    """Players' extras [(entry, d or None)] without those that need a mod that is gone."""
    def named(d):
        return {x.lower() for x in (*d["provides"], *(m["id"] for m in d["mods"]))} if d else set()

    def projects(d):
        return {(on, str(k["project"])) for on, k in known.get(d["sha1"], {}).items() if k and k.get("project")}

    def marks(e, d):
        return named(d) | ({(e["on"], str(e["project"]))} if e.get("project") else set())
    wants = needs([e for e, d in extras if not d])
    wants = [{x.lower() for x in d["requires"]} if d else wants.get(id(e), set()) for e, d in extras]
    lost, left = set().union(*(marks(e, d) for e, d in gone)), list(zip(extras, wants))
    base = set().union(*(named(d) | projects(d) for d in there))
    while True:
        have = base.union(*(marks(e, d) for (e, d), _ in left))
        out = [x for x in left if x[1] & lost - have]
        if not out:
            return [x for x, _ in left]
        lost = lost.union(*(marks(e, d) for (e, d), _ in out))
        left = [x for x in left if x not in out]


def _needs(entries, src, about) -> dict:
    """{id(entry): what it can't load without}, for mods that never were on the server."""
    out, ask = {}, {}
    for e in entries:
        if "inside" in e:
            try:
                out[id(e)] = {x.lower() for x in packfix._describe(io.BytesIO(src.read(e["inside"])))["requires"]}
            except (zipfile.BadZipFile, RuntimeError, OSError):
                pass
        elif e["on"] == "curseforge":
            deps = (about.get(e["entry"]["fileID"]) or {}).get("dependencies") or []
            out[id(e)] = {("curseforge", str(x["modId"])) for x in deps if x.get("relationType") == 3}
        elif e.get("sha1"):
            ask[e["sha1"]] = e
    found = packfix._ask("/version_files", {"hashes": list(ask), "algorithm": "sha1"}) if ask else None
    for sha1, version in (found or {}).items():
        if sha1 in ask:
            out[id(ask[sha1])] = {("modrinth", str(x["project_id"])) for x in version.get("dependencies") or []
                                  if x.get("dependency_type") == "required" and x.get("project_id")}
    return out


def _write_client(rec, base: Path | None, kind, body, dest: Path):
    known, key, spec = body.get("known") or {}, body.get("curseforge_key"), rec["spec"]
    try:
        remembered = json.loads((_current(rec) / "files.json").read_text())
    except (OSError, ValueError):
        remembered = None
    src = zipfile.ZipFile(base) if base else None
    try:
        index = json.loads(src.read("modrinth.index.json" if kind == "modrinth" else "manifest.json")) if src else {}
        own = [("overrides/", "overrides/"), ("client-overrides/", "client-overrides/")] if kind == "modrinth" else \
            [((index.get("overrides") or "overrides").rstrip("/") + "/", "overrides/")]
        entries, others, about = [], [], {}
        if kind == "modrinth":
            for f in index.get("files") or []:
                if is_mod(f["path"]):
                    entries.append({"file": f["path"].split("/")[1], "sha1": f["hashes"].get("sha1"), "on": "modrinth",
                                    "project": _project(f["downloads"][0]), "entry": f})
                elif (f.get("env") or {}).get("client") != "unsupported":
                    others.append(f)
        elif index.get("files"):
            wanted = [f["fileID"] for f in index["files"]]
            for i in range(0, len(wanted) if key else 0, 200):
                about.update({f["id"]: f for f in presets._json(
                    "https://api.curseforge.com/v1/mods/files", {"x-api-key": key, "Content-Type": "application/json"},
                    json.dumps({"fileIds": wanted[i:i + 200]}).encode())["data"]})
            for f in index["files"]:
                a = about.get(f["fileID"]) or {}
                name = a.get("fileName", "")
                if a and not name.lower().endswith(".jar"):
                    others.append(f)
                    continue
                entries.append({"file": name, "on": "curseforge", "project": f["projectID"], "entry": f,
                                "sha1": next((h["value"] for h in a.get("hashes") or [] if h["algo"] == 1), None)})
        for old, new in own if src else []:
            for info in src.infolist():
                if info.filename.startswith(old) and is_mod(info.filename[len(old):]):
                    entries.append({"file": info.filename.rsplit("/", 1)[1], "on": kind, "project": None, "inside": info.filename,
                                    "to": new + info.filename[len(old):], "sha1": hashlib.sha1(src.read(info)).hexdigest()})
        stay, add = players_mods(rec, entries, known, remembered, lambda some: _needs(some, src, about))
        files, inside = others + [e["entry"] for e in stay if "entry" in e], []
        for folder, f, d in add:
            k = known.get(d["sha1"]) or {}
            if kind == "modrinth" and (m := k.get("modrinth")) and m.get("hashes", {}).get("sha512"):
                files.append({"path": f"{MODS}/{f}", "hashes": {a: m["hashes"][a] for a in ("sha1", "sha512") if a in m["hashes"]},
                              "env": {"client": "required", "server": "required"}, "downloads": [m["url"]], "fileSize": m["size"]})
            elif kind == "curseforge" and (c := k.get("curseforge")):
                files.append({"projectID": int(c["project"]), "fileID": int(c["file"]), "required": True})
            else:
                inside.append((folder, f))
        name = str(body.get("name") or index.get("name") or "Modpack")[:80]
        version = str(body.get("version") or index.get("versionId") or index.get("version") or "1")[:60]
        build = spec["loader_version"]
        loader = spec.get("loader") or spec["preset"]
        if kind == "modrinth":
            head = {**index, "formatVersion": 1, "game": "minecraft", "versionId": version, "name": name, "files": files, "dependencies": {
                "minecraft": spec["version"], {"fabric": "fabric-loader"}.get(loader, loader): build}}
        else:
            tag = f"{loader}-{spec['version']}-{build}" if (loader, spec["version"]) == ("neoforge", "1.20.1") else f"{loader}-{build}"
            head = {"author": "", **index, "minecraft": {"version": spec["version"], "modLoaders": [{"id": tag, "primary": True}]},
                    "manifestType": "minecraftModpack", "manifestVersion": 1, "name": name, "version": version,
                    "files": files, "overrides": "overrides"}
            head["minecraft"].update({k: v for k, v in (index.get("minecraft") or {}).items() if k not in head["minecraft"]})
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("modrinth.index.json" if kind == "modrinth" else "manifest.json", json.dumps(head, indent=1))
            kept = {e["inside"] for e in stay if "inside" in e}
            for old, new in own if src else []:
                for info in src.infolist():
                    rel = info.filename[len(old):]
                    if info.is_dir() or not info.filename.startswith(old) or not rel or is_mod(rel) and info.filename not in kept:
                        continue
                    presets._pack_path(Path("/"), rel)          # nothing that would leave the player's folder
                    with src.open(info) as a, zf.open(new + rel, "w") as b:
                        shutil.copyfileobj(a, b, 1 << 20)
            for folder, f in inside:
                fh, size = safefs.open_read(rec["datadir"], f"{folder}/{f}")
                with fh, zf.open(zipfile.ZipInfo(f"overrides/{MODS}/{f}"), "w", force_zip64=size > 1 << 31) as b:
                    shutil.copyfileobj(fh, b, 1 << 20)
    finally:
        if src:
            src.close()


# ------------------------------------------------------------- which pack is this

MARKS = {"project": r'modpackProjectID"?\s*[=:]\s*"?(\d+)|"projectID"\s*:\s*"?(\d+)', "name": r'modpackName"?\s*[=:]\s*"([^"\n]{1,80})"',
         "version_name": r'modpackVersion"?\s*[=:]\s*"([^"\n]{1,60})"'}
HASHED = 80 << 20


def hints(rec) -> dict:
    """What might tell the site which pack a server runs, if it doesn't know: the uploaded pack's
    checksums and what it calls itself, and what the pack wrote down for Better Compatibility Checker."""
    out = {}
    path, noted = client_file(rec), client_file(rec).with_suffix(".sums")
    if path.exists():
        try:
            out = json.loads(noted.read_text())
        except (OSError, ValueError):
            import fingerprint
            with open(path, "rb") as fh:
                out["sha1"] = hashlib.file_digest(fh, "sha1").hexdigest()
            out["print"] = fingerprint.murmur2(path.read_bytes()) if path.stat().st_size <= HASHED else None
            noted.write_text(json.dumps(out))
        out["named"] = _named(path)
    for file in ("config/bcc-common.toml", "config/bcc.json"):
        text = safefs.read_text(rec["datadir"], file)
        said = {k: next(g for g in m.groups() if g) for k, pattern in MARKS.items() if (m := re.search(pattern, text))}
        said = {k: v for k, v in said.items() if v not in ("0", "CHANGE_ME", "Example", "1.2.3")}
        if said:
            out["marks"] = said
            break
    return out


def declare(rec, pack, update):
    """The owner says which pack this is. Nothing about the files changes."""
    history = rec.get("packs") or [{"at": 0, "modpack": None, **version_of(rec)}]
    rec["spec"].update(preset="modpack", modpack=pack, loader=rec["spec"].get("loader") or rec["spec"]["preset"])
    rec["packs"] = [*history, {"at": max(int(time.time()), history[-1]["at"] + 1), **version_of(rec)}][-KEPT:]
    forget_old(rec)
    update(rec)
