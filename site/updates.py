"""New versions: noticing them, and bringing the hosters and the site to them.

The hosters go first, one after the other, then the site. Each one checks the new
version before touching anything and goes back by itself if it doesn't come up
(updater.py). The first failure ends the whole update, so a bad release reaches
one machine at most. Newer hosters work with an older site, never the other way
round, which is why the site is last.
"""
import sys
import threading
import time

import config as site_cfg
import db
import fleet
import hosters as hoster_api
from hosters import HosterError

sys.path.append(str(site_cfg.PROJECT_DIR))
import updater
from updater import UpdateError, number

VERSION = updater.installed()        # read once: what runs, not what is on disk by now
FOUND = site_cfg.DATA_DIR / "update.json"
RUN = site_cfg.DATA_DIR / "update-run.json"
EVERY = 6 * 3600
ABLE = (0, 5, 0)                     # the first hoster version that updates itself

_worker: threading.Thread | None = None
_lock = threading.Lock()


def check() -> dict:
    """Ask GitHub now."""
    found = {k: v for k, v in updater.release().items() if k in ("version", "page")}
    found["at"] = time.time()
    updater.write_json(FOUND, found)
    return found


def latest() -> dict:
    return updater.read_json(FOUND) or {"version": VERSION, "page": "", "at": 0}


def _loop():
    time.sleep(15)
    while True:
        wait = EVERY
        if time.time() - latest()["at"] > EVERY:
            try:
                check()
            except (UpdateError, OSError) as exc:
                print(f"[site] looking for updates: {exc}", flush=True)
                wait = 1800
        time.sleep(wait)


def start():
    threading.Thread(target=_loop, daemon=True).start()


def target() -> str:
    """The version everything should have: never older than this site."""
    return max(latest()["version"], VERSION, key=number)


def machines() -> list[dict]:
    """Every hoster, and what an update would do with it."""
    out = []
    for h in db.all("SELECT * FROM hosters ORDER BY name COLLATE NOCASE"):
        snap = fleet.hoster_state(h["id"])
        version = snap["capacity"].get("version") or ""
        out.append({
            "id": h["id"], "name": h["name"], "version": version, "ok": snap["ok"],
            "current": number(version) >= number(target()), "able": number(version) >= ABLE,
            "stops": snap["capacity"].get("backend") == "process"})
    return out


def pending() -> bool:
    return number(VERSION) < number(target()) or any(
        m["ok"] and not m["current"] and m["able"] for m in machines())


# ---------------------------------------------------------------- the update

def progress() -> dict | None:
    """The last update: {"version", "state": working|done|failed, "text", "steps"}"""
    run = updater.read_json(RUN)
    if not run or run["state"] in ("done", "failed"):
        return run
    if run["state"] == "site":
        mine = updater.status("site") or {}
        if mine.get("version") != run["version"]:
            return {**run, "state": "working", "text": "Updating the site"}
        run.update(state=mine["state"], text=mine["text"] if mine["state"] == "failed"
                   else f"Updating the site: {mine['text'].lower()}")
        if mine["state"] != "working":
            if mine["state"] == "done":
                run["text"] = f"mchoster {run['version']} is installed."
            updater.write_json(RUN, run)
        return run
    if not (_worker and _worker.is_alive()):
        run.update(state="failed", text="The site was restarted in the middle. Machines that were done "
                                        "stay updated; start again for the rest.")
        updater.write_json(RUN, run)
        return run
    return {**run, "state": "working"}


def begin(router: bool, by: str):
    global _worker
    with _lock:
        if (progress() or {}).get("state") == "working":
            raise UpdateError("An update is already running.")
        if not pending():
            raise UpdateError("Everything is up to date.")
        if db.one("SELECT 1 FROM servers WHERE copy_step IN ('switch', 'start', 'failover')"):
            raise UpdateError("A server is moving to another machine. Try again when that is done.")
        run = {"version": target(), "state": "hosters", "text": "Starting", "router": router, "steps": {}}
        updater.write_json(RUN, run)
        _worker = threading.Thread(target=_run, args=(run, by), daemon=True)
        _worker.start()


def _run(run, by):
    def save(text, **more):
        run.update(text=text, **more)
        updater.write_json(RUN, run)
    version = run["version"]
    db.audit(by, "update.start", version)
    try:
        for h in db.all("SELECT * FROM hosters ORDER BY name COLLATE NOCASE"):
            def step(state, text):
                run["steps"][str(h["id"])] = {"state": state, "text": text}
                save(f"Updating {h['name']}")
            _hoster(h, version, step)
        if number(VERSION) < number(version):
            save("Updating the site", state="site")
            updater.begin("site", version, run["router"])
        else:
            save("Every hoster that could be reached is up to date.", state="done")
    except (HosterError, UpdateError, OSError) as exc:
        save(f"{exc}", state="failed")
        db.audit("system", "update.failed", f"{version}: {exc}"[:500])
    except Exception as exc:
        print(f"[site] update: {exc!r}", flush=True)
        save("Something went wrong. The site's log has the details.", state="failed")


def _hoster(h, version, step):
    state = fleet.poll(h)
    if not state["ok"]:
        return step("skipped", "Can't be reached, so it keeps its version. Update again when it is back.")
    before = state["capacity"].get("version", "")
    if number(before) >= number(version):
        return step("done", f"Has {before}")
    if number(before) < ABLE:
        return step("skipped", "Too old to do this by itself. Run ./start-hoster update there once.")
    up = {sid for sid, s in state["servers"].items() if s["status"] in ("running", "starting")}
    step("working", "Starting")
    hoster_api.call(h, "POST", "/update", body={"version": version}, timeout=30)
    deadline = time.time() + 900
    while True:
        time.sleep(2)
        state = fleet.poll(h)
        if state["ok"]:
            c, how = state["capacity"], state["capacity"].get("update") or {}
            if how.get("state") == "failed" and how.get("version") == version:
                step("failed", how["text"])
                raise UpdateError(f"{h['name']} was not updated: {how['text'].rstrip('.')}. The update stopped there.")
            if c.get("version") == version and how.get("state") != "working":
                break
            step("working", how.get("text") or "Working")
        if time.time() > deadline:
            step("failed", "No answer after 15 minutes")
            raise UpdateError(f"{h['name']} didn't finish. Look at logs/update.log on that machine.")
    # Minecraft keeps running next to the agent. Make sure before going on.
    deadline = time.time() + 120
    while lost := [s for sid, s in state["servers"].items()
                   if sid in up and s["status"] not in ("running", "starting")]:
        if time.time() > deadline:
            step("failed", "Updated, but a server stopped")
            raise UpdateError(f"{h['name']} is updated, but {len(lost)} of its servers stopped. "
                              "The site was left as it is; look at that first.")
        time.sleep(4)
        state = fleet.poll(h)
    step("done", f"Updated from {before} to {version}")
