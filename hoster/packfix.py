"""Getting a broken modpack to start.

1. ``remove_client_only`` sets aside mods that are certain to be client-only.
2. ``repair`` starts the server, and when it fails reads the log and crash
   report, changes one thing (or one group), and tries again until it runs or
   the evidence no longer points at anything.

Nothing is deleted: a mod taken out moves to ``mods-disabled/`` with a reason,
and can be switched back on. Test starts of a server that already has a world
use a scratch world, so removing a mod while testing can't damage the real one.

Everything read here (jars, logs) is written by strangers. Jars are only opened
as zip files with size limits, never run, and a log can only ever lead to
switching off a mod of the same server.
"""
import hashlib
import io
import json
import re
import tempfile
import time
import tomllib
import urllib.parse
import zipfile
from pathlib import Path

import curseforge
import fingerprint
import presets
import safefs

MODS, OFF = "mods", "mods-disabled"
MAX_STARTS = 25
MAX_SECONDS = 2 * 3600
START_TIMEOUT = 25 * 60     # big packs take many minutes the first time
IDLE_SECONDS = 150          # a start that uses no CPU for this long waits for something that never comes
IDLE_CPU = 20               # percent of one thread: being asked for its status costs a little
TICK_MS = 180_000           # big packs do a lot right after "Done", and Minecraft ends itself after 60 s of that
FROZEN = 200                # how long it may take to answer after "Done"
HANG_SECONDS = 25           # Forge often reports a fatal error and never exits
MAX_TRIES = 6               # downloads to find one missing mod
MAX_MOD = 200 << 20
MAX_CASCADE = 6             # a "culprit" more mods than this need is likely innocent
SCRATCH = ".mchoster-test"

# Part of the game or loader, never a jar in mods/.
BUILTIN = {"minecraft", "forge", "neoforge", "java", "fabricloader", "fabric-loader", "fml",
           "javafml", "lowcodefml", "mcp", "quilt_loader", "mixinextras"}
# Well-known client-only mods, for files Modrinth has never seen.
CLIENT_ONLY = {"optifine", "oculus", "iris", "embeddium", "rubidium", "sodium", "magnesium",
               "betterf3", "entityculling", "modmenu", "reeses_sodium_options", "drippyloadingscreen",
               "sodiumextra", "notenoughanimations", "fancymenu"}


# Why a mod is off that can come back once the other one is there.
LACKED = re.compile(r"^needs .*(?:missing from the pack|which was removed|from CurseForge by hand)$")


class Stopped(Exception):
    pass


# ----------------------------------------------------------------- reading jars

def _read(zf, name, limit=1 << 20) -> str:
    info = zf.getinfo(name)
    if info.file_size > limit:
        return ""
    return zf.read(info).decode("utf-8", "replace")


def _describe(data, depth=0) -> dict:
    """What one jar is: {mods: [{id,name,version}], requires, client, packages, mixins}"""
    out = {"mods": [], "requires": {}, "client": False, "server": False, "loaders": [], "packages": set(),
           "mixins": set(), "provides": set()}
    with zipfile.ZipFile(data) as zf:
        names = zf.namelist()
        have = set(names)
        for n in names[:60_000]:
            if n.endswith(".class") and "/" in n:
                out["packages"].add(n.rsplit("/", 1)[0].replace("/", "."))
            elif "/" not in n and n.endswith(".json") and "mixin" in n.lower():
                out["mixins"].add(n)
        if "fabric.mod.json" in have:
            out["loaders"].append("fabric")
            try:
                d = json.loads(_read(zf, "fabric.mod.json"), strict=False)
                out["mods"].append({"id": d["id"], "name": str(d.get("name") or d["id"]),
                                    "version": str(d.get("version", ""))})
                out["provides"] |= {str(x) for x in d.get("provides") or []}
                out["requires"].update({k: d["id"] for k in d.get("depends") or {}})
                out["client"] = d.get("environment") == "client"
                out["server"] = d.get("environment") == "server"
            except (ValueError, KeyError, TypeError, AttributeError):
                pass
        for toml, loader in (("META-INF/neoforge.mods.toml", "neoforge"),
                             ("META-INF/mods.toml", "forge")):
            if toml not in have:
                continue
            out["loaders"].append(loader)
            if len(out["loaders"]) > 1 and out["mods"]:
                continue        # one jar for several loaders: the first is enough
            _describe_toml(_read(zf, toml), out)
        if "mcmod.info" in have and not out["mods"]:
            out["loaders"].append("forge")
            try:
                d = json.loads(_read(zf, "mcmod.info"), strict=False)
                for m in d if isinstance(d, list) else d.get("modList", []):
                    out["mods"].append({"id": m["modid"], "name": str(m.get("name") or m["modid"]),
                                        "version": str(m.get("version", ""))})
            except (ValueError, KeyError, TypeError, AttributeError):
                pass
        if depth < 2:       # libraries bundled inside also satisfy dependencies
            for n in names:
                if n.startswith(("META-INF/jarjar/", "META-INF/jars/")) and n.endswith(".jar") \
                        and zf.getinfo(n).file_size < 64 << 20:
                    try:
                        inner = _describe(io.BytesIO(zf.read(n)), depth + 1)
                    except (zipfile.BadZipFile, RuntimeError, OSError):
                        continue
                    out["provides"] |= {m["id"] for m in inner["mods"]} | inner["provides"]
    return out


def _describe_toml(text, out):
    try:
        d = tomllib.loads(text)
        mods = d.get("mods") or []
        deps = d.get("dependencies") or {}
        groups = list(deps.items()) if isinstance(deps, dict) else [(None, deps)]
        own = str(mods[0]["modId"]) if mods else ""
        for m in mods:
            out["mods"].append({"id": str(m["modId"]), "name": str(m.get("displayName") or m["modId"]),
                                "version": str(m.get("version", ""))})
        out["client"] = d.get("clientSideOnly") is True or any(
            m.get("clientSideOnly") is True for m in mods)
        for owner, rows in groups:
            for r in rows if isinstance(rows, list) else []:
                must = r.get("mandatory") is True or str(r.get("type", "")).lower() == "required"
                if must and str(r.get("side", "BOTH")).upper() != "CLIENT":
                    out["requires"][str(r["modId"])] = str(owner or own)
    except (tomllib.TOMLDecodeError, KeyError, TypeError, AttributeError, IndexError):
        # Real packs contain files Forge accepts and a strict parser doesn't.
        for mid in re.findall(r'^\s*modId\s*=\s*"([\w-]+)"', text.split("[[dependencies")[0], re.M):
            if mid not in {m["id"] for m in out["mods"]}:
                out["mods"].append({"id": mid, "name": mid, "version": ""})
        out["client"] = bool(re.search(r"^\s*clientSideOnly\s*=\s*true", text, re.M))


_jars: dict = {}


def scan(datadir, folder=MODS) -> dict:
    """{file name: description} for a folder of mods."""
    out = {}
    try:
        entries = safefs.listdir(datadir, folder)
    except safefs.FsError:
        return out
    for e in entries:
        if e["dir"] or not e["name"].lower().endswith(".jar"):
            continue
        key = (str(datadir), e["name"], e["size"], e["mtime"])
        if key not in _jars:
            d = {"mods": [], "requires": {}, "client": False, "server": False, "loaders": [], "packages": set(),
                 "mixins": set(), "provides": set(), "broken": True}
            try:
                fh, _ = safefs.open_read(datadir, f"{folder}/{e['name']}")
                with fh:
                    h = hashlib.file_digest(fh, "sha1").hexdigest()
                    fh.seek(0)
                    d = {**_describe(fh), "sha1": h, "broken": False}
            except (zipfile.BadZipFile, safefs.FsError, OSError, RuntimeError, ValueError,
                    NotImplementedError, KeyError):
                pass
            if len(_jars) > 5000:
                _jars.clear()
            _jars[key] = d
        out[e["name"]] = {**_jars[key], "size": e["size"]}
    return out


def title(file, d) -> str:
    return d["mods"][0]["name"] if d["mods"] else file


def by_hand(rec) -> list[dict]:
    """The pack's mods that are missing because only a person can download them."""
    waiting = rec["spec"].get("by_hand") or []
    if not waiting:
        return []
    have = {k: d for folder in (OFF, MODS) for k, d in scan(rec["datadir"], folder).items()}
    sums, names = {d.get("sha1") for d in have.values()}, {f.lower() for f in have}
    return [w for w in waiting if w["sha1"] not in sums and w["file"].lower() not in names]


def listing(rec) -> list[dict]:
    reasons = (rec.get("packfix") or {}).get("reasons", {})
    rows = []
    for folder, on in ((MODS, True), (OFF, False)):
        for f, d in scan(rec["datadir"], folder).items():
            rows.append({"file": f, "name": title(f, d), "enabled": on, "size": d["size"],
                         "version": d["mods"][0]["version"] if d["mods"] else "",
                         "reason": None if on else reasons.get(f)})
    return sorted(rows, key=lambda r: (r["enabled"], r["name"].lower()))


# --------------------------------------------------------------------- Modrinth

API = "https://api.modrinth.com/v2"


def _ask(path, body=None):
    try:
        return presets._json(API + path, {"Content-Type": "application/json"},
                             json.dumps(body).encode() if body is not None else None)
    except (presets.InstallError, OSError, ValueError):
        return None         # every use of Modrinth is optional


def lookup(mods: dict) -> dict:
    """{file: (Modrinth version, project)} for files Modrinth recognises."""
    by_hash = {d["sha1"]: f for f, d in mods.items() if d.get("sha1")}
    found = _ask("/version_files", {"hashes": list(by_hash), "algorithm": "sha1"}) if by_hash else {}
    ids = sorted({v["project_id"] for v in (found or {}).values()})
    projects = {}
    for i in range(0, len(ids), 100):
        q = urllib.parse.quote(json.dumps(ids[i:i + 100]))
        projects.update({p["id"]: p for p in _ask(f"/projects?ids={q}") or []})
    return {by_hash[h]: (v, projects[v["project_id"]]) for h, v in (found or {}).items()
            if h in by_hash and v["project_id"] in projects}


# ---------------------------------------------------------------- reading crashes

DONE = re.compile(r"\bDone \([\d.,]+ ?s\)!")
LISTED = re.compile(r"There are \d+ ?(?:/|of a max)")       # what it says to "list"
FATAL = re.compile(
    r"Failed to start the minecraft server|[Cc]rash report (?:has been )?saved|Preparing crash report"
    r"|Encountered an unexpected exception|Loading errors encountered|Incompatible mods? (?:set )?found"
    r"|Missing or unsupported mandatory dependencies|Mod [Ll]oading has failed"
    r"|Exception in thread \"main\"|Could not execute entrypoint stage"
    r"|Failed to load datapacks, can't proceed")
STUCK = "-- Stuck --\n"
_JAR = re.compile(r"[~\[(/]([^\[\]()~/%!:\n]+?\.jar)")


def _clean(text):
    return re.sub("§.", "", text)


class Evidence:
    def __init__(self, text: str, mods: dict):
        self.text, self.mods = _clean(text), mods
        self.by_id, self.by_mixin, self.by_package = {}, {}, {}
        self.supplied = set(BUILTIN)
        for f, d in mods.items():
            for m in d["mods"]:
                self.by_id.setdefault(m["id"].lower(), f)
            for m in d["mixins"]:
                self.by_mixin[m] = f
            for p in d["packages"]:
                self.by_package.setdefault(p, set()).add(f)
            self.supplied |= {x.lower() for x in d["provides"]} | {m["id"].lower() for m in d["mods"]}

    def file_of(self, mod_id):
        return self.by_id.get((mod_id or "").lower())

    # -- dependencies

    def missing(self) -> list[tuple[str, str, bool]]:
        """[(file that needs it, mod id needed, is it installed in a wrong version)]"""
        out = []
        for need, by, actual in re.findall(
                r"Mod ID: '([^'\n]+)', Requested by: '([^'\n]+)', Expected range: '[^'\n]*', "
                r"Actual version: '([^'\n]*)'", self.text):
            out.append((by, need, "MISSING" not in actual))
        # Fabric's solver: "HARD_DEP_NO_CANDIDATE waystones 1.0 {depends balm @ [>=21]}"
        for by, need in re.findall(r"(?<!NEG_)HARD_DEP\w* ([\w-]+) \S+ \{depends ([\w-]+) @", self.text):
            out.append((by, need, need.lower() in self.supplied))
        for by, need in re.findall(r"\bMod ([\w-]+) requires ([\w-]+) ", self.text):
            out.append((by, need, not re.search(rf"{re.escape(need)} is not installed", self.text)))
        for line in self.text.splitlines():
            m = re.search(r"[Mm]od '[^'\n]*' \(([\w-]+)\) \S+ requires (.*)", line)
            if m and (n := re.search(r"(?:\(|of )([\w-]+)\)?, which is missing", m[2])):
                out.append((m[1], n[1], False))
            elif m and (n := re.search(r"\(([\w-]+)\).*wrong version", m[2])):
                out.append((m[1], n[1], True))
        seen = {}
        for by, need, wrong in out:
            f = self.file_of(by)
            if f and need.lower() not in BUILTIN | {by.lower()}:
                seen.setdefault((f, need), wrong)
        return [(f, need, wrong) for (f, need), wrong in seen.items()]

    def unusable(self) -> list[tuple[str, str]]:
        """Mods asking for another game, loader or Java version."""
        rows = re.findall(r"Mod ID: '(\w+)', Requested by: '([^'\n]+)', Expected range: '([^'\n]*)'",
                          self.text)
        rows += [(n, b, "") for b, n in re.findall(r"\bMod ([\w-]+) requires ([\w-]+) ", self.text)]
        return [(f, f"made for a different version of {need} {want}".strip())
                for need, by, want in rows
                if need.lower() in BUILTIN and (f := self.file_of(by))]

    def conflicts(self) -> list[tuple[str, str]]:
        out = []
        solver = re.findall(r"NEG_HARD_DEP ([\w-]+) \S+ \{breaks ([\w-]+) @", self.text)
        for a, b in solver + re.findall(r"[Mm]od (?:'[^'\n]*' \()?([\w-]+)\)?[^\n]{0,80}?(?:is incompatible with|"
                               r"breaks|conflicts with)[^\n]{0,60}?\(?\b([\w-]+)\)?(?:,|\.|$| )", self.text):
            if (fa := self.file_of(a)) and (fb := self.file_of(b)) and fa != fb:
                out.append((fa, fb))
        return out

    def bad_data(self) -> list[str]:
        """Mods whose data pack this Minecraft can't read. It gives up before the world is loaded
        then, without a crash report, and often doesn't even exit."""
        if "Failed to load datapacks" not in self.text and "Registry loading errors" not in self.text:
            return []
        packs = [re.sub(r"^mod[:/]", "", p) for p in re.findall(r"Failed to parse [\w.-]+:\S+ from pack ([\w.:/-]+)", self.text)]
        found = [self.file_of(p) or self.file_of(p.split(":")[0]) for p in packs]
        if not any(found):
            found = [self.file_of(n) for n in re.findall(r"Errors in element ([\w.-]+):", self.text)]
        return list(dict.fromkeys(f for f in found if f))

    # -- suspects, strongest evidence first

    def named(self) -> list[tuple[str, str]]:
        """Mods the loader itself blames."""
        out = []
        for part in re.split(r"^-- (?:MOD|Mod loading issue)", self.text, flags=re.M)[1:]:
            part = part.split("\n-- ")[0]
            f = next((j for j in _JAR.findall("/" + "/".join(
                re.findall(r"Mod [Ff]ile: *(.*)", part))) if j in self.mods), None)
            f = f or next((g for i in re.findall(r"\(([\w-]+)\)", " ".join(
                re.findall(r"Failure message: *(.*)", part))) if (g := self.file_of(i))), None)
            if f:
                out.append((f, _why(part)))
        for pattern in (r"\(([\w-]+)\) (?:has failed to load|encountered an error)",
                        r"Failed to create mod instance\. ModID: ([\w-]+)",
                        r"provided by '([\w-]+)'",
                        r"Mixin apply for mod ([\w-]+) failed",
                        r"from mod ([\w-]+) failed",
                        r"Suspected Mods?:\s*[^\n(]*\(([\w-]+)\)"):
            hits = list(re.finditer(pattern, self.text))
            for m, after in zip(hits, [*hits[1:], None]):
                if f := self.file_of(m[1]):
                    # The reason follows the name, up to the next mod's failure.
                    end = after.start() if after else m.end() + 6000
                    out.append((f, _why(self.text[m.end():min(end, m.end() + 6000)])))
        return _unique(out)

    def traced(self) -> list[tuple[str, str]]:
        """Mods whose code is in the stack trace, deepest cause first."""
        out = []
        why = _why(self.text)
        for m in re.findall(r"([\w.-]*mixins?[\w.-]*\.json)[^\n]{0,200}(?:failed|FAILED|InvalidInjection|"
                            r"InvalidMixin|Critical injection)", self.text):
            if m in self.by_mixin:
                out.append((self.by_mixin[m], why))
        for part in reversed(re.split(r"\nCaused by: ", self.text)):
            for line in part.splitlines():
                if not line.lstrip().startswith("at "):
                    continue
                f = next((j for j in _JAR.findall(line) if j in self.mods), None)
                if not f and (h := re.search(r"\$[a-z]{3}\d+\$([\w-]+?)\$", line)):
                    f = self.file_of(h[1])          # code a mixin put into the game
                if not f and (c := re.search(r"at (?:[^\s/(]*/+)*([\w.$]+)\.[\w$<>]+\(", line)):
                    owners = self.by_package.get(c[1].rsplit(".", 1)[0], ())
                    f = next(iter(owners)) if len(owners) == 1 else None
                if f:
                    out.append((f, why))
        return _unique(out)


def _unique(rows):
    return list({f: (f, why) for f, why in reversed(rows)}.values())[::-1]


def waiting(text) -> str:
    """From what Java wrote about its threads, the ones that start the server. Others,
    like those that watch a mod's settings files, always wait."""
    blocks = re.split(r"\n\s*\n", text.rpartition("Full thread dump")[2])
    names = ('"Server thread"', '"main"', '"Worker-', '"modloading-worker')
    return "\n\n".join(b.strip("\n") for n in names for b in blocks if b.lstrip("\n").startswith(n))


def _why(text) -> str:
    if text.startswith(STUCK):
        return "makes the server freeze while it starts"
    if re.search(r"invalid dist DEDICATED_SERVER|environment type SERVER|"
                 r"(?:NoClassDefFoundError|ClassNotFoundException): net[/.]minecraft[/.]client", text):
        return "needs the game client, so it can't run on a server"
    if re.search(r"(?:NoClassDefFoundError|ClassNotFoundException): net[/.]minecraft[/.]class_\d", text):
        return "uses game code that isn't in this version, or only exists on the player's side"
    causes = [c for c in re.findall(r"^\s*(?:Caused by: |Exception message: )?"
                                    r"([\w.$]+(?:Exception|Error)(?:: [^\n]{0,140})?)", text, re.M)
              if "Mod Loading has failed" not in c]
    return f"crashed the server ({causes[-1]})" if causes else "stopped the server from starting"


# ----------------------------------------------------------------------- fixing

class Fixer:
    """Works on one server. ``say`` reports progress, ``save`` persists the
    report, ``cancelled`` is polled so a person can stop a long run."""

    def __init__(self, rec, backend, ping, say, save, cancelled, key=None, client=None):
        """`key`: for CurseForge. `client`: the pack as players get it, if there is one."""
        self.rec, self.dir = rec, Path(rec["datadir"])
        self.backend, self.ping = backend, ping
        self._say, self.save, self.cancelled = say, save, cancelled
        old = rec.get("packfix") or {}
        self.report = {"state": "running", "steps": [], "summary": "",
                       "reasons": old.get("reasons", {})}
        self.loader = rec["spec"].get("loader") or rec["spec"]["preset"]
        self.mc = rec["spec"].get("version") or ""
        self.tried = set()
        self.known = None
        self.key, self.client = key, client
        self._listed, self._recognised, self.over = None, {}, False

    def say(self, text, step=False):
        self._say(text)
        if step:
            self.report["steps"].append(text)
        self.rec["packfix"] = self.report
        self.save()
        if not step and not self.over and self.cancelled():
            raise Stopped

    def finish(self, ok, summary):
        if n := len(by_hand(self.rec)):
            summary += f" {n} {'mod' if n == 1 else 'mods'} of the pack can only be downloaded by hand, see the list under Mods."
        self.report.update(state="fixed" if ok else "stuck", summary=summary)
        self.over, self.rec["unfixed"] = True, not ok
        self.say(summary)

    # -- moving mods

    def needed_by(self, file, mods) -> list[str]:
        """Enabled mods that can't load without this one (and those that need them)."""
        out, queue = [], [file]
        while queue:
            gone = queue.pop()
            left = {f: d for f, d in mods.items() if f != file and f not in out}
            supplied = {x.lower() for d in left.values()
                        for x in (*d["provides"], *(m["id"] for m in d["mods"]))}
            ids = {m["id"].lower() for m in mods[gone]["mods"]} | \
                  {x.lower() for x in mods[gone]["provides"]}
            for f, d in left.items():
                if any(r.lower() in ids and r.lower() not in supplied for r in d["requires"]):
                    out.append(f)
                    queue.append(f)
        return out

    def disable(self, file, reason, mods, cascade=True):
        name = title(file, mods[file])
        names = [file, *(self.needed_by(file, mods) if cascade else [])]
        for f in names:
            why = reason if f == file else f"needs {name}, which was removed"
            safefs.move(self.dir, f"{MODS}/{f}", f"{OFF}/{f}")
            self.report["reasons"][f] = why
            self.say(f"Removed {title(f, mods[f])}: {why}", step=True)
            mods.pop(f)

    def enable(self, file, name, why):
        safefs.move(self.dir, f"{OFF}/{file}", f"{MODS}/{file}")
        self.report["reasons"].pop(file, None)
        self.say(f"Put {name} back: {why}", step=True)

    # -- step 0: mods that were missing before

    def complete(self):
        """Get what else there is of the pack, and put back what was only off because of it."""
        spec, pack = self.rec["spec"], self.rec["spec"].get("modpack") or {}
        if self.key and "by_hand" not in spec and not pack.get("manifest_url") and (listed := self.listed()):
            # Installed before anybody kept track of this.
            elsewhere, spec["by_hand"] = curseforge.locked(list(listed.values()), self.key)
            mods = {**scan(self.dir, OFF), **scan(self.dir)}
            sums = {d.get("sha1") for d in mods.values()}
            for name, url, hashes in elsewhere:
                if name not in mods and hashes["sha1"] not in sums and self.put(url, name, hashes):
                    self.say(f"Added {name}: it belongs to the pack and was missing", step=True)
        while True:
            on, back = scan(self.dir), []
            have = BUILTIN | {x.lower() for d in on.values() for x in (*d["provides"], *(m["id"] for m in d["mods"]))}
            for f, d in scan(self.dir, OFF).items():
                if LACKED.search(self.report["reasons"].get(f, "")) and d["requires"] and f not in on \
                        and not {m["id"].lower() for m in d["mods"]} & have and all(r.lower() in have for r in d["requires"]):
                    back.append((f, d))
            for f, d in back:
                self.enable(f, title(f, d), "what it needs is here now")
            if not back:
                return

    def listed(self) -> dict:
        """{sha1: what CurseForge says about the file} for the files a CurseForge pack lists."""
        if self._listed is None:
            self._listed = {}
            try:
                with zipfile.ZipFile(self.client) as zf:
                    ids = [int(f["fileID"]) for f in json.loads(zf.read("manifest.json")).get("files", []) if f.get("required", True)]
                self._listed = {curseforge.sha1(f): f for f in curseforge.files(ids, self.key)}
            except (OSError, KeyError, TypeError, ValueError, AttributeError, zipfile.BadZipFile, presets.InstallError):
                pass            # not a CurseForge pack, or it can't be asked: only nice to have
        return self._listed

    # -- step 1

    def remove_client_only(self, among=None):
        """`among`: only these files, the rest was looked at before."""
        self.say("Looking for client-only mods")
        mods = scan(self.dir)
        if not mods:
            return
        self.known = lookup(mods)
        # Same mod twice: keep the newest. Loaders refuse to start otherwise.
        owners = {}
        for f, d in mods.items():
            if d["mods"]:
                owners.setdefault(d["mods"][0]["id"].lower(), []).append(f)
        for files in owners.values():
            files.sort(key=lambda f: (presets._vkey(mods[f]["mods"][0]["version"]), presets._vkey(f)))
            for f in files[:-1]:
                self.disable(f, f"a second copy ({files[-1]} is kept)", mods, cascade=False)
        flagged = {}
        for f, d in mods.items():
            if among is not None and f not in among:
                continue
            v = self.known.get(f)
            if d["client"]:
                flagged[f] = "client-only, according to the mod itself"
            elif v and v[1].get("server_side") == "unsupported":
                flagged[f] = "client-only, according to Modrinth"
            elif not v and d["mods"] and d["mods"][0]["id"].lower() in CLIENT_ONLY:
                flagged[f] = "a well-known client-only mod"
            elif d["loaders"] and self.loader not in d["loaders"] \
                    and not (self.loader == "neoforge" and "forge" in d["loaders"]) \
                    and not (self.loader == "forge" and self.mc == "1.20.1"):
                flagged[f] = f"made for {' / '.join(d['loaders'])}, not {self.loader}"
        # A flagged mod that a real server mod needs stays: libraries are
        # sometimes labelled client-only, and the test start will tell.
        for f in list(flagged):
            if f in mods and all(x in flagged for x in self.needed_by(f, mods)):
                self.disable(f, flagged[f], mods)
        if not self.report["steps"]:
            self.say("No client-only mods found", step=True)

    # -- step 2

    def start_once(self, scratch) -> tuple[bool, str]:
        """Start the server. Returns (is it up, everything it said)."""
        presets.set_properties(self.dir, {"server-port": self.backend.server_port(self.rec),
                                          "server-ip": ""})
        began = time.time()
        self.backend.launch(self.rec, ["--universe", SCRATCH] if scratch else [])
        bad_since = answered = done = idle = None
        stuck, looked = False, began
        while True:
            if self.cancelled():
                raise Stopped
            time.sleep(3)
            state = self.backend.states().get(self.rec["id"])
            if not state or not state["running"]:
                break
            said = "\n".join(self.backend.tail(self.rec, 3000))
            # Minecraft can answer pings before the world has loaded, which is
            # too early to call it a success.
            if done is None and DONE.search(said):
                # A mod may still freeze it right after that, so it has to answer something first.
                done = time.time()
                try:
                    self.backend.command(self.rec, "list")
                except (OSError, RuntimeError):
                    pass
            if done:
                after = said[m.end():] if (m := DONE.search(said)) else said
                if LISTED.search(after) or time.time() - done > FROZEN and not bad_since:
                    return True, ""
                said = after
            elif not self.ping(self.rec["host_port"]):
                answered = None
            elif not (answered := answered or time.time()) or time.time() - answered > 90:
                return True, ""
            if bad_since is None and FATAL.search(said):
                bad_since = time.time()
            if bad_since and time.time() - bad_since > HANG_SECONDS:
                break
            if time.time() - looked > 12:
                looked = time.time()
                cpu = (self.backend.stats([self.rec["id"]]).get(self.rec["id"]) or {}).get("cpu_pct")
                idle = (idle or looked) if cpu is not None and cpu < IDLE_CPU else None
            stuck = idle and time.time() - idle > IDLE_SECONDS or time.time() - began > START_TIMEOUT
            if stuck:
                self._say("It got stuck. Looking for what it waits for")
                self.backend.threads(self.rec)
                time.sleep(3)
                break
        text = "\n".join(self.backend.tail(self.rec, 6000))
        self.backend.kill(self.rec)
        if state and state.get("oom") or "java.lang.OutOfMemoryError" in text:
            raise presets.InstallError("The server ran out of memory while starting. Give it more "
                                       "RAM; removing mods is not the answer.")
        if stuck and (asleep := waiting(text)):
            return False, STUCK + asleep
        return False, self.crash_report(began) + "\n-- Console --\n" + text

    def crash_report(self, since) -> str:
        try:
            files = [e for e in safefs.listdir(self.dir, "crash-reports")
                     if e["mtime"] >= since - 5 and e["name"].endswith(".txt")]
        except safefs.FsError:
            return ""
        if not files:
            return ""
        newest = max(files, key=lambda e: e["mtime"])["name"]
        text = safefs.read_text(self.dir, f"crash-reports/{newest}", 4 << 20)
        return text.split("\n-- System Details --")[0]  # after this every mod is listed

    def repair(self, leave_running=True) -> bool:
        """Whether the server starts. Leaves it running then, if asked to."""
        settings = presets.parse_properties(safefs.read_text(self.dir, "server.properties"))
        level = settings.get("level-name") or "world"
        if settings.get("max-tick-time", "60000") == "60000":       # else somebody chose it
            presets.set_properties(self.dir, {"max-tick-time": TICK_MS})
            self.say("Gave slow mods more time: the server may be busy for 3 minutes at once before it counts as frozen", step=True)
        try:
            safefs.listdir(self.dir, level)
            scratch = True
        except safefs.FsError:
            scratch = False
        began = time.time()
        try:
            for n in range(1, MAX_STARTS + 1):
                self.say(f"Test start {n}" + (" (this can take several minutes)" if n == 1 else ""))
                up, text = self.start_once(scratch)
                if up:
                    if scratch or not leave_running:
                        self.backend.stop(self.rec)
                        self._drop(SCRATCH)
                        if leave_running:
                            self.backend.launch(self.rec)
                    self.finish(True, self._result(n))
                    return True
                # Half-made by a failed start of ours: nothing was here before.
                self._drop(SCRATCH if scratch else level)
                if time.time() - began > MAX_SECONDS:
                    self.finish(False, "Gave up after two hours. The steps so far are kept.")
                    return False
                if not self.fix(text):
                    self.finish(False, "The server still doesn't start, and the crash doesn't point to "
                                "a mod I can safely change. The console has the full error.")
                    return False
        finally:
            if scratch:
                self._drop(SCRATCH)
        self.finish(False, f"Still not starting after {MAX_STARTS} attempts.")
        return False

    def _drop(self, name):
        try:
            safefs.delete(self.dir, name)
        except (safefs.FsError, OSError):
            pass

    def _result(self, starts):
        off = sum(s.startswith("Removed") for s in self.report["steps"])
        new = sum(s.startswith("Added") for s in self.report["steps"])
        upd = sum(s.startswith("Updated") for s in self.report["steps"])
        if not off and not new and not upd:
            return "The pack starts, and no mod had to change."
        parts = [f"{off} {'mod' if off == 1 else 'mods'} removed"] if off else []
        parts += [f"{upd} updated"] if upd else []
        parts += [f"{new} added"] if new else []
        return f"The pack starts: {', '.join(parts)}, {starts} test " \
               f"{'start' if starts == 1 else 'starts'}."

    def fix(self, text) -> bool:
        """Change something in response to a failed start. False: no idea."""
        mods = scan(self.dir)
        ev = Evidence(text, mods)
        changed = False
        for file, need, wrong in ev.missing():
            if file in mods and self.supply(file, need, wrong, mods):
                changed = True
        for file, why in ev.unusable():
            if file in mods:
                self.disable(file, why, mods)
                changed = True
        if changed:
            return True
        for a, b in ev.conflicts():
            if a in mods and b in mods:
                if self.update(b, f"conflicts with {title(a, mods[a])}", mods) \
                        or self.update(a, f"conflicts with {title(b, mods[b])}", mods):
                    return True
                drop, keep = sorted((a, b), key=lambda f: len(self.needed_by(f, mods)))
                self.disable(drop, f"conflicts with {title(keep, mods[keep])}", mods)
                return True
        why = f"has data that Minecraft {self.mc} can't read"
        for file in ev.bad_data():
            if file in mods and len(self.needed_by(file, mods)) <= MAX_CASCADE:
                if self.update(file, why, mods):
                    mods = scan(self.dir)
                else:
                    self.disable(file, why, mods)
                changed = True
        if changed:
            return True
        named = ev.named()
        # Several client-only mods can be reported at once. For other errors
        # only the first counts: the rest are often knock-on failures.
        for file, why in [x for x in named if "game client" in x[1]]:
            if file in mods and len(self.needed_by(file, mods)) <= MAX_CASCADE:
                self.disable(file, why, mods)
                changed = True
        if changed:
            return True
        for file, why in named + ev.traced():
            if file in mods and len(self.needed_by(file, mods)) <= MAX_CASCADE:
                if "game client" in why or not self.update(file, why, mods):
                    self.disable(file, why, mods)
                return True
        if text.startswith(STUCK) and STUCK not in self.tried:
            self.tried.add(STUCK)
            self.say("It got stuck, and no mod is to blame for sure. Trying the same again", step=True)
            return True
        return False

    def update(self, file, why, mods) -> bool:
        """Swap a troublesome mod for its newest version, once per mod."""
        if self.known is None:
            self.known = lookup(mods)
        entry, d = self.known.get(file), mods[file]
        if not d["mods"] or ("update", d["mods"][0]["id"]) in self.tried:
            return False
        self.tried.add(("update", d["mods"][0]["id"]))
        name, mid = title(file, d), d["mods"][0]["id"]
        new = self.fetch(entry[1]["id"], mid, mods) if entry else None
        if not new and (mine := self.recognise(file, mods)):
            best = next(iter(curseforge.newest(mine["modId"], self.mc, self.loader, self.key)), None)
            if best and best["id"] > mine["id"] and best.get("downloadUrl"):
                new = self.put(best["downloadUrl"], best["fileName"], {"sha1": curseforge.sha1(best)}, mid, mods, best.get("fileLength"))
        if not new:
            return False
        safefs.move(self.dir, f"{MODS}/{file}", f"{OFF}/{file}")
        self.report["reasons"][file] = f"replaced by {new}: the old version {why}"
        self.say(f"Updated {name} to {new}: the old version {why}", step=True)
        return True

    # -- dependencies

    def supply(self, file, need, wrong, mods) -> bool:
        """Make ``need`` available for ``file``, or give up on ``file``."""
        name = title(file, mods[file])
        have = next((f for f, d in mods.items()
                     if any(m["id"].lower() == need.lower() for m in d["mods"])), None)
        if have and not wrong:
            return True     # an earlier step this round already brought it in
        if not wrong:
            for f, d in scan(self.dir, OFF).items():
                if any(m["id"].lower() == need.lower() for m in d["mods"]) \
                        and "client-only" in self.report["reasons"].get(f, "") and f not in self.tried:
                    self.tried.add(f)
                    self.enable(f, title(f, d), f"{name} needs it")
                    mods.update(scan(self.dir))
                    return True
        if need.lower() not in self.tried:
            self.tried.add(need.lower())
            if new := self.download(file, need, mods):
                if have:
                    safefs.move(self.dir, f"{MODS}/{have}", f"{OFF}/{have}")
                    self.report["reasons"][have] = f"replaced by {new}, the version {name} needs"
                self.say(f"Added {new}: {name} needs it", step=True)
                mods.clear()
                mods.update(scan(self.dir))
                return True
        shut = next((w for w in self.rec["spec"].get("by_hand") or [] if curseforge.alike(need, w["file"], w["name"])), None)
        self.disable(file, f"needs {shut['name']}, which has to be downloaded from CurseForge by hand" if shut else
                     f"needs {need}, which is " + ("installed in a different version" if wrong else "missing from the pack"), mods)
        return True

    def download(self, file, need, mods) -> str | None:
        """Fetch a missing mod: first what the mod's own page lists as required, then a
        project of that name. On CurseForge if there is a key for it, then on Modrinth."""
        if self.key and (new := self.from_curseforge(file, need, mods)):
            return new
        if self.known is None:
            self.known = lookup(mods)
        entry = self.known.get(file)
        projects = [d["project_id"] for d in (entry[0].get("dependencies") or [] if entry else [])
                    if d.get("dependency_type") == "required" and d.get("project_id")]
        if re.fullmatch(r"[\w-]{2,64}", need):
            projects += [need, need.replace("_", "-")]
        return next((n for p in dict.fromkeys(projects) if (n := self.fetch(p, need, mods))), None)

    def recognise(self, file, mods) -> dict | None:
        """What CurseForge says about an installed mod."""
        if not self.key or file not in mods:
            return None
        if file not in self._recognised:
            found = self.listed().get(mods[file].get("sha1"))
            if not found and mods[file]["size"] <= 40 << 20:          # the number takes long to work out
                fh, _ = safefs.open_read(self.dir, f"{MODS}/{file}")
                with fh:
                    number = fingerprint.murmur2(fh.read())
                got = curseforge.attempt(f"/fingerprints/{curseforge.MINECRAFT}", self.key, {"fingerprints": [number]}) or {}
                found = next((m["file"] for m in got.get("exactMatches") or []), None)
            self._recognised[file] = found
        return self._recognised[file]

    def from_curseforge(self, file, need, mods) -> str | None:
        mine = self.recognise(file, mods) or {}
        # Authors often list what their mod can't do without as optional.
        linked = [d["modId"] for kind in (3, 2) for d in mine.get("dependencies") or [] if d["relationType"] == kind]
        found = curseforge.projects(linked, self.key)
        found += [p for p in curseforge.search(need, self.key) if p["id"] not in linked and curseforge.alike(need, p["slug"], p["name"])]
        found.sort(key=lambda p: not curseforge.alike(need, p["slug"], p["name"]))
        tries = 0
        for p in found[:12]:
            newest = curseforge.newest(p["id"], self.mc, self.loader, self.key)
            named = [f for f in newest if curseforge.alike(need, f["fileName"])]
            for f in {f["id"]: f for f in (*newest[:1], *named[:1])}.values():
                if not f.get("downloadUrl"):
                    if curseforge.alike(need, p["slug"], p["name"], f["fileName"]):
                        listed = self.rec["spec"].setdefault("by_hand", [])
                        if not any(curseforge.alike(need, w["file"], w["name"]) for w in listed):
                            listed.append(curseforge.by_hand(f, p))
                    continue
                if tries == MAX_TRIES:
                    return None
                tries += 1
                if new := self.put(f["downloadUrl"], f["fileName"], {"sha1": curseforge.sha1(f)}, need, mods, f.get("fileLength")):
                    return new
        return None

    def fetch(self, project, need, mods) -> str | None:
        """Put the newest fitting version of a Modrinth project into mods/, if
        it really contains the mod id ``need``. Returns its file name."""
        q = urllib.parse.urlencode({"loaders": json.dumps([self.loader]),
                                    "game_versions": json.dumps([self.mc])})
        versions = _ask(f"/project/{urllib.parse.quote(project, safe='')}/version?{q}")
        if not versions:
            return None
        f = next((x for x in versions[0]["files"] if x["primary"]), versions[0]["files"][0])
        return self.put(f["url"], f["filename"], f["hashes"], need, mods, f["size"])

    def put(self, url, name, hashes, need=None, mods=(), size=0) -> str | None:
        """Download a mod into mods/, if it really contains the mod id `need`."""
        name = Path(name).name
        if name in mods or not re.fullmatch(r"[^/\\\0]{1,200}\.jar", name) or (size or 0) > MAX_MOD:
            return None
        with tempfile.TemporaryDirectory() as tmp:
            # Not straight into the server's folder: its owner controls that.
            path = Path(tmp, "mod.jar")
            try:
                presets._download(presets._pack_url(url), path, hashes, self.key)
                d = _describe(path)
            except (presets.InstallError, zipfile.BadZipFile, OSError):
                return None
            if need and need.lower() not in {m["id"].lower() for m in d["mods"]} | {x.lower() for x in d["provides"]}:
                return None
            with open(path, "rb") as fh:
                safefs.write(self.dir, f"{MODS}/{name}", fh, path.stat().st_size)
            return name
