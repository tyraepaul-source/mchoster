"""Bringing a server along as a .zip: from the browser to here, and from here to its hoster.

The browser sends the file in pieces, before there is a server or an order for it. It is kept
in site-data/imports, looked into (server_zip.py), and once a server is made from it, sent on
in the background. The hoster says how much it has, so either side can be restarted at any
moment. A file goes away when its server has it, or after a day if nothing came of it.

A backup of a server here can become another server in the same way. It is fetched as soon as it
is chosen, because automatic backups are replaced by newer ones.
"""
import json
import os
import re
import secrets
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import config as site_cfg
import db
import fleet
import kinds
import limits
import server_zip
import sizes
from auth import has_perm
from hosters import HosterError, Remote

FOLDER = site_cfg.DATA_DIR / "imports"
PIECE = 32 << 20                 # proxies such as Cloudflare refuse more than 100 MB at once
SEND = 64 << 20
SPARE = 5 << 30                  # always left free on this machine
KEEP = 24 * 3600
UNPAID = 14 * 86400
MANY = 3                         # files one person can have waiting for a server
GB = 1 << 30
KINDS = ("vanilla", "paper", "folia", "fabric", "forge", "neoforge", "bedrock")

_lock = threading.RLock()
_pool = ThreadPoolExecutor(2)
_sending: set[int] = set()
_not_before: dict[int, float] = {}
_fetching: dict[str, str] = {}   # import id -> '' while its backup is on the way, or what went wrong


class ImportProblem(RuntimeError):
    pass


def path(row_id):
    return FOLDER / f"{row_id}.zip"


def got(row_id) -> int:
    try:
        return path(row_id).stat().st_size
    except OSError:
        return 0


def used(row_id) -> bool:
    """Whether a server or an order still needs this file."""
    return bool(db.one("SELECT 1 FROM servers WHERE import=?", row_id) or db.one(
        "SELECT 1 FROM orders WHERE status IN ('pending_payment','paid','provisioning') AND config LIKE ?", f'%"{row_id}"%'))


def remove(row_id):
    db.run("DELETE FROM imports WHERE id=?", row_id)
    path(row_id).unlink(missing_ok=True)


# ------------------------------------------------------------- from the browser

def sold(where="enabled=1 AND archived=0") -> list:
    """The plans that take a server somebody brings along."""
    return [p for p in db.all(f"SELECT * FROM listings WHERE preset='any' AND {where}") if not kinds.problem(kinds.of_plan(p), "import")]


def allowance(user) -> int:
    """The largest file this account may bring, in bytes. 0: none."""
    if kinds.problem(limits.kinds(user), "import"):
        return 0
    if has_perm("manage_servers", user):
        return 1000 * GB
    given = [h["disk_gb"] or 1000 for h in limits.of(user)["hosters"].values()] if limits.may_create(user) else []
    if site_cfg.homelab():
        return max(given, default=0) * GB
    room = given + [sizes.largest_disk(p) for p in sold()]
    taking = {p["id"] for p in sold("1")}
    room += [json.loads(r["hold"])["disk_gb"] for r in db.all(
        "SELECT hold, listing_id FROM orders WHERE user_id=? AND status='reserved'", user["id"]) if r["listing_id"] in taking]
    return max(room, default=0) * GB


def begin(user, name, size) -> dict:
    limit = allowance(user)
    if not limit:
        raise ImportProblem("Your account can't import servers.")
    if size < 1:
        raise ImportProblem("This file is empty.")
    if size > limit:
        raise ImportProblem(f"This file is larger than any server you can get ({limit // GB} GB).")
    with _lock:
        mine = db.all("SELECT * FROM imports WHERE user_id=?", user["id"])
        for row in mine:
            if not used(row["id"]):
                remove(row["id"])
        if sum(used(r["id"]) for r in mine) >= MANY:
            raise ImportProblem("Your last imports are still waiting for their servers. Try again when those are done.")
        FOLDER.mkdir(mode=0o700, exist_ok=True)
        coming = sum(max(0, r["size"] - got(r["id"])) for r in db.all("SELECT * FROM imports"))
        if shutil.disk_usage(FOLDER).free - coming - SPARE < size:
            raise ImportProblem("There isn't enough space on the site's machine for this file right now.")
        row_id = secrets.token_hex(16)
        db.run("INSERT INTO imports (id, user_id, name, size, at) VALUES (?,?,?,?,?)", row_id, user["id"], name[:200], size, time.time())
    return {"id": row_id, "got": 0, "piece": PIECE}


def from_backup(user, server, spec, backup, open_it, kept=False) -> str:
    """Get a backup ready to be made into another server, and return the id of its file.
    `kept`: it was kept here, where its owner can't change it. `backup`: its size and time. `open_it()`: a path on this machine, or a response to read."""
    row_id = begin(user, f"Backup of {server['name']}", backup["size"])["id"]
    db.run("UPDATE imports SET source=? WHERE id=?", json.dumps({
        "name": server["name"], "at": backup["at"], "kept": kept, "pack": server["preset"] == "modpack", "hoster_id": server["hoster_id"],
        "preset": spec.get("loader") if server["preset"] == "modpack" else server["preset"],
        **{k: spec.get(k) or "" for k in ("version", "loader_version")},
        **{k: server[k] for k in ("vcpus", "ram_gb", "disk_gb")}}), row_id)
    _fetching[row_id] = ""
    threading.Thread(target=_fetch, args=(row_id, backup["size"], open_it), daemon=True).start()
    return row_id


def _fetch(row_id, size, open_it):
    try:
        source, target = open_it(), path(row_id)
        if isinstance(source, (str, os.PathLike)):
            try:
                os.link(source, target)                  # the same file twice, which takes no time or space
                source = None
            except OSError:
                source = open(source, "rb")
        if source:
            with source, open(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as fh:
                n = 0
                while chunk := source.read(1 << 20):
                    fh.write(chunk)
                    n += 1
                    if n % 64 == 0 and not db.one("SELECT 1 FROM imports WHERE id=?", row_id):
                        break                            # they chose something else
        if not db.one("SELECT 1 FROM imports WHERE id=?", row_id):
            target.unlink(missing_ok=True)
        elif got(row_id) != size:
            raise ImportProblem("The backup didn't arrive complete.")
        _fetching.pop(row_id, None)
    except Exception as exc:
        if not isinstance(exc, (HosterError, ImportProblem, OSError)):
            print(f"[site] backup for a new server: {exc!r}", flush=True)
        _fetching[row_id] = f"The backup couldn't be fetched: {getattr(exc, 'strerror', None) or exc}"
        path(row_id).unlink(missing_ok=True)


def progress(row) -> dict:
    """For the page: how far a file is, and where it comes from."""
    source, have = json.loads(row["source"] or "null"), got(row["id"])
    out = {"got": have, "size": row["size"], "name": row["name"], "found": json.loads(row["found"] or "null")}
    if source:
        out["backup"] = {k: source[k] for k in ("name", "at")}
        out["error"] = _fetching.get(row["id"]) or (
            "Getting the backup was interrupted. Choose it again." if have != row["size"] and row["id"] not in _fetching else None)
        out["ready"] = have == row["size"] and row["id"] not in _fetching
    return out


def filled_in(user, row_id) -> dict | None:
    """The form for a new server, as the one whose backup this is has it."""
    row = db.one("SELECT * FROM imports WHERE id=? AND user_id=? AND source!=''", row_id, user["id"])
    if not row:
        return None
    source = json.loads(row["source"])
    return {"kind": "import", "import_id": row["id"], "name": source["name"][:46] + " (from backup)",
            "hoster_id": str(source["hoster_id"]), "online_mode": "1", "autofix": "1", "shared": "1",
            **{k: source[k] for k in ("vcpus", "ram_gb", "disk_gb")}, "backup_of": source["name"]}


def find(user, row_id):
    row = db.one("SELECT * FROM imports WHERE id=? AND user_id=?", row_id, user["id"])
    if not row:
        raise ImportProblem("The uploaded file is gone. Choose it again.")
    return row


def receive(row, at, stream, length) -> int:
    """Add a piece. Returns how much is here now, which is also the answer to a wrong `at`."""
    with _lock:
        have = got(row["id"])
        if row["source"] or at != have or have + length > row["size"] or not 0 < length <= PIECE:
            return have
        with open(path(row["id"]), "ab") as fh:
            try:
                left = length
                while left:
                    chunk = stream.read(min(1 << 20, left))
                    if not chunk:
                        raise ImportProblem("The connection was interrupted.")
                    fh.write(chunk)
                    left -= len(chunk)
            except BaseException:
                fh.flush()
                fh.truncate(have)
                raise
        path(row["id"]).chmod(0o600)
        db.run("UPDATE imports SET at=? WHERE id=?", time.time(), row["id"])
        return have + length


def look(row) -> dict:
    if row["found"]:
        return json.loads(row["found"])
    if got(row["id"]) != row["size"] or row["id"] in _fetching:
        raise ImportProblem("The file hasn't arrived completely. Choose it again.")
    try:
        found = server_zip.look(path(row["id"]), backup=bool(row["source"]))
    except server_zip.NoServer as exc:
        remove(row["id"])
        raise ImportProblem(str(exc)) from exc
    if row["source"] and found["preset"] != "bedrock" and not found.get("ours"):   # no need to guess, and the software isn't in a backup
        source = json.loads(row["source"])
        if source["preset"] in KINDS and source["version"] and server_zip.number(source["version"]) >= server_zip.number(found["world"]):
            found.update({k: source[k] for k in ("preset", "version", "loader_version")})
        if source["pack"]:
            found["notes"].append("The modpack's mods and settings are in the backup, but the new server doesn't know which modpack "
                                  "it is. Once it runs, you can tell it under Settings > Modpack.")
    db.run("UPDATE imports SET found=? WHERE id=?", json.dumps(found), row["id"])
    return found


def chosen(user, form, disk_gb) -> dict:
    """What the server should run, from the form. Raises ImportProblem."""
    if not form.get("import_id"):
        raise ImportProblem("Choose the .zip with your server.")
    row = find(user, form["import_id"])
    found = look(row)
    kind, version = form.get("import_kind") or found["preset"], form.get("import_version", "").strip()
    build = form.get("import_loader_version", "").strip()
    if kind not in KINDS or (kind == "bedrock") != (found["preset"] == "bedrock"):
        raise ImportProblem("Bedrock and Java servers can't be turned into each other." if kind in KINDS else "Choose what the server runs.")
    if kind == "bedrock":
        version = build = ""
    elif not re.fullmatch(r"\d+(\.\d+)+", version):
        raise ImportProblem("Choose the Minecraft version of your server.")
    elif found["world"] and server_zip.number(version) < server_zip.number(found["world"]):
        raise ImportProblem(f"The world was last played on Minecraft {found['world']}, and can't go back to {version}.")
    if kind not in server_zip.LOADERS:
        build = ""
    if build and not re.fullmatch(r"[\w.+\-]{1,64}", build):
        raise ImportProblem("Choose a loader version.")
    need = found["size"] / GB
    if need + 0.5 > disk_gb:                             # the software needs some as well
        raise ImportProblem(f"Unpacked, this server takes {need:.1f} GB. That doesn't fit on {disk_gb} GB of disk.")
    return {"preset": kind, "version": version, "loader": kind if kind in server_zip.LOADERS else "", "loader_version": build,
            "modpack": None, "online_mode": found["online"],
            # Nobody's software runs just because it is in a .zip, unless it is ours or an admin's.
            "import": {"exact": bool(json.loads(row["source"] or "{}").get("kept")) or has_perm("manage_servers", user), "id": row["id"], "size": row["size"], **{k: found[k] for k in ("root", "into", "level")}}}


# --------------------------------------------------------------- to the hoster

def _send(server):
    row_id, sid = server["import"], server["id"]
    remote = Remote(db.one("SELECT * FROM hosters WHERE id=?", server["hoster_id"]), server["hoster_server_id"])
    try:
        state = remote.incoming()
        size = path(row_id).stat().st_size if path(row_id).exists() else None
        if state["waiting"] and size is None:
            remote.incoming(error="The uploaded file is gone from the site. Delete this server and import it again.")
        elif state["waiting"]:
            have = state["got"]
            with open(path(row_id), "rb") as fh:
                while have < size:
                    fh.seek(have)
                    n = min(SEND, size - have)
                    have = remote.send_piece(have, fh, n)["got"]
                    if not db.one("SELECT 1 FROM servers WHERE id=?", sid):
                        return                           # deleted meanwhile
            remote.incoming(done=True)
        db.run("UPDATE servers SET import='' WHERE id=?", sid)
        with _lock:
            if not used(row_id):
                remove(row_id)
        fleet.poll(remote.hoster)
    except HosterError as exc:
        # Away, full, or it doesn't know the server yet.
        _not_before[sid] = time.time() + (10 if exc.unreachable else 30)
        print(f"[site] import for #{sid}: {exc}", flush=True)
    except Exception as exc:
        _not_before[sid] = time.time() + 60
        print(f"[site] import for #{sid}: {exc!r}", flush=True)
    finally:
        _sending.discard(sid)


def tick():
    for server in db.all("SELECT * FROM servers WHERE import!=''"):
        if server["id"] not in _sending and time.time() >= _not_before.get(server["id"], 0):
            _sending.add(server["id"])
            _pool.submit(_send, server)


def tidy():
    with _lock:
        rows = db.all("SELECT * FROM imports")
        for row in rows:
            if time.time() - row["at"] > UNPAID:         # an order nobody pays for doesn't keep it forever
                db.run("UPDATE orders SET status='cancelled', note='It was not paid for, so the uploaded server was removed.' "
                       "WHERE status='pending_payment' AND config LIKE ?", f'%"{row["id"]}"%')
            if time.time() - row["at"] > KEEP and not used(row["id"]):
                remove(row["id"])
        known = {r["id"] for r in rows}
        for file in FOLDER.glob("*.zip"):
            if file.stem not in known:
                file.unlink(missing_ok=True)


def _loop():
    n = 0
    while True:
        try:
            tick()
            if n % 600 == 0:
                tidy()
        except Exception as exc:
            print(f"[site] imports: {exc!r}", flush=True)
        n += 1
        time.sleep(2)


def start():
    threading.Thread(target=_loop, daemon=True).start()
