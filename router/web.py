"""Website routing: turns the routes into a Caddy config and runs Caddy.

Caddy does the HTTP and TLS work, including getting certificates. Nobody has to
know it is there: it is downloaded once (a pinned version, checked against its
checksum), listens for instructions on a private socket, and its config is
generated, never edited.
"""
import asyncio
import hashlib
import http.client
import io
import json
import os
import platform
import re
import signal
import socket
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

VERSION = "2.11.9"
SHA512 = {
    "amd64": "0e85544340290a16ce4bfb76fe7d65e9de1bf3a6e67f5ccfff30b30d27ea4c73e078077b7bf3e58ae60b6b12e44327705287059c775bca5782e8ee85ea7edd75",
    "arm64": "9e5e76d7888542924de2c25353ae87c5f77e2a22c5b1198633cae13688922282e05383d142599205c88d8d80eee5e967d291214d7abce4835329a191b20dd6e0",
    "armv7": "ea042518bfb5eec5070a3119430263ae920b2d1e878c733a80d3d0ced1168afe5816362f295de46915d651a67f31f4d8a67ac67326f507d90cda71274b8ee689",
}
ARCH = {"x86_64": "amd64", "aarch64": "arm64", "armv7l": "armv7"}

# https://www.cloudflare.com/ips/
CLOUDFLARE = """173.245.48.0/20 103.21.244.0/22 103.22.200.0/22 103.31.4.0/22 141.101.64.0/18
108.162.192.0/18 190.93.240.0/20 188.114.96.0/20 197.234.240.0/22 198.41.128.0/17
162.158.0.0/15 104.16.0.0/13 104.24.0.0/14 172.64.0.0/13 131.0.72.0/22 2400:cb00::/32
2606:4700::/32 2803:f800::/32 2405:b500::/32 2405:8100::/32 2a06:98c0::/29 2c0f:f248::/32""".split()
HOME = ["127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
        "169.254.0.0/16", "::1/128", "fc00::/7", "fe80::/10"]
FALLBACK = "mchoster.internal"        # certificate shown for unknown names

PAGE = """<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>%s</title>
<style>:root{color-scheme:light dark}body{margin:0;min-height:100vh;display:grid;place-items:center;font:15px/1.5 system-ui,sans-serif;background:light-dark(#fff,#0a0a0b);color:light-dark(#09090b,#fafafa)}main{max-width:420px;padding:24px}h1{font-size:22px;margin:0 0 8px;letter-spacing:-.02em;overflow-wrap:anywhere}p{margin:0;color:light-dark(#52525b,#a1a1aa)}</style>
<main><h1>%s</h1><p>%s</p></main></html>"""


def page(status, title, text) -> dict:
    # Caddy replaces {placeholders} in bodies, so the page's own braces are escaped.
    body = (PAGE % (title, title, text)).replace("{", "\\{")
    return {"handler": "static_response", "status_code": status, "body": body,
            "headers": {"Content-Type": ["text/html; charset=utf-8"], "Cache-Control": ["no-store"]}}


def literal(text: str) -> str:
    return text.replace("{", "\\{")


def parse_target(target: str) -> tuple[str, str, str]:
    """http://host:port/base -> (scheme, host:port, /base)"""
    scheme, rest = target.split("://", 1)
    dial, _, base = rest.partition("/")
    if not re.search(r":\d+$", dial):
        dial += ":443" if scheme == "https" else ":80"
    return scheme, dial, "/" + base.rstrip("/") if base.rstrip("/") else ""


def _matcher(route) -> dict:
    m = {} if route["host"] == "*" else {"host": [route["host"]]}
    if route.get("path"):
        m["path"] = [route["path"], route["path"] + "/*"]
    return m


def _proxy(route, web) -> list[dict]:
    o = route.get("options", {})
    scheme, dial, base = parse_target(route["target"])
    out = []
    if o.get("strip_path") and route.get("path"):
        out.append({"handler": "rewrite", "strip_path_prefix": route["path"]})
    if base:
        out.append({"handler": "rewrite", "uri": literal(base) + "{http.request.uri}"})
    timeout = o.get("timeout") or web["timeout"]
    transport = {"protocol": "http", "dial_timeout": "5s"}
    if timeout:
        transport["response_header_timeout"] = f"{timeout}s"
    if scheme == "https":
        transport["tls"] = {"insecure_skip_verify": not o.get("verify_cert")}
    set_up = {"X-Real-Ip": ["{http.vars.client_ip}"]}
    for name, value in o.get("request_headers", []):
        set_up[name] = [literal(value)]
    proxy = {
        "handler": "reverse_proxy", "transport": transport,
        "upstreams": [{"dial": dial}, *({"dial": parse_target(t)[1]} for t in o.get("backups", []))],
        "headers": {"request": {"set": set_up}},
        # Without this, open WebSockets are cut whenever any route changes.
        "stream_close_delay": "24h",
    }
    if o.get("stream"):
        # 1 ms. Not -1: Caddy would then keep the app working for visitors who left.
        proxy["flush_interval"] = 1_000_000
    if o.get("backups"):
        proxy["load_balancing"] = {"selection_policy": {"policy": "first"}, "try_duration": "6s"}
        proxy["health_checks"] = {"passive": {"fail_duration": "30s"}}
    return [*out, proxy]


def _handlers(route, web) -> list[dict]:
    o = route.get("options", {})
    out = []
    if o.get("home_only"):
        out.append({"handler": "subroute", "routes": [{
            "match": [{"not": [{"client_ip": {"ranges": HOME}}]}], "terminal": True,
            "handle": [page(403, "Only available at home",
                            "This address can only be opened from the local network.")]}]})
    if route["kind"] == "redirect":
        keep = "{http.request.uri}" if o.get("keep_path", True) else ""
        return [*out, {"handler": "static_response", "status_code": 301 if o.get("permanent") else 302,
                       "headers": {"Location": [literal(route["target"].rstrip("/") if keep
                                                        else route["target"]) + keep]}}]
    limit = o["max_upload_mb"] if o.get("max_upload_mb") is not None else web["max_upload_mb"]
    if limit:
        out.append({"handler": "request_body", "max_size": limit * 1024 * 1024})
    if web["compress"] and not o.get("stream"):
        out.append({"handler": "encode", "encodings": {"zstd": {}, "gzip": {}},
                    "prefer": ["zstd", "gzip"]})
    headers = {name: [literal(value)] for name, value in o.get("response_headers", [])}
    if web["hsts"] and route.get("tls") != "off":
        headers["Strict-Transport-Security"] = ["max-age=31536000"]
    if headers:
        out.append({"handler": "headers", "response": {"deferred": True, "set": headers}})
    return [*out, *_proxy(route, web)]


def order(route):
    """Exact names, then wildcards, then "everything else"; longer paths first."""
    return (route["host"] == "*", route["host"].startswith("*."), -route["host"].count("."), -len(route.get("path") or ""))


def build(state: dict, socket_path: str, log_dir: str, data_dir: str) -> dict:
    """The complete Caddy config for a state written by the site."""
    web = state["web"]
    routes = sorted((r for r in state["routes"] if r["kind"] in ("http", "redirect")), key=order)
    trusted = CLOUDFLARE if web["cloudflare"] else []

    shared = []
    if web["blocked"]:
        shared.append({"match": [{"client_ip": {"ranges": web["blocked"]}}], "terminal": True,
                       "handle": [{"handler": "static_response", "abort": True}]})
    serve = [{**({"match": [m]} if (m := _matcher(r)) else {}), "handle": [{"handler": "subroute", "routes": [
        {"handle": _handlers(r, web)}]}], "terminal": True} for r in routes]
    serve.append({"handle": [page(404, "We don't recognise this domain yet",
                                  "It points here, but nobody has set up where it should go.")]})
    errors = {"routes": [
        {"match": [{"expression": "{http.error.status_code} == 413"}], "terminal": True,
         "handle": [page(413, "That file is too large", "It is over the upload limit for this site.")]},
        {"match": [{"expression": "{http.error.status_code} == 504"}], "terminal": True,
         "handle": [page(504, "This site took too long to answer", "Try again in a moment.")]},
        {"handle": [page(502, "This site isn't answering",
                         "The address is right, but the app behind it is not running.")]}]}
    common = {"read_header_timeout": "30s", "idle_timeout": "5m", "errors": errors,
              "client_ip_headers": ["Cf-Connecting-Ip", "X-Forwarded-For"],
              "trusted_proxies": {"source": "static", "ranges": trusted}, "trusted_proxies_strict": 1}
    if web["access_log"]:
        common["logs"] = {}

    # Redirect to https. Not when Cloudflare already talked https to the visitor
    # but http to us ("Flexible" mode): that would loop forever.
    secure = [r["host"] for r in routes if r["tls"] != "off" and r["host"] != "*"]
    to_https = []
    if web["redirect_https"] and secure:
        flexible = {"header": {"X-Forwarded-Proto": ["https"]}, "remote_ip": {"ranges": CLOUDFLARE}}
        to_https = [{"match": [{"host": list(dict.fromkeys(secure)), "not": [flexible]}],
                     "terminal": True, "handle": [{"handler": "static_response", "status_code": 308,
                     "headers": {"Location": ["https://{http.request.host}{http.request.uri}"]}}]}]
    protocols = ["h1", "h2"] + (["h3"] if web["http3"] else [])

    automatic = sorted({r["host"] for r in routes if r["tls"] == "auto"})
    own = sorted({r["host"] for r in routes if r["tls"] == "self" and r["host"] != "*"} | {FALLBACK})
    acme = {"module": "acme", **({"email": web["email"]} if web["email"] else {})}
    if web.get("acme_ca"):
        acme["ca"] = web["acme_ca"]
    policies = [{"subjects": own, "issuers": [{"module": "internal"}]}]
    if automatic:
        policies.append({"subjects": automatic, "issuers": [acme]})
    logs = {"default": {"level": "INFO", "exclude": ["http.log.access"]}}
    if web["access_log"]:
        logs["access"] = {"include": ["http.log.access"], "encoder": {"format": "json"}, "writer": {
            "output": "file", "filename": f"{log_dir}/access.log", "mode": "0600",
            "roll_size_mb": 50, "roll_keep": 4}}
    return {
        "admin": {"listen": f"unix/{socket_path}", "config": {"persist": False}},
        "storage": {"module": "file_system", "root": data_dir},
        "logging": {"logs": logs},
        "apps": {
            "http": {
                "http_port": web["http_port"], "https_port": web["https_port"], "grace_period": "5s",
                "servers": {
                    "https": {"listen": [f":{web['https_port']}"], "protocols": protocols, **common,
                              "tls_connection_policies": [{"fallback_sni": FALLBACK,
                                                           "default_sni": FALLBACK}],
                              "automatic_https": {"disable": True}, "routes": shared + serve},
                    "http": {"listen": [f":{web['http_port']}"], "protocols": ["h1"], **common,
                             "automatic_https": {"disable": True},
                             "routes": shared + to_https + serve}}},
            "tls": {"certificates": {
                        "automate": own + automatic,
                        "load_files": [{"certificate": c["cert"], "key": c["key"]}
                                       for c in state.get("certs", [])]},
                    "automation": {"policies": policies}},
            "pki": {"certificate_authorities": {"local": {"install_trust": False}}}}}


# --------------------------------------------------------------- the process

class _Socket(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=30)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def download(dest: Path):
    arch = ARCH.get(platform.machine())
    if platform.system() != "Linux" or not arch:
        raise RuntimeError(f"Website routing isn't available for {platform.system()} on "
                           f"{platform.machine()}.")
    url = (f"https://github.com/caddyserver/caddy/releases/download/v{VERSION}/"
           f"caddy_{VERSION}_linux_{arch}.tar.gz")
    with urllib.request.urlopen(url, timeout=60) as resp:
        data = resp.read(200 << 20)
    if hashlib.sha512(data).hexdigest() != SHA512[arch]:
        raise RuntimeError("The downloaded web engine doesn't match its checksum, so it was not used.")
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        program = tar.extractfile("caddy").read()
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp")
    tmp.write_bytes(program)
    tmp.chmod(0o700)              # it may be allowed to open ports 80 and 443
    tmp.replace(dest)


class Caddy:
    def __init__(self, root: Path):
        self.program = root / "router" / "bin" / f"caddy-{VERSION}"
        self.log_dir, self.data_dir = root / "logs", root / "site-data" / "caddy"
        self.pidfile = root / "site-data" / "caddy.pid"
        self.proc = None
        self.error = self.code = None
        self.phase = None
        self.cert_errors: dict[str, str] = {}
        self._dir = tempfile.mkdtemp(prefix="mchoster-")     # unix socket paths must be short
        self.socket = self._dir + "/caddy.sock"
        self._loaded = None
        self._started_as = None      # changes when the program is given permission for low ports

    def running(self) -> bool:
        return bool(self.proc) and self.proc.returncode is None

    def _kill_leftover(self):
        """A Caddy that outlived a router that was killed would hold the ports."""
        try:
            pid = int(self.pidfile.read_text())
            if os.readlink(f"/proc/{pid}/exe").startswith(str(self.program.parent)):
                os.kill(pid, signal.SIGTERM)
                for _ in range(40):
                    os.kill(pid, 0)
                    time.sleep(0.1)
        except (OSError, ValueError):
            pass

    async def _start(self):
        if not self.program.exists():
            self.phase = "Downloading the web engine"
            await asyncio.to_thread(download, self.program)
        self.phase = None
        self.log_dir.mkdir(exist_ok=True)
        self.data_dir.mkdir(mode=0o700, exist_ok=True)
        await asyncio.to_thread(self._kill_leftover)
        Path(self.socket).unlink(missing_ok=True)
        first = Path(self._dir, "start.json")
        first.write_text(json.dumps({"admin": {"listen": f"unix/{self.socket}",
                                               "config": {"persist": False}}}))
        self._started_as = self.program.stat().st_ctime_ns
        self.proc = await asyncio.create_subprocess_exec(
            str(self.program), "run", "--config", str(first), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, limit=1 << 20,
            env={**os.environ, "HOME": str(self.data_dir), "XDG_DATA_HOME": str(self.data_dir),
                 "XDG_CONFIG_HOME": str(self.data_dir)})
        self.pidfile.write_text(str(self.proc.pid))
        asyncio.create_task(self._read_log(self.proc))
        for _ in range(100):
            if Path(self.socket).exists() or not self.running():
                break
            await asyncio.sleep(0.1)
        if not self.running():
            raise RuntimeError("The web engine didn't start. See logs/caddy.log.")

    async def _read_log(self, proc):
        path = self.log_dir / "caddy.log"
        if path.exists() and path.stat().st_size > 20 << 20:
            path.replace(path.with_suffix(".log.1"))
        with open(path, "ab", buffering=0) as log:
            while True:
                try:
                    line = await proc.stderr.readline()
                except ValueError:
                    continue
                if not line:
                    return
                log.write(line)
                self._note_certificate(line)

    def _note_certificate(self, line: bytes):
        """Remember why a certificate could not be fetched, to show in the site."""
        if b"tls" not in line:
            return
        try:
            entry = json.loads(line)
        except ValueError:
            return
        name = entry.get("identifier") or ""
        if entry.get("level") == "error" and entry.get("error") and name:
            detail = re.search(r"urn:ietf:params:acme:error:\S+ - (.+)", str(entry["error"]))
            self.cert_errors[name] = (detail[1] if detail else str(entry["error"]))[:300]
        elif name and "obtained successfully" in entry.get("msg", ""):
            self.cert_errors.pop(name, None)

    def _call(self, path, body) -> str | None:
        conn = _Socket(self.socket)
        try:
            conn.request("POST", path, body, {"Content-Type": "application/json"})
            resp = conn.getresponse()
            text = resp.read().decode("utf-8", "replace")
            if resp.status == 200:
                return None
            try:
                return json.loads(text)["error"]
            except (ValueError, KeyError):
                return text
        finally:
            conn.close()

    async def apply(self, state: dict):
        """Bring Caddy in line with the state. Safe to call again to retry."""
        config = json.dumps(build(state, self.socket, str(self.log_dir), str(self.data_dir)))
        if self.running() and self._loaded == config and not self.error:
            return
        try:
            # Permission is given to the file and only counts for a fresh start. Until it
            # is, whatever already works keeps running.
            if self.code == "permission" and self.running() \
                    and self.program.stat().st_ctime_ns != self._started_as:
                await self.stop()
            if not self.running():
                self._loaded = None
                await self._start()
            problem = await asyncio.to_thread(self._call, "/load", config)
        except Exception as exc:
            self.error, self.code, self.phase = str(exc), "engine", None
            return
        if not problem:
            self._loaded, self.error, self.code = config, None, None
            return
        port = m[1] if (m := re.search(r":(\d+): bind", problem)) else ""
        if "permission denied" in problem:
            self.code = "permission"
            self.error = f"Linux doesn't let mchoster use port {port} yet."
        elif "address already in use" in problem:
            self.code, self.error = "busy", f"Another program is using port {port}."
        else:
            self.code, self.error = "config", problem[:500]

    def certificates(self) -> list[str]:
        """Names that have an automatic certificate right now."""
        return [p.stem.replace("wildcard_", "*") for p in self.data_dir.glob("certificates/acme*/*/*.crt")]

    async def stop(self):
        if self.running():
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), 10)
            except asyncio.TimeoutError:
                self.proc.kill()
                await self.proc.wait()
        self.pidfile.unlink(missing_ok=True)
        self.proc = self._loaded = self.error = self.code = None
