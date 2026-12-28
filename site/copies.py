"""Copies of servers: plain ones, and live ones that can take over.

A *shallow* copy gets the latest files once and is then a server of its own.

A *live* copy keeps following its original. Minecraft can't run one world in two
places, so one of the two runs (the original) and the other stands by: stopped,
its share of the machine reserved, and brought up to date every few minutes. If
the original's machine goes silent, the copy takes over by itself.

Unlinking ends that. Whichever of the two was not unlinked carries on:

* unlink the copy:     the original just keeps running.
* unlink the original: the last changes are copied while it is stopped, and it
                       starts again where the copy was. That moves a server.

When the machines change roles, the two entries on the site trade places (their
hoster and size) instead of their names. So the original keeps its id, owner,
address, settings and orders wherever it runs, and the copy's entry is always the
one standing by.

The steps are kept in the database and each can be repeated, so a restart of the
site carries on where it was. One thread decides what happens next, which means a
server is never worked on twice at once.
"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import db
import fleet
import routing
from hosters import HosterError, Remote

INTERVAL = 300           # seconds between updates of a live copy
RETRY = 30
WARNING = 60             # seconds players are told ahead of a move
SILENT = 90              # seconds without the original's hoster before the copy takes over
BATCH = 256 << 20
NEEDS = (0, 4, 0)        # the first hoster version that can do this
UP = ("starting", "running")

_pool = ThreadPoolExecutor(4)
_working: dict[int, dict] = {}        # copy id -> progress
_not_before: dict[int, float] = {}
_silent_since: dict[int, float] = {}


class CopyError(RuntimeError):
    pass


class Waiting(CopyError):
    """Nothing is wrong, it just can't happen yet."""


def able(hoster_id) -> bool:
    version = fleet.hoster_state(hoster_id)["capacity"].get("version", "0")
    return tuple(int(n) for n in version.split(".") if n.isdigit()) >= NEEDS


def _get(server_id):
    return db.one("SELECT * FROM servers WHERE id=?", server_id)


def _hoster(server):
    return db.one("SELECT * FROM hosters WHERE id=?", server["hoster_id"])


def _remote(server) -> Remote:
    return Remote(_hoster(server), server["hoster_server_id"])


def _set(copy, **changes):
    db.run(f"UPDATE servers SET {', '.join(k + '=?' for k in changes)} WHERE id=?",
           *changes.values(), copy["id"])


def followers(server_id) -> list:
    return db.all("SELECT * FROM servers WHERE copy_of=? AND copy_kind!=''", server_id)


def moving(server_id) -> bool:
    """Whether its files or its machine are being changed by a live copy right now."""
    return any(c["copy_step"] != "sync" or c["id"] in _working for c in followers(server_id))


def live_copy(server_id):
    return next((c for c in followers(server_id) if c["copy_kind"] == "live"), None)


# ----------------------------------------------------------- moving the files

def _transfer(source, target, progress, with_backups=True) -> bool:
    """One pass. Whether nothing had to be sent, logs aside: those never stand still."""
    listing = source.listing()
    if not with_backups:              # a server of its own starts its own
        listing = {"files": {p: m for p, m in listing["files"].items() if not p.startswith("backups/")},
                   "dirs": [d for d in listing["dirs"] if d.split("/")[0] != "backups"]}
    need = target.plan(listing)
    progress.update(done=0, total=sum(size for _, size in need))
    batch, size = [], 0
    for i, (path, n) in enumerate(need):
        batch.append(path)
        size += n
        if size >= BATCH or len(batch) >= 4000 or i == len(need) - 1:
            with source.pack(batch) as resp:
                target.unpack(resp, int(resp.headers["Content-Length"]))
            progress["done"] += size
            batch, size = [], 0
    return all(path.startswith("logs/") for path, _ in need)


def _freeze(source, patient) -> bool:
    """A move can't be put off halfway because a backup is being made: wait for it."""
    deadline = time.time() + 3600
    while True:
        try:
            return source.freeze(True)
        except HosterError as exc:
            if not patient or "server is busy" not in str(exc) or time.time() > deadline:
                raise
        time.sleep(3)


def _sync(copy, original, progress, final=False, patient=False):
    source, target = _remote(original), _remote(copy)
    whole = copy["copy_kind"] == "live"
    status = source.info()["status"]
    if status not in ("running", "stopped", "crashed"):
        raise Waiting(f"Waiting until {original['name']} is ready ({status}).")
    if status == "running":
        if final:
            raise CopyError(f"{original['name']} is still running.")
        _transfer(source, target, progress, whole)   # most of it, without holding anything up
    frozen = False
    try:
        frozen = _freeze(source, patient or final)
        clean = False
        for _ in range(8):
            if clean := _transfer(source, target, progress, whole):
                break
            time.sleep(1 if frozen else 0)
    finally:
        if frozen:
            try:
                source.freeze(False)
            except HosterError:
                pass                             # the hoster does it itself after a while
    if not clean and not frozen:
        raise CopyError("The server's files changed while they were copied.")
    target.apply(source.export()["packfix"], loose=frozen)
    _set(copy, synced_at=time.time(), copy_error="")


# -------------------------------------------------------------- trading places

PLACE = ("hoster_id", "hoster_server_id", "host_port", "vcpus", "ram_gb", "disk_gb", "status", "error")


def _trade(copy, original, step):
    """The original's entry gets the copy's place and the other way round, and
    routes that lead to it follow."""
    ports = {}
    for row in (copy, original):
        try:
            ports[row["id"]] = _remote(row).info()["host_port"]
        except HosterError:
            ports[row["id"]] = row["host_port"]
    here, there = _hoster(original), _hoster(copy)
    names = [n for n in (here["host"], here["public_host"]) if n]
    old = [f"{n}:{ports[original['id']]}" for n in names]
    columns = ", ".join(f"{c}=?" for c in PLACE)

    def place(row):
        return [ports[row["id"]] if c == "host_port" else row[c] for c in PLACE]
    db.together(
        (f"UPDATE servers SET {columns} WHERE id=?", *place(copy), original["id"]),
        (f"UPDATE servers SET {columns}, copy_step=?, copy_error='' WHERE id=?",
         *place(original), step, copy["id"]),
        (f"UPDATE routes SET target=? WHERE kind IN ('java', 'bedrock') AND target IN ({', '.join('?' * len(old))})",
         f"{there['host']}:{ports[copy['id']]}", *old))
    fleet.poll(here)
    fleet.poll(there)
    routing.publish()


def _start(server):
    remote = _remote(server)
    if remote.info()["status"] not in UP:
        remote.action("start")


def _warn(source, progress):
    """Tell players about the restart, a minute ahead. Doesn't wait if nobody is on."""
    if ((source.info().get("live") or {}).get("players") or {}).get("online") == 0:
        return
    progress.pop("total", None)
    progress["restart_at"] = end = time.time() + WARNING
    try:
        for left in (60, 30, 10, 5, 4, 3, 2, 1):
            time.sleep(max(0, end - left - time.time()))
            source.command(f"say This server restarts in {left} second{'s' if left > 1 else ''}."
                           + (" You can rejoin at the same address shortly after." if left > 5 else ""))
        time.sleep(max(0, end - time.time()))
    except HosterError as exc:
        if exc.unreachable:
            raise                            # otherwise it was stopped meanwhile, which is fine
    finally:
        progress.pop("restart_at", None)


def _switch(copy, original, progress):
    """Unlinking the original: move it to where the copy is."""
    source = _remote(original)
    try:
        if source.info()["status"] == "running":
            _sync(copy, original, progress, patient=True)
            _warn(source, progress)
        deadline, asked = time.time() + 150, False
        while (status := source.info()["status"]) in (*UP, "stopping"):
            if time.time() > deadline:
                raise CopyError("it did not stop.")
            if status in UP and not asked:
                try:
                    source.action("stop")
                    asked = True
                except HosterError as exc:
                    if exc.unreachable:
                        raise                # otherwise it is busy: ask again
            time.sleep(1)
        _sync(copy, original, progress, final=True)
        _remote(copy).standby(False, original["listing_id"])
    except (HosterError, CopyError) as exc:
        _set(copy, copy_step="sync")
        if copy["copy_run"]:
            try:
                _start(original)
            except HosterError:
                pass
        raise CopyError(f"{original['name']} was not moved: {exc}") from exc
    _trade(copy, original, "start")


def _settle(copy, original):
    """After a switch: see the original up in its new place, then let go."""
    if copy["copy_run"]:
        info = _remote(original).info()
        reason = info["error"]
        if info["status"] == "stopped" and not reason:
            try:
                _remote(original).action("start")
                return
            except HosterError as exc:
                if exc.unreachable:
                    raise
                reason = str(exc)
        if info["status"] in ("starting", "stopping"):
            return
        if info["status"] != "running":
            where = _hoster(original)["name"]
            _trade(copy, original, "sync")
            original = _get(original["id"])
            _start(original)
            _set(copy, copy_run=0)
            raise CopyError(f"{original['name']} did not start on {where}, so it stayed where it "
                            f"was. {reason or ''}".strip())
    _remote(copy).standby(False)
    _let_go(copy)
    db.audit("system", "server.moved", f"#{original['id']} {original['name']} now runs on "
                                       f"{_hoster(original)['name']}")


def _let_go(copy):
    _set(copy, copy_of=0, copy_kind="", copy_step="", copy_run=0, copy_error="", synced_at=0)
    fleet.poll(_hoster(copy))


def _fail_over(copy, original):
    _remote(copy).standby(False, original["listing_id"])
    lost = _hoster(original)["name"]
    _set(copy, copy_run=1, synced_at=0)
    _trade(copy, original, "failover")
    db.audit("system", "server.failover", f"#{original['id']} {original['name']}: {lost} went silent, "
                                          f"continuing on {_hoster(copy)['name']}")


# ------------------------------------------------------------------ deciding

def _work(copy_id):
    progress = _working[copy_id]
    try:
        copy = _get(copy_id)
        original = copy and _get(copy["copy_of"])
        if not copy or not copy["copy_kind"]:
            return
        step = copy["copy_step"]
        if step == "drop":
            _drop(copy)
        elif not original:
            _let_go(copy)
        elif step == "switch":
            _switch(copy, original, progress)
        elif step == "start":
            _settle(copy, original)
        elif step == "failover":
            _start(original)
            _set(copy, copy_step="sync", copy_run=0)
        elif _should_take_over(copy, original):
            _fail_over(copy, original)
        else:
            _sync(copy, original, progress)
            if copy["copy_kind"] == "shallow":
                _let_go(copy)
    except (HosterError, CopyError) as exc:
        busy = isinstance(exc, Waiting) or "server is busy" in str(exc)
        _not_before[copy_id] = time.time() + (5 if busy else RETRY)
        db.run("UPDATE servers SET copy_error=? WHERE id=? AND copy_kind!=''",
               "" if busy else str(exc)[:500], copy_id)
    except Exception as exc:
        _not_before[copy_id] = time.time() + RETRY
        print(f"[site] copy {copy_id}: {exc!r}", flush=True)
        db.run("UPDATE servers SET copy_error='Something went wrong. Trying again shortly.' "
               "WHERE id=? AND copy_kind!=''", copy_id)
    finally:
        _working.pop(copy_id, None)


def _drop(copy):
    try:
        _remote(copy).standby(False)
    except HosterError:
        pass                        # _tidy tells the hoster once it is back
    _let_go(copy)


def _should_take_over(copy, original) -> bool:
    since = _silent_since.get(original["hoster_id"])
    if not (copy["copy_kind"] == "live" and copy["synced_at"] and original["status"] in UP
            and since and time.time() - since > SILENT
            and fleet.hoster_state(copy["hoster_id"])["ok"]):
        return False
    # The hoster's agent may be down while Minecraft itself is fine.
    return not routing.answers("java", f"{_hoster(original)['host']}:{original['host_port']}")


def _due(copy, original) -> bool:
    if copy["copy_step"] == "sync" and original and _should_take_over(copy, original):
        return True
    if time.time() < _not_before.get(copy["id"], 0):
        return False
    return copy["copy_step"] != "sync" or time.time() - copy["synced_at"] > INTERVAL


def _tidy(copies):
    """Tell hosters which servers are standing by. This also catches an original
    whose machine comes back after the copy has taken over: it is stopped."""
    by_id = {c["id"]: c for c in copies}
    busy = {c["id"] for c in copies if c["copy_step"] != "sync" or c["id"] in _working}
    busy |= {by_id[i]["copy_of"] for i in busy}
    for row in db.all("SELECT * FROM servers"):
        snap = fleet.hoster_state(row["hoster_id"])
        live = snap["servers"].get(row["hoster_server_id"]) if snap["ok"] else None
        if not live or row["id"] in busy:
            continue
        wanted = row["copy_kind"] == "live"
        if bool(live.get("standby")) == wanted and not (wanted and live["status"] in UP):
            continue
        listing = _get(row["copy_of"])["listing_id"] if wanted and _get(row["copy_of"]) \
            else row["listing_id"]
        try:
            _remote(row).standby(wanted, listing)
        except HosterError:
            pass


def tick():
    for h in db.all("SELECT id FROM hosters"):
        snap = fleet.hoster_state(h["id"])
        if snap["ok"] or not snap.get("silent"):
            _silent_since.pop(h["id"], None)
        else:
            _silent_since.setdefault(h["id"], time.time())
    copies = db.all("SELECT * FROM servers WHERE copy_kind!=''")
    _tidy(copies)
    sources = {c["copy_of"] for c in copies if c["id"] in _working}
    for copy in copies:
        if copy["id"] in _working or copy["copy_of"] in sources:
            continue                        # one at a time per original
        if _due(copy, _get(copy["copy_of"])):
            sources.add(copy["copy_of"])
            _working[copy["id"]] = {}
            _pool.submit(_work, copy["id"])


def _loop():
    while True:
        try:
            tick()
        except Exception as exc:
            print(f"[site] copies: {exc!r}", flush=True)
        time.sleep(2)


def start():
    threading.Thread(target=_loop, daemon=True).start()


# ---------------------------------------------------------- asked for by people

def unlink(server) -> str:
    """Unlink the server someone is looking at. Returns what happens now."""
    copy = server if server["copy_kind"] == "live" else live_copy(server["id"])
    if not copy:
        raise CopyError("This server has no live copy.")
    original = _get(copy["copy_of"])
    if copy["id"] == server["id"]:
        step, text = "drop", f"{original['name']} carries on by itself."
        run = 0
    else:
        if not copy["synced_at"]:
            raise CopyError("The copy isn't complete yet. Unlink it once it is.")
        for row in (original, copy):
            if not fleet.poll(_hoster(row))["ok"]:
                raise CopyError(f"{_hoster(row)['name']} can't be reached right now.")
        step, text = "switch", f"{original['name']} is moving to {_hoster(copy)['name']}."
        run = int(fleet.describe(original)["status"] in UP)
    if not db.run("UPDATE servers SET copy_step=?, copy_run=?, copy_error='' WHERE id=? AND copy_step='sync'",
                  step, run, copy["id"]).rowcount:
        raise CopyError("These servers are already changing places. Give it a moment.")
    _not_before.pop(copy["id"], None)
    return text


def _progress(copy) -> str:
    p = _working.get(copy["id"]) or {}
    return f", {min(99, 100 * p['done'] // p['total'])}%" if p.get("total") else ""


def overlay(server, live) -> dict:
    """What `live` (from fleet.describe) should say for a copy or its original."""
    mine = server["copy_kind"] != ""
    copy = server if mine else live_copy(server["id"])
    live["link"], live["held"] = None, False
    live["can"]["unlink"] = False
    if not copy:
        return live
    other = _get(copy["copy_of"] if mine else copy["id"])
    if not other:
        return live
    where = _hoster(other)["name"]
    moving = copy["copy_step"] in ("switch", "start", "failover")
    if mine or moving:
        live["can"], live["held"] = dict.fromkeys(live["can"], False), True
    if mine and live["status"] not in ("missing", "unreachable"):
        ready = copy["copy_kind"] == "live" and copy["synced_at"]
        live.update(label="Standing by" if ready else "Copying", tone="ok" if ready else "busy",
                    busy=not ready, phase=None if ready else f"Copying files from {other['name']}"
                                                             f"{_progress(copy)}")
    if moving:
        target = _hoster(server if copy["copy_step"] != "switch" or mine else other)["name"]
        if mine and copy["copy_step"] != "switch":
            target = where
        end = (_working.get(copy["id"]) or {}).get("restart_at")
        when = f"Players were told it restarts in {max(0, round(end - time.time()))} seconds." if end \
            else "Players can rejoin in a moment."
        live.update(label="Moving", tone="busy", phase=f"Moving to {target}{_progress(copy)}. {when}",
                    busy=True)
    if mine and copy["copy_error"]:
        live["error"] = copy["copy_error"]
    if copy["copy_kind"] == "live":
        live["can"]["unlink"] = not moving and copy["copy_step"] != "drop" \
            and (mine or bool(copy["synced_at"]))
        live["link"] = {
            "is_copy": mine, "other": other["id"], "name": other["name"], "hoster": where,
            "synced": copy["synced_at"] or None, "error": copy["copy_error"] or None}
    return live
