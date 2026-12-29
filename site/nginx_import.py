"""Reads an nginx configuration and lists the routes in it.

Understands what people use nginx for in front of apps: server_name, location,
proxy_pass (with upstreams), redirects, certificates, upload limits, timeouts.
Everything else is reported instead of being dropped silently.
"""
import glob
import re
from pathlib import Path
from urllib.parse import urlsplit

TOKEN = re.compile(r'#[^\n]*|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|[{};]|(?:\$\{\w+\}|[^\s{};])+')
DUMP = re.compile(r"^# configuration file (\S+?):\s*$", re.M)      # as printed by nginx -T
DEFAULT = "/etc/nginx/nginx.conf"


class ImportProblem(RuntimeError):
    pass


def parse(text: str) -> list:
    tokens = iter([t for t in TOKEN.findall(text) if t[0] != "#"])

    def block(depth):
        out, words = [], []
        for t in tokens:
            if t == ";":
                if words:
                    out.append((words, None))
                words = []
            elif t == "{":
                out.append((words, block(depth + 1)))
                words = []
            elif t == "}":
                if not depth:
                    raise ImportProblem("There is a } too many in this configuration.")
                return out
            else:
                words.append(t[1:-1] if t[0] in "\"'" else t)
        if depth:
            raise ImportProblem("This configuration ends in the middle of a block.")
        return out
    return block(0)


def _seconds(text) -> int | None:
    m = re.fullmatch(r"(\d+)(ms|s|m|h|d)?", text)
    return int(int(m[1]) * {"ms": .001, "m": 60, "h": 3600, "d": 86400}.get(m[2], 1)) if m else None


def _megabytes(text) -> int | None:
    m = re.fullmatch(r"(\d+)([kKmMgG])?", text)
    if not m:
        return None
    size = int(m[1]) * {"k": 1 / 1024, "m": 1, "g": 1024}.get((m[2] or "").lower(), 1 / 1048576)
    return max(1, round(size)) if int(m[1]) else 0


class Reader:
    def __init__(self, text: str = ""):
        self.files = None               # {name: text} when an nginx -T dump was pasted
        self.local = not text           # a pasted configuration may not name files here
        self.notes: list[str] = []
        self.routes: list[dict] = []
        self.certs: list[tuple[str, str]] = []
        self.upload = None              # http-level limit in MB
        self.upstreams: dict[str, list[str]] = {}
        if text:
            parts = DUMP.split(text)
            if len(parts) > 1:
                self.files = dict(zip(parts[1::2], parts[2::2]))
                text = next(iter(self.files.values()))
        else:
            try:
                text = Path(DEFAULT).read_text(errors="replace")
            except OSError as exc:
                raise ImportProblem("There is no nginx configuration on this machine that mchoster "
                                    "can read. Paste one instead.") from exc
        tree = self._expand(parse(text))
        for words, block in tree:
            if words == ["http"]:
                self._http(self._expand(block))
            elif words == ["stream"]:
                self.notes.append("The stream section (raw TCP or TLS forwarding) was left out. "
                                  "Websites in it need a route with their http address.")
        if not self.routes and any(w[0] == "server" for w, _ in tree if w):
            self._http(tree)            # just a site file was pasted

    def _expand(self, tree, depth=0) -> list:
        """Replace include lines with what they point at."""
        out = []
        for words, block in tree:
            if block is None and words[0] == "include" and len(words) == 2 and depth < 8:
                pattern = words[1] if words[1].startswith("/") else "/etc/nginx/" + words[1]
                if self.files is not None:
                    rx = re.compile(re.escape(pattern).replace(r"\*", "[^/]*"))
                    texts = [t for name, t in self.files.items() if rx.fullmatch(name)]
                elif self.local and not pattern.endswith(("mime.types", "_params")):
                    texts = []
                    for name in sorted(glob.glob(pattern)):
                        try:
                            texts.append(Path(name).read_text(errors="replace"))
                        except OSError:
                            self.notes.append(f"{name} can't be read, so its sites are missing here.")
                else:
                    texts = []
                for text in texts:
                    out += self._expand(parse(text), depth + 1)
            else:
                out.append((words, block))
        return out

    def _http(self, http):
        plain = {w[0]: w[1:] for w, b in http if b is None}
        self.upload = _megabytes(plain.get("client_max_body_size", ["x"])[0])
        for words, block in http:
            if words[0] == "upstream" and block is not None:
                servers = sorted((w for w, _ in block if w[0] == "server"), key=lambda w: "backup" in w)
                self.upstreams[words[1]] = [w[1] for w in servers if "down" not in w]
        found: dict[tuple, dict] = {}
        for words, block in http:
            if words == ["server"]:
                for route in self._server(self._expand(block)):
                    key = (route["host"], route["path"])
                    # http and https are usually written out twice
                    if key not in found or (route["secure"] and not found[key]["secure"]):
                        found[key] = route
        self.routes = [found[k] for k in found]

    def _server(self, block) -> list[dict]:
        names, listens, plain = [], [], {}
        for words, sub in block:
            if sub is None:
                if words[0] == "server_name":
                    names += words[1:]
                elif words[0] == "listen":
                    listens.append(words[1:])
                else:
                    plain[words[0]] = words[1:]
        secure = any("ssl" in l or re.search(r"(^|:)443$", l[0]) for l in listens)
        is_default = any("default_server" in l or "default" in l for l in listens)
        hosts = []
        for name in names:
            if name.startswith("~"):
                self.notes.append(f"{name}: patterns can't be imported. Add those domains by hand.")
            elif name.startswith("."):
                hosts += [name[1:], "*" + name]
            elif name not in ("_", "", "localhost"):
                hosts.append(name.lower())
        if is_default:
            hosts.append("*")
        if not hosts:
            return []
        if secure and "ssl_certificate" in plain and "ssl_certificate_key" in plain:
            pair = (plain["ssl_certificate"][0], plain["ssl_certificate_key"][0])
            if self.local and pair not in self.certs:
                self.certs.append(pair)
        renewed = "letsencrypt" in " ".join(plain.get("ssl_certificate", []))

        places = []        # (path, settings)
        whole = {w[-1].rstrip("/") for w, b in block if w[0] == "location" and b is not None and len(w) == 2}
        for words, sub in block:
            if words[0] == "location" and sub is not None:
                if words[1] == "=" and words[-1] in whole:
                    continue            # comes along with /path/
                if words[1] in ("~", "~*", "=", "@") or words[1].startswith("@"):
                    self.notes.append(f"{hosts[0]}: location {' '.join(words[1:])} was left out.")
                    continue
                path = words[-1].rstrip("/")
                places.append((path, words[-1], {w[0]: w[1:] for w, b in sub if b is None}, sub))
        if "return" in plain:
            places.append(("", "/", {"return": plain["return"]}, []))
        routes = []
        for path, raw, own, sub in places:
            s = {**plain, **own}
            target, options = None, {}
            kind = "http"
            if "return" in own:
                where = own["return"][-1]
                bare = where.replace("$request_uri", "").replace("$uri", "")
                if own["return"][0] not in ("301", "302", "307", "308") or \
                        re.match(r"https?://\$(host|server_name|http_host)", where):
                    continue            # the usual http -> https line, done by default here
                if "$" in bare or "://" not in bare:
                    self.notes.append(f"{hosts[0]}{path}: the redirect to {where} was left out.")
                    continue
                kind, target = "redirect", bare
                options = {"keep_path": bare != where, "permanent": own["return"][0] in ("301", "308")}
            elif "proxy_pass" in own:
                target, options = self._proxy(own, s, path, raw, hosts[0])
            elif "root" in s or "alias" in s or "fastcgi_pass" in s:
                self.notes.append(f"{hosts[0]}{path or '/'}: serves files from disk, which needs its "
                                  "own web server.")
            if target:
                for host in hosts:
                    routes.append({"kind": kind, "host": host, "path": path, "target": target,
                                   "secure": secure, "options": {
                                       **options, "tls": "auto" if renewed else "self"}})
        return routes

    def _proxy(self, own, s, path, raw, name):
        url = own["proxy_pass"][0]
        if "$" in url or url.startswith("http://unix:"):
            self.notes.append(f"{name}{path}: forwards to {url}, which was left out.")
            return None, {}
        parts = urlsplit(url)
        options, dial = {}, parts.netloc
        if parts.netloc in self.upstreams:
            servers = self.upstreams[parts.netloc]
            if not servers or servers[0].startswith("unix:"):
                self.notes.append(f"{name}{path}: its upstream was left out.")
                return None, {}
            dial = servers[0]
            if servers[1:]:
                options["backups"] = [f"{parts.scheme}://{x}" for x in servers[1:]]
        dial = re.sub(r"^0\.0\.0\.0(?=:|$)", "127.0.0.1", dial)
        # With a path in proxy_pass, nginx swaps the location's prefix for it.
        base = parts.path.rstrip("/")
        if parts.path and path:
            options["strip_path"] = True
        if s.get("proxy_buffering") == ["off"]:
            options["stream"] = True
        if (t := _seconds(s.get("proxy_read_timeout", ["x"])[0])) is not None:
            options["timeout"] = max(1, min(t, 86400))
        if "client_max_body_size" in s and (mb := _megabytes(s["client_max_body_size"][0])) is not None:
            options["max_upload_mb"] = mb
        return f"{parts.scheme}://{dial}{base}", options
