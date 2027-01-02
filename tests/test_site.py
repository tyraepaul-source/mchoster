"""Site rules, against a throwaway database and faked hosters."""
import gzip
import hashlib
import hmac
import http.server
import io
import html
import json
import re
import sys
import socket
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "site"))
import config

TMP = tempfile.TemporaryDirectory()
config.CONFIG_PATH = Path(TMP.name, "config.json")
config.DATA_DIR = Path(TMP.name)
config.DB_PATH = Path(TMP.name, "test.db")
config.update(mode="public", registration_open=True, stripe_secret="sk", stripe_webhook_secret="wh")

import app as site
import auth
import backups
import captcha
import datapacks
import db
import fleet
import hosters
import imports
import kinds
import limits
import modpacks
import mods
import billing
import broken
import packs
import pages
import plugins
import properties
import provisioning
import server_zip
import sizes
import subscriptions
import theme
import webhooks
from werkzeug.datastructures import ImmutableMultiDict

auth.ITERATIONS = 1000
CAP = {"available_threads": 8, "available_ram_gb": 32, "available_disk_gb": 100, "isolated": True,
       **{f"{k}_{u}": 0 for k in ("total", "reserve", "allocated") for u in ("threads", "ram_gb", "disk_gb")}}


class Base(unittest.TestCase):
    def setUp(self):
        for t in ("orders", "servers", "listings", "hosters", "users", "user_groups"):
            db.run(f"DELETE FROM {t}")
        fleet._ready.set()
        auth.login_throttle._hits.clear()
        fleet._snap.clear()
        self.sent = []
        self.addCleanup(setattr, hosters, "call", hosters.call)
        self.addCleanup(setattr, fleet, "poll", fleet.poll)
        self.real_poll = fleet.poll
        hosters.call = lambda h, m, p, *a, **k: self.sent.append((m, p)) or {}
        fleet.poll = lambda h: fleet._snap.get(h["id"], {"ok": False, "error": "x"})

    def user(self, name, role="user", perms=()):
        return db.run("INSERT INTO users (username, password_hash, role, perms) VALUES (?,?,?,?)",
                      name, auth.hash_password("password1"), role, json.dumps(perms)).lastrowid

    def hoster(self, status="live", ok=True, **cap):
        hid = db.run("INSERT INTO hosters (name, host, token, status) VALUES ('h','127.0.0.1','t',?)",
                     status).lastrowid
        fleet._snap[hid] = {"ok": ok, "error": None, "at": time.time(), "asked": 0,
                            "capacity": {**CAP, **cap}, "servers": {}}
        return hid

    def plan(self, hoster_ids, price=500, per_user=1):
        return db.run("INSERT INTO listings (name, preset, version, vcpus, ram_gb, disk_gb, "
                      "price_cents, hoster_ids, per_user) VALUES ('p','vanilla','1.21.1',2,4,10,?,?,?)",
                      price, json.dumps(hoster_ids), per_user).lastrowid

    def client(self, name):
        c = site.app.test_client()
        c.token = re.search(r'name="csrf" value="([^"]+)"', c.get("/login").text)[1]
        self.assertEqual(self.post(c, "/login", username=name, password="password1").status_code, 302)
        c.token = re.search(r'name="csrf" content="([^"]+)"', c.get("/account").text)[1]
        return c

    @staticmethod
    def post(c, path, **data):
        return c.post(path, data={"csrf": c.token, **data})


class Placement(Base):
    def test_only_live_isolated_selected_hosters_with_room(self):
        good = self.hoster()
        others = [self.hoster("beta"), self.hoster("offline"), self.hoster(ok=False),
                  self.hoster(isolated=False), self.hoster(available_ram_gb=3)]
        self.hoster()  # fine, but not selected for the plan
        plan = db.one("SELECT * FROM listings WHERE id=?", self.plan([good, *others]))
        self.assertEqual([h["id"] for h in fleet.candidates(plan)], [good])


class Status(Base):
    def test_never_claims_what_nobody_confirmed(self):
        uid, hid = self.user("a"), self.hoster()
        sid = db.run("INSERT INTO servers (user_id, hoster_id, hoster_server_id, name, preset, "
                     "version, vcpus, ram_gb, disk_gb, status, created_at) VALUES "
                     "(?,?,'srv_x','s','vanilla','1',1,1,1,'running','2020-01-01')", uid, hid).lastrowid
        row = db.one("SELECT * FROM servers WHERE id=?", sid)
        self.assertEqual(fleet.describe(row)["status"], "missing")
        fleet._snap[hid]["ok"] = False
        self.assertEqual(fleet.describe(row)["status"], "unreachable")


class PublicPage(Base):
    def setUp(self):
        super().setUp()
        self.hid = self.hoster()
        self.sid = db.run("INSERT INTO servers (user_id, hoster_id, hoster_server_id, name, preset, version, vcpus, "
                          "ram_gb, disk_gb, status, host_port, web_page, created_at) VALUES (?,?,'srv_x','My world',"
                          "'paper','1.21.4',1,1,1,'running',25600,'localhost/server/abc','2020-01-01 00:00:00')",
                          self.user("a"), self.hid).lastrowid
        fleet._snap[self.hid]["servers"]["srv_x"] = {
            "status": "running", "error": None, "phase": None, "started_at": None, "live": {"players": {"online": 3, "max": 77}}}
        self.user("b")
        self.own, self.anyone = self.client("a"), site.app.test_client()
        pages._worlds.clear()
        hosters.call = lambda h, m, p, *a, **k: self.sent.append((m, p, k.get("body") or (a[1] if len(a) > 1 else None))) or {
            "tiles": {"0": {"0,0": 5}}, "spawn": [1, 2], "total": 1, "left": 0, "on": True, "secret": "x"}
        self.addCleanup(setattr, hosters, "_open", hosters._open)
        hosters._open = lambda h, m, p, q=None, **k: self.sent.append((p, q)) or io.BytesIO(b"PNG")

    def set(self, **form):
        return self.post(self.own, f"/servers/{self.sid}/page", **form)

    def test_as_before_until_somebody_changes_it(self):
        text = self.anyone.get("/server/abc").text
        for part in ("My world", "3 of 77", ":25600", "1.21.4"):
            self.assertIn(part, text)
        self.assertEqual(self.anyone.get("/server/abc/map.json").status_code, 404)
        self.assertEqual(self.anyone.get("/server/abc/tiles/0/0_0.png").status_code, 404)
        self.assertEqual(self.anyone.get("/server/abc/modpack.json").status_code, 404)

    def test_the_modpack_is_there_unless_turned_off(self):
        self.assertNotIn("Download the modpack", self.anyone.get("/server/abc").text)      # Paper has none
        db.run("UPDATE servers SET preset='fabric' WHERE id=?", self.sid)
        self.assertIn("Download the modpack", self.anyone.get("/server/abc").text)
        self.set(show="info")
        self.assertNotIn("Download the modpack", self.anyone.get("/server/abc").text)
        self.assertEqual(self.anyone.get("/server/abc/modpack").status_code, 404)
        self.set(show="map", pack="1")
        self.assertIn("Download the modpack", self.anyone.get("/server/abc").text)
        self.addCleanup(setattr, packs, "players", packs.players)
        packs.players = lambda srv, remote, kind=None: {"state": "working", "size": None, "kind": "modrinth", "sign": "secret"}
        self.assertEqual(self.anyone.get("/server/abc/modpack.json").json, {"state": "working", "size": None, "kind": "modrinth"})
        self.assertEqual(self.anyone.get("/server/abc/modpack").status_code, 502)

    def test_nobodys_name_is_given_away(self):
        fleet._snap[self.hid]["servers"]["srv_x"]["live"]["players"]["names"] = ["Alex"]
        self.set(show="map", players="1")
        self.assertNotIn("Alex", self.anyone.get("/server/abc/map.json").text)

    def test_shows_only_what_was_chosen(self):
        self.set(show="info", text="<b>Hello</b>\r\nthere")
        text = self.anyone.get("/server/abc").text
        self.assertIn("&lt;b&gt;Hello&lt;/b&gt;\nthere", text)
        for part in ("of 77", "Online", ":25600", "1.21.4"):
            self.assertNotIn(part, text)
        self.set(show="map")
        text = self.anyone.get("/server/abc").text
        self.assertIn('data-map="/server/abc"', text)
        for part in ("of 77", "Online", ":25600", "1.21.4"):
            self.assertNotIn(part, text)
        self.assertEqual(set(self.anyone.get("/server/abc/map.json").json), {"tiles", "spawn", "total", "left"})
        self.set(show="off")
        for path in ("", "/map.json", "/tiles/0/0_0.png"):
            self.assertEqual(self.anyone.get("/server/abc" + path).status_code, 404)

    def test_the_map(self):
        self.set(show="map", players="1")
        self.assertIn(("POST", "/servers/srv_x/map", {"on": True, "live": False}), self.sent)
        got = self.anyone.get("/server/abc/map.json").json
        self.assertEqual((got["tiles"], got["online"], got["players"]["online"]), ({"0": {"0,0": 5}}, True, 3))
        asked = len(self.sent)
        self.anyone.get("/server/abc/map.json")
        self.assertEqual(len(self.sent), asked, "many visitors, one question")
        self.assertEqual(self.anyone.get("/server/abc/tiles/2/-1_0.png?v=5").data, b"PNG")
        self.assertEqual(self.sent[-1], ("/servers/srv_x/tile", {"name": "2/-1_0"}))
        for bad in ("tiles/6/0_0.png", "tiles/0/x_0.png", "tiles/0/../../x.png", "other"):
            self.assertEqual(self.anyone.get("/server/abc/" + bad).status_code, 404)

    def test_the_live_map(self):
        where = [{"name": n, "x": 1.0, "y": 2.0, "z": 3.0, "world": "minecraft:overworld", "uuid": "secret"} for n in ("Ann", "Bob")]
        hosters.call = lambda h, m, p, *a, **k: self.sent.append((m, p, k.get("body") or (a[1] if len(a) > 1 else None))) or (
            {"state": "live", "players": where} if p.endswith("/live") else {"tiles": {}, "spawn": [1, 2], "total": 1, "left": 0})
        for on in (pages._seen, pages._asking):
            on.clear()
        fleet._snap[self.hid]["capacity"] = {}
        self.set(show="live")
        self.assertEqual(self.anyone.get("/server/abc/live.json").status_code, 404, "its hoster is too old")
        fleet._snap[self.hid]["capacity"] = {"live_map": True}
        self.set(show="live", players="1", hidden="bob, Eve", delay="7")
        self.assertIn(("POST", "/servers/srv_x/map", {"on": True, "live": True}), self.sent)
        got = self.anyone.get("/server/abc/live.json")
        self.assertEqual(got.json, {"state": "live", "players": [{"name": "Ann", "x": 1.0, "y": 2.0, "z": 3.0, "world": "minecraft:overworld"}]})
        asked = len(self.sent)
        self.anyone.get("/server/abc/live.json")
        self.assertEqual(len(self.sent), asked, "many visitors, one question")
        self.assertNotIn("of 77", self.anyone.get("/server/abc").text, "would tell that somebody is hidden")
        self.assertIsNone(self.anyone.get("/server/abc/map.json").json["players"])
        self.assertEqual(self.anyone.get("/server/abc/biomes/0_-1.json").status_code, 200)
        # only some, and back: who was hidden still is
        names = lambda: [p["name"] for p in self.anyone.get("/server/abc/live.json").json["players"]]
        for form, seen in (({"who": "only", "shown": "BOB"}, ["Bob"]), ({"who": "only", "shown": ""}, []), ({"who": "all", "shown": "Bob"}, ["Ann"])):
            self.set(show="live", hidden="bob", **form)
            self.assertEqual(names(), seen, form)
        # late
        self.set(show="live", delay="60")
        self.assertEqual(self.anyone.get("/server/abc/live.json").json, {"state": "late", "players": [], "left": 60})
        now = pages.time.time()
        pages._seen[self.sid].clear()
        pages._seen[self.sid].extend([(now - 500, "live", []), (now - 61, "live", where[:1]), (now - 30, "live", where), (now, "live", where)])
        self.assertEqual([p["name"] for p in self.anyone.get("/server/abc/live.json").json["players"]], ["Ann"])
        # what was chosen for it stays, but is only used there
        self.set(show="map")
        self.assertEqual(self.anyone.get("/server/abc/live.json").status_code, 404)
        self.assertEqual(pages.settings(db.one("SELECT * FROM servers"))["delay"], 60)
        for change in ("preset='folia'", "preset='paper', version='1.12.2'"):
            db.run(f"UPDATE servers SET {change} WHERE id=?", self.sid)
            self.set(show="live")
            self.assertEqual(self.anyone.get("/server/abc/live.json").status_code, 404, change)

    def test_who_and_what_may_be_set(self):
        self.assertEqual(self.post(self.client("b"), f"/servers/{self.sid}/page", show="map").status_code, 404)
        self.set(show="everything")
        db.run("UPDATE servers SET preset='bedrock' WHERE id=?", self.sid)
        self.set(show="map")
        self.assertEqual(db.one("SELECT page_cfg FROM servers")["page_cfg"], "")

    def test_a_hoster_is_told_again_if_it_missed_it(self):
        self.set(show="map")
        row, self.sent[:] = db.one("SELECT * FROM servers"), []
        hoster = db.one("SELECT * FROM hosters")
        for live in ({"map": True}, {}):                    # fine already; too old to know
            pages.sync(hoster, row, live)
        self.assertEqual(self.sent, [])
        pages.sync(hoster, row, {"map": False})
        self.assertEqual(self.sent, [("POST", "/servers/srv_x/map", {"on": True, "live": False})])


class Software(Base):
    def setUp(self):
        super().setUp()
        self.hid = self.hoster()
        self.sid = db.run("INSERT INTO servers (user_id, hoster_id, hoster_server_id, name, preset, version, vcpus, ram_gb, "
                          "disk_gb, status, backups, created_at) VALUES (?,?,'srv_x','s','paper','26.3',4,4,9,'running',0,"
                          "'2020-01-01 00:00:00')", self.user("a"), self.hid).lastrowid
        fleet._snap[self.hid]["servers"]["srv_x"] = {"status": "running", "error": None, "phase": None, "started_at": None, "live": {}}
        self.can = {"to": "folia", "from": "paper", "version": "26.3", "versions": ["26.3"], "problem": None, "plugins": [], "packs": []}
        hosters.call = lambda h, m, p, q=None, body=None, **k: self.sent.append((m, body)) or dict(self.can)
        self.c, self.url = self.client("a"), f"/api/servers/{self.sid}/software"
        self.moved = lambda: [b for m, b in self.sent if m == "POST"]

    def test_moving(self):
        self.assertEqual(self.post(self.c, self.url, version="26.3", backup="1").status_code, 200)
        self.assertEqual(self.moved(), [{"to": "folia", "version": "26.3", "keep": 0, "backup": False}], "its plan has no backups")

    def test_not_without_knowing_what_breaks(self):
        self.can["plugins"] = ["Essentials"]
        self.assertEqual(self.post(self.c, self.url, version="26.3").status_code, 409)
        self.assertEqual(self.moved(), [])
        self.assertEqual(self.post(self.c, self.url, version="26.3", sure="1").status_code, 200)

    def test_when_it_cannot(self):
        self.can["problem"] = "Folia is behind"
        self.assertEqual(self.c.get(self.url).json["problem"], "Folia is behind")
        self.assertEqual(self.post(self.c, self.url, version="26.3", sure="1").status_code, 409)
        self.can["problem"] = None
        db.run("INSERT INTO servers (user_id, hoster_id, hoster_server_id, name, preset, version, vcpus, ram_gb, disk_gb, "
               "copy_of, copy_kind) SELECT user_id, hoster_id, 'srv_y', 'c', preset, version, 1, 1, 1, id, 'live' FROM servers")
        self.assertIn("live copy", self.c.get(self.url).json["problem"])
        self.assertEqual(self.post(self.c, self.url, version="26.3").status_code, 409)
        self.user("b")
        self.assertEqual(self.client("b").get(self.url).status_code, 404)
        self.assertEqual(self.moved(), [])


class ModUpdates(Base):
    """Two mods: one known to both places, one only to CurseForge."""
    def setUp(self):
        super().setUp()
        self.srv = {"id": 1, "name": "S", "version": "1.21.1", "loader": "fabric", "preset": "modpack", "hoster": "h", "mods_from": "",
                    "modpack": json.dumps({"source": "curseforge", "project": "7", "version": "10"})}
        self.files = [{"file": f"{n}-1.jar", "on": True, "sha1": n, "name": n, "version": "1"} for n in ("a", "b", "nobody")]
        self.addCleanup(setattr, packs, "_get", packs._get)
        self.addCleanup(setattr, packs, "_cf", packs._cf)
        config.update(curseforge_key="k")
        self.addCleanup(config.update, curseforge_key="")
        mr = lambda i, file, kind, date, needs=(): {"id": i, "project_id": "MA", "version_number": i, "version_type": kind, "date_published": date,
            "files": [{"filename": file, "primary": True, "url": f"https://cdn.modrinth.com/{file}", "size": 1, "hashes": {"sha1": file[0]}}],
            "dependencies": [{"dependency_type": "required", "project_id": p} for p in needs]}
        cf = lambda i, mod, name, url=True, needs=(): {"id": i, "modId": mod, "fileName": name, "displayName": name, "fileFingerprint": mod, "releaseType": 1,
            "fileDate": f"2026-01-{i:02}", "downloadUrl": f"https://edge.forgecdn.net/{name}" if url else None, "hashes": [{"algo": 1, "value": f"n{i}"}],
            "dependencies": [{"relationType": 3, "modId": n} for n in needs]}
        self.url = True

        def get(url, headers=None, body=None, ttl=0):
            if url.endswith("/version_files"):
                return {"a": mr("1", "a-1.jar", "release", "2026-01-01")}
            if url.endswith("/update"):
                self.assertEqual(body["version_types"], ["release"])
                return {"a": mr("2", "a-2.jar", "release", "2026-02-01")}
            return [{"id": "MA", "slug": "a", "client_side": "required"}]

        def ask(path, body=None, **q):
            index = lambda i, loader=4, mc="1.21.1", kind=1: {"gameVersion": mc, "fileId": i, "releaseType": kind, "modLoader": loader}
            if path == "/fingerprints/432":
                return {"exactMatches": [{"file": cf(1, 21, "a-1.jar")}, {"file": cf(2, 22, "b-1.jar")}]}
            if path == "/mods":
                return [{"id": 21, "latestFilesIndexes": [index(5), index(9, 6), index(8, mc="1.21.4"), index(7, kind=2)]},
                        {"id": 22, "latestFilesIndexes": [index(2)]}]
            if path == "/mods/files":
                self.assertEqual(body, {"fileIds": [5]})
                return [cf(5, 21, "a-5.jar", self.url, [22, 33])]
            if path == "/mods/33":
                return {"name": "Lib", "latestFilesIndexes": [index(6)]}
            if path == "/mods/33/files/6":
                return cf(6, 33, "lib.jar")
            if path == "/mods/7/files":
                return [{"id": i, "displayName": f"v{i}", "releaseType": 1, "gameVersions": [mc, "Fabric"], "isServerPack": i == 13}
                        for i, mc in ((9, "1.21.1"), (11, "1.21.1"), (12, "1.21.4"), (13, "1.21.1"))]
            raise AssertionError(path)
        packs._get, packs._cf = get, ask

    def test_adding_a_mod(self):
        self.srv["mods_from"] = "modrinth"
        self.assertEqual(mods.source_of(self.srv), "modrinth")
        self.srv["mods_from"] = ""
        self.assertEqual(mods.source_of({**self.srv, "modpack": '{"source": "upload", "mods_from": "curseforge"}'}), "curseforge")
        remote = type("R", (), {"mod_files": lambda s, prints: {"mods": self.files, "prints": {"b": 22}}})()
        have = mods.Installed(self.srv, remote)
        rows, left = mods.resolve(self.srv, have, "curseforge", "33")
        self.assertEqual(([(r["name"], r["file"]) for r in rows], left), ([("Lib", "lib.jar")], []))
        with self.assertRaises(mods.There):
            mods.resolve(self.srv, have, "curseforge", "22")
        # The same mod under a different file on the other site: by name, or once somebody found out.
        have.names = {"waystones"}
        self.assertTrue(have.has("curseforge", "99", "Waystones (Forge & NeoForge)", "waystones"))
        self.assertFalse(have.has("modrinth", "W1", "Waystones Teleport Pads", "waystones-pads"))
        have.known["m"] = {"modrinth": {"project": "MMMM"}}
        self.assertFalse(have.has("curseforge", "77"))
        have.is_really("curseforge", "77", "m")
        self.files.append({"sha1": "m", "name": "m", "file": "m.jar", "on": True, "version": "1"})
        recognise = packs.recognise
        self.addCleanup(setattr, packs, "recognise", recognise)
        packs.recognise = lambda *a: {**recognise(*a), "m": {"modrinth": {"project": "MMMM"}}}
        self.assertTrue(mods.Installed(self.srv, remote).has("curseforge", "77"))
        packs.recognise = recognise
        self.files.pop()
        ask = packs._cf
        packs._cf = lambda path, *a, **k: {**ask(path), "downloadUrl": None} if path.endswith("/files/6") else ask(path, *a, **k)
        with self.assertRaisesRegex(modpacks.PackError, "Lib can only be downloaded from curseforge.com"):
            mods.resolve(self.srv, have, "curseforge", "33")
        config.update(curseforge_key="")
        self.assertEqual((mods.source_of(self.srv), mods.chosen("curseforge")), ("modrinth", ""))

    def test_the_newest_that_fits(self):
        known = packs.recognise(self.files, {"a": 21, "b": 22})
        rows = packs.newer_mods(self.srv, self.files, known)
        self.assertEqual([(r["name"], r["file"], r["on"]) for r in rows], [("a", "a-5.jar", "curseforge")])
        self.assertEqual([n["name"] for n in packs.needed(self.srv, rows, known)], ["Lib"])      # 22 is there already
        self.assertEqual(known["nobody"], {})
        self.url = False                          # its author only allows curseforge.com
        self.assertEqual(packs.newer_mods(self.srv, self.files, known)[0]["file"], "a-2.jar")

    def test_versions_of_the_pack(self):
        self.assertEqual(packs.newer_packs(self.srv), {"versions": [{"id": "11", "name": "v11", "steady": True}], "other": ["1.21.4"]})


class SwitchingPacks(Base):
    def setUp(self):
        super().setUp()
        self.hid = self.hoster(switch=True)
        pack = {"source": "modrinth", "project": "P1", "version": "a", "name": "One", "version_name": "1.0", "url": "u"}
        self.sid = db.run("INSERT INTO servers (user_id, hoster_id, hoster_server_id, name, preset, loader, version, modpack, vcpus, ram_gb, "
                          "disk_gb, status, backups, created_at) VALUES (?,?,'srv_x','s','modpack','fabric','1.21.1',?,4,4,9,'stopped',2,"
                          "'2020-01-01 00:00:00')", self.user("a"), self.hid, json.dumps(pack)).lastrowid
        self.live = {"status": "stopped", "error": None, "phase": None, "started_at": None, "live": {}}
        fleet._snap[self.hid]["servers"]["srv_x"] = self.live
        self.hints = {}
        hosters.call = lambda h, m, p, q=None, body=None, **k: self.sent.append((p.rpartition("/")[2], body)) or {"properties": {}, **self.hints}
        v = lambda i, n, mc, loader="fabric": {"id": i, "version_number": n, "game_versions": [mc], "loaders": [loader], "version_type": "release",
            "date_published": i, "files": [{"filename": "x.mrpack", "primary": True, "url": f"https://cdn.modrinth.com/{i}", "hashes": {"sha1": i}}]}
        rows = {"P1": [v("b", "2.0", "1.21.4"), v("a", "1.0", "1.21.1")], "P2": [v("c", "7.10", "1.21.1"), v("d", "7.1", "1.21.1"), v("e", "7.1", "1.20.1", "forge")]}

        def get(url, headers=None, body=None, ttl=0):
            if url.endswith("/version_files"):
                return {"abc": {**rows["P2"][0], "project_id": "P2"}} if body["hashes"] == ["abc"] else {}
            if "/search?" in url:
                return {"hits": [{"project_id": p, "title": t, "description": "", "downloads": 1} for p, t in (("P1", "One"), ("P2", "Two Towers"))]}
            pid = url.split("/project/")[1].split("/")[0]
            return rows[pid] if url.endswith("/version") else {"id": pid, "title": {"P1": "One", "P2": "Two Towers"}[pid], "project_type": "modpack", "slug": pid.lower(), "icon_url": None}
        for module in (packs, modpacks):
            self.addCleanup(setattr, module, "_get", module._get)
            module._get = get
        packs._guessed.clear()
        self.c, self.url = self.client("a"), f"/api/servers/{self.sid}/modpack"

    def last(self, what):
        return next((b for p, b in reversed(self.sent) if p == what), None)

    def test_the_pack_it_is_on(self):
        got = self.c.get(self.url).json
        self.assertEqual((got["now"]["name"], got["now"]["version"], got["now"]["page"]), ("One", "a", "https://modrinth.com/modpack/p1"))
        self.assertEqual([v["id"] for v in got["versions"]], ["b", "a"])
        self.assertIn('id="modpack"', self.c.get(f"/servers/{self.sid}/mods").text)
        self.assertNotIn('id="modpack"', self.c.get(f"/servers/{self.sid}/settings").text)
        db.run("UPDATE servers SET preset='paper' WHERE id=?", self.sid)
        self.assertEqual(self.c.get(f"/servers/{self.sid}/mods").status_code, 404)
        self.assertEqual(self.c.get(self.url).status_code, 404)

    def test_switching(self):
        form = dict(pack_source="modrinth", pack_project="P2", pack_version="e", backup=1)
        self.assertIn("world", self.post(self.c, self.url, **form).json["error"])
        self.assertIsNone(self.last("pack-update"))
        self.assertEqual(self.post(self.c, self.url, world="new", **form).status_code, 200)
        sent = self.last("pack-update")
        self.assertEqual((sent["modpack"]["name"], sent["modpack"]["url"], sent["switch"], sent["backup"], sent["keep"]), (
            "Two Towers", "https://cdn.modrinth.com/e", {"world": "new", "version": "1.20.1", "loader": "forge"}, True, 2))
        for bad in (dict(pack_version="zzz"), dict(pack_source="x"), dict(pack_source="upload")):
            self.assertEqual(self.post(self.c, self.url, **{**form, "world": "new", **bad}).status_code, 409, bad)
        self.live["status"] = "starting"
        self.assertEqual(self.post(self.c, self.url, world="new", **form).status_code, 409)
        self.live["status"] = "stopped"
        fleet._snap[self.hid]["capacity"]["switch"] = False
        self.assertIn("older version", self.post(self.c, self.url, world="new", **form).json["error"])
        self.user("b")
        self.assertEqual(self.post(self.client("b"), self.url, world="new", **form).status_code, 404)

    def test_recognised_from_what_is_there(self):
        db.run("UPDATE servers SET preset='fabric', modpack='' WHERE id=?", self.sid)

        def guess(**hints):
            self.hints = hints
            packs._guessed.clear()
            got = self.c.get(self.url).json
            return got["now"], got["guess"] and (got["guess"]["name"], got["guess"]["version"], got["guess"]["sure"])
        self.assertEqual(guess(), (None, None))
        self.assertEqual(guess(sha1="abc"), (None, ("Two Towers", "c", True)))
        # 7.1 isn't 7.10, nor the 7.1 for another Minecraft version
        self.assertEqual(guess(marks={"name": "two towers!", "version_name": "7.1"}), (None, ("Two Towers", "d", False)))
        self.assertEqual(guess(named={"name": "Two Towers", "version_name": "9"}), (None, ("Two Towers", None, False)))
        self.assertEqual(guess(named={"name": "Two"}), (None, None))
        say = lambda v: self.post(self.c, self.url, **{"is": 1, "pack_source": "modrinth", "pack_project": "P2", "pack_version": v})
        self.assertEqual(say("e").status_code, 409, "for another Minecraft version")
        self.assertIsNone(self.last("pack-is"))
        self.assertEqual(say("d").status_code, 200)
        self.assertEqual(self.last("pack-is")["modpack"]["version"], "d")

    def test_the_site_notices(self):
        spec = {"preset": "modpack", "modpack": {"name": "Two Towers"}, "version": "1.20.1", "loader": "forge", "loader_version": "47"}
        db.run("UPDATE servers SET preset='fabric', modpack='' WHERE id=?", self.sid)
        self.addCleanup(setattr, hosters, "overview", hosters.overview)
        hosters.overview = lambda *a, **k: {"capacity": dict(CAP), "servers": [{**self.live, "id": "srv_x", "host_port": 1, "spec": spec}]}
        row = lambda: tuple(db.one("SELECT preset, version, loader, modpack FROM servers WHERE id=?", self.sid))
        self.real_poll(db.one("SELECT * FROM hosters WHERE id=?", self.hid))
        self.assertEqual(row(), ("modpack", "1.20.1", "forge", '{"name": "Two Towers"}'))
        spec.update(preset="fabric", modpack=None, loader="fabric")
        self.real_poll(db.one("SELECT * FROM hosters WHERE id=?", self.hid))
        self.assertEqual(row()[::3], ("fabric", ""))


class Backups(Base):
    def test_plans_only_mention_what_they_include(self):
        say = lambda a, b: backups.advertise({"backups": a, "site_backups": b})
        self.assertEqual(say(0, 0), [])
        self.assertEqual(say(2, 0), ["2 automatic backups"])
        self.assertEqual(len(say(1, -1)), 2)
        self.assertIn("Unlimited", say(-1, 0)[0])

    def server(self, owner, **more):
        row = dict(user_id=owner, hoster_id=self.hid, hoster_server_id="srv_x", name="My Server", preset="vanilla",
                   version="1", vcpus=1, ram_gb=1, disk_gb=1, status="stopped", created_at="2020-01-01 00:00:00", **more)
        return db.run(f"INSERT INTO servers ({','.join(row)}) VALUES ({','.join('?' * len(row))})", *row.values()).lastrowid

    def test_who_decides_what(self):
        self.hid = self.hoster(version="0.6.0")
        a, _ = self.user("alice"), self.user("root", "superadmin")
        sid = self.server(a, backups=2, site_backups=0)
        get = lambda: db.one("SELECT * FROM servers WHERE id=?", sid)
        self.post(self.client("alice"), f"/servers/{sid}/backup-settings", every=60, backups=-1, site_backups=9,
                  backup_dir="/tmp")
        self.assertEqual((get()["backups"], get()["site_backups"], get()["backup_dir"]), (2, 0, ""))
        self.assertEqual((backups.settings(get())["auto"], backups.settings(get())["every"]), (False, 60))
        self.assertFalse(backups._due(get()))
        self.assertEqual(self.post(self.client("alice"), "/admin/settings/backups", backup_dir="/tmp").status_code, 403)
        self.post(self.client("root"), f"/servers/{sid}/backup-settings", auto=1, every=30, backups=0, site_backups=-1,
                  backup_dir="")
        self.assertEqual((backups.places(get()), backups._due(get())), ((False, True), True))

    def test_kept_here(self):
        self.hid = self.hoster(version="0.6.0")
        sid = self.server(self.user("alice"), site_backups=2)
        drive = Path(TMP.name, "drive")
        drive.mkdir(exist_ok=True)
        row = {**db.one("SELECT * FROM servers WHERE id=?", sid), "backup_dir": str(drive)}
        with self.assertRaises(backups.BackupError):          # not prepared: maybe nothing is mounted there
            backups.folder(row)
        self.assertEqual(backups.clean_folder(str(drive)), str(drive.resolve()))
        for bad in ("x", "/", str(config.PROJECT_DIR / "site"), "/nope/nope/nope"):
            with self.assertRaises(backups.BackupError, msg=bad):
                backups.clean_folder(bad)
        self.assertEqual(backups.folder(row).name, f"{sid}-my-server")
        for i, kind in enumerate(("manual", "auto", "auto", "auto")):
            path = backups.folder(row) / f"{i}.zip"
            path.write_text("x")
            db.run("INSERT INTO backups (server_id,name,path,size,at,kind) VALUES (?,?,?,1,?,?)", sid, path.name,
                   str(path), i, kind)
        backups._prune(row)
        self.assertEqual([r["name"] for r in backups.on_site(sid)], ["3.zip", "0.zip"])
        folder = backups.folder({**row, "name": "Other"})     # renamed: same folder
        backups.remove_all(sid)
        self.assertFalse(folder.exists())
        self.assertTrue(drive.exists())


class SignUp(Base):
    def setUp(self):
        super().setUp()
        self.addCleanup(config.update, captcha=False)
        for t in (auth.register_throttle, auth.captcha_throttle):
            t._hits.clear()

    def sign_up(self, c, name, **data):
        self.post(c, "/register", username=name, password="password1", **data)
        return bool(db.one("SELECT 1 FROM users WHERE username=?", name))

    def visitor(self):
        c = site.app.test_client()
        page = c.get("/register").text
        c.token = re.search(r'name="csrf" value="([^"]+)"', page)[1]
        code = re.search(r'name="captcha_code" value="([^"]+)"', page)
        return c, code and code[1]

    @staticmethod
    def answer(code):
        return captcha._answer(code.rpartition(".")[0])

    def test_captcha_only_when_asked_for(self):
        c, code = self.visitor()
        self.assertIsNone(code)
        self.assertEqual(c.get("/api/captcha").status_code, 404)
        self.assertTrue(self.sign_up(c, "without"))

    def test_captcha(self):
        config.update(captcha=True)
        c, code = self.visitor()
        self.assertFalse(self.sign_up(c, "bot"))
        self.assertFalse(self.sign_up(c, "bot", captcha_code="x.y.\u00e9", captcha="\u00e9"))
        self.assertFalse(self.sign_up(c, "bot", captcha_code=code, captcha="WRONG"))
        self.assertFalse(self.sign_up(c, "bot", captcha_code=code, captcha=self.answer(code)), "one try each")
        code = c.get("/api/captcha").json["code"]
        self.assertNotIn(self.answer(code), code)
        made, rest = code.split(".", 1)
        self.assertFalse(self.sign_up(c, "bot", captcha_code=f"{int(made) + 9}.{rest}", captcha=self.answer(code)))
        self.assertTrue(self.sign_up(c, "person", captcha_code=code, captcha=f" {self.answer(code).lower()} "))
        self.assertFalse(self.sign_up(self.visitor()[0], "again", captcha_code=code, captcha=self.answer(code)))

    def test_captcha_runs_out(self):
        config.update(captcha=True)
        c, code = self.visitor()
        now = time.time
        self.addCleanup(setattr, time, "time", now)
        time.time = lambda: now() + captcha.VALID + 5
        self.assertFalse(captcha.check(code, self.answer(code)))

    def test_guessing_is_limited(self):
        config.update(captcha=True)
        c, code = self.visitor()
        for _ in range(20):
            self.sign_up(c, "bot")
        self.assertFalse(self.sign_up(c, "bot", captcha_code=code, captcha=self.answer(code)))


class Settings(unittest.TestCase):
    KNOWN = {"motd": "Hi", "pvp": "true", "hardcore": "false", "max-players": "20", "server-port": "25565",
             "brand-new": "true", "level-type": "custom:x", "view-distance": "10"}

    def test_every_setting_is_there(self):
        main, more = properties.fields(self.KNOWN, "paper")
        self.assertLessEqual(set(self.KNOWN), {f["key"] for f in main + more})
        self.assertEqual({f["key"]: f["kind"] for f in more}["brand-new"], "bool")

    def test_changes(self):
        shown = ",".join(k for k in self.KNOWN if k != "hardcore")
        form = {"shown": shown, "motd": "Hi\nserver-port=1", "max-players": "20", "server-port": "1",
                "brand-new": "1", "level-type": "custom:x", "view-distance": "12", "unknown": "x"}
        self.assertEqual(properties.changes(self.KNOWN, "paper", form),
                         {"motd": "Hi server-port=1", "pvp": "false", "view-distance": "12"})
        with self.assertRaises(ValueError):
            properties.changes(self.KNOWN, "paper", {**form, "view-distance": "999"})

    def test_colours(self):
        self.assertEqual(theme.css({"accent": "", "light": {}, "dark": {}}), "")
        css = theme.css(theme.read({"accent_on": "1", "accent": "#2563eb"}))
        self.assertIn("--on-solid: #ffffff", css)
        self.assertEqual(css.count('[data-theme="dim"] {'), 1)
        self.assertEqual(theme.read({"dim_bg": "#303030"})["dim"], {"bg": "#303030"})
        for look in theme.LOOKS:                    # what the site ships can be read
            for on in ("bg", "side", "raised", "hover"):
                for name, least in (("text", 7), ("soft", 4.5), ("faint", 4)):
                    self.assertGreaterEqual(theme.contrast(theme.default(name, look), theme.default(on, look)), least, (look, name, on))
        style = (Path(theme.__file__).parent / "static/style.css").read_text()
        for look, start in (("light", ":root {"), ("dim", ':root[data-theme="dim"] {'), ("dark", ':root[data-theme="dark"] {')):
            block = style.split("\n" + start, 1)[1].split("}", 1)[0].replace("#fff;", "#ffffff;")
            for name in theme.COLOURS:
                self.assertIn(f"--{name}: {theme.default(name, look)};", block, look)
        for bad in ({"light_text": "#ffffff"}, {"dark_bg": "red;}"}, {"accent_on": "1", "accent": "x"}):
            with self.assertRaises(theme.ThemeError):
                theme.read(bad)


class BrokenMods(Base):
    def setUp(self):
        super().setUp()
        self.addCleanup(config.update, broken_mods=None)
        self.user("boss", "superadmin")
        self.c = self.client("boss")

    def save(self, **form):
        return self.post(self.c, "/admin/settings/broken", **form)

    def test_the_list(self):
        self.assertEqual(broken.names(), ["Neroland Core"])
        self.assertIn(">Neroland Core</textarea>", self.c.get("/admin/settings").text)
        self.save(on=1, mods=" Neroland  Core\r\n\r\nneroland_core\nAztec's Core\n")
        self.assertEqual(broken.names(), ["Neroland Core", "Aztec's Core"])
        for bad in ("https://www.curseforge.com/minecraft/mc-mods/x", "---", "x" * 101, "\n".join(f"m{n}" for n in range(301))):
            self.save(on=1, mods=bad)
            self.assertEqual(len(broken.names()), 2, bad[:30])
        self.save(mods="A")
        self.assertEqual((broken.names(), broken.current()["mods"]), ([], ["A"]), "off, and still there")
        self.save(on=1, mods="")
        self.assertEqual(broken.names(), [])
        self.user("ann")
        self.assertEqual(self.post(self.client("ann"), "/admin/settings/broken", on=1, mods="B").status_code, 403)

    def test_hosters_are_told(self):
        hid, told = self.hoster(), []
        hosters.call = lambda h, m, p, q=None, body=None, **k: told.append((p, body)) or {}
        provisioning.create_direct(db.one("SELECT * FROM users"), db.one("SELECT * FROM hosters WHERE id=?", hid), "s", {
            "preset": "vanilla", "version": "1.21.1", "loader": None, "loader_version": None}, 1, 2, 5, True)
        self.assertEqual(told[0][1]["broken"], ["Neroland Core"])
        sid = db.one("SELECT id, hoster_server_id s FROM servers")
        self.c.post(f"/api/servers/{sid['id']}/fix", headers={"X-CSRF-Token": self.c.token})
        self.assertEqual([b["broken"] for p, b in told if p.endswith("/fix")], [["Neroland Core"]])


class Plugins(unittest.TestCase):
    @staticmethod
    def version(vid, games, date, needs=(), kind="release"):
        return {"id": vid, "version_number": vid, "game_versions": games, "date_published": date, "version_type": kind,
                "files": [{"primary": True, "filename": f"{vid}.jar", "url": "https://cdn.modrinth.com/x", "hashes": {}}],
                "dependencies": [{"dependency_type": k, "project_id": p, "version_id": None} for k, p in needs]}

    def test_the_right_version(self):
        v = self.version
        rows = [v("old", ["1.20", "1.21"], "1"), v("new", ["1.21"], "2"), v("beta", ["1.21"], "3", kind="beta"),
                v("future", ["26.1"], "4"), v("snap", ["24w10a"], "5")]
        pick = lambda mc: (plugins.pick(rows, mc) or {"id": None})["id"]
        self.assertEqual([pick(mc) for mc in ("1.21", "1.20", "1.21.4", "26.4.1", "1.8")],
                         ["new", "old", "new", "future", None])

    def test_brings_what_it_needs_once(self):
        v = self.version
        world = {"A": v("a", ["1.21"], "1", [("required", "B"), ("required", "C"), ("optional", "X")]),
                 "B": v("b", ["1.21"], "1", [("required", "C"), ("required", "A")]), "C": v("c", ["1.20"], "1")}

        def get(url, body=None):
            pid = url.split("/project/")[1].split("/")[0]
            return [world[pid]] if "/version" in url else {"id": pid, "title": pid}
        self.addCleanup(setattr, plugins, "_get", plugins._get)
        plugins._get = get
        got = plugins.resolve("A", "1.21", set())
        self.assertEqual([(p["project"], p["fits"]) for p in got], [("C", False), ("B", True), ("A", True)])
        self.assertEqual([p["project"] for p in plugins.resolve("A", "1.21", {"A", "C"})], ["B", "A"])


class CurseForge(unittest.TestCase):
    """A valid key may be refused by search alone, with "invalid key"."""

    def setUp(self):
        self.addCleanup(setattr, modpacks, "_get", modpacks._get)
        self.addCleanup(config.update, curseforge_key="")
        config.update(curseforge_key="good")
        pack = {"id": 5, "name": "P", "summary": "", "downloadCount": 1, "classId": modpacks.MODPACKS}

        def get(url, headers=None, body=None, ttl=0):
            if headers["x-api-key"] != "good" or "/mods/search" in url:
                raise modpacks.PackError("refused", 403)
            if "/mods/files" in url:
                return {"data": [{"modId": 5}]}
            return {"data": {"a": [pack]} if "featured" in url else pack}
        modpacks._get = get

    def test_search_refused_for_a_valid_key(self):
        self.assertIsNone(modpacks.key_problem("good"))
        self.assertIn("personal access token", modpacks.key_problem("cfc_pat_x"))
        self.assertEqual(modpacks.search("curseforge", "atm"), {"packs": [], "note": modpacks.NO_SEARCH})
        for text in ("", "5", "https://www.curseforge.com/minecraft/modpacks/p/files/77"):
            self.assertEqual(modpacks.search("curseforge", text)["packs"][0]["id"], "5", text)

    def test_references(self):
        base = "https://www.curseforge.com/minecraft/modpacks/all-the-mods-9"
        for text, want in (("715572", (715572, None)), (base, (None, None)),
                           (base + "/files/7097953", (None, 7097953)),
                           (base + "/download/7097953", (None, 7097953)),
                           ("curseforge://install?addonId=1&fileId=2", (1, 2)),
                           ("all the mods 9", (None, None))):
            self.assertEqual(modpacks._cf_reference(text), want, text)


class Payments(Base):
    def hook(self, order_id, secret=b"wh", paid="paid"):
        body = json.dumps({"type": "checkout.session.completed", "data": {"object": {
            "payment_status": paid, "metadata": {"order_id": str(order_id)}}}}).encode()
        t = int(time.time())
        sig = hmac.new(secret, f"{t}.".encode() + body, hashlib.sha256).hexdigest()
        return site.app.test_client().post("/webhook/stripe", data=body, headers={
            "Stripe-Signature": f"t={t},v1={sig}"}).status_code

    def order(self, plan):
        chosen = {"preset": "vanilla", "version": "1.21.1", "loader": "", "loader_version": "",
                  "modpack": None}
        return db.run("INSERT INTO orders (user_id, listing_id, amount_cents, config) VALUES (?,?,500,?)",
                      self.user("a"), plan, json.dumps({"name": "n", "chosen": chosen})).lastrowid

    def test_paid_once_means_one_server(self):
        order = self.order(self.plan([self.hoster()]))
        self.assertEqual(self.hook(order, secret=b"wrong"), 400)
        self.hook(order, paid="unpaid")
        self.assertEqual(self.sent, [])
        for _ in range(3):
            self.assertEqual(self.hook(order), 200)
        self.assertEqual(self.sent, [("POST", "/servers")])

    def test_paid_without_room_is_remembered_as_paid(self):
        order = self.order(self.plan([self.hoster(available_ram_gb=0)]))
        self.hook(order)
        self.assertEqual(db.one("SELECT status FROM orders WHERE id=?", order)["status"], "paid")


class FakeStripe:
    """What Stripe would say. `subs` is changed by the tests."""

    def __init__(self):
        self.subs, self.sessions, self.calls, self.down = {}, {}, [], False

    def __call__(self, method, path, params=None, timeout=20):
        if self.down:
            raise billing.StripeError("no answer")
        self.calls.append((method, path, params))
        kind, _, rest = path[1:].partition("/")
        if kind == "checkout" and method == "POST":
            sid = f"cs_{len(self.sessions)}"
            self.sessions[sid] = {"id": sid, "url": f"https://checkout.stripe.com/{sid}", "status": "open"}
            return self.sessions[sid]
        if kind == "checkout":
            return self.sessions[rest.split("/")[1]]
        if rest not in self.subs:
            raise billing.StripeError("No such subscription", 404)
        sub = self.subs[rest]
        if method == "DELETE":
            sub["status"] = "canceled"
        elif method == "POST":
            sub["cancel_at_period_end"] = params["cancel_at_period_end"] == "true"
        return sub

    def subscribe(self, sid, start, end):
        self.subs[sid] = {"id": sid, "status": "active", "cancel_at_period_end": False, "customer": "cus_1",
                          "items": {"data": [{"current_period_start": start, "current_period_end": end}]}}


class Paying(Base):
    MONTH = 30 * 86400

    def setUp(self):
        super().setUp()
        self.stripe = FakeStripe()
        self.addCleanup(setattr, billing, "_call", billing._call)
        billing._call = self.stripe
        self.addCleanup(config.update, billing="monthly", stripe_secret="sk")
        self.ahead = 0
        now = time.time
        self.addCleanup(setattr, time, "time", now)
        time.time = lambda: now() + self.ahead
        self.hid = self.hoster()
        self.uid = self.user("a")
        self.pid = self.plan([self.hid], per_user=0)
        self.c = self.client("a")

    def row(self, oid):
        return db.one("SELECT * FROM orders WHERE id=?", oid)

    def buy(self):
        r = self.post(self.c, f"/plans/{self.pid}", name="n")
        return db.one("SELECT id FROM orders ORDER BY id DESC")["id"], r

    def paid(self, oid, sub="sub_1"):
        now = time.time()
        self.stripe.subscribe(sub, now, now + self.MONTH)
        body = json.dumps({"type": "checkout.session.completed", "data": {"object": {
            "payment_status": "paid", "subscription": sub, "metadata": {"order_id": str(oid)}}}}).encode()
        t = int(now)
        sig = hmac.new(b"wh", f"{t}.".encode() + body, hashlib.sha256).hexdigest()
        r = site.app.test_client().post("/webhook/stripe", data=body, headers={"Stripe-Signature": f"t={t},v1={sig}"})
        return r.status_code

    def is_now(self, status):
        """What the hoster says about the order's server."""
        self.sent.clear()
        srv = db.one("SELECT * FROM servers ORDER BY id DESC")
        fleet._snap[self.hid].update(at=time.time() + 10 ** 9, servers={srv["hoster_server_id"]: {
            "id": srv["hoster_server_id"], "status": status, "error": None, "phase": None, "live": {}, "started_at": None}})
        return srv

    def renew(self, sub="sub_1", state="active"):
        dates = self.stripe.subs[sub]["items"]["data"][0]
        dates["current_period_start"], dates["current_period_end"] = \
            dates["current_period_end"], dates["current_period_end"] + self.MONTH
        self.stripe.subs[sub]["status"] = state

    def did(self):
        return [p.rsplit("/", 1)[1] for m, p in self.sent if p.endswith(("/stop", "/start"))]

    def started(self):
        oid, _ = self.buy()
        self.paid(oid)
        return oid, self.is_now("running")


class Monthly(Paying):
    def test_monthly_unless_set_otherwise(self):
        self.assertIn("a month", self.c.get("/plans").text)
        oid, r = self.buy()
        self.assertIn("checkout.stripe.com", r.location)
        sent = self.stripe.calls[-1][2]
        self.assertEqual((sent["mode"], sent["line_items[0][price_data][recurring][interval]"]), ("subscription", "month"))
        config.update(billing="once")
        self.assertIn("one-time", self.c.get("/plans").text)
        two, _ = self.buy()
        self.assertEqual((self.stripe.calls[-1][2]["mode"], self.row(oid)["monthly"], self.row(two)["monthly"]),
                         ("payment", 1, 0))

    def test_paying_twice_is_not_possible(self):
        oid, first = self.buy()
        self.assertEqual(self.post(self.c, f"/orders/{oid}/pay").location, first.location, "the same page again")
        for _ in range(3):
            self.assertEqual(self.paid(oid), 200)
        self.assertEqual([p for _, p in self.sent if p == "/servers"], ["/servers"])
        self.assertEqual(self.paid(oid, "sub_2"), 200)
        self.assertEqual((self.stripe.subs["sub_2"]["status"], self.stripe.subs["sub_1"]["status"]), ("canceled", "active"))
        self.assertEqual(self.row(oid)["subscription"], "sub_1")

    def test_payment_is_noticed_without_a_webhook(self):
        oid, _ = self.buy()
        self.stripe.subscribe("sub_1", time.time(), time.time() + self.MONTH)
        self.stripe.sessions["cs_0"].update(status="complete", payment_status="paid", subscription="sub_1",
                                            metadata={"order_id": str(oid)})
        self.post(self.c, f"/orders/{oid}/pay")
        self.assertEqual((self.row(oid)["status"], len(self.stripe.sessions)), ("active", 1))

    def test_renewal_failure_and_payment(self):
        oid, srv = self.started()
        subscriptions.tick()
        self.ahead = self.MONTH + 3600
        self.renew()                                    # draft bill: active, dates already moved on
        self.is_now("running")
        subscriptions.tick()
        self.assertGreater(self.row(oid)["paid_until"], time.time() + self.MONTH - 86400)
        self.ahead += 7 * 3600
        self.stripe.subs["sub_1"]["status"] = "past_due"
        subscriptions.tick()
        self.assertEqual((self.did(), self.row(oid)["paused"]), ([], 0), "three days first")
        self.c = self.client("a")
        self.assertIn("go through", self.c.get(f"/servers/{srv['id']}").text)
        self.ahead += 3 * 86400
        subscriptions.tick()
        self.assertEqual((self.did(), self.row(oid)["paused"]), (["stop"], 2))
        self.c = self.client("a")
        self.is_now("stopped")
        self.assertEqual(self.post(self.c, f"/api/servers/{srv['id']}/start").status_code, 409)
        self.assertEqual(self.did(), [])
        self.renew(state="unpaid")                      # another month begins: still not paid
        self.ahead += self.MONTH
        subscriptions.tick()
        self.assertEqual(self.row(oid)["paused"], 2)
        self.stripe.subs["sub_1"]["status"] = "active"
        self.ahead += 3600
        subscriptions.tick()
        self.assertEqual((self.did(), self.row(oid)["paused"]), (["start"], 0))

    def test_cancelling(self):
        oid, srv = self.started()
        self.post(self.c, f"/orders/{oid}/end")
        self.assertTrue(self.stripe.subs["sub_1"]["cancel_at_period_end"])
        self.assertIn("Ends on", self.c.get("/orders").text)
        self.post(self.c, f"/orders/{oid}/keep")
        self.assertFalse(self.stripe.subs["sub_1"]["cancel_at_period_end"])
        self.post(self.c, f"/orders/{oid}/end")
        subscriptions.tick()
        self.assertEqual(self.did(), [])
        self.ahead = self.MONTH + 60
        self.stripe.subs["sub_1"]["status"] = "canceled"
        self.is_now("running")
        subscriptions.tick()
        self.assertEqual((self.did(), self.row(oid)["paused"]), (["stop"], 2))
        # They change their mind and subscribe again: the same server, not another one.
        self.is_now("stopped")
        self.c = self.client("a")
        self.stripe.sessions["cs_0"].update(status="complete", payment_status="paid", subscription="sub_1")
        self.assertIn("cs_1", self.post(self.c, f"/orders/{oid}/pay").location)
        self.paid(oid, "sub_2")
        subscriptions.tick()
        self.assertEqual((self.did(), self.row(oid)["subscription"], db.one("SELECT COUNT(*) c FROM servers")["c"]),
                         (["start"], "sub_2", 1))

    def kept(self):
        """What the hoster was last told to keep free."""
        return self.told[-1] if self.told else None

    def delete(self, srv, fails=None):
        self.told = []

        def call(h, method, path, *a, body=None, **k):
            self.sent.append((method, path))
            if path == "/holds":
                self.told.append(body["holds"])
            if path == "/servers":
                self.created = body
            if method == "DELETE" and fails:
                raise fails
            return {}
        hosters.call = call
        return self.post(self.c, f"/servers/{srv['id']}/delete")

    def test_deleting_keeps_the_room_for_the_month(self):
        oid, srv = self.started()
        hosters.call = lambda *a, **k: {"properties": {}}
        self.assertIn("stays reserved until", self.c.get(f"/servers/{srv['id']}/settings").text)
        self.delete(srv)
        size = {"vcpus": 2, "ram_gb": 4, "disk_gb": 10}
        self.assertEqual((self.row(oid)["status"], self.kept()), ("reserved", {f"order-{oid}": size}))
        self.assertEqual([p for _, p in self.sent if p in ("/holds", f"/servers/{srv['hoster_server_id']}")],
                         ["/holds", f"/servers/{srv['hoster_server_id']}"], "kept first, deleted second")
        sub = self.stripe.subs["sub_1"]
        self.assertEqual((sub["status"], sub["cancel_at_period_end"]), ("active", True))
        self.assertIsNone(db.one("SELECT 1 FROM servers"))
        for page in ("/servers", "/plans", "/orders"):
            self.assertIn(f"/orders/{oid}/server", self.c.get(page).text)
        # The plan changed and everything is full, but this is theirs.
        db.run("UPDATE listings SET ram_gb=64, archived=1, enabled=0")
        fleet._snap[self.hid]["capacity"]["available_ram_gb"] = 0
        self.user("b")
        self.assertEqual(self.post(self.client("b"), f"/orders/{oid}/server", name="x").location, "/orders")
        self.assertEqual(self.c.get(f"/orders/{oid}/server").status_code, 200)
        self.post(self.c, f"/orders/{oid}/server", name="again")
        new, row = db.one("SELECT * FROM servers"), self.row(oid)
        self.assertEqual((new["name"], new["ram_gb"], row["status"], row["server_id"], row["hold"], row["ending"]),
                         ("again", 4, "active", new["id"], "", 1))
        self.assertEqual(self.created["hold"], f"order-{oid}")
        self.post(self.c, f"/orders/{oid}/server", name="and again")
        self.assertEqual(db.one("SELECT COUNT(*) c FROM servers")["c"], 1)
        self.post(self.c, f"/orders/{oid}/keep")
        self.assertFalse(sub["cancel_at_period_end"])

    def test_a_kept_room_in_deep_sleep(self):
        oid, srv = self.started()
        self.delete(srv)
        self.user("root", "superadmin")
        root, cap = self.client("root"), fleet._snap[self.hid]["capacity"]
        size = {"vcpus": 2, "ram_gb": 4, "disk_gb": 10}
        do = lambda action, **f: self.post(root, f"/admin/orders/{oid}/{action}", **f) and self.kept()
        self.assertEqual(do("sleep"), {f"order-{oid}": size}, "its hoster is too old")
        fleet.poll = lambda h: fleet._snap[h["id"]]
        cap["sleep"] = True
        self.assertEqual(do("sleep", mode="owner"), {f"order-{oid}": {"vcpus": 0, "ram_gb": 0, "disk_gb": 10}})
        self.assertIn("in deep sleep", root.get("/admin/orders").text)
        self.assertIn(f"/orders/{oid}/server", self.c.get("/servers").text)
        cap["available_ram_gb"] = 3
        self.assertEqual(do("wake")[f"order-{oid}"]["ram_gb"], 0, "somebody else has it now")
        cap["available_ram_gb"] = 4
        self.assertEqual(do("wake"), {f"order-{oid}": size})
        do("sleep", mode="admin")
        for page in ("/servers", "/orders"):
            self.assertNotIn(f"/orders/{oid}/server", self.c.get(page).text)
        self.assertIn("deep sleep", self.post(self.c, f"/orders/{oid}/server", name="again").text)
        self.assertIsNone(db.one("SELECT 1 FROM servers"))
        do("wake")
        self.post(self.c, f"/orders/{oid}/server", name="again")
        self.assertEqual(db.one("SELECT name, asleep FROM servers")["name"], "again")
        # a server that slept keeps sleeping as a room
        db.run("UPDATE servers SET asleep='admin'")
        self.delete(db.one("SELECT * FROM servers"))
        self.assertEqual(self.kept()[f"order-{oid}"]["vcpus"], 0)
        self.assertEqual(self.post(self.c, f"/admin/orders/{oid}/wake").status_code, 403)

    def test_kept_room_ends_with_the_month(self):
        oid, srv = self.started()
        self.delete(srv)
        self.ahead = self.MONTH + 60
        subscriptions.tick()
        self.assertEqual(self.row(oid)["status"], "reserved", "Stripe decides when it is over")
        self.stripe.subs["sub_1"]["status"] = "canceled"
        self.ahead += 700
        subscriptions.tick()
        self.assertEqual((self.row(oid)["status"], self.row(oid)["hold"]), ("ended", ""))
        self.assertEqual(site.holds.wanted(self.hid), {})

    def test_kept_room_when_stripe_is_down(self):
        oid, srv = self.started()
        self.stripe.down = True
        self.delete(srv)
        self.assertEqual((self.row(oid)["status"], self.stripe.subs["sub_1"]["cancel_at_period_end"]), ("reserved", False))
        self.stripe.down = False
        subscriptions.tick()
        self.assertTrue(self.stripe.subs["sub_1"]["cancel_at_period_end"])

    def test_nothing_is_kept_if_it_was_not_paid(self):
        oid, srv = self.started()
        self.ahead = self.MONTH + 60
        self.renew(state="past_due")
        self.c = self.client("a")
        self.is_now("running")
        self.delete(srv)
        self.assertEqual((self.row(oid)["status"], self.kept()), ("ended", None))
        self.ahead += 90
        subscriptions.tick()
        self.assertEqual(self.stripe.subs["sub_1"]["status"], "canceled")

    def test_not_deleted_means_nothing_changed(self):
        oid, srv = self.started()
        self.delete(srv, fails=hosters.HosterError("busy", 409))
        self.assertEqual((self.row(oid)["status"], self.row(oid)["server_id"], self.kept()), ("active", srv["id"], {}))
        self.assertFalse(self.stripe.subs["sub_1"]["cancel_at_period_end"])

    def test_creating_in_kept_room_can_fail(self):
        oid, srv = self.started()
        self.delete(srv)

        def full(*a, **k):
            raise hosters.HosterError("no", 500)
        hosters.call = full
        self.assertIn("could not be created", self.post(self.c, f"/orders/{oid}/server", name="x").text)
        self.assertEqual((self.row(oid)["status"], db.one("SELECT 1 FROM servers")), ("reserved", None))
        fleet._snap[self.hid]["ok"] = False              # its machine is away: use another
        other = self.hoster()
        db.run("UPDATE listings SET hoster_ids=?", json.dumps([self.hid, other]))
        hosters.call = lambda *a, **k: {}
        self.post(self.c, f"/orders/{oid}/server", name="x")
        self.assertEqual(db.one("SELECT hoster_id FROM servers")["hoster_id"], other)

    def test_hosters_are_told_again(self):
        oid, srv = self.started()
        self.delete(srv)
        hoster, want = db.one("SELECT * FROM hosters"), self.kept()
        self.told.clear()
        for now in ({}, want, {**want, "order-999": want[f"order-{oid}"]}):
            site.holds.sync(hoster, {"holds": now})
        site.holds.sync(hoster, {})                      # an older hoster
        self.assertEqual(self.told, [want, want])

    def test_nothing_stops_while_stripe_cannot_be_asked(self):
        oid, _ = self.started()
        self.ahead = 3 * self.MONTH
        self.is_now("running")
        self.stripe.down = True
        subscriptions.tick()
        self.stripe.down, self.stripe.subs = False, {}          # keys of another account
        self.ahead += 86400
        subscriptions.tick()
        self.assertEqual((self.did(), self.row(oid)["paused"]), ([], 0))
        self.assertIn("No such", self.row(oid)["sub_error"])

    def test_paid_by_hand(self):
        config.update(stripe_secret="")
        self.user("boss", "admin", ["manage_billing"])
        admin = self.client("boss")
        oid, _ = self.buy()
        self.post(admin, f"/admin/orders/{oid}/approve")
        srv = self.is_now("running")
        until = self.row(oid)["paid_until"]
        self.assertAlmostEqual(until, subscriptions.month_after(time.time()), delta=5)
        self.post(admin, f"/admin/orders/{oid}/pause")
        self.assertEqual(self.did(), [], "not while it is paid for")
        self.ahead = 40 * 86400
        self.c, admin = self.client("a"), self.client("boss")
        self.is_now("running")
        subscriptions.tick()
        self.assertEqual(self.did(), [], "only an admin decides that")
        self.assertIn("Payment due", admin.get("/admin/orders").text)
        self.post(self.c, f"/admin/orders/{oid}/got")
        self.assertEqual(self.row(oid)["paid_until"], until, "customers can't")
        self.post(admin, f"/admin/orders/{oid}/pause")
        self.assertEqual(self.did(), ["stop"])
        self.is_now("running")
        subscriptions.tick()
        self.assertEqual(self.did(), ["stop"], "again, if something started it")
        self.is_now("stopped")
        self.assertIn("paused", self.c.get(f"/servers/{srv['id']}").text)
        self.post(admin, f"/admin/orders/{oid}/got")
        self.assertEqual((self.did(), self.row(oid)["paused"]), (["start"], 0))
        self.assertGreater(self.row(oid)["paid_until"], time.time() + 27 * 86400)
        self.delete(srv)
        self.assertEqual((self.row(oid)["status"], self.row(oid)["ending"]), ("reserved", 1))
        self.ahead += 32 * 86400
        subscriptions.tick()
        self.assertEqual(self.row(oid)["status"], "ended")

    def test_one_time_orders_are_left_alone(self):
        config.update(billing="once")
        oid, _ = self.buy()
        self.stripe.sessions["cs_0"].update(status="complete", payment_status="paid", metadata={"order_id": str(oid)})
        self.post(self.c, f"/orders/{oid}/pay")
        self.assertEqual(self.row(oid)["status"], "active")
        config.update(billing="monthly")
        self.is_now("running")
        self.ahead = 400 * 86400
        subscriptions.tick()
        self.assertEqual((self.did(), subscriptions.describe(self.row(oid))["can"]), ([], {}))
        self.c = self.client("a")
        self.delete(self.is_now("running"))
        self.assertEqual((self.row(oid)["status"], self.kept()), ("ended", None))

    def test_months(self):
        at = lambda *d: site.subscriptions.datetime(*d, tzinfo=subscriptions.timezone.utc).timestamp()
        self.assertEqual(subscriptions.month_after(at(2027, 1, 31, 5)), at(2027, 2, 28, 5))
        self.assertEqual(subscriptions.month_after(at(2026, 12, 28)), at(2027, 1, 28))

    def test_one_recommended_plan(self):
        self.user("boss", "admin", ["manage_listings"])
        admin, other = self.client("boss"), self.plan([self.hid])
        flagged = lambda: [p["id"] for p in db.all("SELECT id FROM listings WHERE recommended=1")]
        self.assertNotIn("Recommended", self.c.get("/plans").text)
        for pid, now in ((self.pid, [self.pid]), (other, [other]), (other, []), (self.pid, [self.pid])):
            self.post(admin, f"/admin/plans/{pid}/recommend")
            self.assertEqual(flagged(), now)
        self.assertEqual(self.c.get("/plans").text.count("Recommended"), 1)
        self.assertEqual(self.post(self.c, f"/admin/plans/{other}/recommend").status_code, 403)
        self.post(admin, f"/admin/plans/{self.pid}/delete")
        self.assertEqual(flagged(), [])


def a_zip(files):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return out.getvalue()


def level_dat(version):
    name = version.encode()
    return gzip.compress(b"\x0a\0\0\x0a\0\x04Data\x08\0\x04Name\0\x03abc\x0a\0\x07Version\x03\0\x02Id\0\0\0\1\x08\0\x04Name\0"
                         + bytes([len(name)]) + name + b"\0\0\0")


class LookingIntoZips(unittest.TestCase):
    def look(self, files):
        with tempfile.NamedTemporaryFile(suffix=".zip") as f:
            f.write(a_zip(files))
            f.flush()
            return server_zip.look(f.name)

    def is_(self, files, *want):
        got = self.look(files)
        self.assertEqual((got["preset"], got["version"], got["loader_version"]), want, got)
        return got

    def test_what_it_runs(self):
        base = {"srv/server.properties": "level-name=w\nonline-mode=true\n", "srv/w/level.dat": level_dat("1.20.4")}
        jar = lambda **f: a_zip({k.replace("__", "/"): v for k, v in f.items()})
        vanilla = a_zip({"version.json": '{"id": "1.20.4"}', "META-INF/versions.list": "h\t1.20.4\t1.20.4/server-1.20.4.jar"})
        got = self.is_({**base, "srv/server.jar": vanilla, "srv/logs/a.log": "x" * 999}, "vanilla", "1.20.4", "")
        self.assertEqual((got["root"], got["into"], got["notes"]), ("srv/", "", []))
        self.assertEqual(got["size"], sum(len(v) for v in base.values()), "software and logs don't count")
        self.is_({**base, "srv/server.jar": a_zip({"META-INF/versions.list": "h\t1.21.1\t1.21.1/paper-1.21.1.jar"})}, "paper", "1.21.1", "")
        self.is_({**base, "srv/server.jar": a_zip({"META-INF/versions.list": "h\t1.21.4\t1.21.4/folia-1.21.4.jar"}), "srv/bukkit.yml": ""}, "folia", "1.21.4", "")
        self.assertIn("Purpur", self.is_({**base, "srv/purpur-1.20.4-2100.jar": b"", "srv/purpur.yml": ""}, "paper", "1.20.4", "")["notes"][0])
        self.is_({**base, "srv/version_history.json": '{"currentVersion":"git-Paper-496 (MC: 1.20.6)"}'}, "paper", "1.20.6", "")
        self.is_({**base, "srv/fabric-server-launch.jar": a_zip({"install.properties": "fabric-loader-version=0.16.9\ngame-version=1.20.4\n"})}, "fabric", "1.20.4", "0.16.9")
        self.is_({**base, "srv/libraries/net/minecraftforge/forge/1.20.1-47.2.0/x": "", "srv/libraries/net/minecraftforge/forge/1.20.1-47.10.0/x": ""}, "forge", "1.20.4", "47.10.0")
        self.is_({**base, "srv/libraries/net/neoforged/neoforge/21.1.77/x": "", "srv/libraries/net/minecraft/server/1.21.1-2024/x": ""}, "neoforge", "1.21.1", "21.1.77")
        self.is_({**base, "srv/mods/a.jar": a_zip({"META-INF/neoforge.mods.toml": ""})}, "neoforge", "1.20.4", "")

    def test_worlds_and_what_is_missing(self):
        got = self.is_({"My World/level.dat": level_dat("1.21.1"), "My World/region/r.0.0.mca": "x"}, "vanilla", "1.21.1", "")
        self.assertEqual((got["root"], got["into"], got["level"]), ("My World/", "world/", "world"))
        got = self.look({"level.dat": level_dat("1.21.1")})
        self.assertEqual((got["root"], got["into"]), ("", "world/"))
        got = self.is_({"x/lobby/level.dat": level_dat("1.21.1"), "x/lobby_nether/level.dat": "", "x/plugins/a.jar": ""}, "paper", "1.21.1", "")
        self.assertEqual((got["root"], got["into"], got["level"]), ("x/", "", "lobby"))
        got = self.is_({"db/CURRENT": "", "level.dat": "x"}, "bedrock", "", "")
        self.assertEqual(got["into"], "worlds/Bedrock level/")
        got = self.is_({"b/server.properties": "level-name=Hi\n", "b/worlds/Hi/db/CURRENT": "", "b/bedrock_server": "x"}, "bedrock", "", "")
        self.assertEqual((got["root"], got["into"]), ("b/", ""))
        self.assertIn("new one is made", " ".join(self.look({"server.properties": "level-name=gone"})["notes"]))
        self.assertIn("Online mode is off", " ".join(self.look({"server.properties": "online-mode=false"})["notes"]))
        self.assertIn("24w14a", " ".join(self.look({"level.dat": level_dat("24w14a")})["notes"]))

    def test_a_server_with_its_modpacks_list(self):
        world = {"world/level.dat": level_dat("1.20.1"), "mods/a.jar": a_zip({"META-INF/mods.toml": ""})}
        for name, text in (("manifest.json", '{"manifestType": "minecraftModpack"}'), ("modrinth.index.json", "{}")):
            self.is_({**world, name: text, "server.properties": "level-name=world"}, "forge", "1.20.1", "")
            self.is_({**world, name: text}, "forge", "1.20.1", "")
            for pack in ({name: text, "overrides/server.properties": ""}, {name: text, "overrides/level.dat": ""}, {name: text, "mods/a.jar": ""}):
                with self.assertRaisesRegex(server_zip.NoServer, "modpack"):
                    self.look(pack)
            with tempfile.NamedTemporaryFile(suffix=".zip") as f:      # a backup from before its first start
                f.write(a_zip({name: text, "mods/a.jar": world["mods/a.jar"]}))
                f.flush()
                self.assertEqual(server_zip.look(f.name, backup=True)["preset"], "forge")

    def test_our_own_backup(self):
        about = lambda **spec: json.dumps({"spec": {"preset": "modpack", "loader": "forge", "version": "1.20.1", "loader_version": "47.2.0", "modpack": {"name": "Big Pack"}, **spec}})
        files = {"server.properties": "", "world/level.dat": level_dat("1.20.1"), "manifest.json": '"minecraftModpack"'}
        got = self.is_({**files, ".mchoster-backup/about.json": about()}, "forge", "1.20.1", "47.2.0")
        self.assertIn("Big Pack", got["notes"][0])
        self.assertTrue(got["ours"])
        self.is_({"x/" + n: t for n, t in {**files, ".mchoster-backup/about.json": about(preset="paper", loader="", loader_version="", modpack=None)}.items()}, "paper", "1.20.1", "")
        for bad in ("{", about(loader="<b>"), about(version=5)):
            self.assertNotIn("ours", self.look({**files, ".mchoster-backup/about.json": bad}))

    def test_other_files(self):
        for files, why in (({"a.txt": ""}, "no Minecraft server"), ({"modrinth.index.json": "{}"}, "modpack")):
            with self.assertRaisesRegex(server_zip.NoServer, why):
                self.look(files)
        with tempfile.NamedTemporaryFile() as f:
            f.write(b"Rar!" * 99)
            f.flush()
            with self.assertRaisesRegex(server_zip.NoServer, "isn't a .zip"):
                server_zip.look(f.name)


class Imports(Paying):
    """From the browser to the hoster."""

    def setUp(self):
        super().setUp()
        db.run("DELETE FROM imports")
        db.run("UPDATE listings SET preset='any'")
        fleet._snap[self.hid]["capacity"]["imports"] = True
        self.data = a_zip({"server.properties": "motd=x\nonline-mode=false\n", "world/level.dat": level_dat("1.21.1")})
        self.arrived = b""

    def upload(self, c, data=None, step=100):
        data = data or self.data
        r = self.post(c, "/api/imports", name="s.zip", size=len(data))
        if r.status_code != 200:
            return r
        url, got = f"/api/imports/{r.json['id']}", 0
        while got < len(data):
            got = c.put(f"{url}?at={got}", data=data[got:got + step], headers={"X-CSRF-Token": c.token}).json["got"]
        return self.post(c, url)

    def newest(self):
        return db.one("SELECT * FROM imports ORDER BY at DESC")

    def order(self, c, **more):
        return self.post(c, f"/plans/{self.pid}", **{"name": "n", "kind": "import", "import_id": self.newest()["id"],
                                                     "import_kind": "vanilla", "import_version": "1.21.1", **more})

    def hoster_takes(self, fail_once=False):
        fails = [fail_once]

        def call(h, method, path, query=None, body=None, length=None, **k):
            if method == "POST" and path == "/servers":
                self.request = body
            if not path.endswith("/incoming"):
                return {}
            if method == "PUT":
                if fails.pop() if fails else False:
                    raise hosters.HosterError("away")
                self.assertEqual(query["at"], len(self.arrived))
                self.arrived += body.read()              # everything it is given, like a real request
            self.complete = method == "POST"
            return {"waiting": not self.complete, "got": len(self.arrived)}
        hosters.call = call

    def test_bought_with_an_import(self):
        r = self.upload(self.c)
        self.assertEqual((r.json["found"]["preset"], r.json["found"]["version"], r.json["found"]["online"]), ("vanilla", "1.21.1", False))
        row = self.newest()
        self.assertIn("go back to 1.20.1", self.order(self.c, import_version="1.20.1").text)
        self.assertIn("into each other", self.order(self.c, import_kind="bedrock").text)
        self.user("b")
        self.assertIn("gone", self.order(self.client("b")).text, "somebody else's file")
        self.order(self.c)
        oid = db.one("SELECT id FROM orders")["id"]
        self.ahead = 5 * 86400
        imports.tidy()
        self.assertTrue(imports.path(row["id"]).exists(), "kept until it is paid")
        self.ahead = 0
        self.hoster_takes(fail_once=True)
        self.assertEqual(self.paid(oid), 200)
        self.assertEqual(self.request["import"], {"exact": False, "id": row["id"], "size": len(self.data), "root": "", "into": "", "level": ""})
        self.assertFalse(self.request["spec"]["online_mode"])
        srv = db.one("SELECT * FROM servers")
        self.assertEqual((srv["import"], srv["online_mode"]), (row["id"], 0))
        self.addCleanup(setattr, imports, "SEND", imports.SEND)
        imports.SEND = 70
        imports._send(srv)                               # the hoster goes away at first
        self.assertEqual(db.one("SELECT import FROM servers")["import"], row["id"])
        imports._send(srv)
        self.assertEqual((self.arrived, self.complete), (self.data, True))
        self.assertEqual((db.one("SELECT import FROM servers")["import"], self.newest(), imports.path(row["id"]).exists()), ("", None, False))

    def test_pieces(self):
        up = self.post(self.c, "/api/imports", name="s", size=10).json
        put = lambda at, data: self.c.put(f"/api/imports/{up['id']}?at={at}", data=data, headers={"X-CSRF-Token": self.c.token})
        self.assertEqual(put(0, b"12345").json["got"], 5)
        self.assertEqual(put(0, b"12345").json["got"], 5, "sent twice because the answer got lost")
        self.assertEqual(put(5, b"123456").json["got"], 5, "more than was said")
        self.assertEqual(self.post(self.c, f"/api/imports/{up['id']}").status_code, 409)
        self.assertEqual(self.c.put(f"/api/imports/{up['id']}?at=5", data=b"1").status_code, 400)
        self.user("b")
        self.assertEqual(self.client("b").get(f"/api/imports/{up['id']}").status_code, 409)

    def test_who_and_how_much(self):
        self.assertIn("larger than any", self.post(self.c, "/api/imports", name="s", size=11 << 30).json["error"])
        first = self.upload(self.c) and self.newest()["id"]
        self.upload(self.c)
        self.assertFalse(imports.path(first).exists(), "replaced by the next one")
        for _ in range(imports.MANY):
            self.order(self.c)
            last = self.upload(self.c)
        self.assertIn("still waiting", last.json["error"])
        self.ahead = 20 * 86400
        imports.tidy()
        self.assertEqual((db.all("SELECT * FROM imports"), {r["status"] for r in db.all("SELECT status FROM orders")}), ([], {"cancelled"}))
        self.c = self.client("a")
        db.run("UPDATE listings SET preset='vanilla'")
        self.assertIn("can't import", self.upload(self.c).json["error"])
        db.run("UPDATE listings SET preset='any', disk_gb=1")
        self.upload(self.c)
        db.run("UPDATE imports SET found=json_set(found, '$.size', 900000000)")
        self.assertIn("fit on 1 GB", self.order(self.c).text)

    def test_by_an_admin(self):
        self.user("boss", "admin", ["manage_servers"])
        admin = self.client("boss")
        self.assertIn('value="import"', admin.get("/servers/new").text)
        self.upload(admin)
        self.hoster_takes()
        fleet.poll = lambda h: fleet._snap[h["id"]]
        form = dict(name="n", kind="import", import_id=self.newest()["id"], import_kind="fabric", import_version="1.21.1",
                    import_loader_version="0.16.9", vcpus=1, ram_gb=1, disk_gb=5, hoster_id=self.hid, online_mode="1")
        fleet._snap[self.hid]["capacity"]["imports"] = False
        self.assertIn("older version", self.post(admin, "/servers/new", **form).text)
        fleet._snap[self.hid]["capacity"]["imports"] = True
        self.assertEqual(self.post(admin, "/servers/new", **form).status_code, 302)
        spec = self.request["spec"]
        self.assertEqual((spec["preset"], spec["loader"], spec["loader_version"], spec["online_mode"]), ("fabric", "fabric", "0.16.9", False))


    def test_only_some_kinds(self):
        """A plan, and an account, that don't offer everything."""
        only = lambda *k: db.run("UPDATE listings SET kinds=?", json.dumps(k) if k else "")
        placed = lambda: db.one("SELECT COUNT(*) c FROM orders")["c"]
        page = lambda: set(re.findall(r'name="kind" value="(\w+)"', self.c.get(f"/plans/{self.pid}").text))
        self.assertEqual(page(), set(kinds.KINDS))
        only("vanilla", "modded")
        self.assertEqual(page(), {"vanilla", "modded"})
        self.assertIn("can't import", self.post(self.c, "/api/imports", name="s", size=5).json["error"])
        self.assertIn("isn&#39;t available", self.post(self.c, f"/plans/{self.pid}", name="n", kind="paper", version="1.21.1").text)
        self.post(self.c, f"/plans/{self.pid}", name="n", kind="vanilla", version="1.21.1")
        self.assertEqual(placed(), 1)
        # an import is only for what is offered, unless nothing else is
        only("paper", "import")
        self.upload(self.c)
        self.assertIn("runs Vanilla", self.order(self.c).text)
        self.data = a_zip({"server.properties": "x=y\n", "bedrock_server": "x", "worlds/a/db/CURRENT": "x"})
        self.upload(self.c)
        self.assertIn("runs Bedrock", self.order(self.c, import_kind="").text)
        self.assertEqual(placed(), 1)
        only("import")
        self.order(self.c, import_kind="")
        self.assertEqual(placed(), 2)
        # what the account may create counts too
        only("vanilla", "paper")
        self.user("root", "superadmin")
        uid = db.one("SELECT id FROM users WHERE username='a'")["id"]
        self.post(self.client("root"), f"/admin/users/{uid}/perms", limits=1, lim_kinds=1, lim_kind=["paper", "modded", "x"], lim_hoster=[self.hid])
        self.assertEqual(json.loads(db.one("SELECT limits FROM users WHERE id=?", uid)["limits"])["kinds"], ["paper", "modded"])
        self.assertEqual(page(), {"paper"})
        fleet.poll = lambda h: fleet._snap[h["id"]]
        form = dict(name="n", version="1.21.1", vcpus=1, ram_gb=1, disk_gb=1, hoster_id=self.hid)
        self.assertIn("isn&#39;t available", self.post(self.c, "/servers/new", kind="vanilla", **form).text)
        self.assertEqual(set(re.findall(r'name="kind" value="(\w+)"', self.c.get("/servers/new").text)), {"paper", "modded"})
        self.assertEqual(self.post(self.c, "/servers/new", kind="paper", **form).status_code, 302)
        db.run("UPDATE listings SET preset='vanilla'")
        self.assertIn("isn&#39;t available", self.post(self.c, f"/plans/{self.pid}", name="n").text)

    def test_plans_with_several_kinds(self):
        self.user("boss", "admin", ["manage_listings"])
        admin = self.client("boss")
        form = dict(name="P", price="5", vcpus=1, ram_gb=1, disk_gb=5, per_user=1, backups=1, site_backups=0, hoster_ids=[self.hid], enabled=1)
        row = lambda: tuple(db.one("SELECT preset, kinds, version FROM listings WHERE id=?", self.pid))

        def save(**more):
            self.post(admin, f"/admin/plans/{self.pid}", **form, **more)
            return row()
        ticked = lambda: re.findall(r'name="kind" value="(\w+)" checked', admin.get(f"/admin/plans/{self.pid}").text)
        self.assertEqual(save(kind=["vanilla", "import"]), ("any", '["vanilla", "import"]', ""))
        self.assertEqual(ticked(), ["vanilla", "import"])
        self.assertIn("Vanilla or your own server", self.c.get("/plans").text)
        self.assertEqual(save(kind=["vanilla"], version="1.21.1"), ("any", '["vanilla"]', ""), "they choose the version")
        self.assertEqual(save(kind=["vanilla"], version="1.21.1", fixed=1), ("vanilla", "", "1.21.1"))
        self.assertEqual(ticked(), ["keep"])
        self.assertEqual(save(kind=["keep"]), ("vanilla", "", "1.21.1"))
        self.assertEqual(save(kind=["x"]), ("vanilla", "", "1.21.1"), "nothing was changed")
        self.assertEqual(save(kind=list(kinds.KINDS)), ("any", "", ""))
        self.assertEqual(ticked(), ["any"])
        self.assertEqual(save(kind=["bedrock"])[:2], ("bedrock", ""))

    def test_from_a_backup(self):
        """Another server from a backup, on the hoster or on this machine."""
        self.user("boss", "admin", ["manage_servers"])
        uid = db.one("SELECT id FROM users WHERE username='boss'")["id"]
        sid = db.run("INSERT INTO servers (user_id, hoster_id, hoster_server_id, name, preset, version, vcpus, ram_gb, disk_gb) "
                     "VALUES (?,?,'srv_x','Old','modpack','',3,7,9)", uid, self.hid).lastrowid
        name, data = "auto_2026-01-02_03-04-05.zip", self.data

        def call(h, method, path, *a, **k):
            if path.endswith("/backups"):
                return {"backups": [{"name": name, "size": len(data), "at": 5, "kind": "auto"}], "export": None}
            if method == "GET" and path == "/servers/srv_x":
                return {"spec": {"preset": "modpack", "loader": "fabric", "loader_version": "0.16.9", "version": "1.21.4"}}
            if method == "POST" and path == "/servers":
                self.request = k["body"]
            return {}
        hosters.call = call
        self.addCleanup(setattr, hosters, "_open", hosters._open)
        hosters._open = lambda *a, **k: io.BytesIO(data)
        fleet.poll = lambda h: fleet._snap[h["id"]]
        c = self.client("boss")

        def start(**form):
            r = self.post(c, f"/api/servers/{sid}/backup-server", **form)
            for _ in range(100):
                if r.status_code != 200 or self.newest()["id"] not in imports._fetching:
                    break
                time.sleep(.02)
            return r
        self.assertEqual(start(place="server", name="auto_2026-01-01_00-00-00.zip").status_code, 409)
        r = start(place="server", name=name)
        row = self.newest()
        self.assertEqual(r.json["url"], f"/servers/new?import={row['id']}")
        page = c.get(r.json["url"]).text
        for text in ('value="Old (from backup)"', f'name="import_id" value="{row["id"]}"', 'name="vcpus" type="number" min="1" value="3"',
                     'name="ram_gb" type="number" min="1" value="7"', "Made from a backup of Old"):
            self.assertIn(text, page)
        self.assertTrue(c.get(f"/api/imports/{row['id']}").json["ready"])
        found = self.post(c, f"/api/imports/{row['id']}").json["found"]
        self.assertEqual((found["preset"], found["version"], found["loader_version"]), ("fabric", "1.21.4", "0.16.9"))
        form = dict(name="New", kind="import", import_id=row["id"], import_kind="fabric", import_version="1.21.4", vcpus=1, ram_gb=2, disk_gb=5, hoster_id=self.hid)
        self.assertEqual(self.post(c, "/servers/new", **form).status_code, 302)
        self.assertEqual((self.request["spec"]["ram_gb"], self.request["import"]["id"], self.request["import"]["exact"]), (2, row["id"], True))
        # one kept here: the original stays when the import is thrown away
        kept = Path(TMP.name, "kept.zip")
        kept.write_bytes(data)
        db.run("INSERT INTO backups (server_id, name, path, size, at, kind) VALUES (?,?,?,?,5,'auto')", sid, name, str(kept), len(data))
        self.assertEqual(start(place="site", name=name).status_code, 200)
        row = self.newest()
        self.assertEqual(imports.path(row["id"]).read_bytes(), data)
        imports.remove(row["id"])
        self.assertTrue(kept.exists())
        # a hoster that breaks off
        hosters._open = lambda *a, **k: io.BytesIO(data[:50])
        start(place="server", name=name)
        self.assertIn("didn't arrive", c.get(f"/api/imports/{self.newest()['id']}").json["error"])
        self.assertEqual(self.post(c, f"/api/imports/{self.newest()['id']}").status_code, 409)
        # customers go on to the plans, and only with their own servers and files
        hosters._open = lambda *a, **k: io.BytesIO(data)
        self.assertEqual(self.post(self.c, f"/api/servers/{sid}/backup-server", place="server", name=name).status_code, 404)
        db.run("UPDATE servers SET user_id=(SELECT id FROM users WHERE username='a') WHERE id=?", sid)
        url = self.post(self.c, f"/api/servers/{sid}/backup-server", place="server", name=name).json["url"]
        self.assertTrue(url.startswith("/plans?import="))
        self.assertIn(f"/plans/{self.pid}?import=", self.c.get(url).text)
        self.assertNotIn("Made from", c.get(url.replace("/plans", "/servers/new")).text)
        db.run("UPDATE listings SET preset='vanilla'")
        self.assertEqual(self.post(self.c, f"/api/servers/{sid}/backup-server", place="server", name=name).status_code, 403)


class ManagedFiles(Base):
    def test_unlocking(self):
        owner, other = self.user("a"), self.user("b")
        sid = db.run("INSERT INTO servers (user_id, hoster_id, hoster_server_id, name, preset, version, vcpus, ram_gb, disk_gb) "
                     "VALUES (?,?,'srv_1','n','vanilla','1.21.1',2,4,10)", owner, self.hoster()).lastrowid
        asked = []
        hosters.call = lambda h, m, p, query=None, body=None, **k: asked.append((p.rsplit("/", 1)[1], query)) or {"entries": []}
        a, b = self.client("a"), self.client("b")

        def touch():
            asked.clear()
            a.get(f"/api/servers/{sid}/files")
            a.delete(f"/api/servers/{sid}/file?path=x", headers={"X-CSRF": a.token}, data={"csrf": a.token})
            self.post(a, f"/api/servers/{sid}/file/rename?path=x", to="y")
            return [(p, (q or {}).get("unlocked")) for p, q in asked]
        self.assertEqual(touch(), [("files", None), ("file", None), ("rename", None)], "locked unless asked for")
        self.assertEqual(self.post(b, f"/servers/{sid}/managed-files", unlocked=1).status_code, 404)
        self.post(a, f"/servers/{sid}/managed-files", unlocked=1)
        self.assertEqual(touch(), [("files", 1), ("file", 1), ("rename", 1)])
        self.post(a, f"/servers/{sid}/managed-files")
        self.assertEqual(touch()[0], ("files", None))


class DataPacks(Base):
    MATCHA = {"id": "v1", "project_id": "MATCHA", "version_number": "1", "game_versions": ["26.2"], "version_type": "release",
              "date_published": "2026-01-01", "dependencies": [{"dependency_type": "required", "project_id": "GONE"},
                                                                {"dependency_type": "required", "project_id": "AMOD"},
                                                                {"dependency_type": "required", "project_id": "LIB"}],
              "files": [{"filename": "m.zip", "primary": True, "url": "https://cdn.modrinth.com/m.zip", "hashes": {"sha1": "a" * 40}}]}

    def setUp(self):
        super().setUp()
        self.uid, self.hid = self.user("a"), self.hoster(datapacks=True)
        self.sid = db.run("INSERT INTO servers (user_id, hoster_id, hoster_server_id, name, preset, version, vcpus, ram_gb, disk_gb) "
                          "VALUES (?,?,'srv_x','s','vanilla','26.2',1,1,1)", self.uid, self.hid).lastrowid
        self.packs, self.settings = [], {"resource-pack": "", "resource-pack-sha1": ""}
        self.addCleanup(setattr, datapacks, "_get", datapacks._get)
        datapacks._get = self.modrinth

        def call(h, m, p, q=None, body=None, **k):
            self.sent.append((m, p))
            if p.endswith("/properties"):
                self.settings.update(body or {})
                return {"properties": dict(self.settings)}
            if m == "POST" and p.endswith("/install"):
                self.packs = [r for r in self.packs if r["file"] not in body["replaces"]] + [self.row(body["file"], body["hashes"]["sha1"])]
            elif m == "PUT":
                self.packs = [r for r in self.packs if r["file"] != q["file"]] + [self.row(q["file"], k["length"] * "b" + "c" * (40 - k["length"]))]
            elif m == "POST":
                self.packs = [r if r["file"] != body["file"] else {**r, "enabled": body.get("enabled", False)} for r in self.packs]
            return {"datapacks": [dict(r) for r in self.packs]}
        hosters.call = call

    @staticmethod
    def row(file, sha1, **more):
        return {"file": file, "sha1": sha1, "about": "", "broken": False, "assets": True, "folder": False, "enabled": True,
                "size": 1, "path": f"world/datapacks/{file}", **more}

    def modrinth(self, url, body=None):
        if "/version_files/update" in url:
            return {}
        if "/version_files" in url:
            return {"a" * 40: self.MATCHA} if "a" * 40 in body["hashes"] else {}
        if "/projects?" in url:
            return [{"id": "MATCHA", "title": "Matcha"}]
        name = url.split("/project/")[1].split("/")[0]
        if name == "GONE":
            raise modpacks.PackError("gone", 404)
        if "/version" in url:
            return {"MATCHA": [self.MATCHA], "AMOD": [], "LIB": [{**self.MATCHA, "id": "l", "project_id": "LIB", "dependencies": [
                {"dependency_type": "required", "project_id": "MATCHA"}], "files": [{**self.MATCHA["files"][0], "filename": "lib.zip"}]}]}[name]
        return {"id": name, "title": name.title()}

    def test_what_it_needs(self):
        found, missing = datapacks.resolve("MATCHA", "26.2", set())
        self.assertEqual([f["file"] for f in found], ["lib.zip", "m.zip"])
        self.assertEqual(missing, ["a pack that Modrinth doesn't have any more", "Amod"])
        with self.assertRaises(modpacks.PackError):
            datapacks.resolve("AMOD", "26.2", set())

    def test_textures_follow_their_pack(self):
        c = self.client("a")
        at = f"/api/servers/{self.sid}/datapacks"
        r = self.post(c, at + "/install", project="MATCHA").json
        self.assertEqual((r["textures"], r["home"], self.settings["resource-pack"]), ("Matcha", False, "https://cdn.modrinth.com/m.zip"))
        self.post(c, at + "/upload", file=(io.BytesIO(b"123"), "own.zip"))
        self.assertEqual(self.settings["resource-pack"], "https://cdn.modrinth.com/m.zip")            # one at a time
        r = self.post(c, at + "/textures", file="own.zip").json
        self.assertTrue(r["home"])
        self.assertEqual(self.settings["resource-pack"], f"http://localhost/textures/{self.sid}/{'bbb' + 'c' * 37}.zip")
        self.post(c, at + "/upload", file=(io.BytesIO(b"1234"), "own.zip"))                            # a new version
        self.assertEqual(self.settings["resource-pack-sha1"], "bbbb" + "c" * 36)
        self.assertIn(f"/{'bbbb' + 'c' * 36}.zip", self.settings["resource-pack"])
        self.addCleanup(setattr, hosters, "_open", hosters._open)

        class Resp(io.BytesIO):
            headers = {"Content-Length": "4"}
        hosters._open = lambda *a, **k: Resp(b"1234")
        anyone = site.app.test_client()
        self.assertEqual(anyone.get(f"/textures/{self.sid}/{'bbbb' + 'c' * 36}.zip").data, b"1234")
        for wrong in ("a" * 40, "bbb" + "c" * 37, "x"):                                                # not what it offers
            self.assertEqual(anyone.get(f"/textures/{self.sid}/{wrong}.zip").status_code, 404)
        self.post(c, at, file="own.zip", do="off")
        self.assertEqual(self.settings["resource-pack"], "")
        self.settings["resource-pack"] = "https://example.com/mine.zip"                                # set by hand: stays
        self.post(c, at, file="own.zip", do="on")
        self.post(c, at + "/textures", file="")
        self.assertEqual(self.settings["resource-pack"], "https://example.com/mine.zip")

    def test_not_for_bedrock_or_older_hosters(self):
        c = self.client("a")
        fleet._snap[self.hid]["capacity"]["datapacks"] = False
        self.assertEqual(c.get(f"/api/servers/{self.sid}/datapacks").status_code, 409)
        db.run("UPDATE servers SET preset='bedrock' WHERE id=?", self.sid)
        self.assertEqual(c.get(f"/servers/{self.sid}/datapacks").status_code, 404)


class Access(Base):
    def test_csrf_and_ownership(self):
        a, _ = self.user("alice"), self.user("bob")
        sid = db.run("INSERT INTO servers (user_id, hoster_id, hoster_server_id, name, preset, "
                     "version, vcpus, ram_gb, disk_gb) VALUES (?,?,'srv_x','s','vanilla','1',1,1,1)",
                     a, self.hoster()).lastrowid
        bob = self.client("bob")
        self.assertEqual(self.post(bob, f"/api/servers/{sid}/stop").status_code, 404)
        self.assertEqual(bob.get(f"/servers/{sid}").status_code, 404)
        alice = self.client("alice")
        self.assertEqual(alice.post(f"/api/servers/{sid}/stop").status_code, 400)  # no token
        self.assertEqual(self.sent, [])
        self.assertEqual(self.post(alice, f"/api/servers/{sid}/stop").status_code, 200)

    def test_admins_cannot_grant_or_touch_more_than_they_hold(self):
        owner, helper = self.user("owner", "superadmin"), self.user("helper", "admin", ["manage_admins"])
        big = self.user("big", "admin", ["manage_hosters"])
        c = self.client("helper")
        self.post(c, "/admin/admins/new", username="new", password="password1",
                  perms=["manage_hosters", "manage_admins"])
        self.assertEqual(db.one("SELECT perms FROM users WHERE username='new'")["perms"],
                         '["manage_admins"]')
        for target in (owner, helper, big):
            r = self.post(c, f"/admin/users/{target}/password", password="password2")
            self.assertEqual(r.status_code, 403)

    def server(self, owner, hoster, name="s", **more):
        row = dict(user_id=owner, hoster_id=hoster, hoster_server_id=f"srv_{name}", name=name,
                   preset="vanilla", version="1", vcpus=2, ram_gb=8, disk_gb=10, **more)
        return db.run(f"INSERT INTO servers ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                      *row.values()).lastrowid

    def new_server(self, c, hoster, name="n", vcpus=2, ram=8):
        self.post(c, "/servers/new", name=name, vcpus=vcpus, ram_gb=ram, disk_gb=5, hoster_id=hoster,
                  kind="vanilla", version="1.21.1")
        return bool(db.one("SELECT 1 FROM servers WHERE name=?", name))

    def test_out_of_stock(self):
        self.user("root", "superadmin"), self.user("cust")
        config.update(mode="public")
        self.addCleanup(config.update, mode=config.get("mode"))
        hid, r, c = self.hoster(), self.client("root"), self.client("cust")
        form = dict(name="Lonely", price="0", vcpus=1, ram_gb=1, disk_gb=5, per_user=0, backups=1, site_backups=0, enabled=1, kind="any")
        self.assertEqual(self.post(r, "/admin/plans/new", **form).status_code, 302)
        pid = db.one("SELECT id FROM listings WHERE name='Lonely'")["id"]
        def stock():
            seen = ["Out of stock" not in c.get("/plans").text, "out of stock" not in c.get(f"/plans/{pid}").text,
                    "Out of stock" not in r.get("/admin/plans").text]
            self.assertEqual(len(set(seen)), 1, seen)
            return seen[0]
        self.assertFalse(stock())                        # no hoster is selected
        self.post(c, f"/plans/{pid}", name="x", kind="vanilla", version="1.21.1")
        self.assertIsNone(db.one("SELECT 1 FROM orders"))
        self.post(r, f"/admin/plans/{pid}", **form, hoster_ids=hid)
        self.assertTrue(stock())
        self.post(r, f"/admin/plans/{pid}", **{**form, "ram_gb": 33}, hoster_ids=hid)      # more than it has free
        self.assertFalse(stock())
        db.run("UPDATE listings SET ram_gb=1")
        for left in ("available_threads", "available_ram_gb", "available_disk_gb"):
            fleet._snap[hid]["capacity"][left], before = 0, fleet._snap[hid]["capacity"][left]
            self.assertFalse(stock(), left)
            fleet._snap[hid]["capacity"][left] = before
        self.assertTrue(stock())

    STEPS = dict(name="Regular", vcpus=9, per_user=0, backups=1, site_backups=0, enabled=1, kind="any", sizing="slider")

    def slider(self, admin, pid=None, **form):
        """Saves a plan with a slider and returns its row, or what the page said."""
        page = self.post(admin, f"/admin/plans/{pid or 'new'}", **{**self.STEPS, **form})
        return db.one("SELECT * FROM listings WHERE name='Regular'") if page.status_code == 302 else re.search(r'toast error".*?<span>(.*?)</span>', page.text)[1]

    def test_customers_pick_the_size(self):
        self.user("root", "superadmin"), self.user("cust")
        config.update(mode="public")
        self.addCleanup(config.update, mode=config.get("mode"))
        hid, r, c = self.hoster(available_ram_gb=16), self.client("root"), self.client("cust")
        together = dict(pick="together", pricing="each", hoster_ids=hid, step_ram=["16", "4", "32"], step_cpu=["6", "4", "8"],
                        step_disk=["80", "20", "160"], step_price=["12", "0", "20.50"])
        for wrong, why in (({"pick": "x"}, "Choose how"), ({"step_ram": ["4", "4", "8"]}, "different"), ({"step_price": ["1", "0.20", "2"]}, "Stripe"),
                           ({"step_disk": ["x", "1", "1"]}, "whole number"), ({"step_ram": []}, "at least one"), ({"pricing": "rate"}, "starting price"),
                           ({"step_ram": [str(n) for n in range(1, 66)], "step_cpu": ["1"] * 65, "step_disk": ["1"] * 65, "step_price": ["1"] * 65}, "64 steps")):
            self.assertIn(why, self.slider(r, **{**together, **wrong}))
        plan = self.slider(r, **together)
        self.assertEqual((plan["ram_gb"], plan["vcpus"], plan["disk_gb"], plan["price_cents"], sizes.largest_disk(plan)), (4, 4, 20, 0, 160))
        shown = lambda: json.loads(html.unescape(re.search(r"data-sizer='(.*?)'", c.get("/plans").text)[1]))
        self.assertEqual([(s["ram"], *s["cpu"][0]) for s in shown()["steps"]], [(4, 4, 0, 1), (16, 6, 1200, 1), (32, 8, 2050, 0)])     # no room for the last
        self.assertIn('value="16"', c.get(f"/plans/{plan['id']}?ram_gb=16&vcpus=6").text)
        self.assertIn("4 to 32", re.sub(r"\s+", " ", r.get("/admin/plans").text))

        def order(ram, cpu, price, query=""):
            page = self.post(c, f"/plans/{plan['id']}{query}", name="n", kind="vanilla", version="1.21.1", ram_gb=ram, vcpus=cpu, price=price)
            return page.status_code == 302 or re.search(r'toast error".*?<span>(.*?)</span>', page.text)[1]
        for bad in ((16, 6, 1), (16, 4, 1200), (5, 4, 0), ("", "", ""), (32, 8, 2050)):
            self.assertNotEqual(order(*bad), True, bad)
        self.assertIsNone(db.one("SELECT 1 FROM orders"))
        asked = {}
        self.addCleanup(setattr, billing, "create_checkout_session", billing.create_checkout_session)
        billing.create_checkout_session = lambda **k: asked.update(k) or {"id": "cs_1", "url": "https://pay.example/1"}
        self.assertEqual(order(16, 6, 1200, "?ram_gb=4&vcpus=4&price=0"), True)              # the form counts, not the address
        self.assertEqual((asked["amount_cents"], asked["product_name"]), (1200, "Regular (16 GB RAM, 6 threads, 80 GB disk)"))
        o = db.one("SELECT * FROM orders")
        self.assertEqual((o["amount_cents"], json.loads(o["config"])["size"]), (1200, {"vcpus": 6, "ram_gb": 16, "disk_gb": 80}))
        for page in (c.get("/orders"), r.get("/admin/orders")):
            self.assertIn("16 GB RAM, 6 threads, 80 GB disk", page.text)
        # what was ordered counts, whatever becomes of the plan
        plan = self.slider(r, plan["id"], **{**together, "step_ram": ["1", "2", "3"]})
        sent = []
        hosters.call = lambda h, m, p, body=None, **k: sent.append(body) or {"id": "srv_x", "host_port": 1, "status": "provisioning"}
        provisioning.fulfil(o["id"], ("pending_payment",), paid=True)
        srv = db.one("SELECT * FROM servers")
        self.assertEqual((srv["ram_gb"], srv["vcpus"], srv["disk_gb"], srv["listing_id"]), (16, 6, 80, plan["id"]))
        self.assertEqual({k: sent[0]["spec"][k] for k in ("ram_gb", "vcpus", "disk_gb")}, {"ram_gb": 16, "vcpus": 6, "disk_gb": 80})
        # and back to one size
        self.assertEqual(self.slider(r, plan["id"], sizing="one", ram_gb=2, disk_gb=5, price="3")["sizes"], "")

    def test_steps_that_no_hoster_has_room_for(self):
        self.user("root", "superadmin")
        r, one = self.client("root"), self.hoster(available_threads=4, available_ram_gb=20)
        form = dict(pick="together", pricing="rate", base="0", per_ram="1", per_cpu="1", step_ram=["8", "16", "32"], step_cpu=["2", "4", "8"],
                    step_disk=["10"] * 3, step_price=[""] * 3)
        plan = self.slider(r, **form, hoster_ids=one)
        stock = lambda: [s["cpu"][0][2] for s in sizes.shown(plan, provisioning.rooms(None, plan))["steps"]]
        self.assertEqual(stock(), [1, 1, 0])
        two = self.hoster(available_threads=8, available_ram_gb=20)        # enough threads here and RAM nowhere: still no
        plan = self.slider(r, plan["id"], **form, hoster_ids=[one, two])
        self.assertEqual(stock(), [1, 1, 0])
        fleet._snap[two]["capacity"]["available_ram_gb"] = 32
        self.assertEqual(stock(), [1, 1, 1])
        for h in (one, two):
            fleet._snap[h]["capacity"]["available_threads"] = 1
        self.assertEqual(stock(), [0, 0, 0])
        self.assertIn("Out of stock", r.get("/admin/plans").text)

    def test_ram_and_threads_apart(self):
        root = self.user("root", "superadmin")
        hid, r = self.hoster(available_threads=4, available_ram_gb=20), self.client("root")
        apart = dict(pick="apart", hoster_ids=hid, step_ram=["4", "8", "24"], step_cpu=["", "", ""], step_disk=["10"] * 3, step_price=["4", "7", "9"],
                     cpu_n=["6", "2"], cpu_price=["5.5", "0"], base="1", per_ram="0.50", per_cpu="2")
        prices = lambda p: [[z["price_cents"] for z in step] for step in sizes.steps(sizes.of(p))]
        plan = self.slider(r, **apart, pricing="each")
        self.assertEqual(prices(plan), [[400, 950], [700, 1250], [900, 1450]])
        user = db.one("SELECT * FROM users WHERE id=?", root)
        stock = lambda: [[ok for _, _, ok in s["cpu"]] for s in sizes.shown(plan, provisioning.rooms(user, plan))["steps"]]
        self.assertEqual(stock(), [[1, 0], [1, 0], [0, 0]])
        plan = self.slider(r, plan["id"], **apart, pricing="rate")
        self.assertEqual(prices(plan), [[700, 1500], [900, 1700], [1700, 2500]])
        page = r.get(f"/admin/plans/{plan['id']}").text
        self.assertIn('name="per_ram" inputmode="decimal" value="0.50"', page)
        self.assertEqual(re.findall(r'name="cpu_n" inputmode="numeric" value="(\d+)"', page), ["2", "6"])
        self.assertIn("too many", self.slider(r, plan["id"], **{**apart, "pricing": "rate", "step_ram": [str(n) for n in range(1, 65)], "step_cpu": [""] * 64,
                      "step_disk": ["1"] * 64, "step_price": [""] * 64, "cpu_n": [str(n) for n in range(1, 65)], "cpu_price": [""] * 64}))

    def test_what_stays_free_on_a_hoster(self):
        self.user("root", "superadmin")
        hid, bodies = self.hoster(reserve_least=[2, 8], reserve_threads=2, reserve_ram_gb=8, total_threads=16, total_ram_gb=64), []
        hosters.call = lambda h, m, p, body=None, **k: bodies.append((p, body)) or {}
        c = self.client("root")
        self.assertIn('name="reserve_threads"', c.get("/admin/hosters").text)
        form = dict(id=hid, name="h", host="127.0.0.1", port=1, status="live")
        for more in ({}, {"reserve_threads": 2, "reserve_ram_gb": 8}, {"reserve_threads": "x", "reserve_ram_gb": 9}):
            self.post(c, "/admin/hosters/save", **form, **more)
        self.assertEqual(bodies, [])                     # nothing new, or nonsense
        self.post(c, "/admin/hosters/save", **form, reserve_threads=4, reserve_ram_gb=16)
        self.assertEqual(bodies, [("/reserve", {"threads": 4, "ram_gb": 16})])

    def test_admin_limits(self):
        root, a, b = self.user("root", "superadmin"), self.hoster(), self.hoster()
        shared, hidden = self.server(root, a, "shared"), self.server(root, a, "topsecret")
        r = self.client("root")
        self.post(r, "/admin/admins/new", username="lim", password="password1", perms=["manage_servers",
                  "manage_hosters", "manage_admins", "manage_users"], limits=1, lim_max=2, lim_hoster=[a],
                  lim_server=[shared], **{f"lim_threads_{a}": 6, f"lim_ram_gb_{a}": 20})
        me = db.one("SELECT * FROM users WHERE username='lim'")
        self.assertEqual(json.loads(me["limits"]), {"max_servers": 2, "servers": [shared], "hosters": {
            str(a): {"threads": 6, "ram_gb": 20, "disk_gb": 0}}})
        c = self.client("lim")
        self.assertEqual(c.get(f"/servers/{shared}").status_code, 200)
        self.assertEqual(c.get(f"/servers/{hidden}").status_code, 404)
        self.assertNotIn("topsecret", c.get("/servers").text + c.get("/admin/hosters").text)
        self.assertFalse(self.new_server(c, b))                        # not their hoster
        self.assertFalse(self.new_server(c, a, ram=21))
        self.assertTrue(self.new_server(c, a, "one", ram=16))
        self.assertFalse(self.new_server(c, a, "two", ram=5))           # 16 + 5 > 20
        self.assertTrue(self.new_server(c, a, "two", ram=4))
        self.assertFalse(self.new_server(c, a, "three", vcpus=1, ram=1))   # 2 at most
        self.assertEqual(self.post(c, f"/admin/hosters/{b}/delete").status_code, 403)
        self.assertEqual(self.post(c, "/admin/hosters/save", name="x", host="h", port=1, token="t",
                                   status="live").status_code, 403)
        # what they were given can't be passed on, nor taken from someone with more
        self.post(c, "/admin/admins/new", username="sub", password="password1", perms=["manage_servers"],
                  limits=1, lim_all=1)
        self.assertEqual(json.loads(db.one("SELECT limits FROM users WHERE username='sub'")["limits"])
                         ["hosters"], {})
        free = self.user("free", "admin")
        self.assertEqual(self.post(c, f"/admin/users/{free}/password", password="password2").status_code, 403)
        # access ends with the server
        db.run("DELETE FROM servers WHERE id=?", shared)
        names = c.get("/servers").text
        self.assertNotIn("shared", names)
        self.assertIn("one", names)
        self.post(r, f"/admin/users/{me['id']}/perms", perms=["manage_servers"], limits=1, lim_all=1)
        self.assertEqual(c.get(f"/servers/{hidden}").status_code, 200)

    def test_users_who_were_given_something(self):
        root, a, b = self.user("root", "superadmin"), self.hoster(resize=True), self.hoster()
        shared, hidden = self.server(root, a, "shared"), self.server(root, a, "topsecret")
        r = self.client("root")
        self.post(r, "/admin/users/new", username="kim", password="password1", limits=1, lim_all=1, lim_max=2,
                  lim_hoster=[a], lim_server=[shared], **{f"lim_threads_{a}": 6, f"lim_ram_gb_{a}": 20})
        kim = db.one("SELECT * FROM users WHERE username='kim'")
        self.assertEqual((kim["role"], kim["perms"], json.loads(kim["limits"])), ("user", "[]", {
            "max_servers": 2, "servers": [shared], "hosters": {str(a): {"threads": 6, "ram_gb": 20, "disk_gb": 0}}}))
        self.user("nobody")
        none = self.client("nobody")
        self.assertEqual(none.get("/servers/new").status_code, 403)
        self.assertFalse(self.new_server(none, a))
        c = self.client("kim")
        self.assertIn("shared", c.get("/servers").text)
        self.assertNotIn("topsecret", c.get("/servers").text)
        self.assertEqual(c.get(f"/servers/{hidden}").status_code, 404)
        for page in ("/admin/users", "/admin/hosters", "/admin/settings", "/admin/routing/"):
            self.assertEqual(c.get(page).status_code, 403, page)
        # someone else's server: to use, not to delete or resize
        self.assertNotIn("Delete server", c.get(f"/servers/{shared}/settings").text)
        self.assertEqual(self.post(c, f"/servers/{shared}/delete").status_code, 403)
        self.assertEqual(self.post(c, f"/servers/{shared}/size", vcpus=1, ram_gb=1, disk_gb=1).status_code, 403)
        self.assertEqual(self.post(c, f"/servers/{shared}/duplicate").status_code, 403)
        # what they bought as a plan doesn't use up what they were given
        plan = self.plan([a], price=0)
        self.server(kim["id"], a, "bought", listing_id=plan)
        self.assertFalse(self.new_server(c, b))
        self.assertFalse(self.new_server(c, a, ram=21))
        self.assertTrue(self.new_server(c, a, "one", ram=16))
        self.assertFalse(self.new_server(c, a, "two", ram=5))
        self.assertTrue(self.new_server(c, a, "two", ram=4))
        self.assertFalse(self.new_server(c, a, "three", vcpus=1, ram=1))
        one = db.one("SELECT id FROM servers WHERE name='one'")["id"]
        size = lambda sid: tuple(db.one("SELECT vcpus, ram_gb, disk_gb FROM servers WHERE id=?", sid))
        self.post(c, f"/servers/{one}/size", vcpus=2, ram_gb=17, disk_gb=5)       # 17 + 4 > 20
        self.assertEqual(size(one), (2, 16, 5))
        self.post(c, f"/servers/{one}/size", vcpus=4, ram_gb=10, disk_gb=50)
        self.assertEqual(size(one), (4, 10, 50))
        bought = db.one("SELECT id FROM servers WHERE name='bought'")["id"]
        self.assertEqual(self.post(c, f"/servers/{bought}/size", vcpus=9, ram_gb=9, disk_gb=9).status_code, 403)
        # a hoster without isolation is only for admins
        fleet._snap[a]["capacity"]["isolated"] = False
        self.post(c, f"/servers/{one}/delete")
        self.assertFalse(self.new_server(c, a, "four", vcpus=1, ram=1))
        # in a homelab they can sign in, others can't
        config.update(mode="homelab")
        self.addCleanup(config.update, mode="public")
        self.assertEqual(c.get("/servers").status_code, 200)
        self.assertEqual(none.get("/servers").status_code, 302)

    def test_everything_is_everything(self):
        self.user("root", "superadmin")
        r, row = self.client("root"), lambda n: db.one("SELECT * FROM users WHERE username=?", n)
        full = lambda n: site.auth.holds_all(row(n))
        # whatever else the form says
        self.post(r, "/admin/admins/new", username="boss", password="password1", everything=1, limits=1, actions=1, action=["power"], perms=["view_audit"])
        self.assertTrue(full("boss"))
        self.assertEqual(json.loads(row("boss")["denied"]), [])
        # the old way with every server, but not every permission, stays what it was
        self.post(r, "/admin/admins/new", username="some", password="password1", perms=["manage_servers", "manage_admins", "manage_users"], limits=1, lim_all=1)
        self.assertFalse(full("some"))
        # they can't give what they don't have, nor see it offered
        c = self.client("some")
        self.assertNotIn('name="everything"', c.get("/admin/users").text)
        self.post(c, "/admin/admins/new", username="sub", password="password1", everything=1, perms=["manage_servers"])
        self.assertEqual(row("sub")["perms"], '["manage_servers"]')
        self.post(c, f"/admin/users/{row('sub')['id']}/perms", everything=1, perms=["manage_servers"])
        self.assertEqual(row("sub")["perms"], '["manage_servers"]')
        # a full admin can, and it can be taken away again
        c = self.client("boss")
        self.assertIn('name="everything"', c.get("/admin/users").text)
        sid = f"/admin/users/{row('sub')['id']}"
        self.post(c, sid + "/perms", everything=1)
        self.assertTrue(full("sub"))
        self.post(c, sid + "/perms", perms=["view_audit"], limits=1)
        self.assertEqual(site.auth.perms(row("sub")), {"view_audit"})
        # a regular user never, except by being made an admin
        ann = self.user("ann")
        self.post(c, f"/admin/users/{ann}/perms", everything=1)
        self.assertEqual((row("ann")["role"], row("ann")["perms"]), ("user", "[]"))
        self.post(c, f"/admin/users/{ann}/role", everything=1)
        self.assertTrue(full("ann"))
        # also what a later version adds
        config.ALL_PERMISSIONS.append("new")
        self.addCleanup(config.ALL_PERMISSIONS.remove, "new")
        self.assertTrue(full("ann"))

    def test_what_was_taken_away(self):
        root, a = self.user("root", "superadmin"), self.hoster(resize=True)
        r = self.client("root")
        allowed = [x for x in config.ACTIONS if x not in ("delete", "files", "power", "create")]
        self.post(r, "/admin/admins/new", username="helper", password="password1", limits=1, lim_all=1,
                  perms=["manage_servers", "manage_users"], actions=1, action=allowed)
        sid = self.server(root, a, "s")
        c = self.client("helper")
        for path in (f"/servers/{sid}/delete", f"/api/servers/{sid}/start", f"/api/servers/{sid}/folder?path=x",
                     "/servers/new", f"/servers/{sid}/duplicate", f"/api/servers/{sid}/file?path=mods/../x.jar"):
            self.assertEqual(self.post(c, path).status_code, 403, path)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.post(c, f"/api/servers/{sid}/console", command="list").status_code, 200)
        self.assertNotEqual(self.post(c, f"/api/servers/{sid}/file?path=mods/x.jar").status_code, 403)
        page = c.get(f"/servers/{sid}/settings").text
        self.assertNotIn("Delete server", page)
        self.assertNotIn(f"/servers/{sid}/files", page)
        # nor can they get it back through somebody else
        self.post(c, "/admin/users/new", username="other", password="password1", actions=1, action=list(config.ACTIONS))
        self.assertEqual(set(json.loads(db.one("SELECT denied FROM users WHERE username='other'")["denied"])),
                         {"delete", "files", "power", "create"})
        free = self.user("free")
        self.assertEqual(self.post(c, f"/admin/users/{free}/password", password="password2").status_code, 403)
        self.post(r, f"/admin/users/{free}/perms", actions=1, action=["power"])
        self.assertEqual(self.post(c, f"/admin/users/{free}/perms", actions=1, action=list(config.ACTIONS)).status_code, 302)
        self.assertEqual(set(json.loads(db.one("SELECT denied FROM users WHERE id=?", free)["denied"])), {"delete", "files", "create"})

    def test_large_files(self):
        root, a = self.user("root", "superadmin"), self.hoster(pieces=True)
        sid, seen = self.server(root, a, "s"), []

        def call(h, m, p, query=None, body=None, length=None, **k):
            seen.append((m, p, query, body.read() if m == "PUT" else body))
            return {"id": "x" * 32} if m == "POST" else {"got": 3, "done": True}
        hosters.call = call
        c = self.client("root")
        url = f"/api/servers/{sid}/file/piece?path=w.zip"
        up = self.post(c, url, size=6 << 30).json
        self.assertEqual((up["piece"], seen[-1][3]), (imports.PIECE, {"size": 6 << 30}))
        r = c.put(f"{url}&id={up['id']}&at=0", data=b"abc", headers={"X-CSRF-Token": c.token})
        self.assertEqual((r.json["done"], seen[-1][2]["path"], seen[-1][3]), (True, "w.zip", b"abc"))
        self.assertEqual(c.put(f"{url}&id=1&at=0", data=b"abc").status_code, 400)          # no token
        self.user("eve")
        self.assertEqual(self.post(self.client("eve"), url, size=5).status_code, 404)
        self.post(self.r if hasattr(self, "r") else c, "/admin/users/new", username="modder", password="password1", limits=1,
                  lim_server=[sid], actions=1, action=["mods"])
        m = self.client("modder")
        self.assertEqual(self.post(m, url, size=5).status_code, 403)
        self.assertEqual(self.post(m, f"/api/servers/{sid}/file/piece?path=mods/x.jar", size=5).status_code, 200)
        fleet._snap[a]["capacity"]["pieces"] = False
        self.assertIsNone(self.post(c, url, size=50 << 20).json["id"])
        self.assertIn("older version", self.post(c, url, size=6 << 30).json["error"])

    def test_funny_mode_is_off_unless_chosen(self):
        self.user("root", "superadmin")
        self.addCleanup(config.update, funny=False, theme={})
        c, anyone = self.client("root"), site.app.test_client()
        marks = lambda page: ("data-funny" in page, "funny.js" in page)
        self.assertEqual((marks(c.get("/servers").text), marks(anyone.get("/login").text)), ((False, False), (False, False)))
        self.assertEqual(marks(c.get("/admin/settings").text), (False, True))          # to try it out
        self.post(c, "/admin/settings/theme", funny=1, fun=list(theme.FUNNY))
        self.assertEqual((marks(c.get("/servers").text), marks(anyone.get("/login").text)), ((True, True), (True, True)))
        sid = self.server(self.row("root")["id"], self.hoster(), web_page="localhost/server/abc")
        page = anyone.get("/server/abc")
        self.assertEqual((page.status_code, marks(page.text)), (200, (False, False)), sid)
        self.post(c, "/admin/settings/theme", accent="#2563eb")                        # not ticked
        self.assertEqual(marks(c.get("/servers").text), (False, False))
        self.post(c, "/admin/settings/theme", funny=1, fun=["spin", "bars", "x"])
        self.assertIn('data-funny="spin bars"', c.get("/servers").text)
        self.post(c, "/admin/settings/theme", funny=1, reset=1)
        self.assertEqual(marks(c.get("/servers").text), (False, False))
        config.update(funny=True)                                                      # saved by 0.21.0
        self.assertIn(f'data-funny="{" ".join(theme.FUNNY)}"', c.get("/servers").text)

    def test_ones_own_look(self):
        self.user("root", "superadmin")
        self.user("ann")
        self.addCleanup(config.update, funny=False, theme={})
        r, a, anyone = self.client("root"), self.client("ann"), site.app.test_client()

        def sees(c):
            page = c.get("/account" if c is not anyone else "/login").text
            sheet = re.search(r'/theme.css\?v=\w+', page)
            css = c.get(sheet[0]) if sheet else None
            if css:
                self.assertIn("max-age", css.headers["Cache-Control"])
            fun = re.search(r'<html[^>]*data-funny="([^"]*)"', page)
            return next((x for x in ("#15803d", "#7c3aed") if css and x in css.text), None), fun[1] if fun else ""
        green = dict(accent_on=1, accent="#15803d", funny=1, fun=["spin"])
        self.post(r, "/admin/settings/theme", **green)
        self.assertEqual([sees(c) for c in (r, a, anyone)], [("#15803d", "spin")] * 3)
        self.post(a, "/account/look", look="site", fun_look="off")
        self.assertEqual([sees(c) for c in (r, a, anyone)], [("#15803d", "spin"), ("#15803d", ""), ("#15803d", "spin")])
        self.post(a, "/account/look", look="own", accent_on=1, accent="#7c3aed", fun_look="own", funny=1, fun=["roll", "bars"])
        self.assertEqual([sees(c) for c in (r, a, anyone)], [("#15803d", "spin"), ("#7c3aed", "bars roll"), ("#15803d", "spin")])
        self.assertNotIn("max-age", r.get(f"/theme.css?v={theme.version(self.row('ann'))}").headers["Cache-Control"], "somebody else's")
        self.assertIn("Not saved", a.post("/account/look", data={"csrf": a.token, "look": "own", "light_text": "#ffffff"}, follow_redirects=True).text)
        self.assertEqual(sees(a), ("#7c3aed", "bars roll"))
        self.post(a, "/account/look", look="site", fun_look="site")
        self.assertEqual((sees(a), self.row("ann")["look"]), (("#15803d", "spin"), "{}"))
        self.assertEqual(self.post(anyone if hasattr(anyone, "token") else self.tokened(anyone), "/account/look").location, "/login")

    def test_every_request_about_servers_has_a_rule(self):
        for rule in site.app.url_map.iter_rules():
            if "server_id" in rule.arguments:
                self.assertTrue(rule.endpoint in site.NEEDS or rule.endpoint in site.FOR_ALL, rule.endpoint)
        self.assertEqual({a for needs in site.NEEDS.values() for a in needs}, set(config.ACTIONS))
        known = {r.endpoint for r in site.app.url_map.iter_rules()}
        self.assertLessEqual(set(site.NEEDS) | site.LOOKING | site.FOR_ALL, known)

    def test_only_who_controls_everything_gives_access(self):
        self.user("clerk", "admin", ["manage_users"])
        hid = self.hoster()
        c = self.client("clerk")
        self.post(c, "/admin/users/new", username="new", password="password1", limits=1, lim_hoster=[hid])
        self.assertEqual(db.one("SELECT limits FROM users WHERE username='new'")["limits"], "")
        given = self.user("given")
        db.run("UPDATE users SET limits=? WHERE id=?", json.dumps({"max_servers": 0, "servers": [], "hosters": {str(hid): {}}}), given)
        self.assertEqual(self.post(c, f"/admin/users/{given}/password", password="password2").status_code, 403)

    def test_linked_servers(self):
        root, a, b = self.user("root", "superadmin"), self.hoster(), self.hoster()
        first = self.server(root, a, "first", join_host="x.com")
        copy = self.server(root, b, "copy", copy_of=first, copy_kind="live", copy_step="sync", synced_at=1)
        c = self.client("root")
        self.assertEqual(self.post(c, f"/api/servers/{copy}/start").status_code, 409)
        self.assertIn("Move first to", c.get(f"/servers/{first}").text)       # and not the other way round
        self.assertIn("Unlink this copy", c.get(f"/servers/{copy}").text)
        self.post(c, f"/servers/{first}/delete")
        self.assertTrue(db.one("SELECT 1 FROM servers WHERE id=?", first))
        import copies
        import routing
        saved, routing.publish = routing.publish, lambda: None
        self.addCleanup(setattr, routing, "publish", saved)
        db.run("UPDATE servers SET host_port=25600 WHERE id=?", first)
        db.run("UPDATE servers SET host_port=25700 WHERE id=?", copy)
        db.run("DELETE FROM routes")
        db.run("INSERT INTO routes (kind, host, target) VALUES ('java','*','127.0.0.1:25600')")
        get = copies._get
        hosters_call, hosters.call = hosters.call, lambda *a, **k: (_ for _ in ()).throw(
            hosters.HosterError("down"))
        copies._trade(get(copy), get(first), "start")
        hosters.call = hosters_call
        self.assertEqual((get(first)["hoster_id"], get(first)["hoster_server_id"], get(first)["join_host"]),
                         (b, "srv_copy", "x.com"))
        self.assertEqual((get(copy)["hoster_id"], get(copy)["host_port"]), (a, 25600))
        self.assertEqual(db.one("SELECT target FROM routes")["target"], "127.0.0.1:25700")
        self.assertEqual(self.post(c, f"/api/servers/{first}/stop").status_code, 409)   # it is moving

    def test_players_are_warned_before_a_move(self):
        import copies
        said, clock = [], [0.0]

        class Time:
            time = staticmethod(lambda: clock[0])
            sleep = staticmethod(lambda s: clock.__setitem__(0, clock[0] + s))

        class Remote:
            online = 2
            info = lambda self: {"live": {"players": {"online": self.online}}}
            command = lambda self, text: said.append((round(clock[0]), text))
        saved, copies.time = copies.time, Time
        self.addCleanup(setattr, copies, "time", saved)
        copies._warn(Remote(), {})
        self.assertEqual(said[0][0], 0)
        self.assertIn("restarts in 60 seconds", said[0][1])
        self.assertEqual([at for at, _ in said], [0, 30, 50, 55, 56, 57, 58, 59])
        self.assertEqual(round(clock[0]), 60)
        said.clear()
        Remote.online = 0
        copies._warn(Remote(), {})
        self.assertEqual((said, round(clock[0])), ([], 60))

    @staticmethod
    def tokened(c):
        c.token = re.search(r'name="csrf" value="([^"]+)"', c.get("/login").text)[1]
        return c

    def row(self, name):
        return db.one("SELECT * FROM users WHERE username=?", name)

    def owner(self, sid):
        return db.one("SELECT u.username FROM servers s JOIN users u ON u.id=s.user_id WHERE s.id=?", sid)["username"]

    def friends(self, *names, **more):
        """A group with 8 threads and 16 GB of RAM on one hoster, made on the site."""
        self.root = self.user("root", "superadmin")
        self.hid, ids = self.hoster(resize=True, available_threads=32), [self.user(n) for n in names]
        self.r = self.client("root")
        self.post(self.r, "/admin/groups/save", **{"name": "Friends", "member": ids, "limits": 1, "sharing": 1, "lim_hoster": [self.hid],
                  f"lim_threads_{self.hid}": 8, f"lim_ram_gb_{self.hid}": 16, **more})
        return db.one("SELECT * FROM user_groups WHERE name='Friends'")["id"]

    def test_a_group_uses_its_room_together(self):
        gid = self.friends("ann", "ben")
        ann, ben = self.client("ann"), self.client("ben")
        self.assertTrue(self.new_server(ann, self.hid, "one", 4, 8))
        self.assertFalse(self.new_server(ben, self.hid, "two", 5, 8))
        self.assertTrue(self.new_server(ben, self.hid, "two", 4, 8))
        self.assertFalse(self.new_server(ann, self.hid, "three", 1, 1))
        one = db.one("SELECT id FROM servers WHERE name='one'")["id"]
        self.post(ann, f"/servers/{one}/size", vcpus=5, ram_gb=8, disk_gb=5)
        self.assertEqual(db.one("SELECT vcpus FROM servers WHERE id=?", one)["vcpus"], 4)
        # what somebody was given themselves doesn't come on top, except for servers
        extra = self.server(self.root, self.hid, "extra")
        self.post(self.r, f"/admin/users/{self.row('ann')['id']}/perms", group=gid, limits=1, lim_hoster=[self.hid], lim_server=[extra])
        self.assertFalse(self.new_server(ann, self.hid, "three", 1, 1))
        self.assertEqual((ann.get(f"/servers/{extra}").status_code, ben.get(f"/servers/{extra}").status_code), (200, 404))
        # leaving takes one's servers along, and the room with them
        self.post(self.r, f"/admin/users/{self.row('ann')['id']}/perms", group=0)
        self.assertTrue(self.new_server(ben, self.hid, "three", 4, 8))
        self.post(self.r, f"/admin/groups/{gid}/delete")
        self.assertEqual(self.row("ben")["group_id"], 0)
        self.assertFalse(self.new_server(ben, self.hid, "four", 1, 1))

    def test_what_a_group_cannot_do(self):
        gid = self.friends("ann", actions=1, action=[a for a in config.ACTIONS if a not in ("console", "delete")])
        ann = self.client("ann")
        sid = self.server(self.row("ann")["id"], self.hid)
        self.assertEqual(self.post(ann, f"/servers/{sid}/delete").status_code, 403)
        self.assertEqual(self.post(ann, f"/api/servers/{sid}/start").status_code, 200)
        # saving the account doesn't make it the account's own rule
        self.post(self.r, f"/admin/users/{self.row('ann')['id']}/perms", group=gid, actions=1, action=list(config.ACTIONS))
        self.assertEqual(self.row("ann")["denied"], "[]")
        self.assertEqual(self.post(ann, f"/servers/{sid}/delete").status_code, 403)

    def test_sharing_in_a_group(self):
        gid = self.friends("ann", "ben")
        self.user("eve")
        ann, ben, eve = self.client("ann"), self.client("ben"), self.client("eve")
        sid = self.server(self.row("ann")["id"], self.hid, "castle")
        self.assertEqual(ben.get(f"/servers/{sid}").status_code, 404)
        self.assertNotIn("castle", ben.get("/group").text)
        self.post(ann, f"/servers/{sid}/share", share="everyone")
        self.assertEqual((ben.get(f"/servers/{sid}").status_code, eve.get(f"/servers/{sid}").status_code), (200, 404))
        self.assertIn("castle", ben.get("/group").text)
        self.assertEqual(eve.get("/group").status_code, 404)
        self.assertEqual(self.post(ben, f"/api/servers/{sid}/start").status_code, 200)
        for path, data in (("delete", {}), ("size", dict(vcpus=1, ram_gb=1, disk_gb=1)), ("share", {"share": "nobody"}),
                           ("owner", dict(username="ben", password="password1"))):
            self.assertEqual(self.post(ben, f"/servers/{sid}/{path}", **data).status_code, 403, path)
        # an admin turns it off
        self.post(self.r, "/admin/groups/save", id=gid, name="Friends", limits=1, member=[self.row("ann")["id"], self.row("ben")["id"]])
        self.assertEqual(ben.get(f"/servers/{sid}").status_code, 404)
        self.assertNotIn("ann", ben.get("/group").text)
        self.assertEqual(self.post(ann, f"/servers/{sid}/share", share="everyone").status_code, 403)
        # in another group, nothing is shared until they say so
        self.post(self.r, "/admin/groups/save", name="Others", limits=1, sharing=1, member=[self.row("ann")["id"], self.row("eve")["id"]])
        self.assertEqual(eve.get(f"/servers/{sid}").status_code, 404)

    def test_sharing_with_one_member(self):
        gid = self.friends("ann", "ben", "cat")
        eve = self.user("eve")
        ann, ben, cat = self.client("ann"), self.client("ben"), self.client("cat")
        ids = {n: self.row(n)["id"] for n in ("ann", "ben", "cat")}
        sid = self.server(ids["ann"], self.hid, "castle")
        can = lambda: [c.get(f"/servers/{sid}").status_code == 200 for c in (ben, cat)]
        self.post(ann, f"/servers/{sid}/share", share="some", member=[ids["ben"], eve, ids["ann"]])
        self.assertEqual(([u["username"] for u in site.groups.shared_with(sid)], can()), (["ben"], [True, False]))
        self.assertIn("Shared with you", ben.get(f"/servers/{sid}").text)
        self.assertEqual(("castle" in ben.get("/group").text, "castle" in cat.get("/group").text), (True, False))
        self.assertEqual(self.post(ben, f"/servers/{sid}/share", share="everyone").status_code, 403)
        self.assertEqual(self.post(ben, f"/servers/{sid}/delete").status_code, 403)
        self.post(ann, f"/servers/{sid}/share", share="everyone")
        self.assertEqual(can(), [True, True])
        self.post(ann, f"/servers/{sid}/share", share="some", member=[ids["cat"]])
        self.assertEqual(can(), [False, True])
        # giving it to somebody in the group leaves the rest as it is
        self.post(ann, f"/servers/{sid}/owner", username="ben", password="password1")
        self.assertEqual((can(), ann.get(f"/servers/{sid}").status_code), ([True, True], 404))
        # leaving the group ends it, also after coming back
        for group in (0, gid):
            self.post(self.r, f"/admin/users/{ids['cat']}/perms", group=group)
            self.assertEqual(can(), [True, False])
        self.post(ben, f"/servers/{sid}/share", share="some", member=[ids["cat"]])
        self.post(self.r, "/admin/groups/save", id=gid, name="Friends", limits=1, member=list(ids.values()))      # turned off
        self.assertEqual(can(), [True, False])
        db.run("DELETE FROM servers WHERE id=?", sid)
        self.assertEqual(db.all("SELECT * FROM server_shares"), [])

    def test_giving_a_server_away(self):
        self.friends("ann", "ben")
        self.user("eve")
        ann = self.client("ann")
        sid = self.server(self.row("ann")["id"], self.hid, "castle", shared=1)
        give = lambda c, sid, to, password="password1": self.post(c, f"/servers/{sid}/owner", username=to, password=password)
        give(ann, sid, "ben", "wrong-one")
        give(ann, sid, "be")
        give(ann, sid, "eve")                  # has no room: a second account is no way around limits
        self.assertEqual(self.owner(sid), "ann")
        give(ann, sid, "ben")                  # the same room, so nothing to check
        self.assertEqual(self.owner(sid), "ben")
        self.assertEqual(ann.get(f"/servers/{sid}").status_code, 200)       # still shared
        self.assertEqual(self.post(ann, f"/servers/{sid}/delete").status_code, 403)
        # an admin who controls everything may give more than somebody's limits
        give(self.r, sid, "eve")
        self.assertEqual(self.owner(sid), "eve")
        self.assertEqual(ann.get(f"/servers/{sid}").status_code, 404)
        self.assertEqual(self.client("eve").get(f"/servers/{sid}").status_code, 200)
        # not a bought one, and none of an admin's on a machine that doesn't isolate
        bought = self.server(self.row("ann")["id"], self.hid, "bought", listing_id=1)
        give(ann, bought, "ben")
        self.assertEqual(self.owner(bought), "ann")
        fleet._snap[self.hid]["capacity"]["isolated"] = False
        mine = self.server(self.root, self.hid, "mine")
        give(self.r, mine, "ann")
        self.assertEqual(self.owner(mine), "root")
        # guessing the password ends
        fleet._snap[self.hid]["capacity"]["isolated"] = True
        other = self.server(self.row("ann")["id"], self.hid, "other")
        for _ in range(8):
            give(ann, other, "ben", "wrong-one")
        give(ann, other, "ben")
        self.assertEqual(self.owner(other), "ann")

    def test_owning_a_server_is_enough_to_sign_in(self):
        self.user("ann")
        hid, uid = self.hoster(), self.row("ann")["id"]
        config.update(mode="homelab")
        self.addCleanup(config.update, mode="public")
        self.assertFalse(auth.may_sign_in(self.row("ann")))
        sid = self.server(uid, hid, listing_id=1)
        self.assertFalse(auth.may_sign_in(self.row("ann")))         # a customer of before
        db.run("UPDATE servers SET listing_id=NULL WHERE id=?", sid)
        self.assertTrue(auth.may_sign_in(self.row("ann")))

    def test_users_become_admins_and_back(self):
        gid = self.friends("ann")
        uid, sid = self.row("ann")["id"], self.server(self.root, self.hid, "secret")
        mine = self.server(uid, self.hid, "mine", shared=1)
        ann = self.client("ann")
        self.post(self.r, f"/admin/users/{uid}/role", perms=["manage_servers"])
        row = self.row("ann")
        self.assertEqual((row["role"], row["perms"], row["group_id"]), ("admin", '["manage_servers"]', 0))
        self.assertEqual(row["limits"], site.limits.NOTHING)        # not "no limits"
        self.assertEqual((ann.get(f"/servers/{sid}").status_code, ann.get(f"/servers/{mine}").status_code), (404, 200))
        self.post(self.r, f"/admin/users/{uid}/perms", perms=["manage_servers"], limits=1, lim_all=1)
        self.assertEqual(ann.get(f"/servers/{sid}").status_code, 200)
        self.post(self.r, f"/admin/users/{uid}/role")
        row = self.row("ann")
        self.assertEqual((row["role"], row["perms"], row["limits"]), ("user", "[]", site.limits.NOTHING))
        self.assertEqual((ann.get(f"/servers/{sid}").status_code, ann.get(f"/servers/{mine}").status_code), (404, 200))
        # it takes both permissions, gives no more than one has, and never touches the owner or oneself
        self.user("half", "admin", ["manage_admins"])
        full = self.user("full", "admin", ["manage_admins", "manage_users"])
        self.assertEqual(self.post(self.client("half"), f"/admin/users/{uid}/role").status_code, 403)
        c = self.client("full")
        for target in (self.root, full):
            self.assertEqual(self.post(c, f"/admin/users/{target}/role").status_code, 403)
        self.post(c, f"/admin/users/{uid}/role", perms=["manage_servers", "manage_users"], limits=1, lim_all=1)
        self.assertEqual((self.row("ann")["perms"], self.row("ann")["limits"]), ('["manage_users"]', site.limits.NOTHING))

    def test_groups_are_for_who_controls_everything(self):
        gid = self.friends("ann")
        self.user("clerk", "admin", ["manage_users"])
        c = self.client("clerk")
        self.assertEqual(self.post(c, "/admin/groups/save", id=gid, name="x", limits=1).status_code, 403)
        self.assertEqual(self.post(c, f"/admin/groups/{gid}/delete").status_code, 403)
        ben = self.user("ben")
        self.post(c, f"/admin/users/{ben}/perms", group=gid)
        self.assertEqual(self.row("ben")["group_id"], 0)
        self.assertEqual(self.post(c, f"/admin/users/{self.row('ann')['id']}/password", password="password2").status_code, 403)

    def test_orders_are_locked_as_somebody_else(self):
        self.friends("ann")
        uid, plan = self.row("ann")["id"], self.plan([self.hid], price=0, per_user=5)
        clerk = self.user("clerk", "admin", ["manage_billing"])
        order = db.run("INSERT INTO orders (user_id, listing_id, amount_cents) VALUES (?,?,500)", uid, plan).lastrowid
        sid = self.server(uid, self.hid, "bought", listing_id=plan)
        db.run("INSERT INTO orders (user_id, listing_id, status, server_id) VALUES (?,?,'active',?)", uid, plan, sid)
        before = [tuple(r) for r in db.all("SELECT * FROM orders")]
        self.post(self.r, f"/admin/users/{uid}/become")
        for path in (f"/plans/{plan}", f"/orders/{order}/cancel", f"/orders/{order}/pay", f"/orders/{order}/server"):
            self.assertEqual(self.post(self.r, path, name="x").location, "/servers", path)
        self.post(self.r, f"/servers/{sid}/delete")
        self.assertTrue(db.one("SELECT 1 FROM servers WHERE id=?", sid))
        self.assertNotIn("Delete server", self.r.get(f"/servers/{sid}/settings").text)
        self.assertNotIn("/cancel", self.r.get("/orders").text)
        self.assertEqual(self.post(self.r, f"/api/servers/{sid}/start").status_code, 200)       # the rest works
        self.post(self.r, "/become-self")
        self.post(self.r, f"/admin/users/{clerk}/become")
        self.assertEqual(self.post(self.r, f"/admin/orders/{order}/cancel").location, "/servers")
        self.assertEqual([tuple(r) for r in db.all("SELECT * FROM orders")], before)
        self.assertIn("/cancel", self.client("ann").get("/orders").text)

    def test_admin_heading_only_with_something_under_it(self):
        self.user("root", "superadmin")
        for name, role, perms, shown in (("u", "user", [], False), ("none", "admin", [], False), ("srv", "admin", ["manage_servers"], False),
                                         ("log", "admin", ["view_audit"], True), ("root", "", [], True)):
            if role:
                self.user(name * 3, role, perms)
            self.assertEqual('<span class="group">Admin' in self.client(name * 3 if role else name).get("/servers").text, shown, name)

    def test_becoming_somebody_else(self):
        self.friends("ann")
        uid = self.row("ann")["id"]
        other = self.user("second", "superadmin")
        sid = self.server(self.root, self.hid, "secret")
        mine = self.server(uid, self.hid, "mine")
        full = self.user("full", "admin", config.ALL_PERMISSIONS)
        self.user("most", "admin", [p for p in config.ALL_PERMISSIONS if p != "view_audit"])
        lim = self.user("lim", "admin", config.ALL_PERMISSIONS)
        db.run("UPDATE users SET limits=? WHERE id=?", site.limits.NOTHING, lim)
        for name in ("most", "lim", "ann"):
            self.assertEqual(self.post(self.client(name), f"/admin/users/{full}/become").status_code, 403, name)
        c = self.client("full")
        for target in (other, full):
            self.assertEqual(self.post(c, f"/admin/users/{target}/become").status_code, 403)
        self.post(c, f"/admin/users/{uid}/become")
        self.assertIn("Back to full", c.get("/servers").text)
        self.assertEqual((c.get(f"/servers/{sid}").status_code, c.get("/admin/users").status_code), (404, 403))
        self.assertEqual(self.post(c, "/account", current="password1", new="password2", again="password2").status_code, 403)
        self.assertEqual(self.post(c, f"/admin/users/{lim}/become").status_code, 403)       # ann may not
        self.post(c, f"/servers/{mine}/rename", name="better")
        self.assertEqual(db.one("SELECT actor FROM audit_log WHERE action='server.rename' ORDER BY id DESC")["actor"], "full as ann")
        self.post(c, "/become-self")
        self.assertEqual(c.get(f"/servers/{sid}").status_code, 200)
        # it ends together with the right to it
        self.post(c, f"/admin/users/{uid}/become")
        db.run("UPDATE users SET perms='[]' WHERE id=?", full)
        self.assertIn('<span class="who">full<', c.get("/servers").text)
        db.run("UPDATE users SET disabled=1 WHERE id=?", full)
        self.assertEqual(c.get("/servers").status_code, 302)

    def test_deep_sleep(self):
        gid = self.friends("ann", "ben")
        fleet._snap[self.hid]["capacity"]["sleep"] = True
        ann = self.client("ann")
        self.assertTrue(self.new_server(ann, self.hid, "one", 8, 16))
        row = lambda: db.one("SELECT * FROM servers WHERE name='one'")
        sid = row()["id"]
        live = {"status": "stopped", "error": None, "phase": None, "started_at": None, "live": {}, "sleep": ""}
        fleet._snap[self.hid]["servers"][row()["hoster_server_id"]] = live
        self.assertEqual(self.post(ann, f"/servers/{sid}/sleep", mode="owner").status_code, 403)
        hosters.call = lambda h, m, p, *a, **k: self.sent.append((m, p)) or {"properties": {}}
        self.assertEqual(["Put into deep sleep" in c.get(f"/servers/{sid}/settings").text for c in (ann, self.r)], [False, True])

        def sleep(mode):
            self.post(self.r, f"/servers/{sid}/sleep", mode=mode)
            live["sleep"] = row()["asleep"]
            return live["sleep"]
        self.assertEqual(sleep("admin"), "admin")
        now = ann.get(f"/api/servers/{sid}").json
        self.assertEqual((now["label"], now["can"]["start"]), ("Deep sleep", False))
        self.assertEqual((sleep("wake"), sleep("owner")), ("", "owner"))
        self.assertTrue(ann.get(f"/api/servers/{sid}").json["can"]["start"])
        # meanwhile it doesn't use up what the group has, and waking it needs that back
        self.assertTrue(self.new_server(self.client("ben"), self.hid, "two", 2, 2))
        r = self.post(ann, f"/api/servers/{sid}/start")
        self.assertEqual(r.status_code, 409)
        self.assertIn("6 CPU threads left", r.json["error"])
        db.run("DELETE FROM servers WHERE name='two'")
        self.assertEqual(self.post(ann, f"/api/servers/{sid}/start").status_code, 200)
        self.assertEqual(row()["asleep"], "")
        self.assertFalse(self.new_server(ann, self.hid, "three", 1, 1))
        db.run("UPDATE servers SET copy_kind='live', copy_of=1 WHERE id=?", sid)
        live["sleep"] = ""
        self.assertEqual(sleep("owner"), "")

    def test_homelab_is_admins_only(self):
        self.user("alice")
        c = self.client("alice")
        config.update(mode="homelab")
        self.addCleanup(config.update, mode="public")
        self.assertEqual(c.get("/servers").status_code, 302)


class Webhooks(Base):
    def setUp(self):
        super().setUp()
        db.run("DELETE FROM webhooks")
        self.sent = []
        self.addCleanup(setattr, webhooks._queue, "put_nowait", webhooks._queue.put_nowait)
        webhooks._queue.put_nowait = self.sent.append
        webhooks._last.clear(), webhooks._down.clear()
        self.hid = self.hoster()
        self.row = db.one("SELECT * FROM hosters WHERE id=?", self.hid)
        self.ann, self.ben = self.user("ann"), self.user("ben")
        self.root = self.user("root", "superadmin")
        self.sid = db.run("INSERT INTO servers (user_id, hoster_id, hoster_server_id, name, preset, version, vcpus, ram_gb, disk_gb, host_port) "
                          "VALUES (?,?,'srv_a','Castle','vanilla','1.21.1',1,1,1,25600)", self.ann, self.hid).lastrowid

    def hook(self, uid, *events, **more):
        return webhooks.save({"name": "x", "url": "https://example.com/x", "kind": "json", "events": json.dumps(events), **more}, uid)

    def live(self, status="running", **more):
        webhooks.look(self.row, {"ok": True, "servers": {"srv_a": {"status": status, "live": {}, **more}}})
        out = [(h, d["event"], d["text"]) for h, d in self.sent]
        self.sent.clear()
        return out

    def test_what_is_noticed(self):
        mine = self.hook(self.ann, *[e for e, x in webhooks.EVENTS.items() if not x[2]])
        self.assertEqual(self.live("stopped"), [])                    # the first look is only a start
        self.live("starting")
        self.assertEqual(self.live("running"), [(mine, "server.started", "Castle is running.")])
        players = lambda *n, online=None: {"live": {"players": {"online": len(n) if online is None else online, "names": list(n)}}}
        self.live(**players())
        self.assertEqual(self.live(**players("Kim")), [(mine, "player.joined", "Kim joined Castle. 1 online.")])
        self.assertEqual(self.live(**players("Lee")), [(mine, "player.joined", "Lee joined Castle. 1 online."), (mine, "player.left", "Kim left Castle. 1 online.")])
        self.assertEqual(self.live(**players("Kim", online=40)), [])   # it doesn't name everybody any more
        self.assertEqual([e for _, e, _ in self.live("starting", crash={"at": 5, "why": "Boom."})], ["server.crashed"])
        self.assertEqual(self.live("running", crash={"at": 5, "why": "Boom."})[0][1], "server.started")
        self.live("stopping"), self.live("starting")                   # a restart is no stop
        self.assertEqual([e for _, e, _ in self.live("running")], ["server.started"])
        self.assertEqual(self.live("crashed", error="No memory."), [(mine, "server.crashed", "Castle crashed. No memory.")])
        self.assertEqual(self.live("fixing", question={"id": "q", "text": "Remove Core"}), [
            (mine, "fix.question", "The pack fixer of Castle waits for an answer. Remove Core?")])
        self.assertEqual(self.live("fixing", question={"id": "q", "text": "Remove Core"}), [])
        self.assertEqual([e for _, e, _ in self.live("crashed", unfixed=True, error="No.")], ["fix.failed"])
        self.live("fixing")
        self.assertEqual([e for _, e, _ in self.live("starting", unfixed=False)], ["fix.done"])
        self.assertEqual([e for _, e, _ in self.live("starting", backup={"at": 9, "ok": False, "error": "Full"})], ["backup.failed"])
        self.assertEqual(self.live("starting", backup={"at": 10, "ok": True, "result": "same"}), [])

    def test_who_is_told(self):
        anns, bens = self.hook(self.ann, "server.stopped"), self.hook(self.ben, "server.stopped")
        whole, other = self.hook(self.root, "server.stopped", "hoster.down", whole=1), self.hook(self.root, "server.stopped", servers="[999]")
        told = lambda: (self.live("running"), sorted(h for h, _, _ in self.live("stopped")))[1]
        self.assertEqual(told(), sorted([anns, whole]))
        db.run("INSERT INTO user_groups (name, limits) VALUES ('G', ?)", limits.NOTHING)
        gid = db.one("SELECT id FROM user_groups")["id"]
        self.addCleanup(db.run, "DELETE FROM user_groups")
        db.run("UPDATE users SET group_id=? WHERE id IN (?,?)", gid, self.ann, self.ben)
        db.run("UPDATE servers SET shared=1 WHERE id=?", self.sid)
        self.assertEqual(told(), sorted([anns, bens, whole]))         # shared with ben now
        db.run("UPDATE servers SET shared=0 WHERE id=?", self.sid)
        db.run("UPDATE users SET disabled=1 WHERE id=?", self.ann)
        self.assertEqual(told(), [whole])
        # Hosters that are away for a moment are nobody's business.
        webhooks.look(self.row, {"ok": False, "error": "no"})
        self.assertEqual(self.sent, [])
        webhooks._down[self.hid][0] -= 100
        webhooks.look(self.row, {"ok": False, "error": "no"})
        webhooks.look(self.row, {"ok": False, "error": "no"})
        self.assertEqual([(h, d["event"]) for h, d in self.sent], [(whole, "hoster.down")])
        db.run("UPDATE users SET role='admin', perms='[]' WHERE id=?", self.root)
        self.sent.clear()
        self.assertEqual(told(), [])                                   # no longer an admin of everything

    def test_nobody_reaches_another_ones(self):
        c, bens = self.client("ann"), self.hook(self.ben, "server.stopped")
        for action in ("test", "toggle", "delete"):
            self.assertEqual(self.post(c, f"/webhooks/{bens}/{action}").status_code, 404)
        self.assertEqual(self.post(c, "/webhooks/save", id=bens, url="https://evil.com", event="server.stopped").status_code, 404)
        self.assertNotIn(f"hook-{bens}", c.get("/webhooks").text)
        self.post(c, "/webhooks/save", url="https://discord.com/api/webhooks/1/x", event=["server.stopped", "user.registered"], whole="1", some="1", server=[self.sid, 12345])
        w = db.one("SELECT * FROM webhooks WHERE user_id=?", self.ann)
        self.assertEqual((w["kind"], w["whole"], w["events"], w["servers"]), ("discord", 0, '["server.stopped"]', f"[{self.sid}]"))
        page = self.client("root").get("/webhooks").text
        self.assertIn(f"hook-{bens}", page)
        self.assertNotIn(db.one("SELECT secret FROM webhooks WHERE id=?", bens)["secret"], page)
        self.assertEqual(self.post(self.client("root"), f"/webhooks/{bens}/toggle").status_code, 302)
        self.assertEqual(db.one("SELECT enabled FROM webhooks WHERE id=?", bens)["enabled"], 0)
        for bad in ("ftp://a.com", "javascript:x", "https://u:p@a.com/", "https://a.com:99999/", "http://a b.com", "nothing"):
            with self.assertRaises(webhooks.WebhookError, msg=bad):
                webhooks.read(ImmutableMultiDict([("url", bad), ("event", "server.stopped")]), None, False)

    def test_only_the_outside_can_be_called(self):
        for ip in ("127.0.0.1", "10.0.0.1", "192.168.77.1", "172.17.0.1", "169.254.169.254", "100.64.0.1", "0.0.0.0", "::1", "fe80::1%eth0", "fd00::1",
                   "::ffff:192.168.77.1", "64:ff9b::c0a8:1", "2002:c0a8:1::", "224.0.0.1", "::"):
            self.assertFalse(webhooks.outside(ip), ip)
        for ip in ("1.1.1.1", "2606:4700:4700::1111", "::ffff:1.1.1.1"):
            self.assertTrue(webhooks.outside(ip), ip)
        got = []

        class Receiver(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                got.append((self.path, dict(self.headers), self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(302 if self.path == "/go" else 429 if self.path == "/busy" else 204)
                self.send_header("Location", "/elsewhere")
                self.send_header("Retry-After", "2.5")
                self.end_headers()

            def log_message(self, *a):
                pass
        server = http.server.HTTPServer(("127.0.0.1", 0), Receiver)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        here = f"http://127.0.0.1:{server.server_port}"
        anns, mine = (db.one("SELECT * FROM webhooks WHERE id=?", self.hook(u, "server.stopped", url=here + "/x")) for u in (self.ann, self.root))
        data = {"event": "server.stopped", "text": "Castle stopped.", "at": 0, "server": {"id": 1, "name": "Castle", "owner": "ann", "address": "a.b"}}
        with self.assertRaisesRegex(webhooks.WebhookError, "private network"):
            webhooks.deliver(anns, data)
        # A name that leads outside at first and inside a moment later: only the first answer is used.
        look = socket.getaddrinfo
        self.addCleanup(setattr, socket, "getaddrinfo", look)
        asked = []
        socket.getaddrinfo = lambda *a, **k: asked.append(a) or [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.77.1" if len(asked) > 1 else "203.0.113.9", 80))]
        real = webhooks.socket.socket.connect
        self.addCleanup(setattr, webhooks, "outside", webhooks.outside)
        webhooks.outside = lambda ip: ip == "203.0.113.9"
        to = []

        class Fake(socket.socket):
            def connect(self, where):
                to.append(where)
                raise OSError("stop")
        self.addCleanup(setattr, socket, "socket", socket.socket)
        plain, socket.socket = socket.socket, Fake
        with self.assertRaises(webhooks.WebhookError):
            webhooks.deliver(anns, data)
        socket.socket, socket.getaddrinfo = plain, look
        self.assertEqual((to, len(asked)), ([("203.0.113.9", 80)], 1))
        self.assertEqual(got, [])
        webhooks.deliver(mine, data)                                   # an admin of everything may use the own network
        path, headers, sent = got.pop()
        self.assertEqual(headers["X-Mchoster-Signature"], "sha256=" + hmac.new(mine["secret"].encode(), sent, "sha256").hexdigest())
        self.assertEqual(json.loads(sent)["server"]["name"], "Castle")
        with self.assertRaisesRegex(webhooks.WebhookError, "302"):     # not followed
            webhooks.deliver({**mine, "url": here + "/go"}, data)
        self.assertEqual([p for p, *_ in got], ["/go"])
        with self.assertRaises(webhooks.WebhookError) as caught:
            webhooks.deliver({**mine, "url": here + "/busy"}, data)
        self.assertEqual(caught.exception.later, 3)

    def test_the_shape_of_a_message(self):
        data = {"event": "player.joined", "text": "@everyone <b>&", "at": 0, "server": {"name": "Castle", "owner": "ann", "address": "a.b"}}
        hook = {"kind": "discord", "message": ""}
        out = json.loads(webhooks.body(hook, data))
        self.assertEqual((out["allowed_mentions"], out["embeds"][0]["title"]), ({"parse": []}, "Player joined: Castle"))
        self.assertIn("&lt;b&gt;&amp;", json.loads(webhooks.body({**hook, "kind": "slack"}, data))["text"])
        self.assertEqual(json.loads(webhooks.body({**hook, "kind": "teams"}, data))["type"], "message")
        self.assertEqual(json.loads(webhooks.body({"kind": "json", "message": "{server} at {address}: {text}"}, data))["text"], "Castle at a.b: @everyone <b>&")

    def test_it_gives_up_in_the_end(self):
        self.addCleanup(setattr, webhooks, "deliver", webhooks.deliver)
        self.addCleanup(setattr, webhooks, "TRIES", webhooks.TRIES)
        webhooks.TRIES = (0, 0)
        tries = []

        def fail(hook, data):
            tries.append(1)
            exc = webhooks.WebhookError("nope")
            exc.later = None
            raise exc
        webhooks.deliver = fail
        hid = self.hook(self.ann, "server.stopped")
        for _ in range(webhooks.GIVE_UP + 3):
            webhooks._send(hid, {})
        w = db.one("SELECT * FROM webhooks WHERE id=?", hid)
        self.assertEqual((w["enabled"], w["fails"], len(tries)), (0, webhooks.GIVE_UP, webhooks.GIVE_UP * 2))
        self.assertIn("turned off", w["error"])


if __name__ == "__main__":
    unittest.main()
