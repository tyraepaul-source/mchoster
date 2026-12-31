"""What goes where: domains to websites and Minecraft servers.

This decides; the router program (../router) does. The two only share files in
site-data: routing.json is written here and followed there, router-status.json
comes back. Addresses for servers are never stored as routes. They are worked
out from the servers that exist, so they disappear along with the server.
"""
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import struct
import subprocess
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import config as site_cfg
import db

STATE = site_cfg.DATA_DIR / "routing.json"
STATUS = site_cfg.DATA_DIR / "router-status.json"
STOPPED = site_cfg.DATA_DIR / "router-stopped"      # someone ran ./mchoster-router stop
CERTS = site_cfg.DATA_DIR / "certs"
LAUNCHER = site_cfg.PROJECT_DIR / "mchoster-router"

MODES = {
    "external": ("Another program", "nginx or something else sends traffic here. mchoster opens no "
                                    "extra ports."),
    "minecraft": ("mchoster, Minecraft only", "Servers get their own addresses. Websites stay with "
                                              "nginx or whatever you use now."),
    "all": ("mchoster, everything", "Websites, certificates and Minecraft. Nothing else needed."),
}
KINDS = {
    "http": ("Website", "Any web app or site"),
    "java": ("Minecraft Java", "Many addresses can share one port"),
    "bedrock": ("Minecraft Bedrock", "Needs its own port for each server"),
    "redirect": ("Redirect", "Send visitors to another address"),
}
DEFAULTS = {
    "mode": "external", "site_domain": "", "join_pattern": "", "page_pattern": "", "own_names": False, "reserved_names": "",
    "trusted_proxies": "",
    "max_upload_mb": 10240, "timeout": 600, "redirect_https": True, "compress": True, "http3": True,
    "hsts": False, "cloudflare": True, "access_log": True, "blocked": "", "email": "",
    "http_port": 80, "https_port": 443, "java_port": 25565,
    "tcpshield": False, "java_direct": False, "java_public_port": 25565,       # the port TCPShield connects to
}
TOKENS = {"random_id": "a random code, like k7m2xq", "name": "the server's name",
          "id": "its number", "owner": "the owner's username", "group": "the owner's group, if any"}
LABEL = r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?"
HOSTNAME = re.compile(rf"{LABEL}(?:\.{LABEL})*")
HEADER = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]{1,100}")
PRIVATE_NAMES = (".local", ".lan", ".home", ".internal", ".home.arpa", ".localhost", ".test")

_lock = threading.RLock()


class RoutingError(ValueError):
    pass


def settings() -> dict:
    return {**DEFAULTS, **(site_cfg.get("routing") or {})}


def save(**changes):
    with _lock:
        site_cfg.update(routing={**(site_cfg.get("routing") or {}), **changes})


# ----------------------------------------------------------- reading input

def clean_host(text: str, wildcard=False) -> str:
    """A bare lowercase domain from whatever was pasted, such as a full link."""
    host = re.sub(r"^\w+://", "", text.strip().lower()).split("/")[0].rstrip(".")
    if not host.startswith("["):
        host = re.sub(r":\d+$", "", host)
    star, bare = ("*.", host[2:]) if host.startswith("*.") else ("", host)
    if wildcard and host == "*":
        return host
    try:
        bare = bare if bare.isascii() else bare.encode("idna").decode()
    except UnicodeError:
        bare = ""
    if len(bare) > 253 or not HOSTNAME.fullmatch(bare) or (star and not wildcard):
        raise RoutingError(f"“{text.strip()[:80]}” is not a domain. Enter something like "
                           "play.example.com.")
    return star + bare


def clean_target(text: str, kind: str) -> str:
    """'192.168.0.5:8096' and friends -> a full target."""
    text = text.strip()
    if kind == "redirect":
        if "://" not in text:
            text = "https://" + text
        if not re.fullmatch(r"https?://[^\s/{}]+(/[^\s{}]*)?", text) or len(text) > 1000:
            raise RoutingError("Enter the address to redirect to, like https://example.com.")
        return text
    scheme, rest = text.split("://", 1) if "://" in text else ("http", text)
    m = re.fullmatch(r"([A-Za-z0-9._-]{1,253}|\[[0-9a-fA-F:]+\])(?::(\d{1,5}))?(/[\w./~%@+-]*)?", rest)
    if not m or (kind == "http" and scheme not in ("http", "https")):
        raise RoutingError("Enter where it runs, like 192.168.0.5:8096.")
    host, port, path = m[1], m[2], (m[3] or "").rstrip("/")
    if port and not 1 <= int(port) <= 65535:
        raise RoutingError("Ports go from 1 to 65535.")
    if kind == "http":
        return f"{scheme}://{host}{':' + port if port else ''}{path}"
    return f"{host}:{port or (25565 if kind == 'java' else 19132)}"


def split_target(target: str) -> tuple[str, str, str]:
    """http://host/base/ -> (http, host:80, /base)"""
    scheme, rest = target.split("://", 1)
    dial, _, base = rest.partition("/")
    if not re.search(r":\d+$", dial):
        dial += ":443" if scheme == "https" else ":80"
    return scheme, dial, "/" + base.rstrip("/") if base.rstrip("/") else ""


def clean_ranges(text: str) -> list[str]:
    out = []
    for item in re.split(r"[\s,]+", text.strip()):
        if item:
            try:
                out.append(str(ipaddress.ip_network(item, strict=False)))
            except ValueError as exc:
                raise RoutingError(f"“{item[:60]}” is not an IP address or range.") from exc
    return out


def _headers(text: str) -> list[list[str]]:
    out = []
    for line in filter(str.strip, text.splitlines()):
        name, sep, value = line.partition(":")
        if not sep or not HEADER.fullmatch(name.strip()):
            raise RoutingError(f"Write headers as Name: value. This one isn't: {line.strip()[:60]}")
        out.append([name.strip(), value.strip()[:2000]])
    return out


def whole(text, low, high, label) -> int:
    if not re.fullmatch(r"\d{1,9}", str(text).strip()) or not low <= int(text) <= high:
        raise RoutingError(f"{label} must be a whole number from {low} to {high}.")
    return int(text)


def _is_here(host: str) -> bool:
    """Is this one of this machine's own addresses?"""
    try:
        ip = socket.gethostbyname(host.strip("[]"))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((ip, 9))              # sends nothing
            return ip == s.getsockname()[0]  # only our own addresses are reached from themselves
    except OSError:
        return False


def _no_loop(kind, target, port):
    s = settings()
    if kind == "http":
        m = re.match(r"(https?)://(\[.+?\]|[^:/]+)(?::(\d+))?", target)
        host, dest = m[2], int(m[3] or (443 if m[1] == "https" else 80))
        own = {s["http_port"], s["https_port"]}
    elif kind in ("java", "bedrock"):
        host, dest = target.rsplit(":", 1)
        dest, own = int(dest), {s["java_port"]} if kind == "java" else {port}
    else:
        return
    if dest in own and _is_here(host):
        raise RoutingError("That is mchoster's own port on this machine, so the traffic would go "
                           "in circles. Enter the port the app itself uses.")


def read_route(form) -> dict:
    """A route from the posted form."""
    kind = form.get("kind", "")
    if kind not in KINDS:
        raise RoutingError("Choose what the route is for.")
    typed = form.get("host", "").strip()
    path, port, options = "", None, {}
    if kind == "bedrock":
        host = clean_host(typed) if typed else ""
        port = whole(form.get("port") or 19132, 1024, 65535, "The public port")
    else:
        host = "*" if form.get("everything") else clean_host(typed, wildcard=True)
    if kind in ("http", "redirect"):
        pasted = re.sub(r"^\w+://", "", typed).partition("/")[2]
        path = "/" + (form.get("path", "").strip() or pasted).strip("/")
        path = "" if path == "/" else path
        if path and not re.fullmatch(r"(/[\w.~%@+-]+)+", path):
            raise RoutingError("Paths may contain letters, digits and . _ ~ - only, like /photos.")
        tls = form.get("tls", "auto")
        options["tls"] = tls if tls in ("auto", "self", "off") else "auto"
        options["home_only"] = bool(form.get("home_only"))
    target = clean_target(form.get("target", ""), kind)
    if kind == "http":
        for flag in ("strip_path", "verify_cert", "stream"):
            options[flag] = bool(form.get(flag))
        if form.get("max_upload_mb", "") != "":
            options["max_upload_mb"] = whole(form["max_upload_mb"], 0, 10_000_000, "The upload limit")
        if form.get("timeout", "") != "":
            options["timeout"] = whole(form["timeout"], 1, 86400, "The time limit")
        options["backups"] = [clean_target(t, kind) for t in form.get("backups", "").split()]
        if any(t.split("://")[0] != target.split("://")[0] for t in options["backups"]):
            raise RoutingError("Backups must use http or https like the main address does.")
        options["request_headers"] = _headers(form.get("request_headers", ""))
        options["response_headers"] = _headers(form.get("response_headers", ""))
    elif kind == "redirect":
        options["keep_path"] = bool(form.get("keep_path"))
        options["permanent"] = bool(form.get("permanent"))
    elif kind == "java":
        options["proxy"] = bool(form.get("proxy"))
    options = {k: v for k, v in options.items() if (v is not False and v != []) or k == "keep_path"}
    _no_loop(kind, target, port)
    return {"kind": kind, "host": host, "path": path, "target": target, "port": port,
            "options": options}


def taken(route, ignore=None) -> str | None:
    """Why this route would clash with another, or None."""
    for r in db.all("SELECT * FROM routes WHERE id!=?", ignore or 0):
        if route["kind"] == "bedrock" == r["kind"] and r["port"] == route["port"]:
            return f"Port {r['port']} already goes to {r['target']}. Bedrock needs a different port " \
                   "for each server."
        web = ("http", "redirect")
        same = route["kind"] == r["kind"] == "java" or (route["kind"] in web and r["kind"] in web)
        if same and (r["host"], r["path"]) == (route["host"], route["path"]):
            where = "Everything else" if r["host"] == "*" else r["host"] + r["path"]
            return f"{where} already has a route."
    s = settings()
    if route["kind"] in ("http", "redirect") and s["site_domain"] \
            and (route["host"], route["path"]) == (s["site_domain"], ""):
        return f"{route['host']} is this site's own domain."
    if route["kind"] == "java" and any(route["host"] in names.every(s) for s in db.all(
            "SELECT join_host, hosts FROM servers WHERE join_host!='' OR hosts!=''")):
        return f"{route['host']} already belongs to one of your servers."
    return None


def add(route) -> int:
    return db.run("INSERT INTO routes (kind, host, path, target, port, options) VALUES (?,?,?,?,?,?)",
                  route["kind"], route["host"], route["path"], route["target"], route.get("port"),
                  json.dumps(route["options"])).lastrowid


# ------------------------------------------------------ addresses for servers

def _groupless(pattern: str) -> str:
    """For somebody without a group: {group}-{owner} is just the owner."""
    return re.sub(r"\{group\}[-_.]?|(?<=[\w}])[-_]\{group\}(?=\.|/|$)", "", pattern)


def _fill(pattern: str, server) -> str:
    """A label can't be longer than 63 characters, so long names are cut until it fits."""
    for most in (40, 24, 16, 10, 6):
        slug = lambda t: re.sub(r"[^a-z0-9]+", "-", t.lower()).strip("-")[:most].strip("-") or "server"
        values = {"random_id": server["random_id"], "name": slug(server["name"]), "id": str(server["id"]),
                  "owner": slug(server["owner"]), "group": slug(server["group"]) if server.get("group") else ""}
        out = re.sub(r"\{(\w+)\}", lambda m: values[m[1]], pattern if values["group"] else _groupless(pattern))
        if max(map(len, out.split("/")[0].split("."))) <= 63:
            break
    return out


SAMPLE = {"random_id": "k7m2xq", "name": "My server", "id": 12, "owner": "alex", "group": "friends"}


def _check_tokens(pattern):
    names = re.findall(r"\{(.*?)\}", pattern)
    if unknown := [n for n in names if n not in TOKENS]:
        raise RoutingError(f"{{{unknown[0]}}} isn't something mchoster can fill in. Use "
                           + ", ".join(f"{{{t}}}" for t in TOKENS) + ".")
    if not {"random_id", "name", "id"} & set(names):
        raise RoutingError("Put {random_id}, {name} or {id} in the address, so that every server "
                           "gets a different one.")


def clean_join_pattern(text: str) -> str:
    text = re.sub(r"^\w+://", "", text.strip()).rstrip("/").lower()
    if not text:
        return ""
    _check_tokens(text)
    if "/" in text:
        host, path = text.split("/", 1)
        token = re.search(r"\{\w+\}", text)[0]
        better = host if "{" in host else f"{token}.{host}"
        raise RoutingError("Minecraft can't use addresses with a path: the game only sends the "
                           f"domain. Use {better} to join, and put {text} under Web page.")
    clean_host(_fill(text, SAMPLE))
    if "." not in re.sub(r"\{\w+\}", "", text).strip("."):
        raise RoutingError("Include your domain, like {random_id}.mc.example.com.")
    return text


def clean_page_pattern(text: str, reserved) -> str:
    text = re.sub(r"^\w+://", "", text.strip()).rstrip("/")
    if not text:
        return ""
    _check_tokens(text)
    host, _, path = text.partition("/")
    if "{" in host or not path:
        raise RoutingError("The web page needs a normal domain and the changing part after a slash, "
                           "like example.com/server/{random_id}.")
    host = clean_host(host)
    if not re.fullmatch(r"[\w.~-]+(/[\w.~-]+)*", re.sub(r"\{\w+\}", "x", path)):
        raise RoutingError("The path may only contain letters, digits and . _ ~ -")
    first = path.split("/")[0]
    if first in reserved or "{" in first:
        raise RoutingError(f"mchoster uses /{first} itself. Try {host}/server/{{random_id}}."
                           if first in reserved else
                           f"Start the path with a fixed word, like {host}/server/{{random_id}}.")
    return f"{host}/{path}"


def assign(again=False):
    """Give every server the addresses the rules ask for. With `again`, servers
    that already have one get a new one if the rules changed."""
    with _lock:
        s = settings()
        rows = [{**dict(r), "group": r["owner_group_name"]} for r in db.all(names.SQL + "ORDER BY s.id")]
        rules = {r["id"]: names.rule(r) for r in rows}
        for column in ("join_host", "web_page"):
            pattern = {r["id"]: s["page_pattern"] if column == "web_page" else rules[r["id"]]["pattern"] for r in rows}
            used = {r[column] for r in rows if r[column] and not again}
            if column == "join_host":
                used |= {r["host"] for r in db.all("SELECT host FROM routes WHERE kind='java'")}
                used |= {h for r in rows for h in names.custom(r)["hosts"]}
            for row in rows:
                # Bedrock never says which name a player typed.
                if not pattern[row["id"]] or column == "join_host" and (row["preset"] == "bedrock" or names.custom(row)["only"]):
                    if row[column]:
                        db.run(f"UPDATE servers SET {column}='' WHERE id=?", row["id"])
                    continue
                if row[column] and not again:
                    continue
                if not row["random_id"]:
                    letters = "abcdefghjkmnpqrstuvwxyz23456789"      # none that look alike
                    row["random_id"] = "".join(secrets.choice(letters) for _ in range(
                        6 if column == "join_host" or pattern[row["id"]] and s["join_pattern"] else 10))
                    db.run("UPDATE servers SET random_id=? WHERE id=?", row["random_id"], row["id"])
                own = f"{row['own_name']}.{names.base(pattern[row['id']])}" if column == "join_host" and row["own_name"] else ""
                value, n = own if own and own not in used else _fill(pattern[row["id"]], row), 1
                while value in used:
                    n += 1
                    unique = {**row, "name": f"{row['name'][:36]}-{n}",
                              "random_id": f"{row['random_id']}{n}"}
                    value = _fill(pattern[row["id"]], unique)
                used.add(value)
                if value != row[column]:
                    db.run(f"UPDATE servers SET {column}=? WHERE id=?", value, row["id"])


def join_address(server) -> str | None:
    """The one to show. All of them work, see names.every."""
    if settings()["mode"] == "external" or server["preset"] == "bedrock" or not (hosts := names.every(server)):
        return None
    return with_port(hosts[0])


def with_port(host) -> str:
    s = settings()
    return host + ("" if s["tcpshield"] or s["java_port"] == 25565 else f":{s['java_port']}")


def _nobodys(s) -> str | None:
    """What addresses of servers look like, for the router. One of these that leads nowhere belonged
    to a server that is gone."""
    rules = [json.loads(r["naming"]) for table in ("users", "user_groups", "listings")
             for r in db.all(f"SELECT DISTINCT naming FROM {table} WHERE naming!=''")]
    patterns = {s["join_pattern"], *(r["pattern"] for r in rules)} - {""}
    out = {"[^.]+".join(map(re.escape, re.split(r"\{\w+\}", p))) for q in patterns for p in (q, _groupless(q))}
    if s["own_names"] or any(r["own"] for r in rules):
        out |= {r"[^.]+\." + re.escape(names.base(p)) for p in patterns}
    return "|".join(sorted(out)) or None


def dns_name(pattern: str) -> str:
    """The wildcard record that covers every address a pattern can make."""
    labels = pattern.split(".")
    last = max(i for i, label in enumerate(labels) if "{" in label)
    return "*." + ".".join(labels[last + 1:])


# ------------------------------------------------------------- certificates

def add_certificate(cert: str, key: str) -> list[str]:
    cert, key = cert.strip() + "\n", key.strip() + "\n"
    CERTS.mkdir(mode=0o700, exist_ok=True)
    tmp = CERTS / f"new-{secrets.token_hex(4)}"
    paths = tmp.with_suffix(".pem"), tmp.with_suffix(".key")
    try:
        for path, text in zip(paths, (cert, key)):
            with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as fh:
                fh.write(text)
        try:
            ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(*paths, password=lambda: "")
            info = ssl._ssl._test_decode_cert(str(paths[0]))
        except (ssl.SSLError, ValueError, OSError) as exc:
            reason = str(exc)
            raise RoutingError("The key doesn't belong to this certificate." if "MISMATCH" in reason
                               else "This isn't a certificate and key in PEM format (text that "
                                    "starts with -----BEGIN).") from exc
        names = [v.lower() for k, v in info.get("subjectAltName", ()) if k == "DNS"]
        if not names:
            raise RoutingError("This certificate doesn't list any domains.")
        expires = ssl.cert_time_to_seconds(info["notAfter"])
        if expires < time.time():
            raise RoutingError("This certificate has expired.")
        cid = db.run("INSERT INTO certificates (names, expires) VALUES (?,?)", json.dumps(names),
                     time.strftime("%Y-%m-%d", time.gmtime(expires))).lastrowid
        for path, ext in zip(paths, ("pem", "key")):
            path.rename(CERTS / f"{cid}.{ext}")
        return names
    finally:
        for path in paths:
            path.unlink(missing_ok=True)


def remove_certificate(cid: int):
    db.run("DELETE FROM certificates WHERE id=?", cid)
    for ext in ("pem", "key"):
        (CERTS / f"{cid}.{ext}").unlink(missing_ok=True)


def certificate_files(certs) -> dict:
    """{path here: what to call it elsewhere, without .pem or .key}"""
    out = {}
    for c in certs:
        label = c["names"][0].replace("*", "wildcard")
        out[c["cert"]] = label if label not in out.values() else f"{label}-{Path(c['cert']).stem}"
    return out


def certificates() -> list[dict]:
    return [{"cert": str(CERTS / f"{c['id']}.pem"), "key": str(CERTS / f"{c['id']}.key"),
             "names": json.loads(c["names"])} for c in db.all("SELECT * FROM certificates ORDER BY id")]


def covered(host, names) -> bool:
    return host in names or ("." in host and "*." + host.split(".", 1)[1] in names)


def _tls(host, wish, names) -> str:
    if wish == "off":
        return "off"
    if covered(host, names):
        return "own"
    private = "." not in host or host.endswith(PRIVATE_NAMES) or re.fullmatch(r"[\d.]+", host)
    return "self" if wish == "self" or host.startswith("*") or private else "auto"


# ---------------------------------------------------------- telling the router

def build() -> dict:
    s = settings()
    certs = certificates()
    covers = {n for c in certs for n in c["names"]}
    rows = [{**dict(r), "options": json.loads(r["options"])}
            for r in db.all("SELECT * FROM routes WHERE enabled=1 ORDER BY id")]
    here = f"http://127.0.0.1:{site_cfg.port()}"
    own = [(s["site_domain"], "")] if s["site_domain"] else []
    if s["page_pattern"]:
        host, path = s["page_pattern"].split("/", 1)
        if host != s["site_domain"]:
            own += [(host, "/" + path.split("/")[0]), (host, "/static")]
    # The site's own certificate choice follows "auto"; it must never be locked out by a route.
    site_tls = s.get("site_tls", "auto")
    rows = [r for r in rows if (r["host"], r["path"]) not in own]
    rows += [{"id": 0, "kind": "http", "host": h, "path": p, "target": here, "port": None,
              "options": {"tls": site_tls}} for h, p in own]
    routes = [{**{k: r[k] for k in ("id", "kind", "host", "path", "target", "port", "options")},
               "tls": _tls(r["host"], r["options"].get("tls", "auto"), covers)} for r in rows]
    java = {r["host"]: {"target": r["target"], "name": r["host"] if r["host"] != "*" else "This server",
                        "proxy": bool(r["options"].get("proxy"))}
            for r in rows if r["kind"] == "java"}
    for srv in db.all("SELECT s.name, s.join_host, s.hosts, s.host_port, h.host FROM servers s JOIN hosters h ON h.id=s.hoster_id "
                      "WHERE (s.join_host!='' OR s.hosts!='') AND s.host_port AND s.preset!='bedrock'"):
        for host in names.every(srv):
            java.setdefault(host, {"target": f"{srv['host']}:{srv['host_port']}", "name": srv["name"], "proxy": False})
    # While a server changes machines, say so instead of "isn't running".
    for srv in db.all("SELECT o.name, o.host_port, h.host FROM servers c JOIN servers o ON o.id=c.copy_of "
                      "JOIN hosters h ON h.id=o.hoster_id WHERE c.copy_step IN ('switch', 'start', 'failover')"):
        for entry in java.values():
            if entry["target"] == f"{srv['host']}:{srv['host_port']}":
                entry["note"] = f"{srv['name']} is moving to another machine. Try again in a minute."
    web = {k: s[k] for k in ("http_port", "https_port", "max_upload_mb", "timeout", "compress", "http3",
                             "hsts", "cloudflare", "redirect_https", "access_log", "email")}
    web["blocked"] = clean_ranges(s["blocked"])
    if s.get("acme_ca"):
        web["acme_ca"] = s["acme_ca"]
    return {"mode": s["mode"], "java_port": s["java_port"], "tcpshield": s["tcpshield"],
            "java_names": _nobodys(s),
            "java_direct": s["java_direct"], "web": web, "certs": certs,
            "routes": routes, "java": java}


def publish():
    """Write the wanted state if it changed. Cheap, so it is simply called often."""
    with _lock:
        assign()
        text = json.dumps(build(), indent=1, sort_keys=True)
        try:
            if STATE.read_text() == text:
                return
        except OSError:
            pass
        tmp = STATE.with_suffix(".tmp")
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            fh.write(text)
        tmp.replace(STATE)


def router_status() -> dict | None:
    """The router's own report, or None if it isn't running."""
    try:
        data = json.loads(STATUS.read_text())
        return data if time.time() - data["at"] < 15 else None
    except (OSError, ValueError, KeyError):
        return None


_last_try = 0.0


def ensure_router(force=False):
    """Start or stop the router to match the chosen mode."""
    global _last_try
    wanted = settings()["mode"] != "external"
    if force:
        STOPPED.unlink(missing_ok=True)
    if bool(router_status()) == wanted or (wanted and STOPPED.exists()):
        return
    if not wanted and not STATUS.exists():
        return
    if not force and time.time() - _last_try < 60:
        return
    _last_try = time.time()
    subprocess.Popen([str(LAUNCHER), "start" if wanted else "retire"], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def _loop():
    while True:
        try:
            publish()
            ensure_router()
        except Exception as exc:
            print(f"[site] routing: {exc!r}", flush=True)
        time.sleep(4)


def start():
    threading.Thread(target=_loop, daemon=True).start()


# ------------------------------------------------------------------- checks

CLOUDFLARE = [ipaddress.ip_network(n) for n in (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22", "141.101.64.0/18",
    "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22", "198.41.128.0/17",
    "162.158.0.0/15", "104.16.0.0/13", "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22")]
_pool = ThreadPoolExecutor(32)
_cache: dict = {}


def _cached(key, seconds, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < seconds:
        return hit[1]
    value = fn()
    if len(_cache) > 5000:
        _cache.clear()
    _cache[key] = (time.time(), value)
    return value


def public_ip() -> str | None:
    def ask():
        try:
            with urllib.request.urlopen("https://1.1.1.1/cdn-cgi/trace", timeout=4) as resp:
                m = re.search(r"^ip=([\d.]+)$", resp.read(4096).decode(), re.M)
                return m[1] if m else None
        except OSError:
            return None
    return _cached("public", 600, ask)


def lan_ip() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))        # sends nothing; just picks the interface
            return s.getsockname()[0]
        except OSError:
            return "127.0.0.1"


def dns(host: str) -> str:
    """'here', 'cloudflare', 'tcpshield', 'none', or the address it points to instead."""
    def ask():
        name = f"mchoster-check{host[1:]}" if host.startswith("*") else host
        try:
            full, aliases, ips = socket.gethostbyname_ex(name)
        except OSError:
            return "none"
        if any(n.rstrip(".").endswith(("tcpshield.com", "tcpshield.net")) for n in (full, *aliases)):
            return "tcpshield"
        ip = ips[0]
        addr = ipaddress.ip_address(ip)
        if any(addr in net for net in CLOUDFLARE):
            return "cloudflare"
        return "here" if addr.is_private or ip == public_ip() else ip
    return _cached(("dns", host), 30, ask)


UNKNOWN = b"We don't recognise this address yet."       # what the router tells strangers


def shield_reaches_us(record: str) -> bool | None:
    """Begin joining a made-up server through TCPShield. Only our own router
    answers that with this message. (Server list pings won't do: TCPShield
    answers those itself.) None if nothing useful came back."""
    def ask():
        name = record.replace("*", "mchoster-check-" + secrets.token_hex(4)).encode()
        packet = b"\0\xff\x05" + bytes([len(name)]) + name + b"\x63\xdd\x02"
        login = b"\0\x08mchoster" + secrets.token_bytes(16)
        got = b""
        try:
            with socket.create_connection((name.decode(), 25565), 5) as s:
                s.settimeout(5)
                s.sendall(bytes([len(packet)]) + packet + bytes([len(login)]) + login)
                while len(got) < 60_000 and (part := s.recv(8192)):
                    got += part
                    if UNKNOWN in got:
                        return True
        except OSError:
            pass
        return False if got else None
    return _cached(("shield", record), 15, ask) if len(record) < 90 else None


def answers(kind: str, target: str) -> bool:
    def ask():
        if kind == "http":
            m = re.match(r"(https?)://(\[.+?\]|[^:/]+)(?::(\d+))?", target)
            host, port = m[2].strip("[]"), int(m[3] or (443 if m[1] == "https" else 80))
        else:
            host, port = target.rsplit(":", 1)
            host, port = host.strip("[]"), int(port)
        try:
            if kind != "bedrock":
                socket.create_connection((host, port), 2).close()
                return True
            magic = bytes.fromhex("00ffff00fefefefefdfdfdfd12345678")
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(2)
                s.connect((host, port))
                s.send(b"\x01" + struct.pack(">Q", 1) + magic + struct.pack(">Q", 2))
                return s.recv(2048)[:1] == b"\x1c"
        except OSError:
            return False
    return _cached(("up", kind, target), 8, ask)


def check(route, status) -> dict:
    """One line about how a route is doing."""
    kind, host = route["kind"], route["host"]
    if not route["enabled"]:
        return {"tone": "off", "label": "Off", "detail": ""}
    if kind != "redirect" and not answers(kind, route["target"]):
        return {"tone": "bad", "label": "Not answering",
                "detail": f"Nothing answers at {route['target']}."}
    if host and host != "*":
        where = dns(host)
        if where == "none":
            return {"tone": "busy", "label": "No DNS record",
                    "detail": f"{host} doesn't lead anywhere yet. Add a record for it where you "
                              "manage the domain."}
        if where == "tcpshield":
            if kind != "java":
                return {"tone": "bad", "label": "Goes to TCPShield",
                        "detail": "TCPShield only passes Minecraft Java."}
            if not settings()["tcpshield"]:
                return {"tone": "bad", "label": "TCPShield is off here",
                        "detail": "Turn on “Players come through TCPShield” under Server addresses."}
            where = "here"
        if where == "cloudflare" and kind in ("java", "bedrock"):
            return {"tone": "bad", "label": "Cloudflare proxy is on",
                    "detail": "Cloudflare's proxy only passes websites. Set this record to DNS only."}
        if where not in ("here", "cloudflare"):
            return {"tone": "busy", "label": "Points elsewhere",
                    "detail": f"{host} points to {where}, not to this network."}
    problem = ((status or {}).get("web") or {}).get("certificate_errors", {}).get(host)
    if problem and json.loads(route["options"]).get("tls", "auto") == "auto":
        return {"tone": "busy", "label": "No certificate yet",
                "detail": f"mchoster keeps trying. Last answer: {problem}"}
    return {"tone": "ok", "label": "Working", "detail": ""}


def check_all(status) -> dict:
    rows = db.all("SELECT * FROM routes")
    return dict(zip([r["id"] for r in rows], _pool.map(lambda r: check(r, status), rows)))


import names  # noqa: E402  (it needs this module too)
