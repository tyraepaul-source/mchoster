"""Client for the hoster agents' token-authenticated API."""
import json
import urllib.error
import urllib.request
from urllib.parse import quote, urlencode


class HosterError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status          # None: the hoster could not be reached

    @property
    def unreachable(self):
        return self.status is None


class Part:
    """The next `left` bytes of a file, for sending: a request takes a file to its end."""

    def __init__(self, fh, left):
        self.fh, self.left = fh, left

    def read(self, n=-1) -> bytes:
        data = self.fh.read(self.left if n < 0 else min(n, self.left))
        self.left -= len(data)
        return data


def _open(hoster, method, path, query=None, body=None, length=None, timeout=20):
    host = f"[{hoster['host']}]" if ":" in hoster["host"] else hoster["host"]
    url = f"http://{host}:{hoster['port']}/v1{path}"
    if query:
        url += "?" + urlencode(query)
    headers = {"Authorization": f"Bearer {hoster['token']}"}
    if isinstance(body, dict):
        body = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    elif body is not None:
        headers["Content-Type"] = "application/octet-stream"
        headers["Content-Length"] = str(length)
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")
        try:
            detail = json.loads(detail)["error"]
        except (ValueError, KeyError, TypeError):
            detail = f"unexpected answer from the hoster (HTTP {exc.code})"
        raise HosterError(detail, exc.code) from exc
    except (OSError, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        text = "timed out" if isinstance(reason, TimeoutError) else \
            getattr(reason, "strerror", None) or str(reason)
        raise HosterError(f"{hoster['name']} can't be reached ({text})") from exc


def call(hoster, method, path, query=None, body=None, **kw) -> dict:
    try:
        with _open(hoster, method, path, query, body, **kw) as resp:
            return json.loads(resp.read() or b"{}")
    except HosterError:
        raise
    except (OSError, ValueError) as exc:
        raise HosterError(f"{hoster['name']} sent an incomplete answer") from exc


def overview(hoster, timeout=6) -> dict:
    try:
        return call(hoster, "GET", "/overview", timeout=timeout)
    except HosterError as exc:
        if exc.status == 404:
            raise HosterError("this hoster runs an older version of mchoster - update its files "
                              "and run ./mchoster-hoster restart", 404) from exc
        raise


class Remote:
    """One server on its hoster."""

    def __init__(self, hoster, sid, unlocked=False):
        self.hoster, self.base = hoster, f"/servers/{quote(sid or '-', safe='')}"
        self.unlocked = {"unlocked": 1} if unlocked else {}      # may change managed files

    def _call(self, method, path="", query=None, body=None, **kw):
        return call(self.hoster, method, self.base + path, query, body, **kw)

    def action(self, name, **body):
        return self._call("POST", f"/{name}", body=body)

    def delete(self):
        return self._call("DELETE", timeout=60)

    def console(self, n=200):
        return self._call("GET", "/console", {"tail": n})["lines"]

    def command(self, text):
        return self._call("POST", "/console", body={"command": text})

    def files(self, path):
        return self._call("GET", "/files", {"path": path, **self.unlocked})["entries"]

    def download(self, path):
        """An open response to stream from; the caller closes it."""
        return _open(self.hoster, "GET", self.base + "/file", {"path": path}, timeout=60)

    def upload(self, path, stream, length):
        return self._call("PUT", "/file", {"path": path, **self.unlocked}, stream, length=length, timeout=600)

    def begin_file(self, path, size):
        """For a large file: the id to send its pieces under."""
        return self._call("POST", "/piece", {"path": path, **self.unlocked}, {"size": size})["id"]

    def file_piece(self, path, uid, at, stream, length):
        return self._call("PUT", "/piece", {"path": path, "id": uid, "at": at, **self.unlocked}, Part(stream, length),
                          length=length, timeout=600)

    def drop_file(self, uid):
        return self._call("DELETE", "/piece", {"id": uid})

    def delete_file(self, path):
        return self._call("DELETE", "/file", {"path": path, **self.unlocked})

    def mkdir(self, path):
        return self._call("POST", "/folder", {"path": path, **self.unlocked})

    def folder_zip(self, path, start=False, names=()):
        """{"state": working|ready|none, ...} of a folder as a .zip, or only of `names` in it.
        Starting says what to ask for afterwards as "result"."""
        if start:
            return self._call("POST", "/folder-zip", body={"path": path, **({"names": names} if names else {})})
        return self._call("GET", "/folder", {"path": path})

    def look_into(self, path):
        return self._call("GET", "/unzip", {"path": path}, timeout=60)

    def unzip(self, **wishes):
        return self._call("POST", "/unzip", self.unlocked, body=wishes)

    def unzipping(self):
        """{"working": bool, "error": why the last one failed}"""
        return self._call("GET", "/unzip")

    def open_folder_zip(self):
        """An open response to stream from; the caller closes it."""
        return _open(self.hoster, "GET", self.base + "/folder", {"get": 1}, timeout=120)

    def resize(self, size):
        return self._call("POST", "/size", body=size, timeout=60)

    def rename_file(self, path, to):
        return self._call("POST", "/rename", self.unlocked, body={"from": path, "to": to})

    def copy_file(self, path, to):
        return self._call("POST", "/copy", self.unlocked, body={"from": path, "to": to}, timeout=600)

    def mods(self):
        return self._call("GET", "/mods", timeout=60)

    def answer(self, question, accept, key):
        return self._call("POST", "/answer", body={"id": question, "accept": accept, "curseforge_key": key})

    def fix_by_asking(self, ask):
        return self._call("POST", "/fixing", body={"ask": ask})

    def set_mod(self, file, enabled):
        return self._call("POST", "/mods", body={"file": file, "enabled": enabled})

    def install_mod(self, wanted):
        return self._call("POST", "/mods/install", body=wanted, timeout=300)

    def plugins(self):
        return self._call("GET", "/plugins", timeout=60)["plugins"]

    def change_plugin(self, **change):
        return self._call("POST", "/plugins", body=change)

    def install_plugin(self, wanted):
        return self._call("POST", "/plugins/install", body=wanted, timeout=300)

    def datapacks(self):
        return self._call("GET", "/datapacks", timeout=60)["datapacks"]

    def change_datapack(self, **change):
        return self._call("POST", "/datapacks", body=change, timeout=300)

    def install_datapack(self, wanted):
        return self._call("POST", "/datapacks/install", body=wanted, timeout=300)

    def upload_datapack(self, file, stream, length):
        return self._call("PUT", "/datapacks", {"file": file}, stream, length=length, timeout=600)

    def properties(self):
        return self._call("GET", "/properties")["properties"]

    def set_properties(self, changes):
        return self._call("POST", "/properties", body=changes)

    # ---- newer versions of modpacks and mods, see packs.py

    def mod_files(self, prints):
        return self._call("GET", "/mods", {"files": 1, **({"prints": 1} if prints else {})}, timeout=120)

    def update_pack(self, **wishes):
        return self._call("POST", "/pack-update", body=wishes, timeout=60)

    def sleep(self, mode):
        return self._call("POST", "/sleep", body={"mode": mode})

    def pack_hints(self):
        return self._call("GET", "/pack-hints", timeout=60)

    def pack_is(self, pack):
        return self._call("POST", "/pack-is", body={"modpack": pack})

    def players_pack(self):
        return self._call("GET", "/players-pack", timeout=60)

    def build_players_pack(self, **details):
        return self._call("POST", "/players-pack", body=details, timeout=900)

    def open_players_pack(self, sign, kind):
        """An open response to stream from; the caller closes it."""
        return _open(self.hoster, "GET", self.base + "/players-pack", {"sign": sign, "kind": kind}, timeout=120)

    def server_pack(self, start=False):
        return self._call("POST" if start else "GET", "/server-pack")

    def open_server_pack(self):
        return _open(self.hoster, "GET", self.base + "/server-pack", {"get": 1}, timeout=120)

    # ---- a server brought along, see imports.py

    def incoming(self, done=False, error=""):
        """{"waiting", "got"}: how much of the file is there."""
        if done or error:
            return self._call("POST", "/incoming", body={"error": error} if error else {})
        return self._call("GET", "/incoming")

    def send_piece(self, at, stream, length):
        return self._call("PUT", "/incoming", {"at": at}, Part(stream, length), length=length, timeout=600)

    # ---- between Paper and Folia

    def software(self):
        return self._call("GET", "/software", timeout=60)

    def move_software(self, **wishes):
        return self._call("POST", "/software", body=wishes, timeout=60)

    # ---- the map on its public page, see pages.py

    def map(self):
        return self._call("GET", "/map")

    def set_map(self, on, live=False):
        return self._call("POST", "/map", body={"on": on, "live": live})

    def live(self):
        """Where its players are: {"state", "players": [{"name", "x", "y", "z", "world"}]}."""
        return self._call("GET", "/live", timeout=40)

    def biomes(self, name):
        """An open response, as for tile()."""
        return _open(self.hoster, "GET", self.base + "/biomes", {"name": name})

    def tile(self, name):
        """An open response to stream from; the caller closes it."""
        return _open(self.hoster, "GET", self.base + "/tile", {"name": name})

    # ---- backups, see backups.py

    def backups(self):
        return self._call("GET", "/backups")

    def backup(self, **wishes):
        return self._call("POST", "/backups", body=wishes)

    def open_backup(self, name, outside=False):
        """An open response to stream from; the caller closes it."""
        return _open(self.hoster, "GET", self.base + "/backup",
                     {"name": name, **({"outside": 1} if outside else {})}, timeout=120)

    def remove_backup(self, name, outside=False):
        return self._call("DELETE", "/backup", {"name": name, **({"outside": 1} if outside else {})})

    def send_backup(self, name, stream, length):
        return self._call("PUT", "/backup", {"name": name}, stream, length=length, timeout=600)

    def restore(self, name, outside=False):
        return self._call("POST", "/restore", body={"name": name, "outside": outside})

    def start_export(self, stop):
        return self._call("POST", "/exported", body={"stop": stop})

    def open_export(self):
        return _open(self.hoster, "GET", self.base + "/exported", timeout=120)

    # ---- copying, see copies.py

    def info(self):
        return self._call("GET")

    def export(self):
        return self._call("GET", "/export")

    def listing(self):
        return self._call("GET", "/listing", timeout=300)

    def pack(self, paths):
        """An open response with these files; the caller closes it."""
        return _open(self.hoster, "POST", self.base + "/pack", body={"paths": paths}, timeout=120)

    def plan(self, listing):
        return self._call("POST", "/plan", body=listing, timeout=300)["need"]

    def unpack(self, stream, length):
        return self._call("PUT", "/unpack", body=stream, length=length, timeout=600)

    def apply(self, packfix, loose):
        return self._call("POST", "/apply", body={"packfix": packfix, "loose": loose}, timeout=600)

    def freeze(self, on):
        return self._call("POST", "/freeze", body={"on": on}, timeout=120)["running"]

    def standby(self, on, listing_id=None):
        return self._call("POST", "/standby", body={"on": on, "listing_id": listing_id})
