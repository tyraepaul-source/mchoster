"""Routing as the site sees it: input, server addresses, nginx import, access."""
import html
import io
import json
import subprocess
import unittest
import zipfile

import test_site as t
import config
import db
import nginx_export
import nginx_import
import routing

for name in ("STATE", "STATUS", "STOPPED"):
    setattr(routing, name, config.DATA_DIR / getattr(routing, name).name)
routing.CERTS = config.DATA_DIR / "certs"
routing.ensure_router = lambda force=False: None
routing.dns = lambda host: "here"
routing.public_ip = lambda: "203.0.113.1"

NGINX = """
http {
  client_max_body_size 40G;
  upstream app { server 10.0.0.2:80 backup; server 10.0.0.1:80; }
  server { listen 80; server_name a.com; return 301 https://$host$request_uri; }
  server { listen 443 ssl; server_name a.com .b.com; proxy_read_timeout 1h;
    location / { proxy_pass http://app; }
    location /api/ { proxy_pass http://10.0.0.3:9/v1/; proxy_buffering off; }
    location ~ \\.php$ { fastcgi_pass x; } }
  server { listen 80 default_server; server_name _; location / { proxy_pass http://10.0.0.9:9090; } }
  server { listen 80; server_name old.com; return 301 https://new.com$request_uri; }
}"""


class Routing(t.Base):
    def setUp(self):
        db.run("DELETE FROM routes")
        super().setUp()
        config.update(routing={"mode": "all", "site_domain": "site.com"})
        self.user("root", "superadmin")

    def msg(self, response, c):
        return html.unescape(c.get("/account").text)

    def test_only_with_permission(self):
        self.user("cust")
        self.user("adm", "admin", ["manage_settings", "manage_servers"])
        self.user("net", "admin", ["manage_routing"])
        for name, code in (("cust", 403), ("adm", 403), ("net", 200)):
            c = self.client(name)
            self.assertEqual(c.get("/admin/routing/").status_code, code)
            self.post(c, "/admin/routing/routes/new", kind="http", host=f"{name}.com", target="1.1.1.1")
        self.assertEqual([r["host"] for r in db.all("SELECT host FROM routes")], ["net.com"])

    def test_cleaning(self):
        self.assertEqual(routing.clean_host("https://A.Example.com:80/x"), "a.example.com")
        self.assertEqual(routing.clean_target("10.0.0.1:80", "http"), "http://10.0.0.1:80")
        self.assertEqual(routing.clean_target("10.0.0.1", "java"), "10.0.0.1:25565")
        for bad in ("", "a b", "{x}.com", "*.a.com", "a..b", "-"):
            with self.assertRaises(routing.RoutingError):
                routing.clean_host(bad)
        for bad in ("", "ftp://a", "a:99999", "a/{x}", "a:1 b"):
            with self.assertRaises(routing.RoutingError):
                routing.clean_target(bad, "http")

    def test_patterns(self):
        self.assertEqual(routing.clean_join_pattern("{random_id}.mc.x.com"), "{random_id}.mc.x.com")
        self.assertEqual(routing.dns_name("{random_id}.mc.x.com"), "*.mc.x.com")
        with self.assertRaisesRegex(routing.RoutingError, r"Use \{random_id\}\.x\.com to join"):
            routing.clean_join_pattern("x.com/server/{random_id}")
        for bad in ("mc.x.com", "{nope}.x.com", "{name}", "{owner}.x.com"):
            with self.assertRaises(routing.RoutingError):
                routing.clean_join_pattern(bad)
        with self.assertRaises(routing.RoutingError):
            routing.clean_page_pattern("x.com/admin/{id}", {"admin"})

    def server(self, name, port=25600):
        return db.run("INSERT INTO servers (user_id, hoster_id, hoster_server_id, name, preset, version,"
                      " vcpus, ram_gb, disk_gb, host_port) VALUES ((SELECT id FROM users LIMIT 1),?,"
                      "'s',?,'vanilla','1.21.1',1,1,1,?)", self.hid, name, port).lastrowid

    def test_addresses_come_and_go_with_servers(self):
        self.hid = self.hoster()
        routing.save(join_pattern="{name}.mc.com", page_pattern="site.com/server/{random_id}")
        first, second = self.server("My Server!"), self.server("my server", 25601)
        routing.publish()
        java = json.loads(routing.STATE.read_text())["java"]
        self.assertEqual({h: r["target"] for h, r in java.items()}, {
            "my-server.mc.com": "127.0.0.1:25600", "my-server-2.mc.com": "127.0.0.1:25601"})
        page = db.one("SELECT web_page FROM servers WHERE id=?", first)["web_page"].split("/", 1)[1]
        visitor = t.site.app.test_client()
        self.assertIn("My Server!", visitor.get("/" + page, headers={"Host": "site.com"}).text)
        self.assertEqual(visitor.get("/" + page, headers={"Host": "other.com"}).status_code, 404)
        db.run("DELETE FROM servers WHERE id=?", second)
        routing.publish()
        self.assertEqual(list(json.loads(routing.STATE.read_text())["java"]), ["my-server.mc.com"])

    def test_the_site_can_not_be_locked_out(self):
        c = self.client("root")
        self.post(c, "/admin/routing/routes/new", kind="http", host="site.com", target="10.0.0.1")
        self.assertFalse(db.all("SELECT * FROM routes"))
        routing.add({"kind": "http", "host": "site.com", "path": "", "target": "http://10.0.0.1",
                     "options": {}})
        mine = [r for r in routing.build()["routes"] if r["host"] == "site.com"]
        self.assertEqual([r["target"] for r in mine], [f"http://127.0.0.1:{config.port()}"])

    def test_no_limit_is_kept(self):
        c = self.client("root")
        self.post(c, "/admin/routing/routes/new", kind="http", host="a.com", target="10.0.0.1",
                  max_upload_mb="0")
        self.assertEqual(json.loads(db.one("SELECT options FROM routes")["options"])["max_upload_mb"], 0)

    def test_visitor_address_only_from_trusted(self):
        seen = {}

        def inner(environ, start):
            seen.update(ip=environ["REMOTE_ADDR"], scheme=environ["wsgi.url_scheme"])
        app = t.site.RealVisitor(inner)

        def ask(peer, **headers):
            app({"REMOTE_ADDR": peer, "wsgi.url_scheme": "http", **headers}, None)
            return seen["ip"], seen["scheme"]
        sent = {"HTTP_X_REAL_IP": "8.8.8.8", "HTTP_X_FORWARDED_PROTO": "https"}
        self.assertEqual(ask("127.0.0.1", **sent), ("8.8.8.8", "https"))
        self.assertEqual(ask("192.168.0.9", **sent), ("192.168.0.9", "http"))
        # Cloudflare's header counts only if Cloudflare was really the visitor
        self.assertEqual(ask("127.0.0.1", HTTP_CF_CONNECTING_IP="1.2.3.4", **sent)[0], "8.8.8.8")
        self.assertEqual(ask("127.0.0.1", HTTP_X_REAL_IP="104.16.0.1",
                             HTTP_CF_CONNECTING_IP="1.2.3.4")[0], "1.2.3.4")

    def test_nginx(self):
        r = nginx_import.Reader(NGINX)
        got = {x["host"] + x["path"]: (x["target"], x["options"]) for x in r.routes}
        self.assertEqual(set(got), {"a.com", "b.com", "*.b.com", "a.com/api", "b.com/api", "*.b.com/api",
                                    "*", "old.com"})
        self.assertEqual(got["a.com"], ("http://10.0.0.1:80", {
            "backups": ["http://10.0.0.2:80"], "timeout": 3600, "tls": "self"}))
        self.assertEqual(got["a.com/api"][0], "http://10.0.0.3:9/v1")
        self.assertTrue(got["a.com/api"][1]["strip_path"] and got["a.com/api"][1]["stream"])
        self.assertEqual(got["old.com"][1]["keep_path"], True)
        self.assertEqual(r.upload, 40960)
        self.assertIn("php", " ".join(r.notes))
        for bad in ("server {", "}"):
            with self.assertRaises(nginx_import.ImportProblem):
                nginx_import.Reader(bad)

    def put(self, host, target, path="", kind="http", port=None, **options):
        routing.add({"kind": kind, "host": host, "path": path, "target": target, "port": port,
                     "options": {"tls": "self", **options}})

    def test_there_and_back(self):
        first = nginx_import.Reader(NGINX)
        for r in first.routes:
            routing.add(r)
        routing.save(max_upload_mb=first.upload)
        made = nginx_export.current()
        again = nginx_import.Reader(made.text)
        plain = lambda r: {(x["host"], x["path"], x["target"], json.dumps(x["options"], sort_keys=True)) for x in r.routes}
        mine = {x for x in plain(again) if x[0] != "site.com"}
        self.assertEqual(mine, plain(first))
        self.assertEqual((again.upload, again.notes), (first.upload, []))

    def test_export(self):
        self.put("a.com", "http://10.0.0.1:80", request_headers=[["X-A", 'q"$x\\']])
        self.put("a.com", "https://app.lan/base", "/api", strip_path=True, home_only=True)
        self.put("b.com", "http://10.0.0.2", "/only")
        self.put("*", "http://10.0.0.9:1")
        self.put("off.com", "http://10.0.0.3")
        self.put("", "10.0.0.4:19132", kind="bedrock", port=19133)
        self.put("one.mc", "10.0.0.5:25565", kind="java")
        self.put("two.mc", "10.0.0.6:25565", kind="java")
        db.run("UPDATE routes SET enabled=0 WHERE host='off.com'")
        routing.save(blocked="6.6.6.0/24")
        made = nginx_export.current()
        text, notes = made.text, " ".join(made.notes)
        for piece in ('proxy_set_header X-A "q\\"${dollar}x\\\\";', 'geo $dollar', "proxy_pass https://app.lan/base/;", "location = /api {",
                      "listen 19133 udp;", "if ($blocked) { return 444; }", "6.6.6.0/24 1;", "/etc/letsencrypt/live/site.com/fullchain.pem"):
            self.assertIn(piece, text)
        self.assertNotIn("server_name off.com", text)
        for piece in ("off.com", "one.mc", "two.mc", "app.lan"):
            self.assertIn(piece, notes)
        # b.com has one path; the rest of it is "everything else", like in the router
        block = text.split("server_name b.com;")[1].split("server_name")[0]
        self.assertIn("location / {\n            proxy_pass http://10.0.0.9:1;", block)
        nginx_import.parse(text)                         # every brace has its other half

    def test_who_may_export(self):
        made = subprocess.run("openssl req -x509 -newkey rsa:2048 -nodes -days 9 -subj /CN=x -addext subjectAltName=DNS:*.c.com,DNS:c.com "
                              "-keyout - -out -".split(), capture_output=True, text=True, check=True).stdout
        cut = made.index("-----BEGIN CERTIFICATE")
        routing.add_certificate(made[cut:], made[:cut])
        cid = db.one("SELECT MAX(id) id FROM certificates")["id"]
        self.addCleanup(routing.remove_certificate, cid)
        self.put("x.c.com", "http://10.0.0.1")
        self.assertIn("ssl_certificate_key /etc/nginx/certs/wildcard.c.com.key;", nginx_export.current().text)
        self.user("adm", "admin", ["manage_settings"])
        for name, code in (("adm", 403), ("root", 200)):
            c = self.client(name)
            for path in ("export", "export?download=1", f"certificates/{cid}/export"):
                self.assertEqual(c.get(f"/admin/routing/{path}").status_code, code)
        with zipfile.ZipFile(io.BytesIO(c.get(f"/admin/routing/certificates/{cid}/export").data)) as zf:
            self.assertEqual(sorted(zf.namelist()), ["wildcard.c.com.key", "wildcard.c.com.pem"])
            self.assertIn(b"PRIVATE KEY", zf.read("wildcard.c.com.key"))
        self.assertEqual(c.get("/admin/routing/certificates/999/export").status_code, 404)


if __name__ == "__main__":
    unittest.main(argv=["x", "Routing"])
