"""Moving a server between Paper and Folia, with its world, settings and plugins.

Folia is Paper with the world split into regions that run on several threads. Both read
the same files, so a move only trades server.jar. What can go wrong is known ahead:

* Minecraft can't open a world in an older version, and Folia is often a version behind.
* Folia refuses plugins that don't say they support it. They are switched off, and back
  on when the server returns to Paper.
"""
import re

import paper
import presets
import safefs

NAMES = {"paper": "Paper", "folia": "Folia"}


def other(rec) -> str | None:
    return {"paper": "folia", "folia": "paper"}.get(rec["spec"]["preset"])


def newer(versions, than) -> list[str]:
    """The ones this world can go to, closest first."""
    return sorted((v for v in versions if presets._vkey(v) >= presets._vkey(than)), key=presets._vkey)


def level(datadir) -> str:
    return presets.parse_properties(safefs.read_text(datadir, "server.properties")).get("level-name") or "world"


def packs(datadir) -> list[str]:
    """Data packs somebody added."""
    try:
        return [e["name"] for e in safefs.listdir(datadir, f"{level(datadir)}/datapacks") if e["name"] != "bukkit"
                and (e["dir"] or e["name"].endswith(".zip"))]
    except safefs.FsError:
        return []


def options(rec) -> dict:
    """Where this server could go, or why it can't, and what would stop working."""
    to, now = other(rec), rec["spec"]["version"]
    out = {"to": to, "from": rec["spec"]["preset"], "version": now, "versions": [], "problem": None, "plugins": [],
           "fine": [], "packs": [], "back": len(rec.get("parked") or []), "last": rec.get("move")}
    if not to:
        return {**out, "problem": "Only Paper and Folia servers can be moved to each other."}
    if rec.get("standby"):
        return {**out, "problem": "This is a live copy of another server."}
    if not rec.get("installed") or rec["status"] == "eula":
        return {**out, "problem": "The server has to be installed first."}
    try:
        known = presets.list_versions(to)
    except (presets.InstallError, OSError, ValueError, KeyError):
        return {**out, "problem": f"{NAMES[to]}'s versions can't be looked up right now. Try again in a moment."}
    out["versions"] = newer(known, now)
    if not out["versions"]:
        newest = max(known, key=presets._vkey, default="")
        return {**out, "problem": f"{NAMES[to]} doesn't support Minecraft {now} yet, only up to {newest}. A world can't go "
                                  f"back to an older version, so this has to wait until {NAMES[to]} catches up."}
    if to == "folia":
        on = [p for p in paper.listing(rec["datadir"]) if p["enabled"] and not p["broken"]]
        out["plugins"] = [p["name"] for p in on if not p["folia"]]
        out["fine"] = [p["name"] for p in on if p["folia"]]
        out["packs"] = packs(rec["datadir"])
    return out


def trade(rec, to, version, jar):
    """Put the new server.jar in place. The server is stopped."""
    spec, base = rec["spec"], rec["datadir"]
    new = {"preset": to, "version": version, **presets.papermc_spec(version)}
    with open(jar, "rb") as fh:
        safefs.write(base, "server.jar", fh, jar.stat().st_size)
    spec.update(new)
    if to == "folia":
        parked = []
        for p in paper.listing(base):
            if p["enabled"] and not p["folia"] and not p["broken"]:
                paper.switch(base, p["file"], False)
                parked.append(p["file"])
        rec["parked"] = parked
    else:
        for p in paper.listing(base):
            if not p["enabled"] and p["file"] in (rec.get("parked") or []) \
                    and not safefs.exists(base, f"{paper.ON}/{p['file']}"):
                paper.switch(base, p["file"], True)
        rec["parked"] = []


# ------------------------------------------------------------- Folia's threads
# Left alone, Folia uses one thread for the world on anything below ten, which is what
# Paper does. The rest of the server's threads are for the network, chunks and cleaning up.

THREADS = "region-threads"
_FILE = "config/paper-global.yml"
_BLOCK = re.compile(r"^(threaded-regions:[ \t]*\r?\n(?:[ \t]+.*\r?\n)*?[ \t]+threads:[ \t]*)(-?\d+)(?=[ \t\r]*$)", re.M)


def _threads(datadir) -> str | None:
    m = _BLOCK.search(safefs.read_text(datadir, _FILE))
    return m[2] if m else None


def _usual(rec) -> str:
    return str(max(1, int(rec["spec"]["vcpus"]) // 2))


def threads(rec) -> str:
    """"0": mchoster decides."""
    found = _threads(rec["datadir"])
    return "0" if found in (None, "-1", "0", rec.get("region_auto")) else found


def set_threads(rec, value: str):
    base = rec["datadir"]
    if value == "0":
        value = rec["region_auto"] = _usual(rec)
    text = safefs.read_text(base, _FILE)
    if _BLOCK.search(text):
        text = _BLOCK.sub(lambda m: m[1] + value, text, count=1)
    elif re.search(r"^threaded-regions:", text, re.M):
        text = re.sub(r"^threaded-regions:.*$", f"threaded-regions:\n  threads: {value}", text, count=1, flags=re.M)
    else:
        text = text + ("" if not text or text.endswith("\n") else "\n") + f"threaded-regions:\n  threads: {value}\n"
    safefs.write_text(base, _FILE, text)


def before_start(rec):
    if threads(rec) == "0" and _threads(rec["datadir"]) != _usual(rec):
        set_threads(rec, "0")
