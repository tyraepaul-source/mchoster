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
import secrets
import tempfile
import time
import tomllib
import urllib.parse
import zipfile
from collections import Counter
from pathlib import Path

import curseforge
import fingerprint
import presets
import safefs

MODS, OFF = "mods", "mods-disabled"
MAX_STARTS = 25
MAX_SECONDS = 2 * 3600
SEARCH_SECONDS = 4 * 3600   # on top of that, for finding out by trying which mod it is
START_TIMEOUT = 25 * 60     # big packs take many minutes the first time
IDLE_SECONDS = 150          # a start that uses no CPU for this long waits for something that never comes
IDLE_CPU = 20               # percent of one thread: being asked for its status costs a little
SLOW_SECONDS = 240          # from then on, look every minute which mod the others wait for
SAMPLE_SECONDS = 60
SAMPLES = 5                 # one look proves nothing: it has to be the same mod nearly every time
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
LACKED = re.compile(r"^needs .*(?:missing from the pack|which was removed|from CurseForge by hand|known to break packs)$")
BROKEN = "on the site's list of mods that break packs"


# Off only while the others are tried without it.
TRYING = "set aside for a moment, to find out which mod breaks the pack"


ANSWERS: dict[str, dict] = {}      # server id: what somebody answered. Holds a key, so it's never written down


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


def plain(name) -> str:
    """For comparing names: spaces, capitals and signs don't matter."""
    return "".join(c for c in str(name).casefold() if c.isalnum())


def note_broken(rec, body):
    """The site sends its list of mods that break packs along with whatever may start the fixer."""
    if isinstance(body.get("broken"), list):
        rec["broken"] = [str(x)[:200] for x in body["broken"][:1000]]


def switched(rec, file, on):
    """Somebody switched a mod on or off. One from the list that they want stays from then on."""
    reasons = rec.setdefault("packfix", {}).setdefault("reasons", {})
    d = scan(rec["datadir"], MODS if on else OFF).get(file)
    names = {plain(title(file, d)), *(plain(m["id"]) for m in d["mods"])} if d else set()
    if on and names & {plain(n) for n in rec.get("broken") or ()}:
        rec["wanted"] = sorted({*rec.get("wanted", ()), *names})
    elif not on and rec.get("wanted"):
        rec["wanted"] = sorted(set(rec["wanted"]) - names)
    if on:
        reasons.pop(file, None)
    else:
        reasons[file] = "switched off by hand"


def put_back_tried(rec):
    """Mods that were set aside during a search go back in, whatever ended it."""
    reasons, folder = (rec.get("packfix") or {}).get("reasons", {}), Path(rec["datadir"])
    for f in [f for f, why in reasons.items() if why == TRYING]:
        try:
            safefs.move(folder, f"{OFF}/{f}", f"{MODS}/{f}")
        except (safefs.FsError, OSError):
            pass                       # someone was first
        reasons.pop(f)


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
SLOW = "-- Slow --\n"         # followed by the file of the mod that holds up the rest
ONE_THREAD = "-Dmax.bg.threads=1"     # Minecraft's own setting for what works in the background
FREEZES = "makes the server freeze while it starts"
_DUMP = re.compile(r"^(?:[\d-]+ [\d:]+\n)?[^\n]*Full thread dump.*?^JNI global refs[^\n]*\n?(?:\s*Heap\n(?: [^\n]*(?:\n|\Z))*)?", re.M | re.S)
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

    def tangled(self) -> bool:
        """Minecraft's own fault: mods bring buildings in an old format, and it converts those
        while it makes the world. Two threads doing that can wait for each other forever, or
        one ends with an error. Whether it happens is chance, and any mod can be in the picture."""
        if not self.text.startswith(STUCK):
            return False
        return ("StructureTemplateManager" in self.text and "datafixers.types.Type.rewrite" in self.text
                or "Exception generating new chunk" in self.text and
                re.search(r"Requested chunk unavailable|Recursive update", self.text) is not None)

    # -- suspects, strongest evidence first

    def named(self) -> list[tuple[str, str]]:
        """Mods the loader itself blames."""
        if self.text.startswith(SLOW):
            return [(self.text.splitlines()[1], "it is so slow that the server takes forever to start")]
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
                if not f and (n := re.search(r"\(([\w.-]+)@[^/()]*/", line)):
                    f = self.file_of(n[1])          # Java names the mod itself
                if f:
                    out.append((f, why))
        return _unique(out)

    def holding(self) -> str | None:
        """The mod that keeps the others waiting: its code has a lock that at least
        two more of the threads that start the server want."""
        for lock, n in Counter(re.findall(r"- waiting to lock <(0x\w+)>", self.text)).most_common():
            if n < 2:
                break
            for block in self.text.split("\n\n"):
                inside, has, outside = block.partition(f"- locked <{lock}>")
                if not has:
                    continue
                frames = [x for x in [inside.rstrip().splitlines()[-1], *outside.splitlines()] if x.lstrip().startswith("at ")]
                if found := self._first(frames):
                    return found
        return None

    def busy(self) -> str | None:
        """The mod whose own code is what's running, if there is just one."""
        at_work = {self._first([x for x in b.splitlines() if x.lstrip().startswith("at ")])
                   for b in self.text.split("\n\n") if "java.lang.Thread.State: RUNNABLE" in b}
        return at_work.pop() if len(at_work) == 1 else None

    def _first(self, frames) -> str | None:
        """The mod that the first line belongs to, not counting what it uses of Java itself."""
        first = next((x for x in frames if not re.search(r"at (?:java|javax|jdk|sun)\.", x)), "")
        found = Evidence.traced(_Lines(self, first))
        return found[0][0] if found else None


class _Lines(Evidence):
    """The same mods, for a few lines of the text."""
    def __init__(self, whole, text):
        self.__dict__.update(whole.__dict__)
        self.text = text


def _unique(rows):
    return list({f: (f, why) for f, why in reversed(rows)}.values())[::-1]


def waiting(text) -> str:
    """From what Java wrote about its threads, the ones that start the server. Others,
    like those that watch a mod's settings files, always wait."""
    blocks = re.split(r"\n\s*\n", text.rpartition("Full thread dump")[2])
    names = ('"Server thread"', '"main"', '"Worker-', '"modloading-worker')
    return "\n\n".join(b.strip("\n") for n in names for b in blocks if b.lstrip("\n").startswith(n))


def uncaught(text) -> str:
    """Errors that ended one of Minecraft's threads. What waits for that thread then waits forever."""
    return "\n".join(re.findall(r"Caught exception in thread [^\n]*\n((?:[\w.$]+(?:Exception|Error)[^\n]*\n)(?:(?:\s+(?:at |\.\.\. )|Caused by: )[^\n]*\n?)*)", text))


def _why(text) -> str:
    if text.startswith(STUCK):
        return FREEZES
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
        self.good, self.found = None, []        # mods known to start together, and the ones a search removed
        self.searching, self.chance = 0, False  # seconds spent on that, and on waiting for answers
        self.denied, self.adding = set(), None  # what somebody said no to; what a download is for, see put
        if rec.pop("resumed", None):            # the hoster restarted while this waited for an answer
            self.report["steps"] = old.get("steps", [])
            self.denied = {tuple(k) if isinstance(k, list) else k for k in old.get("denied", [])}
        put_back_tried(rec)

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

    # -- asking first

    def agreed(self, text, why, items) -> set:
        """Which of these changes to make: {key: (name, reason)}. All of them, unless this server is
        set to ask. Then it waits, however long it takes, and doesn't ask the same thing twice."""
        if not self.rec["spec"].get("ask"):
            return set(items)
        items = {k: v for k, v in items.items() if k not in self.denied}
        if not items:
            return set()
        qid, began = secrets.token_hex(6), time.time()
        keys = {f"{i}": k for i, k in enumerate(items)}
        self.rec["question"] = {"id": qid, "text": text, "why": why, "items": [
            {"key": i, "name": items[k][0], "why": items[k][1]} for i, k in keys.items()]}
        self._say(f"Waiting for an answer: {text}")
        self.save()
        try:
            while True:
                if self.cancelled():
                    raise Stopped
                if not self.rec["spec"].get("ask"):       # switched over meanwhile
                    yes = set(items)
                    break
                answer = ANSWERS.pop(self.rec["id"], {})
                if answer.get("id") == qid:
                    self.key = answer.get("key") or self.key
                    yes = {keys[i] for i in answer.get("accept", ()) if i in keys}
                    break
                time.sleep(0.5)
        finally:
            self.rec.pop("question", None)
            self.searching += time.time() - began
            self.save()
        for k in set(items) - yes:
            self.denied.add(k)
            self.report["denied"] = sorted(self.denied, key=str)
            self.say(f"Skipped, as you wanted: {text}" + (f" ({items[k][0]})" if len(items) > 1 else ""), step=True)
        return yes

    def one(self, key, text, why) -> bool:
        return bool(self.agreed(text, why, {key: (text, why)}))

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

    def disable(self, file, reason, mods, cascade=True, sure=False, own=None) -> bool:
        """`sure`: somebody agreed to it already. `own`: {file: reason} of those that would go anyway.
        False: they didn't want it."""
        name = title(file, mods[file])
        names = [file, *(self.needed_by(file, mods) if cascade else [])]
        also = ", ".join(title(f, mods[f]) for f in names[1:])
        if not sure and not self.one(("off", file), f"Remove {name}", reason[:1].upper() + reason[1:] + "." + (f" These need it and go too: {also}." if also else "")):
            return False
        for f in names:
            why = reason if f == file else (own or {}).get(f) or f"needs {name}, which was removed"
            safefs.move(self.dir, f"{MODS}/{f}", f"{OFF}/{f}")
            self.report["reasons"][f] = why
            self.say(f"Removed {title(f, mods[f])}: {why}", step=True)
            mods.pop(f)
        return True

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
            lost = {("add", name): (name, url, hashes) for name, url, hashes in elsewhere if name not in mods and hashes["sha1"] not in sums}
            yes = self.agreed("Add mods that belong to the pack and are missing", "Modrinth has exactly the same files.",
                              {k: (name, "") for k, (name, *_) in lost.items()})
            for name, url, hashes in [lost[k] for k in lost if k in yes]:
                if self.put(url, name, hashes):
                    self.say(f"Added {name}: it belongs to the pack and was missing", step=True)
        while True:
            on, back = scan(self.dir), []
            have = BUILTIN | {x.lower() for d in on.values() for x in (*d["provides"], *(m["id"] for m in d["mods"]))}
            for f, d in scan(self.dir, OFF).items():
                if LACKED.search(self.report["reasons"].get(f, "")) and d["requires"] and f not in on \
                        and not {m["id"].lower() for m in d["mods"]} & have and all(r.lower() in have for r in d["requires"]):
                    back.append((f, d))
            yes = self.agreed("Put back mods that were waiting for another one", "What they need is here now.",
                              {("on", f): (title(f, d), "") for f, d in back})
            back = [(f, d) for f, d in back if ("on", f) in yes]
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

    # -- mods the site's admins know to be broken

    def has_world(self) -> bool:
        settings = presets.parse_properties(safefs.read_text(self.dir, "server.properties"))
        try:
            safefs.listdir(self.dir, settings.get("level-name") or "world")
            return True
        except safefs.FsError:
            return False

    def is_broken(self, *names) -> bool:
        names = {plain(n) for n in names}
        return bool(names & {plain(n) for n in self.rec.get("broken") or ()}) and not names & set(self.rec.get("wanted") or ())

    def broken(self) -> dict:
        return {f: d for f, d in scan(self.dir).items() if self.is_broken(title(f, d), *(m["id"] for m in d["mods"]))}

    def remove_broken(self) -> bool:
        """Take out what is on the list, with the mods that need it."""
        found = self.broken()
        if not found:
            return False
        mods = scan(self.dir)
        items = {}
        for f, d in found.items():
            also = ", ".join(title(x, mods[x]) for x in self.needed_by(f, mods))
            items[("off", f)] = (title(f, d), f"These need it and go too: {also}." if also else "")
        yes = self.agreed("Remove mods that are known to break packs", "An admin of this site put them on a list.", items)
        for f, d in found.items():
            if ("off", f) not in yes:
                self.rec["wanted"] = sorted({*self.rec.get("wanted", ()), plain(title(f, d)), *(plain(m["id"]) for m in d["mods"])})
            elif f in mods:
                self.disable(f, BROKEN, mods, sure=True)
        self.save()
        return bool(yes)

    def check_list(self):
        """Before the first test start. In a world that exists, taking out a mod takes its blocks
        with it, so there they only go if the pack doesn't start, see repair."""
        if not self.has_world():
            self.remove_broken()
        elif found := self.broken():
            names = ", ".join(title(f, d) for f, d in found.items())
            self.say(f"Known to break packs: {names}. Left in for now, because this world may have things from "
                     f"{'it' if len(found) == 1 else 'them'}", step=True)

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
        twice = {}
        for files in owners.values():
            files.sort(key=lambda f: (presets._vkey(mods[f]["mods"][0]["version"]), presets._vkey(f)))
            for f in files[:-1]:
                twice[f] = f"a second copy ({files[-1]} is kept)"
        yes = self.agreed("Remove second copies of the same mod", "The server doesn't start with two versions of one mod.",
                          {("off", f): (f, why) for f, why in twice.items()})
        for f in [f for f in twice if ("off", f) in yes]:
            self.disable(f, twice[f], mods, cascade=False, sure=True)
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
        flagged = {f: why for f, why in flagged.items() if f in mods and all(x in flagged for x in self.needed_by(f, mods))}
        yes = self.agreed("Remove mods that a server has no use for", "They only do something on the player's side.",
                          {("off", f): (title(f, mods[f]), why) for f, why in flagged.items()})
        for f in flagged:
            if ("off", f) in yes and f in mods:
                self.disable(f, flagged[f], mods, sure=True, own=flagged)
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
        stuck, looked, mods, seen = False, began, None, []
        sampled = began + SLOW_SECONDS - SAMPLE_SECONDS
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
            if done is None and not idle and not bad_since and time.time() - sampled > SAMPLE_SECONDS:
                sampled = time.time()
                self.backend.threads(self.rec)
                time.sleep(2)
                mods = mods or scan(self.dir)
                now = Evidence(waiting("\n".join(self.backend.tail(self.rec, 3000))), mods)
                seen.append(now.holding() or now.busy())
                often, n = Counter(seen[-SAMPLES:]).most_common(1)[0]
                if often and n >= SAMPLES - 1:
                    self.backend.kill(self.rec)
                    return False, f"{SLOW}{often}\n"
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
        if stuck and not idle and time.time() - began > START_TIMEOUT:
            # Busy all the time. Who happens to be at work right now has nothing to do with it.
            return False, STUCK
        if stuck and (asleep := waiting(text)):
            return False, STUCK + asleep + "\n\n" + uncaught(_DUMP.sub("", text))
        return False, self.crash_report(began) + "\n-- Console --\n" + _DUMP.sub("", text)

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
            if self.one("tick", "Give slow mods more time", "Minecraft ends itself after being busy for 1 minute. Big packs often need up to 3 right after they start."):
                presets.set_properties(self.dir, {"max-tick-time": TICK_MS})
                self.say("Gave slow mods more time: the server may be busy for 3 minutes at once before it counts as frozen", step=True)
        if FREEZES in self.report["reasons"].values():       # blamed by a version that didn't know better, perhaps
            self.one_thread()
        scratch = self.has_world()
        began = time.time()
        try:
            for n in range(1, MAX_STARTS + 1):
                self.say(f"Test start {n}" + (" (this can take several minutes)" if n == 1 else ""))
                up, text = self.start_once(scratch)
                if up:
                    if len(self.found) > 1:
                        self.backend.kill(self.rec)
                        self._drop(SCRATCH if scratch else level)
                        self.spare()
                        if not scratch and leave_running:
                            self.backend.launch(self.rec)
                    if scratch or not leave_running:
                        self.backend.stop(self.rec)
                        self._drop(SCRATCH)
                        if leave_running:
                            self.backend.launch(self.rec)
                    self.finish(True, self._result(n))
                    return True
                # Half-made by a failed start of ours: nothing was here before.
                self._drop(SCRATCH if scratch else level)
                if time.time() - began - self.searching > MAX_SECONDS:
                    self.finish(False, "Gave up after two hours. The steps so far are kept.")
                    return False
                if self.remove_broken():
                    continue
                if not self.fix(text):
                    if (found := self.search()) is True:
                        continue
                    if found:
                        self.finish(False, found)
                        return False
                    if text == STUCK:
                        self.finish(False, f"The server is still busy starting after {START_TIMEOUT // 60} minutes, and no single "
                                    "mod is to blame for that. More CPU threads may help, or fewer mods.")
                        return False
                    self.finish(False, "The server still doesn't start, and what could be tried was skipped. Press Fix pack again "
                                "after you changed something yourself. The console has the full error." if self.denied else
                                "The server still doesn't start, and the crash doesn't point to "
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
            if file in mods and self.disable(file, why, mods):
                changed = True
        if changed:
            return True
        if ev.tangled() and self.one_thread():
            return True
        for a, b in ev.conflicts():
            if a in mods and b in mods:
                if self.update(b, f"conflicts with {title(a, mods[a])}", mods) \
                        or self.update(a, f"conflicts with {title(b, mods[b])}", mods):
                    return True
                drop, keep = sorted((a, b), key=lambda f: len(self.needed_by(f, mods)))
                if self.disable(drop, f"conflicts with {title(keep, mods[keep])}", mods) \
                        or self.disable(keep, f"conflicts with {title(drop, mods[drop])}", mods):
                    return True
        why = f"has data that Minecraft {self.mc} can't read"
        for file in ev.bad_data():
            if file in mods and len(self.needed_by(file, mods)) <= MAX_CASCADE:
                if self.update(file, why, mods):
                    mods, changed = scan(self.dir), True
                elif self.disable(file, why, mods):
                    changed = True
        if changed:
            return True
        named = ev.named()
        # Several client-only mods can be reported at once. For other errors
        # only the first counts: the rest are often knock-on failures.
        for file, why in [x for x in named if "game client" in x[1]]:
            if file in mods and len(self.needed_by(file, mods)) <= MAX_CASCADE and self.disable(file, why, mods):
                changed = True
        if changed:
            return True
        refused = 0
        for file, why in named + ev.traced():
            if file in mods and len(self.needed_by(file, mods)) <= MAX_CASCADE:
                if "game client" not in why and self.update(file, why, mods) or self.disable(file, why, mods):
                    return True
                refused += 1
                if refused == 3:            # further down are only mods that happened to be near
                    break
        if not refused and text.startswith(STUCK) and STUCK not in self.tried:
            self.tried.add(STUCK)
            self.say("It got stuck, and no mod is to blame for sure. Trying the same again", step=True)
            return True
        return False

    # -- when nothing points to a mod: try with fewer of them

    def in_order(self, mods) -> list[list[str]]:
        """The mods, each after the ones it needs, so that the first so many always work on
        their own. Mods that need each other stay together. Those known to be fine come first."""
        by = {x.lower(): f for f, d in mods.items() for x in (*d["provides"], *(m["id"] for m in d["mods"]))}
        needs = {f: {by[r.lower()] for r in d["requires"] if r.lower() in by} - {f} for f, d in mods.items()}
        reach = {}
        for f in mods:
            seen, queue = set(), [f]
            while queue:
                for g in needs[queue.pop()] - seen:
                    seen.add(g)
                    queue.append(g)
            reach[f] = seen
        out, placed = [], set()
        for f in sorted(mods, key=lambda f: (f not in (self.good or ()), len(reach[f]), f)):
            # What it needs reaches less than it does, so that goes first.
            for g in sorted({f, *reach[f]} - placed, key=lambda g: (len(reach[g]), g)):
                if g not in placed:
                    unit = sorted({g} | {h for h in reach[g] if g in reach[h]})
                    placed.update(unit)
                    out.append(unit)
        return out

    def only(self, units) -> bool:
        """Whether the server starts with just these mods."""
        want, reasons = {f for u in units for f in u}, self.report["reasons"]
        for f in [f for f, why in reasons.items() if why == TRYING and f in want]:
            safefs.move(self.dir, f"{OFF}/{f}", f"{MODS}/{f}")
            reasons.pop(f)
        for f in [f for f in scan(self.dir) if f not in want]:
            reasons[f] = TRYING                 # written down first: this may be interrupted
            self.save()
            safefs.move(self.dir, f"{MODS}/{f}", f"{OFF}/{f}")
        try:
            for _ in range(2):
                up, text = self.start_once(True)
                self._drop(SCRATCH)
                if up or not (Evidence(text, {}).tangled() and self.one_thread(back=False)):
                    break
            return up
        finally:
            self.backend.kill(self.rec)
            self._drop(SCRATCH)

    def search(self):
        """Find one mod that keeps the server from starting, by halves: if it starts with the first
        half, the mod is in the other one. True: removed it. Text: why there is no use going on."""
        mods = scan(self.dir)
        if not mods or not self.one("search", "Find out by trying which mod it is", "The error doesn't point to one mod. This starts the server "
                                    "with half of the mods, then with half of what is left, and so on. It can take a few hours."):
            return None
        began = time.time()
        units, left = self.in_order(mods), lambda: SEARCH_SECONDS - self.searching - (time.time() - began)
        try:
            if self.good is None:
                self.say("Nothing points to one mod, so finding out by trying: first without any mods", step=True)
                if not self.only([]):
                    return "The server doesn't start without any mods either, so they are not the problem. The console has the full error."
                self.good = set()
            low, high = next((i for i, u in enumerate(units) if not self.good.issuperset(u)), len(units) - 1), len(units)
            while high - low > 1:
                if left() < 0:
                    return "Trying which mod it is took too long, so all of them are back. The steps before that are kept."
                middle = (low + high) // 2
                self.say(f"Trying {sum(map(len, units[:middle]))} of the {len(mods)} mods, "
                         f"{(high - low - 1).bit_length()} more {'try' if high - low == 2 else 'tries'} to go")
                if self.only(units[:middle]):
                    low, self.good = middle, {f for u in units[:middle] for f in u}
                else:
                    high = middle
            unit = units[low]
            names = " and ".join(title(f, mods[f]) for f in unit)
            self.say(f"It looks like {names}. Making sure")
            if self.only(units[:high]):
                if self.chance:
                    return f"The server starts at one time and not at another with the same mods. {names} may have to do with it."
                self.chance = True
                self.say(f"With {names} it did start this time, so it is a matter of chance. Trying the whole pack again", step=True)
                return True
        finally:
            put_back_tried(self.rec)
            self.searching += time.time() - began
            self.save()
        why = "found by trying: the pack starts up to this mod, and not with it"
        for f in unit:
            mods = scan(self.dir)
            if f in mods and not self.update(f, why, mods):
                if not self.disable(f, why, mods):
                    return f"The server doesn't start with {title(f, mods[f])}, and you wanted to keep that."
                self.found.append(f)
        return True

    def spare(self):
        """Several mods were removed by trying. Maybe one of them did no harm by itself."""
        for f in self.found[:-1]:
            off = scan(self.dir, OFF)
            if f not in off:
                continue
            why, name = self.report["reasons"].get(f), title(f, off[f])
            self.say(f"Trying whether {name} can stay after all")
            self.enable(f, name, "to see if it works without the others that were removed")
            self.complete()
            up = False
            try:
                up = self.only([[g] for g in scan(self.dir)])
            finally:
                if not up:
                    self.disable(f, why, scan(self.dir), sure=True)

    def one_thread(self, back=True) -> bool:
        """Keep Minecraft from waiting for itself while it makes the world, see tangled()."""
        spec = self.rec["spec"]
        if ONE_THREAD in spec.get("flags", []):
            return False
        why = "With several, Minecraft can lock up on buildings from older versions, which this pack has. Exploring new land gets a bit slower."
        if back and not self.one("thread", "Let one thread make new parts of the world", why):
            return False
        spec["flags"] = [*spec.get("flags", []), ONE_THREAD]
        self.say("New parts of the world are now made by one thread: with several, Minecraft can lock up on "
                 "buildings from older versions, which this pack has", step=True)
        if not back:
            return True
        # Those that were blamed for that get another chance.
        on = scan(self.dir)
        have = {m["id"].lower() for d in on.values() for m in d["mods"]}
        for f, d in scan(self.dir, OFF).items():
            if self.report["reasons"].get(f) == FREEZES and not self.is_broken(title(f, d), *(m["id"] for m in d["mods"])) and f not in on and not {m["id"].lower() for m in d["mods"]} & have:
                self.enable(f, title(f, d), "it may not have been to blame")
        self.complete()
        return True

    def update(self, file, why, mods) -> bool:
        """Swap a troublesome mod for its newest version, once per mod."""
        if self.known is None:
            self.known = lookup(mods)
        entry, d = self.known.get(file), mods[file]
        if not d["mods"] or ("update", d["mods"][0]["id"]) in self.tried:
            return False
        self.tried.add(("update", d["mods"][0]["id"]))
        name, mid = title(file, d), d["mods"][0]["id"]
        self.adding = ("update", file), lambda new: (f"Replace {name} with {new}", f"About the old version: {why}.")
        new = self.fetch(entry[1]["id"], mid, mods) if entry else None
        if not new and (mine := self.recognise(file, mods)):
            best = next(iter(curseforge.newest(mine["modId"], self.mc, self.loader, self.key)), None)
            if best and best["id"] > mine["id"] and best.get("downloadUrl"):
                new = self.put(best["downloadUrl"], best["fileName"], {"sha1": curseforge.sha1(best)}, mid, mods, best.get("fileLength"))
        self.adding = None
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
                    if not self.one(("on", f), f"Put {title(f, d)} back", f"{name} needs it."):
                        continue
                    self.enable(f, title(f, d), f"{name} needs it")
                    mods.update(scan(self.dir))
                    return True
        if not have and (self.is_broken(need) or any(need.lower() in {m["id"].lower() for m in d["mods"]} and self.report["reasons"].get(f) == BROKEN
                                                     for f, d in scan(self.dir, OFF).items())):
            return self.disable(file, f"needs {need}, which is known to break packs", mods)
        if need.lower() not in self.tried:
            self.tried.add(need.lower())
            self.adding = ("add", need.lower()), lambda new: (f"Install {new}", f"{name} needs {need}, which is "
                                                              + ("there in a version that doesn't fit." if have else "missing."))
            new = self.download(file, need, mods)
            self.adding = None
            if new:
                if have:
                    safefs.move(self.dir, f"{MODS}/{have}", f"{OFF}/{have}")
                    self.report["reasons"][have] = f"replaced by {new}, the version {name} needs"
                self.say(f"Added {new}: {name} needs it", step=True)
                mods.clear()
                mods.update(scan(self.dir))
                return True
        shut = next((w for w in self.rec["spec"].get("by_hand") or [] if curseforge.alike(need, w["file"], w["name"])), None)
        return self.disable(file, f"needs {shut['name']}, which has to be downloaded from CurseForge by hand" if shut else
                     f"needs {need}, which is " + ("installed in a different version" if wrong else "missing from the pack"), mods)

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
            if self.adding and not self.one(self.adding[0], *self.adding[1](name)):
                return None
            with open(path, "rb") as fh:
                safefs.write(self.dir, f"{MODS}/{name}", fh, path.stat().st_size)
            return name
