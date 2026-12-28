"""Copying a server's files to another hoster, in passes.

Hosters never talk to each other; the site carries everything between them:

  source                          copy
  listing()  what there is   -->  plan()    which of it is missing or outdated
  pack()     those files     -->  unpack()  into a staging folder
                                  apply()   once complete, all at once

A file counts as the same when its size and time match, so a second pass only
carries what changed. If a file changes while it is read, its time no longer
matches and the next pass sends it again. Nothing in the copy itself changes
until every file has arrived, so an interrupted pass leaves the last good state.
"""
import json
import os
import shutil
import stat
from pathlib import Path

import config as cfg
import safefs
from safefs import FsError

SKIP = ("session.lock",)         # held by a running server; made anew at each start
HEAD_LIMIT = 64 << 20


def _skip(name) -> bool:
    return name in SKIP or name.startswith(".mchoster-") or "\\" in name


def listing(base) -> dict:
    """{"files": {path: [size, time in microseconds]}, "dirs": [...], "odd": [...]}
    Links and other special files are never followed or copied: they are "odd"."""
    files, dirs, odd = {}, [], []
    if not os.path.isdir(base):
        return {"files": files, "dirs": dirs, "odd": odd}
    for root, subdirs, names, fd in os.fwalk(base, follow_symlinks=False):
        rel = os.path.relpath(root, base)
        prefix = "" if rel == "." else rel + "/"
        subdirs[:] = [d for d in subdirs if not _skip(d)]
        for name in [*subdirs, *names]:
            if _skip(name):
                continue
            try:
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(st.st_mode):
                dirs.append(prefix + name)
            elif stat.S_ISREG(st.st_mode):
                files[prefix + name] = [st.st_size, st.st_mtime_ns // 1000]
            else:
                odd.append(prefix + name)
    return {"files": files, "dirs": dirs, "odd": odd}


def pack(base, paths):
    """(length, writer): the files behind a list of what they are."""
    entries = []
    for path in paths:
        try:
            fh, size = safefs.open_read(base, path)
        except FsError:
            continue                    # deleted meanwhile; the next listing says so
        with fh:
            entries.append([path, size, os.fstat(fh.fileno()).st_mtime_ns // 1000])
    head = json.dumps(entries).encode()

    def send(out):
        out(len(head).to_bytes(8, "big") + head)
        for path, left, _ in entries:
            try:
                fh, _ = safefs.open_read(base, path)
                with fh:
                    while left and (chunk := fh.read(min(safefs.CHUNK, left))):
                        out(chunk)
                        left -= len(chunk)
            except FsError:
                pass
            while left:                 # it shrank: keep the promised length
                out(bytes(min(safefs.CHUNK, left)))
                left -= min(safefs.CHUNK, left)
    return 8 + len(head) + sum(e[1] for e in entries), send


# ------------------------------------------------------------ the copy's side

def staging(sid) -> Path:
    return cfg.data_root() / ".staging" / sid


def _wanted(sid) -> Path:
    return staging(sid).with_suffix(".json")


def discard(sid):
    shutil.rmtree(staging(sid), ignore_errors=True)
    _wanted(sid).unlink(missing_ok=True)


def leftovers(known):
    folder = cfg.data_root() / ".staging"
    for name in {p.name.removesuffix(".json") for p in folder.glob("*")} - set(known):
        discard(name)


def _missing(want, *places) -> list[str]:
    return [p for p, mark in want["files"].items() if not any(
        place["files"].get(p) == mark for place in places)]


def plan(rec, want) -> list:
    """Remember what the copy should look like; [[path, size]] still needed."""
    try:
        want = {"files": {str(p): [int(size), int(at)] for p, (size, at) in want["files"].items()},
                "dirs": [str(d) for d in want["dirs"]]}
    except (KeyError, TypeError, ValueError) as exc:
        raise FsError("invalid file list") from exc
    for path in (*want["files"], *want["dirs"]):
        if not safefs.split(path):
            raise FsError("invalid path")
    size = sum(size for size, _ in want["files"].values())
    if size > rec["spec"]["disk_gb"] * 1024 ** 3:
        raise FsError(f"the server's files take {size / 1024 ** 3:.1f} GiB, more than the copy's "
                      f"{rec['spec']['disk_gb']} GiB of disk", 413)
    staging(rec["id"]).mkdir(parents=True, exist_ok=True)
    need = [[p, want["files"][p][0]] for p in
            _missing(want, listing(staging(rec["id"])), listing(rec["datadir"]))]
    if sum(n for _, n in need) > shutil.disk_usage(cfg.data_root()).free - 5 * 1024 ** 3:
        raise FsError("this machine's disk is too full for the copy", 413)
    _wanted(rec["id"]).write_text(json.dumps(want))
    return need


def unpack(rec, reader, length):
    def exactly(n):
        data = b""
        while len(data) < n:
            if not (part := reader.read(n - len(data))):
                raise FsError("the transfer was cut short")
            data += part
        return data
    size = int.from_bytes(exactly(8), "big")
    if size > min(HEAD_LIMIT, length):
        raise FsError("invalid transfer")
    try:
        entries = [(str(p), int(n), int(at)) for p, n, at in json.loads(exactly(size))]
    except (TypeError, ValueError) as exc:
        raise FsError("invalid transfer") from exc
    if any(n < 0 for _, n, _ in entries) or 8 + size + sum(n for _, n, _ in entries) != length:
        raise FsError("invalid transfer")
    base = staging(rec["id"])
    for path, n, at in entries:
        safefs.write(base, path, reader, n)
        os.utime(base.joinpath(*safefs.split(path)), ns=(at * 1000, at * 1000), follow_symlinks=False)


def apply(rec, loose=False):
    """Make the copy match the plan, or change nothing if files are missing.
    A running server never stops writing some files, such as its log. `loose`
    takes those as they arrived, and does without the ones deleted meanwhile."""
    try:
        want = json.loads(_wanted(rec["id"]).read_text())
    except (OSError, ValueError) as exc:
        raise FsError("nothing was planned", 409) from exc
    base, stage = Path(rec["datadir"]), staging(rec["id"])
    base.mkdir(exist_ok=True)
    new, old = listing(stage), listing(base)
    if loose:
        for path in _missing(want, new, old):
            mark = new["files"].get(path) or old["files"].get(path)
            if mark:
                want["files"][path] = mark
            else:
                del want["files"][path]
    if _missing(want, new, old):
        raise FsError("some files are still missing", 409)
    dirs = set(want["dirs"])
    for path in [*(d for d in old["dirs"] if d not in dirs), *old["odd"],
                 *(f for f in old["files"] if f not in want["files"])]:
        try:
            safefs.delete(base, path)
        except FsError as exc:
            if exc.status != 404 and "not a folder" not in str(exc):   # gone with its folder
                raise
    for path in want["dirs"]:
        safefs.mkdir(base, path)
    for path, mark in want["files"].items():
        if old["files"].get(path) != mark:
            safefs.move(stage, path, path, to=base)
    discard(rec["id"])
