"""What a backup needs besides the server's own files to be that exact server again.

Next to the worlds, settings, plugins and mods, a backup holds the server's software, and in
the folder .mchoster-backup:

* about.json: what runs and how it is started, which modpack it is, which files came with
  the pack, and a checksum of each file of the software;
* client.zip: the modpack itself, as it was installed, if its author's file is of that kind;
* signature: tells this hoster that about.json is its own.

So nothing has to be downloaded to go back, even if a mod loader or modpack is no longer offered.

A backup in the server's folder may have been changed by its owner or a plugin. The software in it
is only used if the signature and the checksums are right. Backups the site kept come from
the site, which nobody but it can write to, and may be from another hoster.
"""
import hashlib
import hmac
import io
import json
import re
import shutil
import zipfile

import config as cfg
import packs
import presets
import safefs
from safefs import FsError

FOLDER = ".mchoster-backup"
# At the top of a server's folder: what is installed, not made by playing.
SOFTWARE = {"libraries", "versions", "cache", "server.jar", "fabric-server-launch.jar", "bedrock_server", "definitions"}
TEXT = re.compile(r"[\w.+\-]{1,64}")
LAUNCH = re.compile(r"@libraries/(?!.*\.\./)[\w.+/\-]{1,300}\.txt|[\w.+\-]{1,200}\.jar")
FLAG = re.compile(r"-XX:[+-]?\w+(=\w+)?|-Dmax\.bg\.threads=1")
PACK = {"source": 20, "project": 100, "version": 100, "name": 300, "version_name": 300, "url": 2000, "manifest_url": 2000, "mods_from": 20}
MOST = 64 << 20


def is_software(path: str) -> bool:
    top, _, rest = path.partition("/")
    return top in SOFTWARE or not rest and top.lower().endswith(".jar")


def _sign(data: bytes) -> str:
    return hmac.new((cfg.token_hash() or "").encode(), b"backup\0" + data, hashlib.sha256).hexdigest()


class Keep:
    """Goes along with writing one .zip."""

    def __init__(self, rec, software=True):
        self.rec, self.software, self.sums = rec, software, {}
        self.client = packs.client_file(rec)

    def extra(self) -> int:
        """Bytes that come on top of the server's files."""
        try:
            return self.client.stat().st_size
        except OSError:
            return 0

    def finish(self, zf):
        rec = self.rec
        if self.extra():
            zf.write(self.client, f"{FOLDER}/client.zip", zipfile.ZIP_STORED)
        try:
            came = json.loads((packs._current(rec) / "files.json").read_text())
        except (OSError, ValueError):
            came = None
        data = json.dumps({"format": 1, "server": rec["id"], "spec": packs.version_of(rec), "pack_at": (rec.get("packs") or [{"at": 0}])[-1]["at"],
                           "pack_files": came, "parked": rec.get("parked") or [], "software": self.sums}).encode()
        zf.writestr(f"{FOLDER}/about.json", data)
        zf.writestr(f"{FOLDER}/signature", _sign(data))


def without_software(found: dict) -> dict:
    return {"files": {p: m for p, m in found["files"].items() if not is_software(p)},
            "dirs": [d for d in found["dirs"] if d.split("/")[0] not in SOFTWARE]}


# ------------------------------------------------------------------ reading it

def _spec(raw) -> dict:
    """The part of a server's record that says what runs. Raises ValueError and the like for anything odd."""
    out = {"preset": raw["preset"], "java": int(raw.get("java") or 0), "autofix": bool(raw.get("autofix")), "modpack": None}
    for key in ("version", "loader", "loader_version"):
        out[key] = raw.get(key) or ""
        if out[key] and not TEXT.fullmatch(out[key]):
            raise ValueError(key)
    if out["preset"] not in presets.PRESETS or out["loader"] not in ("", *presets.LOADERS) \
            or out["preset"] == "modpack" and not out["loader"] or out["java"] not in (0, *presets.JAVA_VERSIONS):
        raise ValueError("preset")
    out["launch"], out["flags"] = list(raw.get("launch") or []), [f for f in raw.get("flags") or [] if FLAG.fullmatch(f)]
    *first, last = out["launch"] or [""]
    if out["launch"] and (not LAUNCH.fullmatch(last) or first != ([] if last.startswith("@") else ["-jar"])) \
            or not out["launch"] and out["preset"] != "bedrock":
        raise ValueError("launch")
    if pack := raw.get("modpack"):
        out["modpack"] = {k: str(pack[k])[:n] for k, n in PACK.items() if pack.get(k)}
        if isinstance(pack.get("hashes"), dict):
            out["modpack"]["hashes"] = {str(k)[:20]: str(v)[:200] for k, v in list(pack["hashes"].items())[:5]}
    if out["preset"] == "modpack" and not out["modpack"]:
        raise ValueError("modpack")
    return out


def _came(raw) -> dict | None:
    if not raw:
        return None
    return {"mods": {str(f): {"sha1": d.get("sha1"), "ids": [str(i) for i in d["ids"]]} for f, d in raw["mods"].items()},
            "other": {str(p): str(s) for p, s in raw["other"].items()}}


def read(zf, root="", trusted=False) -> dict | None:
    """What a .zip says about its server, or None if it doesn't. `software` is empty unless it may be used."""
    try:
        info = zf.getinfo(f"{root}{FOLDER}/about.json")
        if info.file_size > MOST:
            return None
        data = zf.read(info)
        raw = json.loads(data)
        out = {"spec": _spec(raw["spec"]), "at": int(raw["pack_at"]), "came": _came(raw["pack_files"]), "parked": [str(p) for p in raw["parked"]],
               "software": {str(p): str(s) for p, s in raw["software"].items() if is_software(p)}, "server": raw["server"]}
        try:
            out["signed"] = hmac.compare_digest(zf.read(f"{root}{FOLDER}/signature"), _sign(data).encode()) and bool(cfg.token_hash())
        except KeyError:
            out["signed"] = False
    except (KeyError, ValueError, TypeError, AttributeError):
        return None
    start = (out["spec"]["launch"] or ["bedrock_server"])[-1].lstrip("@")
    if not (trusted or out["signed"]) or start not in out["software"] \
            or not {root + p for p in out["software"]} <= set(zf.namelist()):
        out["software"] = {}
    return out


class Checked(io.RawIOBase):
    """Reads a file of the software, and refuses it at the end if it isn't the one that was put in."""

    def __init__(self, src, expected):
        self.src, self.expected, self.sum = src, expected, hashlib.sha256()

    def read(self, n=-1):
        data = self.src.read(n)
        self.sum.update(data)
        return data

    def check(self):
        if self.sum.hexdigest() != self.expected:
            raise FsError("its server software was changed or is damaged")


def client(zf, to, root="") -> bool:
    """Take the modpack out, if it is there and is one."""
    try:
        with zf.open(f"{root}{FOLDER}/client.zip") as src, open(to, "wb") as out:
            shutil.copyfileobj(src, out, 1 << 20)
    except KeyError:
        return False
    if presets.is_client_pack(to):
        return True
    to.unlink()
    return False


# -------------------------------------------------------------- being it again

def adopt(rec, about, client_zip):
    """Make the server's record say what the backup's did. Its files are there already."""
    at = about["at"]
    before = [p for p in rec.get("packs") or [] if p["at"] < at]
    rec["packs"] = [*before, {"at": at, **about["spec"]}] if at else None
    if not rec["packs"]:
        rec.pop("packs")
    packs.go_back(rec["spec"], about["spec"])
    rec["parked"] = about["parked"]
    folder = packs._current(rec)
    shutil.rmtree(folder, ignore_errors=True)            # may be about another pack
    if about["came"]:
        packs.remember(rec, about["came"])
    if client_zip.exists():
        folder.mkdir(parents=True, exist_ok=True)
        shutil.move(client_zip, folder / "client.zip")
    packs.forget_old(rec)
