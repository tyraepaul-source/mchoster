"""Writes the website routes as an nginx.conf, the other way round from nginx_import.py.

It starts from what the router is told (routing.build), so it holds what is really in use:
the routes that are on, this site's own domain, and the certificate each domain gets.
router/web.py turns the same thing into Caddy's config; the two should behave alike.
What nginx can't do the same way is listed in `notes`.
"""
import re

import db
import routing

CERTS = "/etc/nginx/certs"
LIVE = "/etc/letsencrypt/live"
# https://www.cloudflare.com/ips/
CLOUDFLARE = [*map(str, routing.CLOUDFLARE), "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32", "2405:b500::/32",
              "2405:8100::/32", "2a06:98c0::/29", "2c0f:f248::/32"]
HOME = ["127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
        "169.254.0.0/16", "::1/128", "fc00::/7", "fe80::/10"]
SEND = [("Host", "$host"), ("X-Real-IP", "$remote_addr"), ("X-Forwarded-For", "$remote_addr"),
        ("X-Forwarded-Proto", "$scheme"), ("X-Forwarded-Host", "$host"), ("Upgrade", "$http_upgrade"),
        ("Connection", "$connection_upgrade")]
COMPRESSED = "text/plain text/css text/xml text/javascript application/javascript application/json application/xml " \
             "application/rss+xml application/manifest+json application/wasm image/svg+xml font/ttf font/otf"


def quote(text: str) -> str:
    """A value as it is. nginx has no way to escape a $, so that one comes from a variable."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("$", "${dollar}") + '"'


def _line(text) -> str:
    return " ".join(str(text).split())


def _under(path, other) -> bool:
    """Is this path taken by the other one already?"""
    return not other or path == other or path.startswith(other + "/")


def _order(r):
    return (r["host"] == "*", r["host"].startswith("*."), -r["host"].count("."), -len(r["path"]))


def _applies(route_host, host) -> bool:
    return route_host in ("*", host) or route_host.startswith("*.") and "." in host and host.split(".", 1)[1] == route_host[2:]


class Writer:
    def __init__(self, state: dict, off=()):
        self.state, self.web = state, state["web"]
        self.routes = sorted((r for r in state["routes"] if r["kind"] in ("http", "redirect")), key=_order)
        self.notes: list[str] = []
        self.upstreams: dict[str, list[str]] = {}
        self.automatic, self.own, self.self_signed = [], {}, False
        self.labels = routing.certificate_files(state["certs"])
        servers = [self._server(h) for h in dict.fromkeys(r["host"] for r in self.routes) if h != "*"]
        servers.append(self._server("*"))
        stream = self._stream()
        self._differences(off)
        self.text = "\n".join([*self._head(bool(stream)), *self._http(servers), *stream]) + "\n"
        if "${dollar}" in self.text:
            self.text = self.text.replace("http {\n", 'http {\n    geo $dollar { default "$"; }\n', 1)

    # ---------------------------------------------------------- one website

    def _places(self, host) -> list[dict]:
        """The routes a request to this name can end up at, the way the router decides:
        by name first, then by path."""
        out = []
        for r in self.routes:
            if _applies(r["host"], host) and not any(_under(r["path"], o["path"]) for o in out):
                out.append(r)
        return out

    def _certificate(self, host, tls) -> tuple[str, str]:
        if tls == "own":
            fits = [c for c in self.state["certs"] if routing.covered(host, c["names"])]
            cert = next((c for c in fits if host in c["names"]), fits[0])
            label = self.labels[cert["cert"]]
            self.own[label] = cert["names"]
            return f"{CERTS}/{label}.pem", f"{CERTS}/{label}.key"
        if tls == "auto":
            self.automatic.append(host)
            return f"{LIVE}/{host}/fullchain.pem", f"{LIVE}/{host}/privkey.pem"
        self.self_signed = True
        return f"{CERTS}/self-signed.pem", f"{CERTS}/self-signed.key"

    def _server(self, host) -> str:
        rest = host == "*"
        wishes = [r["tls"] for r in self.routes if r["host"] == host]
        tls = "self" if rest else next((t for t in ("own", "auto", "self") if t in wishes), "off")
        flag = " default_server" if rest else ""
        out = []
        for port, more in ((self.web["http_port"], ""), (self.web["https_port"], " ssl http2")):
            out += [f"listen {port}{more}{flag};", f"listen [::]:{port}{more}{flag};"]
        out.append(f"server_name {'_' if rest else host};")
        cert, key = self._certificate(host, tls)         # "off" only means nobody is sent to https
        out += [f"ssl_certificate {cert};", f"ssl_certificate_key {key};"]
        if self.web["blocked"]:
            out.append("if ($blocked) { return 444; }")
        if self.web["redirect_https"] and tls != "off" and not rest:
            out.append("if ($to_https) { return 308 https://$host$request_uri; }")
        places = self._places(host)
        for r in places:
            for match, uri in self._uris(r):
                out += ["", f"location {match} {{", *("    " + x for x in self._body(r, uri)), "}"]
        if not places or places[-1]["path"]:
            out += ["", "location / {", "    return 404;", "}"]
        title = "Everything else" if rest else host
        return "\n".join(["", f"    # {title}", "    server {", *(f"        {x}" if x else "" for x in out), "    }"])

    @staticmethod
    def _uris(r) -> list[tuple[str, str]]:
        """(location, path to ask the app for). nginx swaps the location for that path; empty
        is as it was asked. A path is two locations, or /photos would match /photos2 as well."""
        path = r["path"]
        if r["kind"] == "redirect":
            return [("/", "")] if not path else [(f"{path}/", ""), (f"= {path}", "")]
        base = routing.split_target(r["target"])[2]
        if not path:
            return [("/", base and base + "/")]
        if r["options"].get("strip_path"):
            return [(f"{path}/", base + "/"), (f"= {path}", base + "/")]
        return [(f"{path}/", base and f"{base}{path}/"), (f"= {path}", base and base + path)]

    def _body(self, r, uri) -> list[str]:
        o, web, out = r["options"], self.web, []
        if o.get("home_only"):
            out.append("if ($at_home = 0) { return 403; }")
        if r["kind"] == "redirect":
            keep = o.get("keep_path", True)
            target = quote(r["target"].rstrip("/") if keep else r["target"])
            return [*out, f"return {301 if o.get('permanent') else 302} {target[:-1]}{'$request_uri' if keep else ''}\";"]
        scheme, dial, _ = routing.split_target(r["target"])
        if o.get("backups"):
            to = self._upstream(r, dial)
        else:
            to = r["target"].split("://", 1)[1].split("/")[0]
        out.append(f"proxy_pass {scheme}://{to}{uri};")
        if scheme == "https":
            name = re.sub(r":\d+$", "", dial)
            if not re.fullmatch(r"[\d.]+|\[.*\]", name):
                out += ["proxy_ssl_server_name on;", f"proxy_ssl_name {name};"]
            elif o.get("verify_cert"):
                out.append(f"proxy_ssl_name {name.strip('[]')};")
            if o.get("verify_cert"):
                out += ["proxy_ssl_verify on;", "proxy_ssl_verify_depth 5;",
                        "proxy_ssl_trusted_certificate /etc/ssl/certs/ca-certificates.crt;"]
        if o.get("stream"):
            out += ["proxy_buffering off;", *(["gzip off;"] if web["compress"] else [])]
        if o.get("timeout"):
            out += [f"proxy_read_timeout {o['timeout']}s;", f"proxy_send_timeout {o['timeout']}s;"]
        if o.get("max_upload_mb") is not None:
            out.append(f"client_max_body_size {self._size(o['max_upload_mb'])};")
        if o.get("request_headers"):          # with one of its own, a location forgets the ones above it
            send = {n.lower(): (n, v) for n, v in SEND}
            send.update({n.lower(): (n, quote(v)) for n, v in o["request_headers"]})
            out += [f"proxy_set_header {n} {v};" for n, v in send.values()]
        headers = {n.lower(): (n, v) for n, v in o.get("response_headers", [])}
        if web["hsts"] and r["tls"] != "off":
            headers["strict-transport-security"] = ("Strict-Transport-Security", "max-age=31536000")
        for n, v in headers.values():
            out += [f"proxy_hide_header {n};", f"add_header {n} {quote(v)} always;"]
        return out

    @staticmethod
    def _size(mb) -> str:
        return f"{mb}m" if mb else "0"

    def _upstream(self, r, dial) -> str:
        servers = [f"server {dial} max_fails=1 fail_timeout=30s;"] + [
            f"server {routing.split_target(t)[1]} backup;" for t in r["options"]["backups"]]
        name = base = re.sub(r"[^a-z0-9]+", "_", (r["host"] + r["path"]).lower()).strip("_") or "everything_else"
        n = 1
        while self.upstreams.get(name, servers) != servers:
            n += 1
            name = f"{base}_{n}"
        self.upstreams[name] = servers
        return name

    # ------------------------------------------------------------ Minecraft

    def _stream(self) -> list[str]:
        """nginx passes Minecraft on by port. It can't see which address a player typed."""
        out = []
        for r in self.state["routes"]:
            if r["kind"] == "bedrock":
                out += ["", "    # Minecraft Bedrock", "    server {", f"        listen {r['port']} udp;",
                        f"        listen [::]:{r['port']} udp;", f"        proxy_pass {r['target']};", "    }"]
        java = self.state["java"]
        targets = {(e["target"], e["proxy"]) for e in java.values()}
        chosen = java.get("*") or (next(iter(java.values())) if len(targets) == 1 else None)
        if chosen:
            port = self.state["java_port"]
            out += ["", "    # Minecraft Java", "    server {", f"        listen {port};", f"        listen [::]:{port};",
                    f"        proxy_pass {chosen['target']};", *(["        proxy_protocol on;"] if chosen["proxy"] else []), "    }"]
        if len(targets) > 1:
            left = [f"{host} ({e['target']})" for host, e in sorted(java.items()) if e is not chosen and host != "*"]
            self.notes.append("nginx can't tell Minecraft Java addresses apart, because it doesn't see which one a player typed. "
                              "These need another program, such as mchoster with “Minecraft only”: " + ", ".join(left) + ".")
        return ["", "stream {", *out[1:], "}"] if out else []

    # ------------------------------------------------------------- around it

    def _differences(self, off):
        web = self.web
        if off:
            self.notes.append("Turned off in mchoster, so left out: " + ", ".join(off) + ".")
        if any(re.search(r"://(127\.|localhost|\[::1\])", r["target"]) for r in self.routes):
            self.notes.append("Addresses starting with 127. or localhost mean the machine mchoster runs on "
                              f"({routing.lan_ip()}). If nginx runs on another one, change them.")
        names = {n for r in self.routes if r["kind"] == "http" for t in [r["target"], *r["options"].get("backups", [])]
                 if not re.fullmatch(r"[\d.]+|\[.*\]|localhost", n := re.sub(r":\d+$", "", routing.split_target(t)[1]))}
        if names:
            self.notes.append("nginx looks these names up once, when it starts, and doesn't start without an answer: "
                              + ", ".join(sorted(names)) + ".")
        if web["http3"]:
            self.notes.append("HTTP/3 is left out, because most installed versions of nginx don't have it. Browsers use HTTP/2.")
        if web["compress"]:
            self.notes.append("Pages are compressed with gzip only. mchoster also uses zstd.")
        self.notes.append("The time limit also ends connections that stay open without sending anything, such as quiet WebSockets.")

    def _head(self, stream) -> list[str]:
        out = ["# nginx.conf made by mchoster from its routes. Replaces /etc/nginx/nginx.conf.",
               "# Try it with: sudo nginx -t"]
        todo = []
        if stream:
            todo += ["Install nginx's stream module, which passes on Minecraft (or delete the stream part at the end):",
                     "  sudo apt install libnginx-mod-stream"]
        if self.automatic:
            todo += ["Get certificates from Let's Encrypt while nginx is stopped. They renew by themselves:"]
            todo += [f"  sudo certbot certonly --standalone --pre-hook 'systemctl stop nginx' --post-hook 'systemctl start nginx' -d {h}"
                     for h in self.automatic]
        if self.self_signed:
            todo += ["Make a self-signed certificate:", f"  sudo mkdir -p {CERTS} && sudo openssl req -x509 -newkey rsa:2048 -nodes "
                     f"-days 3650 -subj /CN=self-signed -keyout {CERTS}/self-signed.key -out {CERTS}/self-signed.pem"]
        if self.own:
            todo += [f"Download your own certificates in mchoster (Routing > Settings) and unpack them in {CERTS}:"]
            todo += [f"  {label}.pem and {label}.key, for {', '.join(names)}" for label, names in self.own.items()]
        for title, lines in (("Before it can start:", todo), ("Not quite the same as in mchoster:", ["- " + n for n in self.notes])):
            if lines:
                out += ["#", f"# {title}", *(f"#   {'  ' if x.startswith('  ') else ''}{_line(x)}" for x in lines)]
        return [*out, "", "worker_processes auto;", "include /etc/nginx/modules-enabled/*.conf;", "",
                "events {", "    worker_connections 4096;", "}", ""]

    def _http(self, servers) -> list[str]:
        web = self.web
        ranges = lambda name, items: [f"geo {name} {{", "    default 0;", *(f"    {x} 1;" for x in items), "}"]
        body = ["server_tokens off;", "server_names_hash_max_size 4096;", "server_names_hash_bucket_size 256;",
                "large_client_header_buffers 4 32k;", "keepalive_timeout 300s;", "client_header_timeout 30s;",
                f"client_max_body_size {self._size(web['max_upload_mb'])};",
                "access_log /var/log/nginx/access.log;" if web["access_log"] else "access_log off;", "",
                "ssl_protocols TLSv1.2 TLSv1.3;", "ssl_session_cache shared:SSL:10m;", ""]
        if web["compress"]:
            body += ["gzip on;", "gzip_vary on;", "gzip_proxied any;", "gzip_min_length 512;", f"gzip_types {COMPRESSED};", ""]
        if web["cloudflare"]:
            body += ["# Behind Cloudflare: see the visitor, not Cloudflare", *(f"set_real_ip_from {n};" for n in CLOUDFLARE),
                     "real_ip_header CF-Connecting-IP;", ""]
        if any(r["options"].get("home_only") for r in self.routes):
            body += ["# Only available at home", *ranges("$at_home", HOME), ""]
        if web["blocked"]:
            body += [*ranges("$blocked", web["blocked"]), ""]
        if web["redirect_https"]:
            body += ["# To https, unless Cloudflare already spoke https with the visitor", *ranges("$realip_remote_addr $from_cloudflare", CLOUDFLARE),
                     'map "$scheme:$from_cloudflare:$http_x_forwarded_proto" $to_https {', "    default 0;", '    "~^http:" 1;',
                     '    "http:1:https" 0;', "}", ""]
        body += ["# WebSockets", "map $http_upgrade $connection_upgrade {", "    default upgrade;", "    '' '';", "}", "",
                 "proxy_http_version 1.1;", "proxy_connect_timeout 5s;", f"proxy_read_timeout {web['timeout']}s;",
                 f"proxy_send_timeout {web['timeout']}s;", "proxy_request_buffering off;", "proxy_max_temp_file_size 0;",
                 "proxy_buffer_size 16k;", "proxy_buffers 8 16k;", *(f"proxy_set_header {n} {v};" for n, v in SEND)]
        for name, lines in self.upstreams.items():
            body += ["", f"upstream {name} {{", *("    " + x for x in lines), "}"]
        return ["http {", *(f"    {x}" if x else "" for x in body), *servers, "}"]


def current() -> Writer:
    off = [_line((r["host"] if r["host"] != "*" else "everything else") + r["path"]) for r in db.all(
        "SELECT * FROM routes WHERE enabled=0 AND kind IN ('http', 'redirect') ORDER BY host, path")]
    return Writer(routing.build(), off)
