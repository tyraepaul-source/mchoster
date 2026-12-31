"""Backups, exports, and going back to a backup.

A backup is a .zip of the whole server: worlds, settings, plugins, mods, and the software
and modpack it runs (whole.py). It is kept in one of two places:

* in the server's own ``backups`` folder, where it counts as the server's disk use;
* "outside": in ``.backups`` next to the servers, only until the site has fetched it.

Making one never stops the game. Minecraft writes its world out and then leaves the
files alone (see agent.freeze), and each file is read in one go. Which backups are
made and how many are kept is the site's business; this module makes room, refuses to
fill the disk, and never removes a backup a person made by hand.

Going back unpacks the backup to one side first. Only then is the server stopped and
the old files traded for the new ones, by renaming, so it is quick and can be undone
even after a power cut.
"""
import hashlib
import json
import os
import re
import shutil
import threading
import time
import zipfile
from calendar import timegm
from pathlib import Path

import config as cfg
import mirror
import safefs
import whole
from safefs import FsError

FOLDER = "backups"
NAME = re.compile(r"(auto|manual)_(\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d)\.zip")     # time in UTC
OTHER_BACKUPS = {FOLDER, "simplebackups", "ftbbackups", "ftbbackups2"}        # made by mods
# At the top of a server's folder: says nothing about the server, or is its software. These stay as they
# are when a backup is put back, except for the software if the backup has it.
LEFT_OUT = OTHER_BACKUPS | {
    "logs", "crash-reports", "libraries", "versions", "cache", "server.jar", "fabric-server-launch.jar",
    "eula.txt", "bedrock_server", "definitions", "premium_cache"}
NOT_KEPT = LEFT_OUT - whole.SOFTWARE
NOT_EXPORTED = OTHER_BACKUPS | {"logs", "crash-reports"}
# A running server rewrites these even if nobody plays.
NOISE = re.compile(r"(^|/)(level\.dat(_old)?|usercache\.json|raids(_end)?\.dat|random_sequences\.dat"
                   r"|scoreboard\.dat|world_clocks\.dat|stopwatches\.dat|LOG(\.old)?)$")
PACKED = (".jar", ".zip", ".gz", ".png", ".ogg", ".jpg", ".xz", ".zst", ".mrpack", ".mcpack")
WHOLE = 64 << 20
SPARE = 5 * 1024 ** 3            # always left free on the machine
EXPORT_TTL = 24 * 3600
GB = 1024 ** 3


class Cancelled(Exception):
    pass


def outside(sid) -> Path:
    return cfg.data_root() / ".backups" / sid


def _restoring(sid) -> Path:
    return cfg.data_root() / ".restore" / sid


def discard(sid):
    for folder in (outside(sid), _restoring(sid)):
        shutil.rmtree(folder, ignore_errors=True)


def tidy(known):
    """Leftovers of deleted servers, exports nobody needs any more, and backups the
    site never came to get."""
    for parent in (".backups", ".restore"):
        for folder in (cfg.data_root() / parent).glob("*"):
            if folder.name not in known:
                shutil.rmtree(folder, ignore_errors=True)
    for f in (cfg.data_root() / ".backups").glob("*/*"):
        if time.time() - f.stat().st_mtime > EXPORT_TTL:
            f.unlink(missing_ok=True)


def new_name(kind) -> str:
    return f"{kind}_{time.strftime('%Y-%m-%d_%H-%M-%S', time.gmtime())}.zip"


def made_at(name) -> int:
    return timegm(time.strptime(NAME.fullmatch(name)[2], "%Y-%m-%d_%H-%M-%S"))


def on_server(rec) -> list[dict]:
    """The backups in the server's own folder, newest first."""
    try:
        entries = safefs.listdir(rec["datadir"], FOLDER)
    except FsError:
        return []
    return sorted(({"name": e["name"], "size": e["size"], "at": made_at(e["name"]),
                    "kind": e["name"].split("_")[0]} for e in entries
                   if not e["dir"] and NAME.fullmatch(e["name"])), key=lambda e: e["name"][-23:], reverse=True)


def remove(rec, name, out=False):
    if not NAME.fullmatch(name):
        raise FsError("no such backup", 404)
    if out:
        (outside(rec["id"]) / name).unlink(missing_ok=True)
    else:
        safefs.delete(rec["datadir"], f"{FOLDER}/{name}")


def open_backup(rec, name, out=False):
    if not NAME.fullmatch(name):
        raise FsError("no such backup", 404)
    return safefs.open_read(outside(rec["id"]) if out else rec["datadir"], name if out else f"{FOLDER}/{name}")


def drop_oldest_automatic(rec, at_least=0) -> bool:
    """Whether there was one to remove, while keeping `at_least` backups."""
    have = on_server(rec)
    autos = [b for b in have if b["kind"] == "auto"]
    if not autos or len(have) <= at_least:
        return False
    remove(rec, autos[-1]["name"])
    return True


# ------------------------------------------------------------------- making one

def contents(base, leave) -> dict:
    found = mirror.listing(base)
    keep = lambda path: path.split("/")[0] not in leave
    return {"files": {p: m for p, m in found["files"].items() if keep(p)},
            "dirs": [d for d in found["dirs"] if keep(d)]}


def everything(base) -> dict:
    """For a backup. The cache holds downloads that end up in versions, where there is such a folder."""
    return contents(base, NOT_KEPT | ({"cache"} if os.path.isdir(Path(base, "versions")) else set()))


def mark(found) -> str:
    """The same for two moments between which no file worth a backup has changed. On a
    running server that is never so, because animals walk around: see agent.touch."""
    lines = sorted(f"{p}\0{size}\0{at}" for p, (size, at) in found["files"].items() if not NOISE.search(p))
    return hashlib.sha256("\n".join(lines).encode("utf-8", "surrogateescape")).hexdigest()[:32]


def machine_room() -> int:
    return shutil.disk_usage(cfg.data_root()).free - SPARE


def server_room(rec) -> int:
    """How much a backup in the server's own folder may take. Something always stays
    free, because a server that uses more than its disk is stopped."""
    allowed = int(rec["spec"]["disk_gb"]) * GB
    return min(allowed - safefs.usage_bytes(rec["datadir"]) - min(GB, allowed // 10), machine_room())


def _size(n) -> str:
    return f"{n / GB:.1f} GB" if n >= GB // 10 else f"{max(1, round(n / (1 << 20)))} MB"


def write_zip(base, found, fh, limit, lengths, progress, cancelled, called=lambda path: path, first=(), keep=None) -> int:
    """`lengths`: how much of a file counts, for files that may still be growing.
    `called`: the name a file gets in the .zip. `first`: (name, text) of files to begin with.
    `keep`: a whole.Keep, which adds what else is needed."""
    total, done = sum(size for size, _ in found["files"].values()) or 1, 0
    with zipfile.ZipFile(fh, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
        for name, text in first:
            zf.writestr(name, text)
        for d in found["dirs"]:
            zf.writestr(zipfile.ZipInfo(called(d) + "/", (1980, 1, 1, 0, 0, 0)), b"")
        for path in sorted(found["files"]):
            try:
                path.encode()
                info = _entry(called(path), found["files"][path][1])
                known = hashlib.sha256() if keep and keep.software and whole.is_software(path) else None
                for part in _read(base, path, lengths.get(path)):
                    if isinstance(part, int):          # comes first: the size
                        info.file_size = part
                        out = zf.open(info, "w", force_zip64=part >= 1 << 31)
                        continue
                    if cancelled():
                        out.close()
                        raise Cancelled
                    out.write(part)
                    if known:
                        known.update(part)
                    done += len(part)
                    progress(min(99, 100 * done // total))
                    if fh.tell() > limit:
                        out.close()
                        raise FsError(f"it takes more than the {_size(limit)} that can be used for it")
                out.close()
                if known:
                    keep.sums[path] = known.hexdigest()
            except FsError as exc:
                if exc.status != 404:                  # deleted meanwhile
                    raise
            except UnicodeEncodeError:
                continue                               # a name no .zip can hold
        if keep:
            keep.finish(zf)
            if fh.tell() > limit:
                raise FsError(f"it takes more than the {_size(limit)} that can be used for it")
    fh.flush()
    os.fsync(fh.fileno())
    return fh.tell()


def _entry(path, at):
    when = time.localtime(at / 1e6)[:6]
    info = zipfile.ZipInfo(path, when if 1980 <= when[0] <= 2107 else (1980, 1, 1, 0, 0, 0))
    info.external_attr = (0o755 if path == "bedrock_server" else 0o644) << 16
    if path.lower().endswith(PACKED):
        info.compress_type = zipfile.ZIP_STORED
    else:
        info.compress_type, info._compresslevel = zipfile.ZIP_DEFLATED, 1
    return info


def _read(base, path, length=None):
    """The size, then the data. Files of a usual size are read whole, and again if
    they were written to at that moment."""
    for attempt in range(6):
        fh, size = safefs.open_read(base, path)
        with fh:
            before = os.fstat(fh.fileno())
            size = size if length is None else min(size, length)
            if size > WHOLE:
                yield size
                left = size
                while left:
                    chunk = fh.read(min(safefs.CHUNK, left)) or bytes(min(safefs.CHUNK, left))
                    yield chunk
                    left -= len(chunk)
                return
            data = fh.read(size)
            after = os.fstat(fh.fileno())
            still = (before.st_mtime_ns, before.st_size) == (after.st_mtime_ns, after.st_size)
        if len(data) == size and (still or length is not None or attempt == 5):
            yield size
            yield data
            return
        time.sleep(0.1)
    raise FsError(f"{path} kept changing")


def require_place(rec, keep):
    if 0 <= keep <= sum(b["kind"] == "manual" for b in on_server(rec)):
        raise FsError(f"{'both places hold' if keep == 2 else f'all {keep} places hold' if keep > 1 else 'the only place holds'}"
                      " a backup made by hand, and those are never replaced. Delete one first", 409)


def make(rec, found, kind, server, out, keep, ratio, lengths, progress, cancelled) -> dict:
    """Write one backup to the server's folder, outside of it, or both. The one in the server's folder
    does without the software if there is no room for it, rather than take the place of older ones."""
    base, name, extra = rec["datadir"], new_name(kind), whole.Keep(rec).extra()
    weigh = lambda what: sum(size for size, _ in what["files"].values()) + extra
    needs = lambda what: int(weigh(what) * min(1, ratio * 1.1)) + (1 << 20)
    small, size = None, 0
    if server:
        require_place(rec, keep)
        if server_room(rec) < needs(found):
            small = whole.without_software(found)
            while server_room(rec) < needs(small) and drop_oldest_automatic(rec, at_least=2):
                pass
            if (room := server_room(rec)) < needs(small):
                raise FsError(f"there isn't enough disk space for it on this server. It needs about {_size(needs(small))}, "
                              f"and {_size(max(0, room))} can be used", 413)
    if out:                                  # first, and copied from there, so nobody can change it in between
        folder = outside(rec["id"])
        folder.mkdir(parents=True, exist_ok=True)
        if (room := machine_room()) < needs(found):
            raise FsError("the hoster's disk is too full for it", 413)
        with safefs.create(folder, name) as fh:
            size = write_zip(base, found, fh, room, lengths, progress, cancelled, keep=whole.Keep(rec))
        if server and not small and server_room(rec) < size:
            small = whole.without_software(found)
    if server:
        try:
            with safefs.create(base, f"{FOLDER}/{name}") as fh:
                if out and not small:
                    with open(outside(rec["id"]) / name, "rb") as src:
                        shutil.copyfileobj(src, fh, 1 << 20)
                else:
                    wrote = write_zip(base, small or found, fh, server_room(rec), lengths, progress, cancelled,
                                      keep=whole.Keep(rec, software=not small))
                    size = size or wrote
        except BaseException:
            if out:
                (outside(rec["id"]) / name).unlink(missing_ok=True)
            raise
    return {"name": name, "size": size, "raw": weigh(found if out or not small else small)}


def prune(rec, keep):
    while keep >= 0 and len(on_server(rec)) > keep and drop_oldest_automatic(rec, at_least=1):
        pass


def export(rec, found, lengths, progress, cancelled, name="export.zip", **more) -> int:
    folder = outside(rec["id"])
    folder.mkdir(parents=True, exist_ok=True)
    room = machine_room()
    if room < sum(size for size, _ in found["files"].values()):
        raise FsError("the hoster's disk is too full for it", 413)
    with safefs.create(folder, name) as fh:
        return write_zip(rec["datadir"], found, fh, room, lengths, progress, cancelled, **more)


def exported(rec, name="export.zip") -> dict | None:
    try:
        st = (outside(rec["id"]) / name).stat()
        return {"size": st.st_size, "at": int(st.st_mtime)}
    except OSError:
        return None


# ------------------------------------------------------------------ going back

def unpack(rec, name, out, progress, cancelled) -> dict | None:
    """Unpack a backup to one side. A backup in the server's folder may have been
    changed by its owner or a plugin, so its contents are not trusted. Returns what it says
    about itself (whole.read), or None for one from before 0.26."""
    fh, _ = open_backup(rec, name, out)
    work = _restoring(rec["id"])
    shutil.rmtree(work, ignore_errors=True)
    (work / "new").mkdir(parents=True)
    try:
        with fh, zipfile.ZipFile(fh) as zf:
            about = whole.read(zf, trusted=out)
            if about and not (out or about["signed"] and about["server"] == rec["id"]):
                about = None
            software = about["software"] if about else {}
            entries = [i for i in zf.infolist() if (parts := safefs.split(i.filename)) and parts[0] != whole.FOLDER
                       and (parts[0] not in LEFT_OUT or "/".join(parts) in software)]
            total = sum(i.file_size for i in entries)
            if not entries:
                raise FsError("this backup is empty")
            replaced = NOT_KEPT if software else LEFT_OUT
            stays = safefs.usage_bytes(rec["datadir"]) - sum(
                size for size, _ in contents(rec["datadir"], replaced)["files"].values())
            if total + max(0, stays) > int(rec["spec"]["disk_gb"]) * GB:
                raise FsError(f"it takes {_size(total)}, more than fits on this server next to its backups", 413)
            if total > machine_room():
                raise FsError("the hoster's disk is too full to unpack it", 413)
            done = 0
            for info in entries:
                if cancelled():
                    raise Cancelled
                if info.is_dir():
                    safefs.mkdir(work / "new", info.filename)
                    continue
                with zf.open(info) as src:             # compares the checksum at the end
                    if known := software.get("/".join(safefs.split(info.filename))):
                        src = whole.Checked(src, known)
                    safefs.write(work / "new", info.filename, src, info.file_size)
                    if src.read(1):
                        raise FsError("it is damaged")
                    if known:
                        src.check()
                done += info.file_size
                progress(min(99, 100 * done // (total or 1)))
            if about:
                whole.client(zf, work / "client.zip")
            return about
    except (zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError, RuntimeError, EOFError) as exc:
        shutil.rmtree(work, ignore_errors=True)
        raise FsError("the backup is damaged, so nothing was changed") from exc
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise


def swap(rec, software=False):
    """Trade the server's files for the unpacked ones. The server is not running."""
    work, base = _restoring(rec["id"]), Path(rec["datadir"])
    leave = NOT_KEPT if software else LEFT_OUT
    (work / "old").mkdir(exist_ok=True)
    (work / "swapping").write_text(json.dumps(sorted(os.listdir(work / "new"))))
    try:
        for name in os.listdir(base):
            if name not in leave and not name.startswith(".mchoster-"):
                os.rename(base / name, work / "old" / name)
        for name in os.listdir(work / "new"):
            os.rename(work / "new" / name, base / name)
    except OSError as exc:
        swap_back(rec)
        raise FsError(f"the files could not be replaced, so nothing was changed ({exc.strerror})") from exc
    (work / "swapping").unlink()


def swapped(rec):
    shutil.rmtree(_restoring(rec["id"]), ignore_errors=True)


def swap_back(rec):
    """Undo a swap that was cut short."""
    work, base = _restoring(rec["id"]), Path(rec["datadir"])
    if not (work / "swapping").exists():
        shutil.rmtree(work, ignore_errors=True)
        return False
    waiting = set(os.listdir(work / "new"))
    for name in json.loads((work / "swapping").read_text()):
        if name not in waiting and os.path.lexists(base / name):       # had already moved in
            os.rename(base / name, work / "new" / name)
    for name in os.listdir(work / "old"):
        os.rename(work / "old" / name, base / name)
    shutil.rmtree(work, ignore_errors=True)
    return True


class Job(threading.Thread):
    """Something slow about one server's files. One at a time per server; the game
    keeps running and can be stopped meanwhile."""

    def __init__(self, rec, kind, text, fn):
        super().__init__(daemon=True)
        self.rec, self.kind, self.text, self.fn = rec, kind, text, fn
        self.pct, self.stop, self.began = 0, threading.Event(), int(time.time())

    def public(self) -> dict:
        return {"kind": self.kind, "text": self.text, "pct": self.pct}

    def progress(self, pct):
        self.pct = pct

    def run(self):
        try:                          # the game goes first (on Linux this is per thread)
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
        except OSError:
            pass
        self.fn(self)
