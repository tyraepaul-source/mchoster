"""What is particular to Paper servers, and to Folia, which is made from it: plugins, and the limit on quick joins.

Plugins that are switched off wait in plugins-disabled/, which Paper doesn't read.
"""
import hashlib
import re
import tempfile
import urllib.parse
import zipfile
from pathlib import Path

import presets
import safefs

ON, OFF = "plugins", "plugins-disabled"
JAR = re.compile(r"[^/\\\0]{1,200}\.jar", re.I)
MAX_JAR = 200 << 20

# --------------------------------------------------- the limit on quick joins
# Paper makes every address wait between two connections. Behind a proxy all players
# share one address, so two people joining at once would be one too many.

THROTTLE = "connection-throttle"        # milliseconds, 0 = off
_FILES = ("config/paper-global.yml", "bukkit.yml")      # newer versions, older ones
_LINE = re.compile(r"^( +connection-throttle:[ \t]*)(-?\d+)(?=[ \t\r]*$)", re.M)
_USUAL = "4000"


def throttle(datadir) -> str | None:
    """What the server's own file says. None before its first start."""
    for file in _FILES:
        if m := _LINE.search(safefs.read_text(datadir, file)):
            return m[2]
    return None


def set_throttle(datadir, value: str):
    for file in _FILES:
        text = safefs.read_text(datadir, file)
        if _LINE.search(text):
            safefs.write_text(datadir, file, _LINE.sub(lambda m: m[1] + value, text, count=1))
            return
    if not safefs.read_text(datadir, "bukkit.yml") and not safefs.read_text(datadir, _FILES[0]):
        # Every version reads this one at its first start, and fills in the rest.
        safefs.write_text(datadir, "bukkit.yml", f"settings:\n  connection-throttle: {value}\n")


def before_start(rec) -> str:
    """Off unless somebody chose something else. Returns what holds now."""
    found, chosen = throttle(rec["datadir"]), rec.get("throttle")
    if chosen is None:
        want = "0" if found in (None, _USUAL) else found
    else:
        want = chosen if found is None else found
    if want != found:
        set_throttle(rec["datadir"], want)
    return want


# ------------------------------------------------------------------- plugins

_seen: dict = {}


def _field(text, name) -> str:
    m = re.search(rf"^{name}:[ \t]*(.*?)[ \t]*(?:#.*)?$", text, re.M)
    return m[1].strip("'\"") if m else ""


def _describe(fh) -> dict:
    sha1 = hashlib.file_digest(fh, "sha1").hexdigest()
    fh.seek(0)
    out = {"sha1": sha1, "name": "", "version": "", "broken": True, "folia": False}
    try:
        with zipfile.ZipFile(fh) as zf:
            for name in ("paper-plugin.yml", "plugin.yml"):
                if name in zf.namelist() and zf.getinfo(name).file_size < 1 << 20:
                    text = zf.read(name).decode("utf-8", "replace")
                    out.update(name=_field(text, "name")[:100], version=_field(text, "version")[:60], broken=False,
                               folia=_field(text, "folia-supported").lower() == "true")
                    break
    except (zipfile.BadZipFile, RuntimeError, OSError, ValueError, NotImplementedError):
        pass
    return out


def listing(datadir) -> list[dict]:
    rows = []
    for folder, on in ((ON, True), (OFF, False)):
        try:
            entries = safefs.listdir(datadir, folder)
        except safefs.FsError:
            continue
        for e in entries:
            if e["dir"] or not JAR.fullmatch(e["name"]):
                continue
            key = (str(datadir), folder, e["name"], e["size"], e["mtime"])
            if key not in _seen:
                try:
                    with safefs.open_read(datadir, f"{folder}/{e['name']}")[0] as fh:
                        found = _describe(fh)
                except (safefs.FsError, OSError):
                    continue
                if len(_seen) > 5000:
                    _seen.clear()
                _seen[key] = found
            d = _seen[key]
            rows.append({**d, "file": e["name"], "name": d["name"] or e["name"], "enabled": on, "size": e["size"]})
    return sorted(rows, key=lambda r: r["name"].lower())


def _name(file) -> str:
    if not isinstance(file, str) or not JAR.fullmatch(file) or file.startswith("."):
        raise safefs.FsError("invalid plugin")
    return file


def switch(datadir, file, on: bool):
    a, b = (OFF, ON) if on else (ON, OFF)
    safefs.move(datadir, f"{a}/{_name(file)}", f"{b}/{file}")


def remove(datadir, file):
    """The plugin only. Its folder with settings stays, in case it comes back."""
    for folder in (ON, OFF):
        if safefs.exists(datadir, f"{folder}/{_name(file)}"):
            return safefs.delete(datadir, f"{folder}/{file}")
    raise safefs.FsError("that plugin is gone already", 404)


def install(datadir, wanted: dict, room: int):
    """{"url", "file", "hashes", "replaces"}: the site looked these up on Modrinth.
    `replaces` are the files that hold this plugin now."""
    url, file, hashes = str(wanted.get("url", "")), _name(wanted.get("file")), wanted.get("hashes")
    if urllib.parse.urlparse(url)[:2] != ("https", "cdn.modrinth.com"):
        raise safefs.FsError("plugins are only downloaded from Modrinth")
    if not isinstance(hashes, dict) or not (hashes.get("sha512") or hashes.get("sha1")):
        raise safefs.FsError("the plugin's checksum is missing")
    old = [_name(f) for f in wanted.get("replaces") or []]
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp, "plugin.jar")       # not in the server's folder: its owner controls that
        presets._download(url, path, hashes)
        size = path.stat().st_size
        if size > min(room, MAX_JAR):
            raise safefs.FsError("not enough disk left on this server", 413)
        # One that is switched off stays off.
        folder = OFF if old and not any(safefs.exists(datadir, f"{ON}/{f}") for f in old) else ON
        with open(path, "rb") as fh:
            safefs.write(datadir, f"{folder}/{file}", fh, size)
    for f in old:                            # two copies of a plugin stop each other from loading
        for place in (ON, OFF):
            if (place, f) != (folder, file) and safefs.exists(datadir, f"{place}/{f}"):
                safefs.delete(datadir, f"{place}/{f}")
