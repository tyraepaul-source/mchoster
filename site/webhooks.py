"""Webhooks: tell Discord, Slack, Teams or any program when something happens.

Everybody can have their own, for servers they may use at that moment. Admins who control
every server can also make ones for the whole site, and see and change everybody's.

What happens to servers is noticed by comparing each answer of a hoster with the one before.
Users choose the address that is called, so it must never lead into this network: the name is
looked up once, checked, and then exactly that address is used. Redirects aren't followed.
"""
import hashlib
import hmac
import http.client
import ipaddress
import json
import queue
import re
import secrets
import socket
import ssl
import threading
import time
from urllib.parse import urlsplit

import db

KINDS = {"discord": "Discord", "slack": "Slack or Mattermost", "teams": "Microsoft Teams", "json": "Another program (JSON)"}
# key: (label, colour, only for the whole site)
EVENTS = {
    "server.started": ("Server is running", 0x2E9E5B, False),
    "server.stopped": ("Server stopped", 0x808080, False),
    "server.crashed": ("Server crashed", 0xD93636, False),
    "player.joined": ("Player joined", 0x3B82F6, False),
    "player.left": ("Player left", 0x808080, False),
    "fix.question": ("Pack fixer needs an answer", 0xE0A030, False),
    "fix.done": ("Modpack is fixed", 0x2E9E5B, False),
    "fix.failed": ("Modpack couldn't be fixed", 0xD93636, False),
    "backup.done": ("Backup made", 0x2E9E5B, False),
    "backup.failed": ("Backup failed", 0xD93636, False),
    "server.created": ("Server created", 0x3B82F6, False),
    "server.deleted": ("Server deleted", 0x808080, False),
    "hoster.down": ("Hoster can't be reached", 0xD93636, True),
    "hoster.up": ("Hoster is back", 0x2E9E5B, True),
    "user.registered": ("Somebody signed up", 0x3B82F6, True),
    "order.placed": ("Plan ordered", 0x3B82F6, True),
}
USUAL = ("server.started", "server.stopped", "server.crashed", "fix.question", "fix.failed", "backup.failed")
WORDS = ("event", "text", "server", "owner", "address", "time")
MOST = 20                    # for each person
GIVE_UP = 25                 # failures in a row, then it is turned off
DOWN_SECONDS = 60
TRIES = (0, 3, 20)           # seconds to wait before each

_queue: queue.Queue = queue.Queue(2000)
_last: dict[int, dict] = {}      # hoster: {server there: what it was like}
_down: dict[int, list] = {}      # hoster: [since when, was it told]


class WebhookError(ValueError):
    pass


# ------------------------------------------------------------------ keeping them

def guess(url) -> str:
    host = (urlsplit(url).hostname or "").lower()
    if re.search(r"(^|\.)discord(app)?\.com$", host):
        return "discord"
    if host == "hooks.slack.com":
        return "slack"
    return "teams" if re.search(r"(^|\.)(webhook\.office\.com|logic\.azure\.com|powerplatform\.com)$", host) else "json"


def read(form, user, everything) -> dict:
    """The settings from the form. `everything`: this person controls every server."""
    url = form.get("url", "").strip()
    parts = urlsplit(url)
    try:
        port_ok = parts.port is None or 0 < parts.port < 65536
    except ValueError:
        port_ok = False
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or not port_ok or len(url) > 2000 \
            or not url.isascii() or re.search(r"[\s\x00-\x1f]", url):
        raise WebhookError("Enter the complete address of the webhook, starting with https://.")
    kind = form.get("kind") if form.get("kind") in KINDS else guess(url)
    whole = bool(everything and form.get("whole"))
    events = [e for e, (_, _, site) in EVENTS.items() if e in form.getlist("event") and (whole or not site)]
    if not events:
        raise WebhookError("Choose at least one thing to be told about.")
    servers = sorted({int(i) for i in form.getlist("server") if i.isascii() and i.isdigit()}) if form.get("some") else []
    if form.get("some") and not servers:
        raise WebhookError("Choose at least one server, or all of them.")
    message = form.get("message", "").strip()[:1000]
    if unknown := [w for w in re.findall(r"\{(\w*)\}", message) if w not in WORDS]:
        raise WebhookError(f"{{{unknown[0]}}} can't be filled in. Use " + ", ".join(f"{{{w}}}" for w in WORDS) + ".")
    return {"name": " ".join(form.get("name", "").split())[:60] or KINDS[kind], "url": url, "kind": kind, "whole": int(whole),
            "events": json.dumps(events), "servers": json.dumps(servers), "message": message}


def save(values, user_id, hook_id=None) -> int:
    if hook_id:
        db.run(f"UPDATE webhooks SET {', '.join(k + '=?' for k in values)}, enabled=1, fails=0, error='' WHERE id=?", *values.values(), hook_id)
        return hook_id
    if db.one("SELECT COUNT(*) n FROM webhooks WHERE user_id=?", user_id)["n"] >= MOST:
        raise WebhookError(f"{MOST} webhooks is the most one person can have.")
    values = {**values, "user_id": user_id, "secret": secrets.token_hex(24)}
    return db.run(f"INSERT INTO webhooks ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", *values.values()).lastrowid


# ------------------------------------------------------------- noticing things

def look(hoster, snap):
    """Compare what a hoster says now with what it said before."""
    hid, now = hoster["id"], time.time()
    if not snap["ok"]:
        since = _down.setdefault(hid, [now, False])
        if not since[1] and now - since[0] >= DOWN_SECONDS and hid in _last:
            since[1] = True
            emit("hoster.down", text=f"{hoster['name']} can't be reached: {snap['error']}")
        return
    if (since := _down.pop(hid, None)) and since[1]:
        emit("hoster.up", text=f"{hoster['name']} answers again.")
    before, _last[hid] = _last.get(hid), {sid: _digest(live) for sid, live in snap["servers"].items()}
    for sid, new in _last[hid].items():
        if before and sid in before and before[sid] != new:
            for event, about in changes(before[sid], new):
                emit(event, (hid, sid), **about)


def _digest(live) -> dict:
    players = (live.get("live") or {}).get("players") or {}
    # A server only names some of its players once there are many.
    names = players.get("names") or []
    backup, question = live.get("backup") or {}, live.get("question") or {}
    return {"status": live["status"], "error": live.get("error"), "crash": live.get("crash") or {}, "unfixed": live.get("unfixed"),
            "question": question.get("id"), "asks": question.get("text"),
            "players": sorted(names) if live["status"] == "running" and players.get("online") == len(names) else None,
            "backup": backup.get("at") if backup.get("result") != "same" else None, "backup_ok": backup.get("ok"), "backup_error": backup.get("error")}


def changes(old, new) -> list[tuple[str, dict]]:
    out, was, status = [], old["status"], new["status"]
    crashed = new["crash"].get("at") and new["crash"].get("at") != old["crash"].get("at")
    if was == "fixing" and status != "fixing":
        out.append(("fix.failed", {"why": new["error"]}) if new["unfixed"] else ("fix.done", {}))
    elif crashed or status == "crashed" and was in ("starting", "running", "stopping"):
        out.append(("server.crashed", {"why": new["crash"].get("why") if crashed else new["error"]}))
    if status == "running" and was != "running":
        out.append(("server.started", {}))
    elif status == "stopped" and was in ("running", "starting", "stopping"):
        out.append(("server.stopped", {}))
    if new["question"] and new["question"] != old["question"]:
        out.append(("fix.question", {"why": f"{new['asks']}?"}))
    if old["players"] is not None and new["players"] is not None:
        n = len(new["players"])
        out += [("player.joined", {"player": p, "online": n}) for p in new["players"] if p not in old["players"]]
        out += [("player.left", {"player": p, "online": n}) for p in old["players"] if p not in new["players"]]
    if new["backup"] and new["backup"] != old["backup"]:
        out.append(("backup.done", {}) if new["backup_ok"] else ("backup.failed", {"why": new["backup_error"]}))
    return out


def _sentence(event, name, about) -> str:
    why = str(about.get("why") or "").strip()[:600]
    plain = {"server.started": f"{name} is running.", "server.stopped": f"{name} stopped.", "server.crashed": f"{name} crashed.",
             "player.joined": f"{about.get('player')} joined {name}. {about.get('online')} online.",
             "player.left": f"{about.get('player')} left {name}. {about.get('online')} online.",
             "fix.question": f"The pack fixer of {name} waits for an answer.", "fix.done": f"The modpack of {name} starts now.",
             "fix.failed": f"The pack fixer couldn't get {name} to start.", "backup.done": f"{name} was backed up.",
             "backup.failed": f"The backup of {name} failed.", "server.created": f"{name} was created.", "server.deleted": f"{name} was deleted."}
    return plain[event] + (f" {why}" if why else "")


def emit(event, server=None, text="", **about):
    """Tell every webhook that wants to know. `server`: (hoster, id there), or a row of it."""
    try:
        import limits
        import names
        import routing
        hooks = [h for h in db.all("SELECT w.* FROM webhooks w JOIN users u ON u.id=w.user_id WHERE w.enabled=1 AND u.disabled=0")
                 if event in json.loads(h["events"])]
        if not hooks:
            return
        row = None
        if server:
            sql = "SELECT s.*, u.username owner, u.group_id owner_group, h.name hoster, h.host hoster_host, h.public_host FROM servers s " \
                  "JOIN users u ON u.id=s.user_id JOIN hosters h ON h.id=s.hoster_id WHERE "
            row = db.one(sql + "s.hoster_id=? AND s.hoster_server_id=?", *server) if isinstance(server, tuple) else server
            if not row or isinstance(server, tuple) and row["copy_kind"]:
                return
        data = {"event": event, "text": text or _sentence(event, row["name"], about), "at": int(time.time())}
        if row:
            address = routing.join_address(row) or (f"{row['public_host'] or row['hoster_host']}:{row['host_port']}" if row["host_port"] else "")
            data["server"] = {"id": row["id"], "name": row["name"], "owner": row["owner"], "hoster": row["hoster"], "address": address}
            data.update({k: v for k, v in about.items() if k in ("player", "online", "why") and v is not None})
        for h in hooks:
            user = db.one("SELECT * FROM users WHERE id=?", h["user_id"])
            if h["whole"] and not limits.sees_all(user) or EVENTS[event][2] and not h["whole"]:
                continue
            chosen = json.loads(h["servers"])
            if row and (chosen and row["id"] not in chosen or not h["whole"] and not limits.may_control(user, row)):
                continue
            _queue.put_nowait((h["id"], data))
    except queue.Full:
        print("[site] webhooks: too many waiting, one is left out", flush=True)
    except Exception as exc:         # nothing else may suffer from this
        print(f"[site] webhooks: {exc!r}", flush=True)


# ------------------------------------------------------------------ sending

def body(hook, data) -> bytes:
    label, colour, _ = EVENTS.get(data["event"], ("Test", 0x3B82F6, False))
    server, text = data.get("server") or {}, data["text"]
    if hook["message"]:
        words = {"event": label, "text": text, "server": server.get("name", ""), "owner": server.get("owner", ""),
                 "address": server.get("address", ""), "time": time.strftime("%H:%M", time.localtime(data["at"]))}
        text = re.sub(r"\{(\w+)\}", lambda m: words[m[1]], hook["message"])
    if hook["kind"] == "discord":
        out = {"username": "mchoster", "allowed_mentions": {"parse": []}, "embeds": [{
            "title": f"{label}: {server['name']}"[:250] if server else label, "description": text[:2000], "color": colour,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(data["at"])),
            **({"footer": {"text": server["address"][:200]}} if server.get("address") else {})}]}
    elif hook["kind"] == "slack":
        safe = lambda t: t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        out = {"text": f"*{safe(label)}*\n{safe(text)}"}
    elif hook["kind"] == "teams":
        out = {"type": "message", "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive", "content": {
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard", "version": "1.4", "body": [
                {"type": "TextBlock", "weight": "Bolder", "text": label}, {"type": "TextBlock", "wrap": True, "text": text}]}}]}
    else:
        out = {**data, "text": text, "title": label}
    return json.dumps(out).encode()


NOT_OURS = [ipaddress.ip_network(n) for n in ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32")]      # hide an IPv4 address inside


def outside(ip) -> bool:
    ip = ipaddress.ip_address(ip.split("%")[0])
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_global and not ip.is_multicast and not any(ip.version == n.version and ip in n for n in NOT_OURS)


def _reach(host, port, anywhere) -> socket.socket:
    """Connect to an address that was checked, not to one that is looked up again."""
    try:
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise WebhookError(f"{host} can't be found") from exc
    if not anywhere and not all(outside(f[4][0]) for f in found):
        raise WebhookError(f"{host} is inside a private network, which webhooks can't reach")
    last = None
    for family, kind, proto, _, where in found[:4]:
        s = socket.socket(family, kind, proto)
        s.settimeout(10)
        try:
            s.connect(where)
            return s
        except OSError as exc:
            s.close()
            last = exc
    raise last


def post(url, content: bytes, headers, anywhere=False) -> tuple[int, dict]:
    parts = urlsplit(url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    sock = _reach(parts.hostname, port, anywhere)

    def enough():
        """Somebody who answers one letter at a time must not keep this busy."""
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
    timer = threading.Timer(20, enough)
    timer.daemon = True
    timer.start()
    try:
        if parts.scheme == "https":
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=parts.hostname)
        conn = http.client.HTTPConnection(parts.hostname, port, timeout=10)
        conn.sock = sock
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        conn.request("POST", path, content, {"Host": parts.netloc, "Content-Type": "application/json", "User-Agent": "mchoster", **headers})
        resp = conn.getresponse()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}
    finally:
        timer.cancel()
        sock.close()


def deliver(hook, data):
    """Send it once. Raises if that didn't work; `later` on the error says when to try again."""
    import limits
    content = body(hook, data)
    headers = {"X-Mchoster-Event": data["event"], "X-Mchoster-Signature": "sha256=" + hmac.new(
        hook["secret"].encode(), content, hashlib.sha256).hexdigest()} if hook["kind"] == "json" else {}
    user = db.one("SELECT * FROM users WHERE id=?", hook["user_id"])
    try:
        status, answer = post(hook["url"], content, headers, anywhere=limits.sees_all(user))
    except (OSError, http.client.HTTPException, ValueError) as exc:
        problem = WebhookError(str(exc) if isinstance(exc, WebhookError) else f"no connection ({getattr(exc, 'strerror', None) or type(exc).__name__})")
        problem.later = 0 if isinstance(exc, WebhookError) else None
        raise problem from exc
    if not 200 <= status < 300:
        problem = WebhookError({401: "the address isn't accepted any more", 403: "it isn't allowed", 404: "this webhook doesn't exist any more",
                                429: "it gets too many messages"}.get(status, f"it answered with error {status}"))
        wait = answer.get("retry-after", "")
        problem.later = min(60, int(float(wait)) + 1) if status == 429 and re.fullmatch(r"[\d.]{1,8}", wait) else None if status >= 500 or status == 429 else 0
        raise problem


def _send(hook_id, data):
    why = ""
    for n, wait in enumerate(TRIES):
        time.sleep(wait)
        hook = db.one("SELECT * FROM webhooks WHERE id=? AND enabled=1", hook_id)
        if not hook:
            return
        try:
            deliver(hook, data)
            db.run("UPDATE webhooks SET at=?, error='', fails=0 WHERE id=?", time.time(), hook_id)
            return
        except WebhookError as exc:
            why = str(exc)[:300]
            if exc.later == 0 or n == len(TRIES) - 1:
                break
            time.sleep(exc.later or 0)
    off = hook["fails"] + 1 >= GIVE_UP
    db.run("UPDATE webhooks SET at=?, error=?, fails=fails+1, enabled=? WHERE id=?", time.time(),
           why + (f". It was turned off after {GIVE_UP} failures in a row" if off else ""), int(not off), hook_id)


def _loop():
    while True:
        hook_id, data = _queue.get()
        try:
            _send(hook_id, data)
        except Exception as exc:
            print(f"[site] webhooks: {exc!r}", flush=True)


def start():
    for _ in range(8):
        threading.Thread(target=_loop, daemon=True).start()
