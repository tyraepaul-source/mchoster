"""Site rules, against a throwaway database and faked hosters."""
import hashlib
import hmac
import json
import re
import sys
import tempfile
import time
import unittest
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
import db
import fleet
import hosters
import modpacks
import properties
import theme

auth.ITERATIONS = 1000
CAP = {"available_threads": 8, "available_ram_gb": 32, "available_disk_gb": 100, "isolated": True,
       **{f"{k}_{u}": 0 for k in ("total", "reserve", "allocated") for u in ("threads", "ram_gb", "disk_gb")}}


class Base(unittest.TestCase):
    def setUp(self):
        for t in ("orders", "servers", "listings", "hosters", "users"):
            db.run(f"DELETE FROM {t}")
        fleet._ready.set()
        fleet._snap.clear()
        self.sent = []
        self.addCleanup(setattr, hosters, "call", hosters.call)
        self.addCleanup(setattr, fleet, "poll", fleet.poll)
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
        for bad in ({"light_text": "#ffffff"}, {"dark_bg": "red;}"}, {"accent_on": "1", "accent": "x"}):
            with self.assertRaises(theme.ThemeError):
                theme.read(bad)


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

    def test_homelab_is_admins_only(self):
        self.user("alice")
        c = self.client("alice")
        config.update(mode="homelab")
        self.addCleanup(config.update, mode="public")
        self.assertEqual(c.get("/servers").status_code, 302)


if __name__ == "__main__":
    unittest.main()
