"""Servers that are brought along as a .zip.

The site has looked into the .zip and says where in it the server is (`root`) and, if it
is only a world, where that goes (`into`). It sends the file in pieces, which are put together in
.incoming next to the servers, so a restart on either side only repeats one piece.

What belongs to the server is unpacked: worlds, settings, plugins, mods, players. The software
is not. It is downloaded fresh afterwards, so nothing in the .zip gets to run that
its owner couldn't also upload as a plugin. The exception is a backup made by mchoster (whole.py) that the site says
can be trusted (`exact`): that server comes back as it was, without downloading anything.
"""
import os
import shutil
import time
import zipfile
from pathlib import Path

import backup
import config as cfg
import safefs
import whole
from safefs import FsError

PIECE = 1 << 28
SOFTWARE = backup.LEFT_OUT | {"bedrock_server.exe", "bedrock_server_symbols.debug", "installer.log"}


def file(sid) -> Path:
    return cfg.data_root() / ".incoming" / f"{sid}.zip"


def client(sid) -> Path:
    """The modpack that was in the .zip."""
    return cfg.data_root() / ".incoming" / f"{sid}.pack"


def discard(sid):
    file(sid).unlink(missing_ok=True)
    client(sid).unlink(missing_ok=True)


def tidy(known):
    for path in (cfg.data_root() / ".incoming").glob("*"):
        if path.stem not in known:
            path.unlink(missing_ok=True)


def read(raw) -> dict:
    """What the site says about a .zip, checked."""
    out = {"size": int(raw["size"]), "got": 0, "ready": False, "exact": bool(raw.get("exact"))}
    if out["size"] < 1:
        raise ValueError
    for key in ("root", "into", "level"):
        out[key] = str(raw.get(key) or "")[:1000]
    for key in ("root", "into"):
        if out[key] and (not safefs.split(out[key]) or not out[key].endswith("/")):
            raise ValueError
    return out


def waiting(rec) -> bool:
    return bool(rec.get("incoming")) and not rec["incoming"]["ready"]


def got(rec) -> int:
    """How much has arrived, in finished pieces."""
    return rec["incoming"]["got"] if rec.get("incoming") else 0


def receive(rec, at: int, reader, length: int, commit) -> int:
    """Write a piece where it belongs. It counts once it is complete, so one that was cut short,
    or comes twice, does no harm. Returns how much is here, also in answer to a wrong `at`."""
    incoming = rec["incoming"]
    if at != incoming["got"] or at + length > incoming["size"]:
        while length > 0 and (chunk := reader.read(min(safefs.CHUNK, length))):      # or the answer gets lost
            length -= len(chunk)
        return incoming["got"]
    if length > backup.machine_room():
        raise FsError("the hoster's disk is too full for this file", 413)
    path = file(rec["id"])
    path.parent.mkdir(mode=0o700, exist_ok=True)
    with open(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), "r+b") as fh:
        fh.seek(at)
        left = length
        while left:
            chunk = reader.read(min(safefs.CHUNK, left))
            if not chunk:
                raise FsError("the piece was cut short")
            fh.write(chunk)
            left -= len(chunk)
        fh.flush()
        os.fsync(fh.fileno())
    if incoming["got"] == at:
        incoming["got"] = at + length
        commit()
    return incoming["got"]


def same(spec, about) -> bool:
    """Whether the server is to run what the one in the .zip did."""
    then = about["spec"]
    if spec["preset"] == "bedrock" or then["preset"] == "bedrock":
        return spec["preset"] == then["preset"]
    return (spec["preset"], spec["version"]) == (then["loader"] or then["preset"], then["version"]) \
        and (spec.get("loader_version") or then["loader_version"]) == then["loader_version"]


def wanted(name: str, incoming: dict, software=()) -> str | None:
    """Where a file of the .zip goes, or None if it stays behind."""
    if "/" not in name:
        name = name.replace("\\", "/")               # some Windows programs write them that way
    if not name.startswith(incoming["root"]):
        return None
    rel = name[len(incoming["root"]):]
    if not rel:
        return None
    if incoming["into"]:
        return incoming["into"] + rel
    top, _, rest = rel.partition("/")
    if rel in software:
        return rel
    if top in SOFTWARE or top.startswith(".") or top == "__MACOSX" or not rest and top.lower().endswith((".jar", ".exe")):
        return None
    return rel


def unpack(rec, progress) -> dict | None:
    """Returns what the .zip says about its server (whole.read), if this is to be the same."""
    incoming, base = rec["incoming"], rec["datadir"]
    if not file(rec["id"]).exists():
        raise FsError("the uploaded file is gone. Delete this server and import it again")
    Path(base).mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(file(rec["id"])) as zf:
            about = whole.read(zf, incoming["root"], trusted=True) if not incoming["into"] else None
            if about and not same(rec["spec"], about):
                about = None
            if about and not incoming.get("exact"):
                about["software"] = {}
            software = about["software"] if about else {}
            entries = [(info, to) for info in zf.infolist() if (to := wanted(info.filename, incoming, software))]
            total = sum(info.file_size for info, _ in entries)
            if not entries:
                raise FsError("there is no server in this file")
            if total > int(rec["spec"]["disk_gb"]) * 1024 ** 3:
                raise FsError(f"unpacked, it takes {total / 1024 ** 3:.1f} GB, and this server has {rec['spec']['disk_gb']} GB", 413)
            if total > backup.machine_room():
                raise FsError("the hoster's disk is too full to unpack it", 413)
            done, told = 0, 0.0
            for info, to in entries:
                try:
                    if info.is_dir() or to.endswith("/"):
                        safefs.mkdir(base, to)
                        continue
                    with zf.open(info) as src:           # compares the checksum at the end
                        if known := software.get(to):
                            src = whole.Checked(src, known)
                        safefs.write(base, to, src, info.file_size)
                        if src.read(1):
                            raise FsError("the .zip is damaged")
                        if known:
                            src.check()
                except FsError as exc:
                    raise FsError(f"{info.filename[-200:]}: {exc}", exc.status) from exc
                done += info.file_size
                if time.time() - told > 1:
                    told = time.time()
                    progress(min(99, 100 * done // (total or 1)))
            if about:
                whole.client(zf, client(rec["id"]), incoming["root"])
            return about
    except RuntimeError as exc:
        raise FsError("the .zip has a password" if "encrypted" in str(exc) else "the .zip can't be read") from exc
    except (zipfile.BadZipFile, zipfile.LargeZipFile, EOFError, ValueError, OSError) as exc:
        if isinstance(exc, OSError) and exc.errno == 28:
            raise FsError("the hoster's disk is full", 413) from exc
        shutil.rmtree(base, ignore_errors=True)
        raise FsError("the .zip is damaged or of a kind that can't be read") from exc
