#!/usr/bin/env python3
"""Updates this folder to a release of mchoster, or leaves it as it was.

    updater.py apply site|hoster [VERSION] [--router]
    updater.py recover              put the old version back after an interrupted update
    updater.py selftest site|hoster used on a new version before it is installed

1. Download the release from GitHub and compare its checksum.
2. Unpack it to one side and see that it starts there, with copies of this
   folder's settings and database.
3. Save the current version, then put the new files in place one by one.
4. Restart. If it doesn't come up, put the old version back and start that.

Settings, databases and servers' files are never part of a release. In a git
clone, step 3 is a fast-forward to the release, so git stays in order.
Standard library only; runs apart from the program it restarts.
"""
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WORK = ROOT / ".update"
REPO = "tyraepaul-source/mchoster"
# Only the person running mchoster can set these, for testing a release.
API = os.environ.get("MCHOSTER_API", f"https://api.github.com/repos/{REPO}")
GIT = os.environ.get("MCHOSTER_GIT", f"https://github.com/{REPO}.git")
ASSET = "mchoster.tar.gz"
MAX_SIZE = 100 << 20
KEEP = {"site-data", "hoster-data", "logs", ".update", ".git", ".venv"}
KEEP_FILES = {"site/config.json", "hoster/config.json"}
VERSION_RE = re.compile(r"\d{1,4}\.\d{1,4}\.\d{1,4}")


class UpdateError(Exception):
    pass


def number(version) -> tuple:
    return tuple(int(n) for n in version.split(".")) if VERSION_RE.fullmatch(version or "") else (0,)


def installed(folder=None) -> str:
    try:
        return ((folder or ROOT) / "VERSION").read_text().strip()
    except OSError:
        return "0.0.0"


# ---------------------------------------------------------------- the release

def _get(url, limit, accept="application/vnd.github+json") -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "mchoster", "Accept": accept})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = resp.read(limit + 1)
    except OSError as exc:
        raise UpdateError(f"GitHub can't be reached ({getattr(exc, 'reason', exc)})") from exc
    if len(data) > limit:
        raise UpdateError("the download is larger than expected")
    return data


def release(version=None) -> dict:
    """{"version", "page", "url", "sha256"} of the newest release, or a given one."""
    if version and not VERSION_RE.fullmatch(version):
        raise UpdateError("invalid version")
    try:
        data = json.loads(_get(f"{API}/releases/" + (f"tags/v{version}" if version else "latest"), 4 << 20))
        found = data["tag_name"].removeprefix("v")
        asset = next(a for a in data["assets"] if a["name"] == ASSET)
        kind, _, digest = (asset.get("digest") or "").partition(":")
    except (ValueError, KeyError, TypeError, AttributeError, StopIteration) as exc:
        raise UpdateError("the release on GitHub is not complete") from exc
    if not VERSION_RE.fullmatch(found) or (version and found != version):
        raise UpdateError("the release on GitHub has an unexpected version")
    if kind != "sha256" or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise UpdateError("the release on GitHub has no checksum")
    return {"version": found, "page": str(data.get("html_url", "")), "sha256": digest,
            "url": asset["browser_download_url"]}


def unpack(rel) -> Path:
    data = _get(rel["url"], MAX_SIZE, "application/octet-stream")
    if hashlib.sha256(data).hexdigest() != rel["sha256"]:
        raise UpdateError("the download is damaged (its checksum doesn't match)")
    stage = WORK / "new"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    archive = WORK / ASSET
    archive.write_bytes(data)
    try:
        with tarfile.open(archive) as tar:
            for m in tar:                                # plain files that stay inside, only
                if not (m.isfile() or m.isdir()) or m.name.startswith("/") or ".." in m.name.split("/"):
                    raise UpdateError(f"the release contains something unexpected ({m.name[:80]})")
                m.mode = 0o755 if m.isdir() or m.mode & 0o100 else 0o644
                tar.extract(m, stage, **({"filter": "data"} if hasattr(tarfile, "data_filter") else {}))
    except (tarfile.TarError, OSError) as exc:
        raise UpdateError(f"the download can't be unpacked ({exc})") from exc
    finally:
        archive.unlink()
    new = stage / "mchoster"
    if installed(new) != rel["version"]:
        raise UpdateError("the download holds a different version than announced")
    for path in files(new):
        if path.split("/")[0] in KEEP or path in KEEP_FILES:
            raise UpdateError(f"the release would overwrite {path}")
    return new


def files(folder) -> list[str]:
    return sorted(str(p.relative_to(folder)) for p in folder.rglob("*")
                  if p.is_file() and not p.is_symlink() and "__pycache__" not in p.parts)


# -------------------------------------------------------------- trying it out

def copy_database(target: Path):
    source = ROOT / "site-data" / "mchoster.db"
    if source.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        a, b = sqlite3.connect(source, timeout=30), sqlite3.connect(target)
        with contextlib.closing(a), contextlib.closing(b):
            a.backup(b)                                  # consistent, also while in use
        target.chmod(0o600)


def parts() -> list[str]:
    """What this folder is used for: a hoster and the site can share one."""
    return [p for p in ("site", "hoster") if (ROOT / p / "config.json").exists()]


def try_out(new: Path):
    copies = []
    try:
        for part in parts():
            shutil.copy2(ROOT / part / "config.json", new / part / "config.json")
            copies.append(new / part / "config.json")
            if part == "site":
                copies.append(new / "site-data")
                copy_database(new / "site-data" / "mchoster.db")
            venv = ROOT / ".venv" / "bin" / "python"     # the site's own Python, if it has one
            python = str(venv) if part == "site" and venv.exists() else sys.executable
            r = subprocess.run([python, "-B", str(new / "updater.py"), "selftest", part], cwd=new,
                               capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL)
            if r.returncode:
                print(r.stdout, r.stderr, flush=True)
                last = (r.stderr.strip() or "it stopped without a message").splitlines()[-1]
                raise UpdateError(f"the new version doesn't work on this machine: {last[:300]}")
    finally:
        for path in copies:
            shutil.rmtree(path) if path.is_dir() else path.unlink(missing_ok=True)


def selftest(part):
    sys.path.insert(0, str(ROOT / part))
    if part == "hoster":
        import agent
        agent.load_state()
    else:
        import app
        for name in app.app.jinja_env.list_templates():
            app.app.jinja_env.get_template(name)
        answer = app.app.test_client().get("/login").status_code
        if answer != 200:
            sys.exit(f"the login page answers {answer}")


# ----------------------------------------------------------- putting in place

MARK = WORK / "installing.json"       # exists only while files are being replaced
LAST = WORK / "last.json"             # how to go back from the installed version


def _git(*args) -> str:
    r = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, timeout=300,
                       stdin=subprocess.DEVNULL, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    if r.returncode:
        raise UpdateError(f"git: {(r.stderr or r.stdout).strip()[-300:]}")
    return r.stdout.strip()


def write_json(path: Path, data):
    tmp = path.with_suffix(".tmp")
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
        json.dump(data, fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _put(source: Path, target: Path):
    """Replace one file so that it is always either the old or the new one."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.mchoster-new")
    shutil.copy2(source, tmp)
    with open(tmp, "rb") as fh:
        os.fsync(fh.fileno())
    os.replace(tmp, target)


def back_up(new: Path) -> dict:
    """Save what is about to change. Returns how to undo it."""
    old = installed()
    save = WORK / f"backup-{old}-{time.time_ns()}"
    save.mkdir(mode=0o700)
    if (ROOT / "site" / "config.json").exists():
        copy_database(save / "mchoster.db")              # for a person; never put back by itself
        shutil.copy2(ROOT / "site" / "config.json", save / "site-config.json")
    for stale in sorted(WORK.glob("backup-*"), key=lambda p: p.stat().st_mtime)[:-3]:
        shutil.rmtree(stale, ignore_errors=True)
    undo = {"version": old, "backup": str(save)}
    if (ROOT / ".git").exists():
        return {**undo, "git": _git("rev-parse", "HEAD")}
    # Files the last update brought that this one no longer has can go.
    before = set((read_json(LAST) or {}).get("files", []))
    fresh = files(new)
    gone = [p for p in sorted(before - set(fresh)) if (ROOT / p).is_file()]
    had = [p for p in fresh if (ROOT / p).is_file()] + gone
    for path in had:
        (save / "code" / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / path, save / "code" / path)
    return {**undo, "had": had, "added": [p for p in fresh if p not in had], "gone": gone, "files": fresh}


def check_git(version) -> str:
    """The release's commit, if this clone can simply move forward to it."""
    if _git("status", "--porcelain", "--untracked-files=no"):
        raise UpdateError("this folder is a git clone with changes of your own. Commit or undo them first")
    _git("fetch", "--quiet", "--no-tags", GIT, f"refs/tags/v{version}")
    commit = _git("rev-parse", "FETCH_HEAD^{commit}")
    try:
        _git("merge-base", "--is-ancestor", "HEAD", commit)
    except UpdateError as exc:
        raise UpdateError("this folder is a git clone that has gone its own way, so it has to be "
                          "updated by hand") from exc
    return commit


def install(new: Path, version):
    commit = check_git(version) if (ROOT / ".git").exists() else None
    undo = back_up(new)
    write_json(MARK, undo)
    try:
        if commit:
            _git("merge", "--ff-only", "--quiet", commit)
        else:
            for path in undo["files"]:
                _put(new / path, ROOT / path)
            for path in undo["gone"]:
                (ROOT / path).unlink(missing_ok=True)
    except BaseException:
        put_back(undo)
        raise
    write_json(LAST, undo)
    MARK.unlink()


def put_back(undo):
    write_json(MARK, undo)
    if undo.get("git"):
        # The clone had no changes of its own when this began.
        (ROOT / ".git" / "index.lock").unlink(missing_ok=True)
        _git("reset", "--hard", "--quiet", undo["git"])
    else:
        for path in undo["had"]:
            _put(Path(undo["backup"]) / "code" / path, ROOT / path)
        for path in undo["added"]:
            (ROOT / path).unlink(missing_ok=True)
    LAST.unlink(missing_ok=True)
    MARK.unlink()


# ------------------------------------------------------------------- the whole

@contextlib.contextmanager
def alone():
    WORK.mkdir(mode=0o700, exist_ok=True)
    with open(WORK / "lock", "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise UpdateError("another update is running in this folder") from exc
        yield


def status(part) -> dict | None:
    """{"version", "state": working|done|failed, "text", "at"} of the last update."""
    data = read_json(WORK / f"status-{part}.json")
    if data and data["state"] == "working":
        try:
            os.kill(data["pid"], 0)
        except (OSError, KeyError):
            data.update(state="failed", text="The update was interrupted. The old version is put back "
                                             "at the next start.")
    return data


def restart(part) -> str | None:
    """What went wrong, or None if it came up."""
    script = ROOT / f"mchoster-{part}"
    if not script.exists():                              # an old version that was put back
        script = ROOT / f"start-{part}"
    try:
        r = subprocess.run([str(script), "restart"], capture_output=True, text=True,
                           timeout=420, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"{script.name}: {exc}"
    print(r.stdout, r.stderr, flush=True)                # goes to logs/update.log
    if r.returncode:
        return re.sub(r"\x1b\[[\d;]*m", "", r.stderr).strip()[-300:] or "it did not start"
    return None


def router_is_old() -> bool:
    """Whether the running router (if any) was started from other files than these."""
    running = read_json(ROOT / "site-data" / "router-status.json")
    if not running or time.time() - running.get("at", 0) > 15:
        return False
    now = hashlib.sha256(b"".join(p.read_bytes() for p in sorted((ROOT / "router").glob("*.py")))).hexdigest()
    return running.get("files") != now


def apply(part, version=None, router=False):
    def say(text, state="working"):
        print(f"{time.strftime('%F %T')} {part}: {text}", flush=True)
        write_json(WORK / f"status-{part}.json", {
            "version": version, "state": state, "text": text, "at": time.time(), "pid": os.getpid()})
    with alone():
        try:
            say("Looking for the release")
            rel = release(version)
            version = rel["version"]
            old = installed()
            if number(version) < number(old):
                raise UpdateError(f"{version} is older than the installed {old}")
            if number(version) > number(old):
                say("Downloading")
                new = unpack(rel)
                say("Checking that it works here")
                try_out(new)
                say("Installing")
                install(new, version)
                shutil.rmtree(WORK / "new", ignore_errors=True)
            # else: a hoster or site sharing this folder has already brought it
            say("Restarting")
            problem = restart(part)
            if problem:
                undo = read_json(LAST)
                if not undo or installed() != version:
                    raise UpdateError(f"{version} did not start: {problem}")
                say("It did not start. Putting the old version back")
                put_back(undo)
                again = restart(part)
                raise UpdateError(f"{version} did not start, so {undo['version']} was put back"
                                  + (", but that did not start either. " if again else ". ")
                                  + f"The details are in {ROOT}/logs/update.log")
            if router and router_is_old():
                say("Restarting the routing")
                if trouble := restart("router"):
                    print(trouble, flush=True)           # the site starts it again by itself
            say(f"{version} is installed", "done")
        except (UpdateError, OSError, subprocess.SubprocessError, sqlite3.Error) as exc:
            say(str(exc)[:600], "failed")
            return 1
    return 0


def recover():
    with alone():
        if undo := read_json(MARK):
            print(f"[update] an update was interrupted, putting {undo['version']} back", flush=True)
            put_back(undo)


def apart() -> list[str]:
    """What to put before a command that has to outlive the service this runs in:
    systemd ends everything a service started together with it."""
    try:
        ours = re.search(r"/mchoster-[a-z]+\.service", Path("/proc/self/cgroup").read_text())
    except OSError:
        return []
    if not ours:
        return []
    return ["systemd-run", *(["--user"] if os.geteuid() else []), "--scope", "--quiet", "--collect"]


def begin(part, version, router=False):
    """Start an update that outlives the calling program."""
    if not VERSION_RE.fullmatch(version):
        raise UpdateError("invalid version")
    if number(version) < number(installed()):
        raise UpdateError(f"{version} is older than the installed {installed()}")
    with alone():
        pass
    (ROOT / "logs").mkdir(exist_ok=True)
    write_json(WORK / f"status-{part}.json", {"version": version, "state": "working", "text": "Starting",
                                              "at": time.time(), "pid": os.getpid()})
    with open(ROOT / "logs" / "update.log", "a") as log:
        subprocess.Popen([*apart(), sys.executable, "-B", str(ROOT / "updater.py"), "apply", part, version,
                          *(["--router"] if router else [])], cwd=ROOT, stdin=subprocess.DEVNULL,
                         stdout=log, stderr=log, start_new_session=True)


def main(args):
    try:
        if args[:1] == ["recover"]:
            return recover()
        if len(args) >= 2 and args[1] in ("site", "hoster"):
            if args[0] == "selftest":
                return selftest(args[1])
            if args[0] == "apply":
                wanted = next((a for a in args[2:] if not a.startswith("--")), None)
                return apply(args[1], wanted, "--router" in args)
    except UpdateError as exc:
        sys.exit(f"[update] {exc}")
    sys.exit(__doc__)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
