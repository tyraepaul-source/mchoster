"""The Routing pages in the admin menu."""
import io
import json
import re
import zipfile
from pathlib import Path

from flask import (Blueprint, Response, abort, current_app, flash, jsonify, redirect, render_template, request,
                   send_file, url_for)

import auth
import config as site_cfg
import db
import names
import nginx_export
import nginx_import
import routing
from auth import needs
from routing import RoutingError

bp = Blueprint("routing", __name__, url_prefix="/admin/routing")
allowed = needs("manage_routing")
UPLOADS = [(100, "100 MB"), (1024, "1 GB"), (10240, "10 GB"), (102400, "100 GB"), (0, "No limit")]
TIMEOUTS = [(60, "1 minute"), (600, "10 minutes"), (3600, "1 hour"), (86400, "1 day")]


def size_label(mb) -> str:
    return dict(UPLOADS).get(mb) or (f"{mb / 1024:g} GB" if mb >= 1024 else f"{mb} MB")


def options(choices, current, label):
    """The usual choices, plus whatever is set now if it isn't one of them."""
    known = [v for v, _ in choices]
    return choices if current in known else [*choices, (current, label(current))]


def audit(action, detail=""):
    db.audit(auth.named(auth.current_user()["username"]), action, detail)


def saved(message):
    routing.publish()
    flash(message, "ok")


@bp.app_context_processor
def _names():
    return dict(ROUTE_KINDS=routing.KINDS)


def ports(s, status) -> list[dict]:
    """The state of each kind of traffic mchoster handles."""
    if s["mode"] == "external":
        return []
    if not status:
        stopped = routing.STOPPED.exists()
        return [{"name": "Router", "tone": "bad" if stopped else "busy", "start": stopped,
                 "label": "Stopped" if stopped else "Starting", "command": "",
                 "detail": "Nothing is being routed." if stopped else ""}]
    out, java, web = [], status["java"], status["web"]
    if s["mode"] == "all":
        row = {"name": "Websites", "where": f"ports {s['http_port']} and {s['https_port']}",
               "tone": "busy", "label": "Starting", "detail": "", "command": ""}
        if web and web["ok"]:
            row.update(tone="ok", label="Ready")
        elif web and web["error"]:
            row.update(tone="bad", label="Needs a hand", detail=web["error"])
            if web["code"] in ("busy", "permission"):
                row["detail"] += " Run this once on the machine mchoster runs on. It stops nginx if " \
                                 "it's there, and puts it back if anything goes wrong:"
                row["command"] = f"{routing.LAUNCHER} takeover"
        elif web and web["phase"]:
            row["label"] = web["phase"]
        out.append(row)
    if java:
        busy = sum(status["connections"].values())
        out.append({"name": "Minecraft Java", "where": f"port {java['port']}", "command": "",
                    "tone": "ok" if java["ok"] else "bad", "label": "Ready" if java["ok"] else "Needs a hand",
                    "detail": java.get("error") or (f"{busy} connected right now" if busy else "")})
    for port, b in status["bedrock"].items():
        if not b["ok"]:
            out.append({"name": "Minecraft Bedrock", "where": f"port {port}", "tone": "bad",
                        "label": "Needs a hand", "detail": b["error"], "command": ""})
    return out


@bp.get("/")
@allowed
def routes():
    s = routing.settings()
    rows = [{**dict(r), "options": json.loads(r["options"])} for r in db.all(
        "SELECT * FROM routes ORDER BY host='*', kind='bedrock', host, path")]
    given = [{**dict(r), "join_host": host} for r in db.all(
        "SELECT s.id, s.name, s.join_host, s.hosts, h.name hoster FROM servers s JOIN hosters h ON h.id=s.hoster_id "
        "WHERE s.join_host!='' OR s.hosts!='' ORDER BY s.name COLLATE NOCASE") for host in names.every(r)]
    guess = re.sub(r":\d+$", "", request.host)
    forward = []
    if s["mode"] == "all":
        forward += [(80, s["http_port"], "TCP"), (443, s["https_port"], "TCP and UDP" if s["http3"]
                                                  else "TCP")]
    if s["mode"] != "external":
        forward.append((s["java_public_port"], s["java_port"], "TCP"))
        forward += [(r["port"], r["port"], "UDP") for r in rows if r["kind"] == "bedrock" and r["enabled"]]
    return render_template(
        "routing/routes.html", tab="routes", s=s, routes=rows, given=given, MODES=routing.MODES,
        ports=ports(s, routing.router_status()), forward=forward, lan_ip=routing.lan_ip(),
        guess="" if re.fullmatch(r"[\d.]+|localhost", guess) else guess)


@bp.get("/status")
@allowed
def status():
    state = routing.router_status()
    return jsonify(ports=ports(routing.settings(), state), routes=routing.check_all(state))


@bp.post("/mode")
@allowed
def mode():
    try:
        choice = request.form.get("mode")
        if choice not in routing.MODES:
            abort(400)
        changes = {"mode": choice}
        if choice == "all":
            domain = request.form.get("site_domain", "").strip()
            if not domain:
                raise RoutingError("Enter the domain this site is on, so that it stays reachable.")
            changes["site_domain"] = routing.clean_host(domain)
        elif choice == "external":
            changes["trusted_proxies"] = " ".join(routing.clean_ranges(
                request.form.get("trusted_proxies", "")))
        routing.save(**changes)
        audit("routing.mode", choice)
        saved("Saved.")
        routing.ensure_router(force=True)
    except RoutingError as exc:
        flash(str(exc), "error")
    return redirect(url_for("routing.routes"))


@bp.post("/start")
@allowed
def start():
    routing.ensure_router(force=True)
    flash("The router is starting.", "ok")
    return redirect(url_for("routing.routes"))


@bp.route("/routes/new", methods=["GET", "POST"], defaults={"route_id": None})
@bp.route("/routes/<int:route_id>", methods=["GET", "POST"])
@allowed
def edit(route_id):
    row = (db.one("SELECT * FROM routes WHERE id=?", route_id) or abort(404)) if route_id else None
    if request.method == "POST":
        try:
            route = routing.read_route(request.form)
            if problem := routing.taken(route, route_id):
                raise RoutingError(problem)
            if row:
                db.run("UPDATE routes SET kind=?, host=?, path=?, target=?, port=?, options=? WHERE id=?",
                       route["kind"], route["host"], route["path"], route["target"], route["port"],
                       json.dumps(route["options"]), route_id)
            else:
                routing.add(route)
            audit("route.update" if row else "route.create", f"{route['host']}{route['path']} -> "
                                                             f"{route['target']}")
            saved("Route saved.")
            return redirect(url_for("routing.routes"))
        except RoutingError as exc:
            flash(str(exc), "error")
    f = request.form if request.method == "POST" else _as_form(row)
    s = routing.settings()
    return render_template("routing/edit.html", route=row, f=f, s=s, size_label=size_label,
                           upload_options=UPLOADS, timeout_options=TIMEOUTS)


def _as_form(row) -> dict:
    if not row:
        kind = request.args.get("kind")
        return {"kind": kind if kind in routing.KINDS else "http", "tls": "auto", "keep_path": "1"}
    o = json.loads(row["options"])
    lines = lambda key: "\n".join(f"{n}: {v}" for n, v in o.get(key, []))
    return {**{k: row[k] for k in ("kind", "host", "path", "target", "port")},
            "everything": row["host"] == "*", **o, "backups": "\n".join(o.get("backups", [])),
            "request_headers": lines("request_headers"), "response_headers": lines("response_headers")}


@bp.post("/routes/<int:route_id>/<any(toggle, delete):action>")
@allowed
def route_action(route_id, action):
    row = db.one("SELECT * FROM routes WHERE id=?", route_id) or abort(404)
    if action == "toggle":
        db.run("UPDATE routes SET enabled=1-enabled WHERE id=?", route_id)
    else:
        db.run("DELETE FROM routes WHERE id=?", route_id)
    audit(f"route.{action}", f"{row['host']}{row['path']} -> {row['target']}")
    saved("Route deleted." if action == "delete" else f"Route turned {'off' if row['enabled'] else 'on'}.")
    return redirect(url_for("routing.routes"))


@bp.route("/addresses", methods=["GET", "POST"])
@allowed
def addresses():
    s = routing.settings()
    form = None
    if request.method == "POST":
        form = request.form
        try:
            reserved = {r.rule.split("/")[1] for r in current_app.url_map.iter_rules()} - {"<path:path>"}
            changes = {"join_pattern": routing.clean_join_pattern(form.get("join_pattern", "")),
                       "page_pattern": routing.clean_page_pattern(form.get("page_pattern", ""), reserved),
                       "own_names": bool(form.get("own_names")),
                       "reserved_names": " ".join(form.get("reserved_names", "").split())[:4000],
                       "tcpshield": bool(form.get("tcpshield")),
                       "java_direct": bool(form.get("java_direct"))}
            changes["java_public_port"] = routing.whole(form.get("java_public_port"), 1, 65535,
                                                        "The outside port") if changes["tcpshield"] else 25565
            routing.save(**changes)
            if form.get("again"):
                routing.assign(again=True)
            audit("routing.addresses", ", ".join(filter(None, (changes["join_pattern"], changes["page_pattern"],
                                                      changes["tcpshield"] and "TCPShield"))) or "off")
            saved("Saved.")
            return redirect(url_for("routing.addresses"))
        except RoutingError as exc:
            flash(str(exc), "error")
    checked = None
    if s["join_pattern"] and s["mode"] != "external":
        record = routing.dns_name(s["join_pattern"])
        checked = {"record": record, "state": routing.dns(record), "ip": routing.public_ip()}
        if s["tcpshield"] and checked["state"] == "tcpshield":
            checked["state"] = {True: "here", False: "wrong"}.get(routing.shield_reaches_us(record), "silent")
        elif s["tcpshield"] and checked["state"] == "here":
            checked["state"] = "bypass"
    rows = [{**dict(r), "hosts": names.every(r)} for r in db.all(
        "SELECT s.id, s.name, s.join_host, s.hosts, s.web_page, h.name hoster FROM servers s JOIN "
        "hosters h ON h.id=s.hoster_id WHERE s.join_host!='' OR s.web_page!='' OR s.hosts!='' ORDER BY s.name COLLATE NOCASE")]
    domain = s["site_domain"] or re.sub(r":\d+$", "", request.host)
    return render_template("routing/addresses.html", tab="addresses", s=s, f=form or s, rows=rows,
                           checked=checked, TOKENS=routing.TOKENS, lan_ip=routing.lan_ip(),
                           domain="example.com" if re.fullmatch(r"[\d.]+|localhost", domain) else domain)


@bp.route("/settings", methods=["GET", "POST"])
@allowed
def settings():
    if request.method == "POST":
        f = request.form
        try:
            port = lambda key, label: routing.whole(f.get(key), 1, 65535, label)
            changes = {
                "max_upload_mb": routing.whole(f.get("max_upload_mb"), 0, 10_000_000, "The upload limit"),
                "timeout": routing.whole(f.get("timeout"), 1, 86400, "The time limit"),
                "blocked": "\n".join(routing.clean_ranges(f.get("blocked", ""))),
                "http_port": port("http_port", "The http port"),
                "https_port": port("https_port", "The https port"),
                "java_port": port("java_port", "The Minecraft port"),
                "email": f.get("email", "").strip()[:200],
                **{k: bool(f.get(k)) for k in ("redirect_https", "compress", "http3", "hsts",
                                               "cloudflare", "access_log")}}
            if len({changes[k] for k in ("http_port", "https_port", "java_port")}) < 3:
                raise RoutingError("Each port can only be used once.")
            if changes["email"] and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", changes["email"]):
                raise RoutingError("That email address doesn't look right.")
            routing.save(**changes)
            audit("routing.settings")
            saved("Saved.")
            return redirect(url_for("routing.settings"))
        except RoutingError as exc:
            flash(str(exc), "error")
    s = {**routing.settings(), **(request.form.to_dict() if request.method == "POST" else {})}
    s["max_upload_mb"], s["timeout"] = (int(s[k]) if str(s[k]).isdigit() else routing.DEFAULTS[k]
                                        for k in ("max_upload_mb", "timeout"))
    certs = [{**dict(c), "names": json.loads(c["names"])} for c in db.all("SELECT * FROM certificates")]
    return render_template(
        "routing/settings.html", tab="settings", s=s, certs=certs,
        uploads=options(UPLOADS, s["max_upload_mb"], size_label),
        timeouts=options(TIMEOUTS, s["timeout"], lambda t: f"{t} seconds"))


@bp.post("/certificates/new")
@allowed
def certificate_new():
    try:
        names = routing.add_certificate(request.form.get("cert", ""), request.form.get("key", ""))
        audit("certificate.create", ", ".join(names)[:300])
        saved("Certificate added. It is used for every domain it covers.")
    except RoutingError as exc:
        flash(str(exc), "error")
    return redirect(url_for("routing.settings"))


@bp.get("/certificates/<int:cid>/export")
@allowed
def certificate_export(cid):
    """Certificate and key, named the way an exported nginx.conf expects them."""
    certs = routing.certificates()
    cert = next((c for c in certs if Path(c["cert"]).stem == str(cid)), None) or abort(404)
    label, out = routing.certificate_files(certs)[cert["cert"]], io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        for path, ext in ((cert["cert"], "pem"), (cert["key"], "key")):
            info = zipfile.ZipInfo(f"{label}.{ext}")
            info.external_attr = 0o600 << 16
            zf.writestr(info, Path(path).read_bytes())
    audit("certificate.export", ", ".join(cert["names"])[:300])
    out.seek(0)
    resp = send_file(out, mimetype="application/zip", as_attachment=True, download_name=f"{label}.zip")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.post("/certificates/<int:cid>/delete")
@allowed
def certificate_delete(cid):
    routing.remove_certificate(cid)
    audit("certificate.delete", f"#{cid}")
    saved("Certificate removed.")
    return redirect(url_for("routing.settings"))


# --------------------------------------------------- nginx, there and back

@bp.get("/export")
@allowed
def nginx_conf():
    made = nginx_export.current()
    if not request.args.get("download"):
        return render_template("routing/export.html", tab="routes", made=made)
    audit("routing.export", f"{len(made.routes)} routes")
    return Response(made.text, mimetype="text/plain", headers={
        "Content-Disposition": "attachment; filename=nginx.conf", "Cache-Control": "no-store"})


@bp.route("/import", methods=["GET", "POST"])
@allowed
def nginx():
    text = request.form.get("text", "")[:2_000_000]
    found, error = None, None
    if request.method == "POST" or request.args.get("here"):
        try:
            found = nginx_import.Reader(text)
        except nginx_import.ImportProblem as exc:
            error = str(exc)
        except RecursionError:
            error = "This configuration is nested too deeply to read."
    if found is None:
        if error:
            flash(error, "error")
        return render_template("routing/import.html", tab="routes", found=None, text=text)

    rows = []
    for r in found.routes:
        try:
            r = {**r, "host": routing.clean_host(r["host"], wildcard=True),
                 "target": routing.clean_target(r["target"], r["kind"])}
        except RoutingError:
            found.notes.append(f"{r['host']}{r['path']} -> {r['target']} can't be used as it is.")
            continue
        own = r["target"].rsplit(":", 1)[-1] == str(site_cfg.port()) and routing._is_here(
            r["target"].split("://")[1].split(":")[0])
        rows.append({**r, "key": f"{r['host']} {r['path']}", "own": own and not r["path"],
                     "taken": routing.taken(r)})
    if not request.form.get("apply"):
        up = list(routing._pool.map(
            lambda r: r["kind"] == "redirect" or routing.answers("http", r["target"]), rows))
        for r, ok in zip(rows, up):
            r["up"] = ok
        return render_template("routing/import.html", tab="routes", found=found, rows=rows, text=text,
                               size_label=size_label)

    picked, added = set(request.form.getlist("pick")), 0
    if request.form.get("upload") and found.upload is not None:
        routing.save(max_upload_mb=found.upload)
    have = {c["names"] for c in db.all("SELECT names FROM certificates")}
    for cert, key in found.certs:
        try:
            with open(cert) as c, open(key) as k:
                pair = c.read(), k.read()
            names = routing.add_certificate(*pair)
            if json.dumps(names) in have:      # imported before
                routing.remove_certificate(db.one("SELECT MAX(id) id FROM certificates")["id"])
        except (OSError, RoutingError):
            continue        # those domains get another certificate instead
    for r in rows:
        if r["key"] not in picked or r["taken"]:
            continue
        if r["own"]:
            if not routing.settings()["site_domain"]:
                routing.save(site_domain=r["host"])
            continue
        routing.add(r)
        added += 1
    audit("routing.import", f"{added} routes")
    saved(f"{added} {'route was' if added == 1 else 'routes were'} added.")
    return redirect(url_for("routing.routes"))
