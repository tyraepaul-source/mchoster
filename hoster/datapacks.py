"""Data packs: .zip files (or folders) in the world's ``datapacks`` folder.

Minecraft turns on every pack it finds there that it doesn't know yet, also when it makes
the world, so a pack can be put there before the first start. Packs that are switched off
wait in datapacks-disabled/, next to the world, which Minecraft doesn't read.

A pack's textures (``assets``) do nothing on a server. The site has players download them.
"""
import hashlib
import json
import re
import shutil
import tempfile
import time
import urllib.parse
import zipfile
from pathlib import Path

import presets
import safefs
import software
from safefs import FsError

OFF = "datapacks-disabled"
FILE = re.compile(r"[^/\\\0]{1,200}\.zip", re.I)
OWN = {"bukkit"}                         # Paper makes this one itself
META = "pack.mcmeta"
MAX_ZIP, MAX_FILES = 512 << 20, 200_000
MAX_INSIDE = 4 << 30
FAILED = "Failed to load datapacks"

_seen: dict = {}


def folder(datadir) -> str:
    return f"{software.level(datadir)}/datapacks"


def _plain(text) -> str:
    """A description may be text, or styled pieces of it."""
    if isinstance(text, list):
        return "".join(map(_plain, text))
    if isinstance(text, dict):
        return str(text.get("text") or text.get("fallback") or "") + _plain(text.get("extra") or [])
    return str(text) if isinstance(text, (str, int, float)) else ""


def about(raw: bytes) -> str:
    try:
        text = _plain(json.loads(raw.decode("utf-8-sig", "replace"), strict=False)["pack"]["description"])
    except (ValueError, KeyError, TypeError, RecursionError):
        return ""
    return " ".join(re.sub("§.", "", text).split())[:200]


def _look(zf) -> dict:
    names = zf.namelist()
    meta = zf.read(META) if META in names and zf.getinfo(META).file_size < 1 << 20 else None
    return {"about": about(meta or b""), "broken": meta is None,
            "assets": any(n.startswith("assets/") and not n.endswith("/") for n in names)}


def _describe(datadir, path, is_dir) -> dict:
    if is_dir:
        meta = safefs.read_text(datadir, f"{path}/{META}")
        return {"sha1": None, "about": about(meta.encode()), "broken": not meta, "assets": safefs.exists(datadir, f"{path}/assets")}
    out = {"sha1": None, "about": "", "broken": True, "assets": False}
    with safefs.open_read(datadir, path)[0] as fh:
        out["sha1"] = hashlib.file_digest(fh, "sha1").hexdigest()
        fh.seek(0)
        try:
            with zipfile.ZipFile(fh) as zf:
                out.update(_look(zf))
        except (zipfile.BadZipFile, RuntimeError, OSError, ValueError, NotImplementedError):
            pass
    return out


def listing(datadir) -> list[dict]:
    rows = []
    for place, on in ((folder(datadir), True), (OFF, False)):
        try:
            entries = safefs.listdir(datadir, place)
        except FsError:
            continue
        for e in entries:
            if e["name"] in OWN or not e["dir"] and not FILE.fullmatch(e["name"]):
                continue
            path = f"{place}/{e['name']}"
            key = (str(datadir), path, e["size"], e["mtime"])
            if key not in _seen:
                try:
                    found = _describe(datadir, path, e["dir"])
                except (FsError, OSError):
                    continue
                if len(_seen) > 5000:
                    _seen.clear()
                _seen[key] = found
            rows.append({**_seen[key], "file": e["name"], "path": path, "folder": e["dir"], "enabled": on, "size": e["size"]})
    return sorted(rows, key=lambda r: r["file"].lower())


def _name(datadir, file) -> str:
    """The name of a pack, there or about to be."""
    if not isinstance(file, str) or len(safefs.split(file)) != 1 or safefs.split(file) != [file] \
            or file.startswith(".") or file in OWN or len(file.encode()) > 255:
        raise FsError("invalid data pack")
    return file


def _place(datadir, file) -> str | None:
    for place in (folder(datadir), OFF):
        if safefs.exists(datadir, f"{place}/{file}"):
            return place
    return None


def switch(datadir, file, on: bool):
    a, b = (OFF, folder(datadir)) if on else (folder(datadir), OFF)
    if safefs.exists(datadir, f"{b}/{_name(datadir, file)}"):
        raise FsError(f"there is already a data pack called {file} there", 409)
    safefs.move(datadir, f"{a}/{file}", f"{b}/{file}")


def remove(datadir, file):
    place = _place(datadir, _name(datadir, file))
    if not place:
        raise FsError("that data pack is gone already", 404)
    safefs.delete(datadir, f"{place}/{file}")


# ---------------------------------------------------------------- adding one

def tidy(path: Path, work: Path) -> Path:
    """The pack in a .zip somebody uploaded. Zipping the folder instead of what is in it is
    a common mistake, and GitHub does it too, so that is put right. Raises FsError if there
    is no data pack in it."""
    try:
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_FILES or sum(i.file_size for i in infos) > MAX_INSIDE:
                raise FsError("it is too large for a data pack", 413)
            files = [i for i in infos if not i.is_dir() and "__MACOSX" not in i.filename]
            metas = sorted((i.filename for i in files if i.filename.rsplit("/", 1)[-1] == META), key=lambda n: n.count("/"))
            top = [m[:-len(META)] for m in metas if m.count("/") == metas[0].count("/")]
            packs = [t for t in top if any(i.filename.startswith(t + "data/") for i in files)]
            if not metas:
                inside = [i.filename for i in files if i.filename.lower().endswith(".zip")]
                raise FsError("there are other .zip files in it. Unzip it, and upload the data pack from it" if inside else
                              "there is no data pack in it (no pack.mcmeta)")
            if not packs:
                raise FsError("this is a resource pack, not a data pack: it has no data folder")
            if len(packs) > 1:
                raise FsError("there is more than one data pack in it. Unzip it, and upload them one by one")
            if packs == [""]:
                return path
            out = work / "tidy.zip"
            with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as new:
                for i in files:
                    if name := i.filename.removeprefix(packs[0]) if i.filename.startswith(packs[0]) else "":
                        with zf.open(i) as src, new.open(zipfile.ZipInfo(name, i.date_time), "w") as dst:
                            shutil.copyfileobj(src, dst, 1 << 20)
            return out
    except (zipfile.BadZipFile, RuntimeError, ValueError, EOFError, NotImplementedError) as exc:
        raise FsError("this .zip is damaged") from exc


def _put(datadir, file, path: Path, room: int, replaces=()):
    size = path.stat().st_size
    if size > room:
        raise FsError("not enough disk left on this server", 413)
    old = [f for f in {file, *replaces} if _place(datadir, f)]
    # One that is switched off stays off.
    place = OFF if old and all(_place(datadir, f) == OFF for f in old) else folder(datadir)
    with open(path, "rb") as fh:
        safefs.write(datadir, f"{place}/{file}", fh, size)
    for f in old:
        for where in (folder(datadir), OFF):
            if (where, f) != (place, file) and safefs.exists(datadir, f"{where}/{f}"):
                safefs.delete(datadir, f"{where}/{f}")


def _zip_name(datadir, file) -> str:
    if not FILE.fullmatch(_name(datadir, file)):
        raise FsError("data packs are uploaded as a .zip")
    return file


def upload(datadir, file, reader, length: int, room: int):
    file = _zip_name(datadir, file)
    if length > min(room, MAX_ZIP):
        raise FsError("not enough disk left on this server" if length > room else "it is too large for a data pack", 413)
    with tempfile.TemporaryDirectory() as tmp:        # not in the server's folder: its owner controls that
        safefs.write(tmp, "pack.zip", reader, length)
        _put(datadir, file, tidy(Path(tmp, "pack.zip"), Path(tmp)), room)


def install(datadir, wanted: dict, room: int):
    """{"url", "file", "hashes", "replaces"}: the site looked these up on Modrinth.
    `replaces` are the files that hold this pack now."""
    url, file, hashes = str(wanted.get("url", "")), _zip_name(datadir, wanted.get("file")), wanted.get("hashes")
    if urllib.parse.urlparse(url)[:2] != ("https", "cdn.modrinth.com"):
        raise FsError("data packs are only downloaded from Modrinth")
    if not isinstance(hashes, dict) or not (hashes.get("sha512") or hashes.get("sha1")):
        raise FsError("the data pack's checksum is missing")
    old = [_name(datadir, f) for f in wanted.get("replaces") or []]
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp, "pack.zip")
        presets._download(url, path, hashes)
        _put(datadir, file, path, min(room, MAX_ZIP), old)


def to_top(file, command, tail):
    """Have a running server put this pack above the others: where two change the same
    thing, the highest one counts. The world remembers the order. Minecraft can only do this
    by turning the pack off and on, and takes a moment for each."""
    if not re.fullmatch(r"[^\x00-\x1f\x7f\"/\\]+", file):
        raise FsError("this data pack's name has characters that commands can't use. Rename it under Files first")
    count = lambda text: sum(text in ln for ln in tail())
    def ask(text, *answers):
        before = [count(a) for a in answers]
        command(text)
        for _ in range(50):
            time.sleep(0.2)
            for i, a in enumerate(answers):
                if count(a) != before[i]:
                    return i
        return None
    unknown, already = f"Unknown data pack 'file/{file}'", f"Pack 'file/{file}' is already enabled"
    if ask(f'datapack disable "file/{file}"', "Disabling data pack [file/", unknown) == 1:
        raise FsError("the server hasn't loaded this data pack yet. Restart it first", 409)
    for _ in range(20):
        if ask(f'datapack enable "file/{file}" last', "Enabling data pack [file/", already) == 0:
            return
        time.sleep(1)
    raise FsError("the server didn't confirm that it turned the data pack on again. Look at the console", 409)


def to_blame(lines) -> bool:
    """Whether a server didn't start because of its data packs."""
    return any(FAILED in ln for ln in lines)
