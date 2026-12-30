"""Unpacking a .zip that is among a server's files.

It goes next to the .zip: either into one folder, or everything right there. Nothing appears
halfway: it is unpacked to one side and moved in once all of it is right. What is in the way
is only replaced if somebody asked for that, and is put back if anything goes wrong.
"""
import json
import shutil
import zipfile
from pathlib import Path

import backup
import config as cfg
import safefs
from safefs import FsError

ENDINGS = (".zip", ".mcworld")
MAX_FILES, MAX_INDEX = 400_000, 96 << 20
JUNK = {"__MACOSX", ".DS_Store", "Thumbs.db", "desktop.ini"}


def work(sid) -> Path:
    return cfg.data_root() / ".unzip" / sid


def _open(base, path):
    if not path.lower().endswith(ENDINGS):
        raise FsError("this isn't a .zip")
    fh = safefs.open_read(base, path)[0]
    try:
        end = zipfile._EndRecData(fh)                    # before a list of millions of files is read
        if not end:
            raise FsError("this isn't a .zip, or it is damaged")
        if end[zipfile._ECD_ENTRIES_TOTAL] > MAX_FILES or end[zipfile._ECD_SIZE] > MAX_INDEX:
            raise FsError("there are too many files in this .zip", 413)
        return fh, zipfile.ZipFile(fh)
    except BaseException as exc:
        fh.close()
        if isinstance(exc, (zipfile.BadZipFile, NotImplementedError, ValueError, OSError, EOFError)):
            raise FsError("this .zip is damaged") from exc
        raise


def _entries(zf) -> list[tuple]:
    """(entry, parts of its path). Refuses the whole .zip if one leads out of it."""
    out = []
    for info in zf.infolist():
        name = info.filename if "/" in info.filename else info.filename.replace("\\", "/")
        if name.startswith("/"):
            raise FsError("this .zip has paths in it that lead somewhere else")
        parts = safefs.split(name)                       # some Windows programs write \ instead
        if any(len(p.encode("utf-8", "surrogateescape")) > 255 or p.startswith(".mchoster-") for p in parts):
            raise FsError("a name in this .zip can't be used")
        if parts and not JUNK & set(parts):
            out.append((info, parts, info.is_dir() or name.endswith("/")))
    if not any(not folder for _, _, folder in out):
        raise FsError("there are no files in this .zip")
    return out


def _wrapped(entries) -> int:
    """1 if everything is in a single folder, which then isn't part of what gets unpacked."""
    return int(len({parts[0] for _, parts, _ in entries}) == 1 and all(len(p) > 1 or folder for _, p, folder in entries))


def look(base, path, level) -> dict:
    """What unpacking would do, for the question that is asked before. `level`: the folder of the server's world."""
    fh, zf = _open(base, path)
    with fh, zf:
        entries = _entries(zf)
    skip, parent = _wrapped(entries), "/".join(safefs.split(path)[:-1])
    inside = {parts[skip] for _, parts, _ in entries if len(parts) > skip}
    there = {e["name"] for e in safefs.listdir(base, parent)}
    world = "level.dat" in inside
    name = entries[0][1][0] if skip else safefs.split(path)[-1].rpartition(".")[0].strip() or "unzipped"
    loose = any(len(parts) == skip + 1 and not folder for _, parts, folder in entries)
    return {"files": sum(not folder for _, _, folder in entries), "size": sum(i.file_size for i, _, _ in entries),
            # Several folders and nothing else, such as a world and its nether, belong side by side.
            "folder": level if world and not parent else name, "here": not skip and not loose,
            "world": world and not parent, "level": level, "inside": sorted(inside)[:5], "clash": sorted(inside & there)[:200]}


def unpack(rec, path, folder, replace, allowed, progress, cancelled, swap):
    """`folder`: the name of the folder it goes into, or "" for right there. `allowed(target)` raises for
    what may not be changed. `swap(fn, replacing)` runs fn while the server can't be started."""
    base, side = rec["datadir"], work(rec["id"])
    parent = "".join(f"{p}/" for p in safefs.split(path)[:-1])
    if folder and (len(safefs.split(folder)) != 1 or "/" in folder or len(folder.encode()) > 255 or folder.startswith(".mchoster-")):
        raise FsError("that name can't be used")
    fh, zf = _open(base, path)
    with fh, zf:
        entries = _entries(zf)
        skip = _wrapped(entries)
        entries = [(i, ([folder] if folder else []) + parts[skip:], d) for i, parts, d in entries if len(parts) > skip]
        targets = sorted({parts[0] for _, parts, _ in entries})
        for name in targets:
            allowed(parent + name)
        taken = [name for name in targets if safefs.exists(base, parent + name)]
        if taken and not replace:
            raise FsError(f"there is already something called {taken[0]} there", 409)
        total, left = sum(i.file_size for i, _, _ in entries), int(rec["spec"]["disk_gb"]) * backup.GB - safefs.usage_bytes(base)
        if taken:
            goes = tuple(parent + name for name in taken)
            left += sum(size for p, (size, _) in backup.contents(base, ())["files"].items()
                        if p in goes or p.startswith(tuple(f"{g}/" for g in goes)))
        if total > left:
            raise FsError(f"unpacked, it takes {backup._size(total)}, and this server has {backup._size(max(0, left))} of disk left for it", 413)
        if total > backup.machine_room():
            raise FsError("the hoster's disk is too full to unpack it", 413)
        shutil.rmtree(side, ignore_errors=True)
        (side / "new").mkdir(parents=True)
        (side / "old").mkdir()
        try:
            done = 0
            for info, parts, is_folder in entries:
                if cancelled():
                    raise backup.Cancelled
                rel = "/".join(parts)
                if is_folder:
                    safefs.mkdir(side / "new", rel)
                    continue
                with zf.open(info) as src:               # compares the checksum at the end
                    safefs.write(side / "new", rel, src, info.file_size)
                    if src.read(1):
                        raise FsError("this .zip is damaged")
                done += info.file_size
                progress(min(99, 100 * done // (total or 1)))
            swap(lambda: _move_in(rec, parent, targets, replace), bool(taken))
        except RuntimeError as exc:
            raise FsError("this .zip has a password" if "encrypted" in str(exc) else "this .zip can't be read") from exc
        except (zipfile.BadZipFile, NotImplementedError, EOFError, ValueError) as exc:
            raise FsError("this .zip is damaged") from exc
        except OSError as exc:
            raise FsError("the hoster's disk is full" if exc.errno == 28 else exc.strerror or "file error") from exc
        finally:
            if not (side / "swapping").exists():
                shutil.rmtree(side, ignore_errors=True)


def _move_in(rec, parent, targets, replace):
    base, side = rec["datadir"], work(rec["id"])
    if not replace and (taken := [n for n in targets if safefs.exists(base, parent + n)]):
        raise FsError(f"there is already something called {taken[0]} there", 409)
    (side / "swapping").write_text(json.dumps({"parent": parent, "targets": targets}))
    try:
        for name in targets:
            if safefs.exists(base, parent + name):
                safefs.move(base, parent + name, name, to=side / "old")
            safefs.move(side / "new", name, parent + name, to=base)
    except (FsError, OSError) as exc:
        put_back(rec)
        raise FsError(f"the files couldn't be moved in, so nothing was changed ({exc})") from exc
    (side / "swapping").unlink()


def put_back(rec) -> bool:
    """Undo a move that didn't get to its end, also after the hoster itself was stopped."""
    base, side = rec["datadir"], work(rec["id"])
    if not (side / "swapping").exists():
        return False
    plan = json.loads((side / "swapping").read_text())
    for name in plan["targets"]:
        if safefs.exists(side / "old", name):
            if safefs.exists(base, plan["parent"] + name):           # the new one had already moved in
                safefs.move(base, plan["parent"] + name, name, to=side / "new")
            safefs.move(side / "old", name, plan["parent"] + name, to=base)
        elif not safefs.exists(side / "new", name) and safefs.exists(base, plan["parent"] + name):
            safefs.move(base, plan["parent"] + name, name, to=side / "new")
    shutil.rmtree(side, ignore_errors=True)
    return True


def discard(sid):
    shutil.rmtree(work(sid), ignore_errors=True)


def tidy(known):
    for path in (cfg.data_root() / ".unzip").glob("*"):
        if path.name not in known:
            shutil.rmtree(path, ignore_errors=True)
