#!/usr/bin/env python3
"""mchoster site.

Two modes: *public*, where people register and order plans, and *homelab*,
where only admin accounts can sign in. Every server action is relayed to a
hoster agent; the site never touches a server's files or process itself.
"""
import ipaddress
import json
import re
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote

from flask import (Flask, Response, abort, flash, g, jsonify, redirect, render_template, request,
                   send_file, session, url_for)
from flask.sessions import SecureCookieSessionInterface
from werkzeug.exceptions import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parent))
import auth
import backups
import captcha
import billing
import broken
import config as site_cfg
import copies
import datapacks
import db
import fleet
import groups
import holds
import imports
import kinds
import hosters as hoster_api
import limits
import modpacks
import mods
import names
import packs
import pages
import properties
import plugins
import provisioning
import routing
import subscriptions
import routing_views
import sizes
import theme
import updates
import webhooks
from auth import has_perm, login_required, needs
from backups import BackupError
from copies import CopyError
from groups import GroupError
from hosters import HosterError, Remote
from imports import ImportProblem
from limits import LimitError
from modpacks import PackError
from provisioning import ProvisionError
from routing import RoutingError
from updater import UpdateError
from webhooks import WebhookError

app = Flask(__name__)
app.config.update(
    SECRET_KEY=site_cfg.secret_key(),
    SESSION_COOKIE_NAME="mchoster",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    MAX_CONTENT_LENGTH=1 << 30,
)


class Sessions(SecureCookieSessionInterface):
    def get_cookie_secure(self, app):
        return request.is_secure


class RealVisitor:
    """Behind a proxy we trust, use the visitor's address and scheme, not the
    proxy's. Anyone else sending these headers is ignored."""

    def __init__(self, inner):
        self.inner = inner

    def __call__(self, environ, start_response):
        if self.trusted(environ.get("REMOTE_ADDR", "")):
            passed = environ.get("HTTP_X_REAL_IP") \
                or environ.get("HTTP_X_FORWARDED_FOR", "").split(",")[-1].strip()
            secure = environ.get("HTTP_X_FORWARDED_PROTO") == "https"
            try:
                ip = ipaddress.ip_address(passed)
                # A plain nginx reports Cloudflare as the visitor; Cloudflare knows better.
                if any(ip in net for net in routing.CLOUDFLARE):
                    secure = secure or '"https"' in environ.get("HTTP_CF_VISITOR", "")
                    ip = ipaddress.ip_address(environ.get("HTTP_CF_CONNECTING_IP", passed))
                environ["REMOTE_ADDR"] = str(ip)
            except ValueError:
                pass
            if secure:
                environ["wsgi.url_scheme"] = "https"
        return self.inner(environ, start_response)

    @staticmethod
    def trusted(peer) -> bool:
        try:
            ip = ipaddress.ip_address(peer)
            return ip.is_loopback or any(ip in ipaddress.ip_network(n) for n in
                                         routing.settings()["trusted_proxies"].split())
        except ValueError:
            return False


app.session_interface = Sessions()
app.wsgi_app = RealVisitor(app.wsgi_app)
app.register_blueprint(routing_views.bp)
app.jinja_env.trim_blocks = app.jinja_env.lstrip_blocks = True
db.init_schema()

STATIC_VERSION = str(int(max(p.stat().st_mtime for p in Path(app.static_folder).iterdir())))
ORDER_LOCK = threading.Lock()

ORDER_STATUS = {   # status: (label, tone)
    "pending_payment": ("Awaiting payment", "busy"), "paid": ("Paid, not placed yet", "bad"),
    "provisioning": ("Creating server", "busy"), "active": ("Active", "ok"),
    "failed": ("Failed", "bad"), "cancelled": ("Cancelled", "off"), "reserved": ("Room kept", "busy"), "ended": ("Server deleted", "off")}
HOSTER_STATUS = {
    "live": ("Live", "Customers and admins can create servers here"),
    "beta": ("Beta", "Only admins and users you give access can create servers here"),
    "offline": ("Offline", "Nobody can create servers here")}

STARTUP = {      # when a hoster's machine is turned on
    "off": ("Nothing", ""),
    "running": ("Servers that were running", "Servers that were running start again after a reboot"),
    "all": ("Every server", "Every server starts after a reboot")}

LOOK_FIELDS = dict(colours=theme.COLOURS, looks=theme.LOOKS, accents=theme.ACCENTS, colour=theme.default, FUNNY=theme.FUNNY)

# ----------------------------------------------------------------- plumbing

@app.before_request
def _csrf():
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.endpoint != "stripe_webhook":
        auth.check_csrf()


# What an account needs for each page and request about servers, see config.ACTIONS. A test
# makes sure that nothing about a server is missing here.
NEEDS = {name: tuple(actions.split()) for actions, names in {
    "files": "server_files api_files api_file api_file_piece api_folder api_folder_zip folder_zip api_file_move api_unzip",
    "mods": "server_mods api_mods api_mod_search api_mod_source api_mod_install api_pack api_modpack api_players_pack players_pack api_server_pack server_pack server_plugins "
            "api_plugins api_plugin_search api_plugin_install "
            "server_datapacks api_datapacks api_datapack_search api_datapack_install api_datapack_upload api_datapack_textures",
    "settings": "api_software server_address server_rename server_page_settings server_properties server_managed_files",
    "backups": "server_backups api_backups api_backup api_restore api_export server_backup_settings",
    "resources": "server_size server_unlink",
    "resources create": "server_duplicate",
    "backups create": "api_backup_server",
    "power": "api_server_action server_sleep api_fix_answer api_fix_mode",
    "console": "api_console",
    "delete": "server_delete",
    "share": "server_share server_owner",
    "create": "server_new order_new order_server api_import_new api_import",
}.items() for name in names.split()}
LOOKING = {"api_console", "order_new", "order_server"}           # fine as long as nothing is sent
# The settings page leaves out what isn't allowed. Players' games download textures, without an account.
FOR_ALL = {"server_console", "server_settings", "api_server", "textures"}
MOD_FILE = re.compile(r"(mods|plugins)(-disabled)?/[^/\\\0]+\.jar|([^/\\\0]+/)?datapacks(-disabled)?/[^/\\\0]+\.zip", re.I)
CAN = {"start": "power", "stop": "power", "kill": "power", "restart": "power", "retry": "power", "eula": "power", "fix": "power",
       "command": "console", "duplicate": "resources", "unlink": "resources", "backup": "backups"}


@app.before_request
def _allowed():
    needed = NEEDS.get(request.endpoint, ())
    if not needed or request.method == "GET" and request.endpoint in LOOKING or not (user := auth.current_user()):
        return
    if request.endpoint in ("api_file", "api_file_piece") and MOD_FILE.fullmatch(request.args.get("path", "")) and auth.can("mods", user):
        return
    if auth.denied(user) & set(needed):
        abort(403)


# Orders and payments are somebody's own business, so not even an admin who uses the site as
# them touches those: neither what they buy nor, as another admin, what others bought.
ORDERING = {"order_new", "order_server", "order_action", "admin_order_action"}
NOT_AS_THEM = "You are using the site as {}, so orders and payments are locked."


def ordered(server_id) -> bool:
    return bool(db.one("SELECT 1 FROM orders WHERE server_id=?", server_id))


@app.before_request
def _not_as_them():
    if request.method == "POST" and request.endpoint in ORDERING and auth.current_user() and g.real:
        flash(NOT_AS_THEM.format(auth.current_user()["username"]) + " Nothing was changed.", "error")
        return redirect(url_for("servers"))


@app.after_request
def _headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault("Content-Security-Policy", (
        "default-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: https://cdn.modrinth.com https://media.forgecdn.net; "
        "form-action 'self' https://checkout.stripe.com https://billing.stripe.com https://invoice.stripe.com; base-uri 'none'; frame-ancestors 'none'"))
    if request.endpoint != "static":
        resp.headers.setdefault("Cache-Control", "no-store")
    return resp


def may_update_all(user) -> bool:
    """Updating touches every machine, so it isn't for admins with limits."""
    return bool(user) and has_perm("manage_settings", user) and limits.of(user) is None


@app.context_processor
def _globals():
    user = auth.current_user()
    may_update = may_update_all(user)
    return dict(update=updates.latest() if may_update and updates.pending() else None,
                may_update=may_update, version=updates.VERSION, user=user, perms=auth.perms(user), is_admin=auth.is_admin(user),
                limited=auth.is_admin(user) and limits.of(user) is not None, limits_of=limits.of,
                may=lambda action: bool(user) and auth.can(action, user), may_create=bool(user) and limits.may_create(user),
                real=user and g.real, group=user and groups.of(user),
                KINDS=kinds.KINDS, kind_words=lambda plan: kinds.words(kinds.of_plan(plan)),
                homelab=site_cfg.homelab(), registration=site_cfg.registration_open(),
                csrf=auth.csrf_token, v=STATIC_VERSION, type_label=provisioning.type_label,
                ORDER_STATUS=ORDER_STATUS, HOSTER_STATUS=HOSTER_STATUS, WITHOUT_MODS=fleet.WITHOUT_MODS, WITH_PLUGINS=fleet.PLUGINS,
                advertise=backups.advertise, monthly=site_cfg.monthly(), theme_version=theme.version(user), effects=theme.effects(user),
                STARTUP=STARTUP, naming_rule=names.shown, NAMING=names.CHOICES if routing.settings()["mode"] != "external" else None,
                NAMING_USUAL=routing.settings()["join_pattern"])


@app.template_filter("threads")
def _threads(n):
    return f"{n} thread" if n == 1 else f"{n} threads"


@app.template_filter("money")
def _money(cents):
    return "Free" if not cents else f"${cents / 100:,.2f}"


@app.template_filter("utc")
def _utc(at):
    """A moment in seconds, the way the database writes them."""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(at))


@app.template_filter("from_json")
def _from_json(value):
    return json.loads(value or "[]")


@app.template_filter("kind_label")
def _kind_label(key):
    return kinds.KINDS.get(key, key)


@app.template_filter("perm_label")
def _perm_label(key):
    return site_cfg.PERMISSIONS.get(key, (key,))[0]


def wants_json() -> bool:
    return request.path.startswith("/api/")


@app.errorhandler(HTTPException)
def _http_error(exc):
    text = {403: "Your account doesn't have access to this.",
            404: "There's nothing at this address.",
            413: "That file is too large (1 GiB at most)."}.get(exc.code, exc.description)
    if wants_json():
        return jsonify(error=text), exc.code
    return render_template("error.html", code=exc.code, text=text), exc.code


@app.errorhandler(HosterError)
def _hoster_error(exc):
    if wants_json():
        # 401 would tell the browser its own login expired.
        code = exc.status if exc.status in (400, 403, 404, 409, 413) else 502
        return jsonify(error=str(exc)), code
    flash(str(exc), "error")
    return redirect(url_for("servers"))


@app.errorhandler(PackError)
def _pack_error(exc):
    return jsonify(error=str(exc)), 502


@app.errorhandler(ImportProblem)
def _import_error(exc):
    return jsonify(error=str(exc)), 409


@app.errorhandler(BackupError)
def _backup_error(exc):
    return jsonify(error=str(exc)), 409


@app.get("/theme.css")
def theme_css():
    user = auth.current_user()
    resp = Response(theme.css(theme.current(user)), mimetype="text/css")
    if request.args.get("v") == theme.version(user):      # the address changes with the colours, whoever's they are
        resp.headers["Cache-Control"] = "public, max-age=31536000"
    return resp


def actor() -> str:
    return auth.named(auth.current_user()["username"])


def form_int(name, low, high, label=None) -> int:
    try:
        n = int(request.form.get(name, ""))
    except ValueError:
        n = low - 1
    if not low <= n <= high:
        raise ProvisionError(f"{label or name} must be a whole number from {low} to {high}.")
    return n


def form_name(default="") -> str:
    name = " ".join(request.form.get("name", "").split()) or default
    if not name or len(name) > 60:
        raise ProvisionError("Enter a name of up to 60 characters.")
    return name


def new_account(role="user", perms=(), limited="", denied=(), group_id=0) -> bool:
    """Create an account from the posted form. Flashes and returns None on error."""
    username, password = request.form.get("username", "").strip(), request.form.get("password", "")
    if not auth.USERNAME.fullmatch(username):
        flash("Usernames are 3-32 letters, digits, dots, dashes or underscores.", "error")
    elif len(password) < 8:
        flash("Passwords need at least 8 characters.", "error")
    elif db.one("SELECT 1 FROM users WHERE username=?", username):
        flash("That username is taken.", "error")
    else:
        uid = db.run("INSERT INTO users (username, email, password_hash, role, perms, limits, denied, group_id) "
                     "VALUES (?,?,?,?,?,?,?,?)", username, request.form.get("email", "").strip()[:200],
                     auth.hash_password(password), role, json.dumps(list(perms)), limited,
                     json.dumps(list(denied)), group_id).lastrowid
        return db.one("SELECT * FROM users WHERE id=?", uid)
    return None


# ------------------------------------------------------------------ account

@app.get("/")
def index():
    if auth.current_user():
        return redirect(url_for("servers"))
    if site_cfg.homelab():
        return redirect(url_for("login"))
    return render_template("index.html", plans=visible_plans())


@app.route("/login", methods=["GET", "POST"])
def login():
    if auth.current_user():
        return redirect(url_for("servers"))
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        key = (request.remote_addr, username.lower())
        if auth.login_throttle.blocked(key):
            flash("Too many failed attempts. Wait ten minutes and try again.", "error")
            return render_template("login.html"), 429
        user = auth.authenticate(username, request.form.get("password", ""))
        if user and auth.may_sign_in(user):
            auth.login_throttle.clear(key)
            auth.login(user)
            target = request.args.get("next", "")
            # Only same-site paths: "//host" and "/\host" lead elsewhere.
            safe = re.match(r"/(?![/\\])", target)
            return redirect(target if safe else url_for("servers"))
        auth.login_throttle.hit(key)
        flash("Only admins can sign in to this site." if user and not user["disabled"]
              else "That username and password don't match an active account.", "error")
    return render_template("login.html")


@app.route("/register", methods=["GET", "POST"])
def register():
    if not site_cfg.registration_open():
        flash("Registration is closed on this site.", "error")
        return redirect(url_for("login"))
    if request.method == "POST":
        if auth.register_throttle.blocked(request.remote_addr):
            flash("Too many new accounts from your network. Try again later.", "error")
        elif site_cfg.captcha() and not captcha_passed():
            pass
        elif user := new_account():
            auth.register_throttle.hit(request.remote_addr)
            auth.login(user)
            db.audit(user["username"], "user.register")
            webhooks.emit("user.registered", text=f"{user['username']} made an account.")
            return redirect(url_for("plans"))
    return render_template("register.html", captcha=captcha.new() if site_cfg.captcha() else None)


def captcha_passed() -> bool:
    """Checked before anything else, so that a bot never gets to the database."""
    if auth.captcha_throttle.blocked(request.remote_addr):
        flash("Too many wrong answers. Wait ten minutes and try again.", "error")
    elif captcha.check(request.form.get("captcha_code", ""), request.form.get("captcha", "")):
        return True
    else:
        auth.captcha_throttle.hit(request.remote_addr)
        flash("Those weren't the letters in the picture. Try the new one.", "error")
    return False


@app.get("/api/captcha")
def api_captcha():
    if not (site_cfg.registration_open() and site_cfg.captcha()):
        abort(404)
    return jsonify(captcha.new())


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


@app.route("/account", methods=["GET", "POST"])
@login_required
def account():
    if request.method == "POST":
        if g.real:
            abort(403, f"Go back to {g.real['username']} first. You can set a new password for others under Users.")
        user, new = auth.current_user(), request.form.get("new", "")
        if not auth.check_password(request.form.get("current", ""), user["password_hash"]):
            flash("The current password is not correct.", "error")
        elif len(new) < 8:
            flash("Passwords need at least 8 characters.", "error")
        elif new != request.form.get("again", ""):
            flash("The new passwords don't match.", "error")
        else:
            db.run("UPDATE users SET password_hash=? WHERE id=?", auth.hash_password(new), user["id"])
            auth.login(db.one("SELECT * FROM users WHERE id=?", user["id"]))
            db.audit(user["username"], "user.password")
            flash("Password changed. Other devices have been signed out.", "ok")
            return redirect(url_for("account"))
    mine = auth.current_user()
    return render_template("account.html", theme=theme.current(mine), funny=theme.funny(mine), own_look=theme.own(mine),
                           site_effects=theme.effects(), **LOOK_FIELDS)


@app.post("/account/look")
@login_required
def account_look():
    try:
        db.run("UPDATE users SET look=? WHERE id=?", theme.read_own(request.form), auth.current_user()["id"])
        flash("Saved.", "ok")
    except theme.ThemeError as exc:
        flash(f"Not saved. {exc}", "error")
    return redirect(url_for("account"))


@app.post("/admin/users/<int:user_id>/become")
@login_required
def become(user_id):
    """Use the site exactly like somebody else does, to see what is wrong for them."""
    other, real = db.one("SELECT * FROM users WHERE id=?", user_id) or abort(404), auth.real_user()
    if not auth.holds_all(auth.current_user()) or not auth.may_become(real, other):
        abort(403)
    session["as"] = user_id
    db.audit(real["username"], "user.become", other["username"])
    return redirect(url_for("servers"))


@app.post("/become-self")
@login_required
def become_self():
    if g.real:
        session.pop("as", None)
        db.audit(g.real["username"], "user.become", "themselves again")
        return redirect(url_for("admin_users"))
    return redirect(url_for("servers"))


@app.get("/group")
@login_required
def group():
    """For the members of a group: who is in it, and what they use together."""
    mine = groups.of(auth.current_user()) or abort(404)
    given = json.loads(mine["limits"])
    return render_template(
        "group.html", mine=mine, given=given, total=limits.used(group_id=mine["id"]),
        hosters=[(h, given["hosters"][str(h["id"])], limits.used(h["id"], group_id=mine["id"])) for h in usable_hosters()],
        members=[(m, limits.used(user_id=m["id"])) for m in groups.members(mine["id"])] if mine["sharing"] else [],
        shared=[s for s in visible_servers() if s["owner_group"] == mine["id"] and (s["shared"] or groups.shared_with(s["id"]))] if mine["sharing"] else [])


# ----------------------------------------------------------------- webhooks

def _webhook(hook_id):
    """One this person may change: their own, or any for an admin who controls every server."""
    me = auth.current_user()
    hook = db.one("SELECT * FROM webhooks WHERE id=?", hook_id)
    if not hook or hook["user_id"] != me["id"] and not limits.sees_all(me):
        abort(404)
    return hook


@app.get("/webhooks")
@login_required
def webhooks_page():
    me = auth.current_user()
    every = limits.sees_all(me)
    rows = db.all("SELECT w.*, u.username owner FROM webhooks w JOIN users u ON u.id=w.user_id "
                  + ("" if every else "WHERE w.user_id=? ") + "ORDER BY w.name COLLATE NOCASE", *(() if every else (me["id"],)))
    return render_template("webhooks.html", every=every, mine=[w for w in rows if w["user_id"] == me["id"] and not w["whole"]],
                           whole=[w for w in rows if w["whole"]], others=[w for w in rows if w["user_id"] != me["id"] and not w["whole"]],
                           EVENTS=webhooks.EVENTS, HOOK_KINDS=webhooks.KINDS, USUAL=webhooks.USUAL, WORDS=webhooks.WORDS,
                           choices=[{"id": s["id"], "name": s["name"]} for s in visible_servers()])


@app.post("/webhooks/save")
@login_required
def webhook_save():
    me = auth.current_user()
    old = _webhook(request.form["id"]) if request.form.get("id") else None
    try:
        values = webhooks.read(request.form, me, limits.sees_all(me))
        allowed = {s["id"] for s in visible_servers()}
        values["servers"] = json.dumps([i for i in json.loads(values["servers"]) if i in allowed])
        if request.form.get("some") and values["servers"] == "[]":
            raise WebhookError("Choose at least one server, or all of them.")
        webhooks.save(values, me["id"], old and old["id"])
        db.audit(actor(), "webhook.update" if old else "webhook.create", f"{values['name']} ({webhooks.KINDS[values['kind']]})")
        flash("Webhook saved. Press Test to see if it arrives.", "ok")
    except WebhookError as exc:
        flash(str(exc), "error")
    return redirect(url_for("webhooks_page"))


@app.post("/webhooks/<int:hook_id>/<any(toggle, delete, test):action>")
@login_required
def webhook_action(hook_id, action):
    hook = _webhook(hook_id)
    if action == "test":
        if auth.webhook_throttle.blocked(str(auth.current_user()["id"])):
            flash("That's a lot of tests. Wait a few minutes.", "error")
            return redirect(url_for("webhooks_page"))
        auth.webhook_throttle.hit(str(auth.current_user()["id"]))
        try:
            webhooks.deliver(hook, {"event": "test", "text": "It works. This is what messages look like.", "at": int(time.time())})
            db.run("UPDATE webhooks SET at=?, error='', fails=0 WHERE id=?", time.time(), hook_id)
            flash("Sent. Look if it arrived.", "ok")
        except WebhookError as exc:
            db.run("UPDATE webhooks SET at=?, error=? WHERE id=?", time.time(), str(exc)[:300], hook_id)
            flash(f"That didn't work: {exc}.", "error")
        return redirect(url_for("webhooks_page"))
    if action == "toggle":
        db.run("UPDATE webhooks SET enabled=1-enabled, fails=0 WHERE id=?", hook_id)
    else:
        db.run("DELETE FROM webhooks WHERE id=?", hook_id)
    db.audit(actor(), f"webhook.{action}", hook["name"])
    flash({"toggle": f"{hook['name']} is {'off' if hook['enabled'] else 'on'}.", "delete": f"{hook['name']} was deleted."}[action], "ok")
    return redirect(url_for("webhooks_page"))


# ------------------------------------------------------------------ servers

SERVER_SQL = ("SELECT s.*, u.username owner, u.group_id owner_group, h.name hoster, h.host hoster_host, "
              "h.public_host FROM servers s JOIN users u ON u.id=s.user_id "
              "JOIN hosters h ON h.id=s.hoster_id ")


def decorate(row) -> dict:
    srv = dict(row)
    srv["live"] = subscriptions.overlay(row, backups.overlay(row, copies.overlay(row, fleet.describe(row))))
    if user := auth.current_user():
        taken = auth.denied(user)
        srv["live"]["can"] = {k: v and CAN[k] not in taken for k, v in srv["live"]["can"].items()}
    srv["direct"] = f"{srv['public_host'] or srv['hoster_host']}:{srv['host_port']}" \
        if srv["host_port"] else None
    srv["address"] = routing.join_address(row) if srv["direct"] else None
    if not srv["address"]:
        srv["address"], srv["direct"] = srv["direct"], None
    srv["page"] = pages.settings(row)
    return srv


def visible_servers() -> list[dict]:
    user = auth.current_user()
    return [decorate(r) for r in db.all(SERVER_SQL + "ORDER BY s.name COLLATE NOCASE, s.id")
            if limits.may_control(user, r)]


def usable_hosters(where="1") -> list:
    """Hosters the signed-in admin may use."""
    return [h for h in db.all(f"SELECT * FROM hosters WHERE {where} ORDER BY name COLLATE NOCASE")
            if limits.may_use(auth.current_user(), h["id"])]


def load_server(server_id):
    """(server, Remote) for a server this user may control, else 404."""
    row = db.one(SERVER_SQL + "WHERE s.id=?", server_id)
    if not row or not limits.may_control(auth.current_user(), row):
        abort(404)
    hoster = db.one("SELECT * FROM hosters WHERE id=?", row["hoster_id"])
    return {**decorate(row), "shares": groups.shared_with(server_id)}, Remote(hoster, row["hoster_server_id"], row["unlocked"])


@app.get("/servers")
@login_required
def servers():
    rows, me = visible_servers(), auth.current_user()
    return render_template("servers.html", servers=rows, hosters=usable_hosters(),
                           owners=limits.sees_all(me) or any(s["user_id"] != me["id"] for s in rows))


@app.get("/api/servers")
@login_required
def api_servers():
    return jsonify(servers=[s["live"] for s in visible_servers()])


@app.get("/api/servers/<int:server_id>")
@login_required
def api_server(server_id):
    return jsonify(load_server(server_id)[0]["live"])


@app.context_processor
def _payment():
    def after_deleting(srv) -> str:
        order = subscriptions.of_server(srv["id"])
        if not order:
            return ""
        if not subscriptions.paid_for(order):
            return "The monthly payments for it end. "
        return "The plan isn't renewed. Its room stays reserved until " \
               f"{subscriptions.day(order['paid_until'])}, for another server of the same size. "
    return dict(payment_note=subscriptions.note, after_deleting=after_deleting,
                kept_room=lambda: subscriptions.of_user(auth.current_user()["id"]))


@app.get("/servers/<int:server_id>")
@login_required
def server_console(server_id):
    return render_template("server/console.html", srv=load_server(server_id)[0], tab="console")


@app.get("/servers/<int:server_id>/files")
@login_required
def server_files(server_id):
    return render_template("server/files.html", srv=load_server(server_id)[0], tab="files")


@app.get("/servers/<int:server_id>/mods")
@login_required
def server_mods(server_id):
    srv = load_server(server_id)[0]
    if srv["preset"] in fleet.WITHOUT_MODS:
        abort(404)
    return render_template("server/mods.html", srv=srv, tab="mods", mod_source=mods.source_of(srv), curseforge=modpacks.curseforge_enabled())


@app.route("/api/servers/<int:server_id>/mods", methods=["GET", "POST"])
@login_required
def api_mods(server_id):
    srv, remote = load_server(server_id)
    if request.method == "GET":
        return jsonify(remote.mods())
    file, on = request.form.get("file", ""), bool(request.form.get("enabled"))
    remote.set_mod(file, on)
    db.audit(actor(), "mod.on" if on else "mod.off", f"#{server_id} {srv['name']}: {file}")
    return jsonify(ok=True)


@app.get("/api/servers/<int:server_id>/mods/search")
@login_required
def api_mod_search(server_id):
    srv, remote = modded_server(server_id)
    source = mods.chosen(request.args.get("from")) or mods.source_of(srv)
    found = mods.search(srv, source, request.args.get("q", "").strip()[:200])
    try:
        have = mods.Installed(srv, remote).has
    except (PackError, KeyError):
        have = lambda *a: False                          # the search works without
    return jsonify(found=[{**p, "have": have(source, p["id"], p["name"], p["slug"])} for p in found], source=source)


@app.post("/api/servers/<int:server_id>/mods/source")
@login_required
def api_mod_source(server_id):
    """Where this server gets its mods from, going forward."""
    srv, _ = modded_server(server_id)
    source = mods.chosen(request.form.get("from")) or abort(400)
    db.run("UPDATE servers SET mods_from=? WHERE id=?", source, server_id)
    db.audit(actor(), "mods.source", f"#{server_id} {srv['name']}: {mods.SOURCES[source]}")
    return jsonify(ok=True)


@app.post("/api/servers/<int:server_id>/mods/install")
@login_required
def api_mod_install(server_id):
    srv, remote = modded_server(server_id)
    source, project = mods.chosen(request.form.get("from")) or abort(400), request.form.get("project", "")
    if not re.fullmatch(mods.PROJECT[source], project):
        abort(400)
    if not fleet.hoster_state(remote.hoster["id"])["capacity"].get("add_mods"):
        return jsonify(error=f"{srv['hoster']} runs an older version of mchoster that can't do this. Update it first."), 409
    have, done = mods.Installed(srv, remote), []
    try:
        rows, left = mods.resolve(srv, have, source, project)
    except mods.There:
        return jsonify(installed=[], missing=[], there=True)
    for row in rows:
        got = remote.install_mod({"url": row["url"], "file": row["file"], "hashes": row["hashes"], "needed": row["project"] != project,
                                  "curseforge_key": site_cfg.get("curseforge_key") or None if source == "curseforge" else None})
        if got.get("there"):
            have.is_really(source, str(row["project"]), got.get("sha1"))
            if row["project"] == project:
                return jsonify(installed=done, missing=[], there=True)
            continue
        done.append(row["name"])
        db.audit(actor(), "mod.install", f"#{server_id} {srv['name']}: {row['name']} {row['to']}")
    return jsonify(installed=done, missing=left)


def modded_server(server_id):
    srv, remote = load_server(server_id)
    if srv["preset"] in fleet.WITHOUT_MODS:
        abort(404)
    return srv, remote


@app.route("/api/servers/<int:server_id>/pack", methods=["GET", "POST"])
@login_required
def api_pack(server_id):
    """Newer versions of the modpack and its mods. Installing one takes a person's click."""
    srv, remote = modded_server(server_id)
    blocked = "It has a live copy. Unlink that first." if copies.live_copy(server_id) else \
        "This is a copy that isn't finished or unlinked yet." if srv["copy_kind"] else None
    if request.method == "GET":
        return jsonify(**packs.overview(srv, remote), blocked=blocked, backup=srv["backups"] != 0)
    if blocked:
        return jsonify(error=blocked), 409
    if srv["live"]["job"] or srv["live"]["status"] not in ("running", "stopped", "crashed"):
        return jsonify(error="The server is busy. Try again in a moment."), 409
    key = site_cfg.get("curseforge_key") or None
    wishes = {"keep": srv["backups"], "backup": bool(request.form.get("backup")) and srv["backups"] != 0, "curseforge_key": key, "broken": broken.names()}
    upload, version = request.files.get("pack_file"), request.form.get("version", "")
    if upload and upload.filename or version:
        if srv["preset"] != "modpack":
            abort(404)
        if version:
            now = json.loads(srv["modpack"] or "{}")
            if version not in {v["id"] for v in packs.newer_packs(srv)["versions"]}:
                return jsonify(error="That version can't be used on this server."), 409
            pack = modpacks.resolve(now["source"], now["project"], version)
        else:
            pack = send_pack(remote.hoster, upload)
        remote.update_pack(modpack=pack, **wishes)
        fleet.poll(remote.hoster)
        db.audit(actor(), "pack.update", f"#{server_id} {srv['name']}: {pack['name']} {pack.get('version_name', '')}".strip())
        return jsonify(ok=True)
    changes = packs.chosen_mods(srv, remote, set(request.form.getlist("mod")))
    if not changes:
        return jsonify(error="Choose at least one mod."), 409
    remote.update_pack(mods=changes, **wishes)
    fleet.poll(remote.hoster)
    db.audit(actor(), "mods.update", f"#{server_id} {srv['name']}: " + ", ".join(f"{c['name']} {c['to']}" for c in changes)[:2000])
    return jsonify(ok=True)


@app.route("/api/servers/<int:server_id>/modpack", methods=["GET", "POST"])
@login_required
def api_modpack(server_id):
    """Which modpack a server runs. POST moves it to another version or another pack, or with
    `is` only notes which one it is."""
    srv, remote = modded_server(server_id)
    f = request.form
    problem = "It has a live copy. Unlink that first." if copies.live_copy(server_id) else \
        "This is a copy that isn't finished or unlinked yet." if srv["copy_kind"] else \
        f"{srv['hoster']} runs an older version of mchoster that can't do this. Update it first." \
        if not fleet.hoster_state(remote.hoster["id"])["capacity"].get("switch") else None
    if request.method == "GET":
        return jsonify(**(packs.standing(srv, remote) if not problem else {"now": packs.runs(srv) or None, "guess": None, "versions": []}),
                       blocked=problem, backup=srv["backups"] != 0)
    if problem:
        return jsonify(error=problem), 409
    if srv["live"]["job"] or srv["live"]["status"] not in ("running", "stopped", "crashed"):
        return jsonify(error="The server is busy, or hasn't been started yet. Try again in a moment."), 409
    source, upload, hint = f.get("pack_source", ""), request.files.get("pack_file"), {}
    if source == "upload":
        if not upload or not upload.filename:
            return jsonify(error="Choose the pack's file."), 409
        try:
            pack = uploaded_pack(remote.hoster, upload)
        except ProvisionError as exc:
            return jsonify(error=str(exc)), 409
        hint, pack = {"version": pack["version"], "loader": pack["loader"]}, pack["modpack"]
    elif source in ("modrinth", "curseforge"):
        try:
            version = next(v for v in modpacks.versions(source, f.get("pack_project", ""), every=True) if v["id"] == f.get("pack_version"))
        except (StopIteration, ValueError):
            return jsonify(error="Pick a modpack and a version."), 409
        pack = modpacks.resolve(source, f["pack_project"], version["id"])
        if f.get("is"):
            if not packs.fits(srv, version):
                return jsonify(error=f"That version is for Minecraft {version['mc']} ({version['loader'] or 'unknown loader'}), so it can't be "
                                     "what this server runs."), 409
            remote.pack_is(pack)
            fleet.poll(remote.hoster)
            db.audit(actor(), "pack.is", f"#{server_id} {srv['name']}: {pack['name']} {pack['version_name']}")
            return jsonify(ok=True)
        # Only for packs that don't say it themselves.
        hint = {"version": version["games"][0] if len(version["games"]) == 1 else "",
                "loader": version["loaders"][0] if len(version["loaders"]) == 1 else ""}
    else:
        return jsonify(error="Pick a modpack and a version."), 409
    if f.get("world") not in ("keep", "new"):
        return jsonify(error="Choose what happens to the world."), 409
    remote.update_pack(modpack=pack, switch={"world": f["world"], **hint}, keep=srv["backups"],
                       backup=bool(f.get("backup")) and srv["backups"] != 0, curseforge_key=site_cfg.get("curseforge_key") or None,
                       broken=broken.names())
    db.run("UPDATE servers SET mods_from='' WHERE id=?", server_id)       # the new pack says it
    fleet.poll(remote.hoster)
    db.audit(actor(), "pack.switch", f"#{server_id} {srv['name']}: {pack['name']} {pack.get('version_name', '')}".strip() + f", {f['world']} world")
    return jsonify(ok=True)


@app.get("/api/servers/<int:server_id>/players-pack")
@login_required
def api_players_pack(server_id):
    return jsonify(packs.players(*modded_server(server_id), request.args.get("kind")))


@app.get("/servers/<int:server_id>/players-pack")
@login_required
def players_pack(server_id):
    return send_players_pack(*modded_server(server_id))


def send_players_pack(srv, remote):
    state = packs.players(srv, remote, request.args.get("kind"))
    if state["state"] != "ready":
        raise HosterError("the pack isn't ready yet, try again in a moment", 409)
    return relay(remote.open_players_pack(state["sign"], state["kind"]), packs.file_name(srv, state["kind"]))


@app.route("/api/servers/<int:server_id>/server-pack", methods=["GET", "POST"])
@login_required
def api_server_pack(server_id):
    """The mods and settings as a pack that can be uploaded to another server."""
    srv, remote = modded_server(server_id)
    try:
        state = remote.server_pack(start=request.method == "POST")
    except HosterError as exc:
        if exc.status == 404:
            raise HosterError(f"{srv['hoster']} runs an older version of mchoster that can't do this. Update it first.", 409) from exc
        raise
    if request.method == "POST":
        fleet.poll(remote.hoster)
        db.audit(actor(), "pack.export", f"#{server_id} {srv['name']}")
        return jsonify(state="working")
    if state["state"] == "none":
        fleet.poll(remote.hoster)
        return jsonify(state="error", error=load_server(server_id)[0]["live"]["error"])
    return jsonify(state)


@app.get("/servers/<int:server_id>/server-pack")
@login_required
def server_pack(server_id):
    srv, remote = modded_server(server_id)
    return relay(remote.open_server_pack(), f"{file_name(srv)}-server.mrpack")


def paper_server(server_id):
    srv, remote = load_server(server_id)
    if srv["preset"] not in fleet.PLUGINS:
        abort(404)
    return srv, remote


@app.get("/servers/<int:server_id>/plugins")
@login_required
def server_plugins(server_id):
    return render_template("server/plugins.html", srv=paper_server(server_id)[0], tab="plugins")


@app.route("/api/servers/<int:server_id>/plugins", methods=["GET", "POST"])
@login_required
def api_plugins(server_id):
    srv, remote = paper_server(server_id)
    if request.method == "GET":
        return jsonify(plugins=plugins.annotate(remote.plugins(), srv["version"], srv["preset"]))
    file, what = request.form.get("file", ""), request.form.get("do")
    if what not in ("on", "off", "remove"):
        abort(400)
    remote.change_plugin(file=file, **({"remove": True} if what == "remove" else {"enabled": what == "on"}))
    db.audit(actor(), f"plugin.{what}", f"#{server_id} {srv['name']}: {file}")
    return jsonify(ok=True)


@app.get("/api/servers/<int:server_id>/plugins/search")
@login_required
def api_plugin_search(server_id):
    srv, _ = paper_server(server_id)
    return jsonify(found=plugins.search(request.args.get("q", "").strip()[:200], srv["version"],
                                        bool(request.args.get("all")), srv["preset"]))


@app.post("/api/servers/<int:server_id>/plugins/install")
@login_required
def api_plugin_install(server_id):
    """Also updates: a file of the same plugin is replaced."""
    srv, remote = paper_server(server_id)
    project = request.form.get("project", "")
    if not re.fullmatch(r"[A-Za-z0-9]{4,20}", project):
        abort(400)
    have = {}
    for p in plugins.annotate(remote.plugins(), srv["version"], srv["preset"]):
        if p["project"]:
            have.setdefault(p["project"], []).append(p["file"])
    wanted = plugins.resolve(project, srv["version"], set(have), srv["preset"])
    for w in wanted:
        remote.install_plugin({"url": w["url"], "file": w["file"], "hashes": w["hashes"],
                               "replaces": have.get(w["project"], [])})
        db.audit(actor(), "plugin.install", f"#{server_id} {srv['name']}: {w['name']} {w['version']}")
    return jsonify(installed=[{k: w[k] for k in ("name", "version", "fits")} for w in wanted])


def java_server(server_id):
    srv, remote = load_server(server_id)
    if srv["preset"] == "bedrock":
        abort(404)
    return srv, remote


@app.get("/servers/<int:server_id>/datapacks")
@login_required
def server_datapacks(server_id):
    return render_template("server/datapacks.html", srv=java_server(server_id)[0], tab="datapacks")


def datapacks_of(srv, remote) -> list[dict]:
    if not fleet.hoster_state(remote.hoster["id"])["capacity"].get("datapacks"):
        raise HosterError(f"{srv['hoster']} runs an older version of mchoster that can't do this. Update it first.", 409)
    return datapacks.annotate(remote.datapacks(), srv["version"])


class Textures:
    """Which data pack's textures players are offered, before and after a change to the packs."""

    def __init__(self, srv, remote):
        self.srv, self.remote, self.rows = srv, remote, datapacks_of(srv, remote)
        self.now = self._setting()
        self.sent = datapacks.sent(self.rows, srv["id"], self.now)

    def _setting(self) -> str:
        return self.remote.properties().get("resource-pack") or ""

    def set(self, row):
        """Offer this pack's textures, or none. Returns the address."""
        t = row and row["textures"]
        url = datapacks.address(t, self.srv["id"], request.host_url) if t else ""
        self.remote.set_properties({"resource-pack": url, "resource-pack-sha1": t["sha1"] if t else ""})
        return url

    def after(self, project=None, file=None) -> dict:
        """The packs have changed. Players keep getting the textures that belong to them; a new
        pack's are offered if nothing else is."""
        rows = [r for r in datapacks_of(self.srv, self.remote) if r["enabled"]]
        new = next((r for r in rows if r["textures"] and (project and r["project"] == project or r["file"] == file)), None)
        if self.sent:
            row = next((r for r in rows if r["textures"] and (r["file"] == self.sent["file"] or
                        self.sent["project"] and r["project"] == self.sent["project"])), None)
            if not row or row["textures"] != self.sent["textures"]:
                url = self.set(row or new)
                return {"textures": (row or new or {}).get("name"), "home": bool(url) and datapacks.at_home(url)}
        elif new and not self.now:
            return {"textures": new["name"], "home": datapacks.at_home(self.set(new))}
        return {"textures": None, "home": False}


@app.route("/api/servers/<int:server_id>/datapacks", methods=["GET", "POST"])
@login_required
def api_datapacks(server_id):
    srv, remote = java_server(server_id)
    if request.method == "GET":
        rows = datapacks_of(srv, remote)
        now = remote.properties().get("resource-pack") or "" if any(r["textures"] for r in rows) else ""
        sent = datapacks.sent(rows, server_id, now)
        return jsonify(datapacks=[{**{k: v for k, v in r.items() if k != "textures"}, "textures": bool(r["textures"]),
                                   "sent": r is sent} for r in rows], other=bool(now) and not sent)
    file, what = request.form.get("file", ""), request.form.get("do")
    if what not in ("on", "off", "remove", "top"):
        abort(400)
    if what == "top":
        remote.change_datapack(file=file, top=True)
        db.audit(actor(), "datapack.top", f"#{server_id} {srv['name']}: {file}")
        return jsonify(ok=True)
    textures = Textures(srv, remote)
    remote.change_datapack(file=file, **({"remove": True} if what == "remove" else {"enabled": what == "on"}))
    db.audit(actor(), f"datapack.{what}", f"#{server_id} {srv['name']}: {file}")
    return jsonify(**textures.after(file=file))


@app.get("/api/servers/<int:server_id>/datapacks/search")
@login_required
def api_datapack_search(server_id):
    srv, _ = java_server(server_id)
    return jsonify(found=datapacks.search(request.args.get("q", "").strip()[:200], srv["version"], bool(request.args.get("all"))))


@app.post("/api/servers/<int:server_id>/datapacks/install")
@login_required
def api_datapack_install(server_id):
    """Also updates: a file of the same data pack is replaced."""
    srv, remote = java_server(server_id)
    project = request.form.get("project", "")
    if not re.fullmatch(r"[A-Za-z0-9]{4,20}", project):
        abort(400)
    textures, have = Textures(srv, remote), {}
    for p in textures.rows:
        if p["project"]:
            have.setdefault(p["project"], []).append(p["file"])
    wanted, missing = datapacks.resolve(project, srv["version"], set(have))
    for w in wanted:
        remote.install_datapack({"url": w["url"], "file": w["file"], "hashes": w["hashes"], "replaces": have.get(w["project"], [])})
        db.audit(actor(), "datapack.install", f"#{server_id} {srv['name']}: {w['name']} {w['version']}")
    return jsonify(installed=[{k: w[k] for k in ("name", "version", "fits")} for w in wanted], missing=missing,
                   **textures.after(project=project))


@app.post("/api/servers/<int:server_id>/datapacks/upload")
@login_required
def api_datapack_upload(server_id):
    srv, remote = java_server(server_id)
    upload = request.files.get("file")
    if not upload or not datapacks.FILE.fullmatch(upload.filename or ""):
        abort(400, "Data packs are uploaded as a .zip.")
    textures = Textures(srv, remote)
    size = upload.stream.seek(0, 2)
    upload.stream.seek(0)
    remote.upload_datapack(upload.filename, upload.stream, size)
    db.audit(actor(), "datapack.upload", f"#{server_id} {srv['name']}: {upload.filename}")
    return jsonify(**textures.after(file=upload.filename))


@app.post("/api/servers/<int:server_id>/datapacks/textures")
@login_required
def api_datapack_textures(server_id):
    """Offer players the textures of one data pack, or no longer."""
    srv, remote = java_server(server_id)
    textures, file = Textures(srv, remote), request.form.get("file", "")
    row = next((r for r in textures.rows if r["file"] == file and r["enabled"] and r["textures"]), None)
    if file and not row:
        abort(409, "That data pack has no textures, or is turned off.")
    if not file and not textures.sent:
        return jsonify(home=False)                       # a resource pack somebody set by hand stays
    url = textures.set(row)
    db.audit(actor(), "datapack.textures", f"#{server_id} {srv['name']}: {file or 'none'}")
    return jsonify(home=bool(url) and datapacks.at_home(url))


@app.get("/textures/<int:server_id>/<sha1>.zip")
def textures(server_id, sha1):
    """For players' games. Only what this server's own settings offer them."""
    row = db.one("SELECT * FROM servers WHERE id=?", server_id)
    if not row or not re.fullmatch(r"[0-9a-f]{40}", sha1):
        abort(404)
    remote = Remote(db.one("SELECT * FROM hosters WHERE id=?", row["hoster_id"]), row["hoster_server_id"])
    try:
        now = remote.properties()
        found = next((r for r in remote.datapacks() if r["enabled"] and r["assets"] and r["sha1"] == sha1), None)
        if not found or now.get("resource-pack-sha1") != sha1 or f"/textures/{server_id}/{sha1}.zip" not in now.get("resource-pack", ""):
            abort(404)
        return relay(remote.download(found["path"]), "textures.zip")
    except HosterError as exc:
        abort(404 if exc.status == 404 else 502)


@app.route("/api/servers/<int:server_id>/software", methods=["GET", "POST"])
@login_required
def api_software(server_id):
    """Moving between Paper and Folia: whether it can, what would break, and doing it."""
    srv, remote = paper_server(server_id)
    can = remote.software()
    if copies.live_copy(server_id):
        can["problem"] = "It has a live copy. Unlink that first."
    elif srv["copy_kind"]:
        can["problem"] = "This is a copy that isn't finished or unlinked yet."
    if request.method == "GET":
        return jsonify(**can, backup=srv["backups"] != 0, threads=srv["vcpus"])
    if can["problem"]:
        return jsonify(error=can["problem"]), 409
    if (can["plugins"] or can["packs"]) and not request.form.get("sure"):
        return jsonify(error="Some plugins or data packs won't work there. Confirm that first."), 409
    to, version = can["to"], request.form.get("version", "")
    remote.move_software(to=to, version=version, keep=srv["backups"],
                         backup=bool(request.form.get("backup")) and srv["backups"] != 0)
    db.audit(actor(), "server.software", f"#{server_id} {srv['name']}: {srv['preset']} {srv['version']} -> {to} {version}")
    return jsonify(ok=True)


@app.get("/servers/<int:server_id>/settings")
@login_required
def server_settings(server_id):
    srv, remote = load_server(server_id)
    main, more = None, []
    if auth.can("settings") and srv["live"]["status"] not in ("missing", "unreachable", "provisioning", "error") \
            and not (srv["preset"] == "bedrock" and srv["live"]["status"] == "eula"):
        try:
            main, more = properties.fields(remote.properties(), srv["preset"])
        except HosterError as exc:
            flash(str(exc), "error")
    hosters = []
    if has_perm("manage_servers") and auth.can("create") and srv["live"]["can"].get("duplicate") and not srv["copy_kind"]:
        hosters = [(h, fleet.hoster_state(h["id"])) for h in usable_hosters("status!='offline'")]
    return render_template("server/settings.html", srv=srv, tab="settings", address=addresses(srv), curseforge=modpacks.curseforge_enabled(), main=main, more=more,
                           hosters=hosters, plan=backups.settings(srv), every=backups.EVERY,
                           may_delete=limits.may_delete(auth.current_user(), srv) and not (g.real and ordered(server_id)), resizing=resizing(srv, remote.hoster),
                           may_allow=has_perm("manage_servers"), may_allow_site=limits.sees_all(auth.current_user()),
                           may_choose_folders=may_choose_folders(),
                           usual_folder=site_cfg.get("backup_dir") or str(backups.standard_folder()),
                           backup_text=backups.describe(srv), able=backups.able(srv["hoster_id"]),
                           kept_here=len(backups.on_site(server_id)),
                           share_with=group_to_share_with(srv), members=groups.members(srv["owner_group"]), may_give=limits.may_hand_over(auth.current_user(), srv),
                           follower=copies.live_copy(server_id), map_state=pages.progress(srv, remote),
                           no_live=pages.no_live(srv), delays=pages.DELAYS)


def addresses(srv) -> dict | None:
    """What the settings say about its address, unless something else than mchoster handles those."""
    if srv["preset"] == "bedrock" or routing.settings()["mode"] == "external":
        return None
    rule, custom, admin = names.of(srv["id"]), names.custom(srv), limits.sees_all(auth.current_user())
    if not (rule["pattern"] or admin):
        return None
    return {"own": rule["own"] or admin, "base": names.base(rule["pattern"]), "admin": admin, "custom": custom,
            "all": [(routing.with_port(h), routing.dns(h) if admin and h in custom["hosts"] else None) for h in names.every(srv)]}


def resizing(srv, hoster) -> dict | None:
    """What the form for another size needs to know, if this account may use it."""
    if not limits.may_resize(auth.current_user(), srv) or srv["live"]["status"] in ("missing", "unreachable"):
        return None
    state = fleet.hoster_state(hoster["id"])
    return {"free": room(hoster, state), "problem": None if state["capacity"].get("resize") else
            f"{hoster['name']} runs an older version of mchoster that can't do this. Update it first."}


@app.post("/servers/<int:server_id>/size")
@login_required
def server_size(server_id):
    srv, remote = load_server(server_id)
    if not limits.may_resize(auth.current_user(), srv):
        abort(403)
    try:
        new = (form_int("vcpus", 1, 1024, "CPU threads"), form_int("ram_gb", 1, 4096, "RAM"),
               form_int("disk_gb", 1, 100_000, "Disk"))
        restarts = provisioning.resize(auth.current_user(), srv, remote.hoster, *new)
        db.audit(actor(), "server.size", f"#{server_id} {srv['name']}: " + " -> ".join(
            f"{c} threads, {r} GB RAM, {d} GB disk" for c, r, d in ((srv["vcpus"], srv["ram_gb"], srv["disk_gb"]), new)))
        flash("Size changed. The server is restarting with it." if restarts else "Size changed.", "ok")
    except ProvisionError as exc:
        flash(str(exc), "error")
    return redirect(url_for("server_settings", server_id=server_id) + "#size")


def group_to_share_with(srv):
    """The owner's group, if this account may share the server with it."""
    group = limits.may_hand_over(auth.current_user(), srv) and groups.get(srv["owner_group"])
    return group if group and group["sharing"] else None


@app.post("/servers/<int:server_id>/share")
@login_required
def server_share(server_id):
    srv, _ = load_server(server_id)
    group, how = group_to_share_with(srv) or abort(403), request.form.get("share")
    if how not in ("nobody", "everyone", "some"):
        abort(400)
    chosen = {int(i) for i in request.form.getlist("member") if i.isascii() and i.isdigit()} if how == "some" else set()
    groups.share(srv, how == "everyone", chosen)
    names = group["name"] if how == "everyone" else ", ".join(u["username"] for u in groups.shared_with(server_id))
    db.audit(actor(), "server.share" if names else "server.unshare", f"#{server_id} {srv['name']}: {names or 'nobody'}")
    if how == "some" and not names:
        flash("Nobody was ticked, so this server isn't shared.", "error")
    else:
        flash(f"Shared with {names}." if names else "This server isn't shared.", "ok")
    return redirect(url_for("server_settings", server_id=server_id) + "#share")


@app.post("/servers/<int:server_id>/owner")
@login_required
def server_owner(server_id):
    """Give a server to somebody else, confirmed with one's own password."""
    srv, remote = load_server(server_id)
    me, real = auth.current_user(), auth.real_user()
    if not limits.may_hand_over(me, srv):
        abort(403)
    here = redirect(url_for("server_settings", server_id=server_id) + "#owner")
    key = ("owner", real["id"])
    if auth.login_throttle.blocked(key):
        flash("Too many failed attempts. Wait ten minutes and try again.", "error")
        return here
    if not auth.check_password(request.form.get("password", ""), real["password_hash"]):
        auth.login_throttle.hit(key)
        flash("That password is not correct. Nothing was changed.", "error")
        return here
    name = request.form.get("username", "").strip()
    to = db.one("SELECT * FROM users WHERE username=? AND disabled=0", name)
    if not to:
        auth.login_throttle.hit(key)         # not a way to find out who has an account
        flash("There is no active account with that name. Nothing was changed.", "error")
        return here
    try:
        provisioning.hand_over(srv, remote.hoster, to, by_admin=limits.sees_all(me))
    except ProvisionError as exc:
        flash(str(exc), "error")
        return here
    auth.login_throttle.clear(key)
    db.audit(actor(), "server.owner", f"#{server_id} {srv['name']}: {srv['owner']} -> {to['username']}")
    flash(f"{srv['name']} now belongs to {to['username']}.", "ok")
    still = limits.may_control(me, db.one(SERVER_SQL + "WHERE s.id=?", server_id))
    return redirect(url_for("server_console", server_id=server_id) if still else url_for("servers"))


@app.post("/servers/<int:server_id>/sleep")
@needs("manage_servers")
def server_sleep(server_id):
    """Deep sleep: stopped, and its CPU and RAM are for others."""
    srv, remote = load_server(server_id)
    mode = {"owner": "owner", "admin": "admin", "wake": None}.get(request.form.get("mode"), 0)
    if mode == 0:
        abort(400)
    try:
        provisioning.sleep(srv, remote, mode)
        db.audit(actor(), "server.sleep" if mode else "server.wake", f"#{server_id} {srv['name']}" + (f": {mode} can wake it" if mode else ""))
        flash(f"{srv['name']} is in deep sleep. Its CPU and RAM are free for others." if mode else f"{srv['name']} is awake. You can start it now.", "ok")
    except ProvisionError as exc:
        flash(str(exc), "error")
    return redirect(url_for("server_settings", server_id=server_id) + "#sleep")


@app.post("/servers/<int:server_id>/page")
@login_required
def server_page_settings(server_id):
    srv, remote = load_server(server_id)
    try:
        new = pages.save(srv, remote, request.form)
        db.audit(actor(), "server.page", f"#{server_id} {srv['name']}: {new['show']}")
        flash("Saved. The map appears bit by bit while it is drawn." if new["show"] in pages.MAPS and srv["page"]["show"] not in pages.MAPS
              else "Public page saved.", "ok")
    except ProvisionError as exc:
        flash(str(exc), "error")
    return redirect(url_for("server_settings", server_id=server_id) + "#page")


@app.post("/servers/<int:server_id>/duplicate")
@needs("manage_servers")
def server_duplicate(server_id):
    srv, _ = load_server(server_id)
    try:
        hoster = db.one("SELECT * FROM hosters WHERE id=?", request.form.get("hoster_id"))
        if not hoster:
            raise ProvisionError("Choose where the copy should go.")
        live = request.form.get("copy") == "live"
        if not live and request.form.get("copy") != "shallow":
            raise ProvisionError("Choose what kind of copy to make.")
        new = provisioning.duplicate(
            auth.current_user(), srv, hoster, live, form_int("vcpus", 1, 1024, "CPU threads"),
            form_int("ram_gb", 1, 4096, "RAM"), form_int("disk_gb", 1, 100_000, "Disk"))
        db.audit(actor(), "server.duplicate", f"#{server_id} {srv['name']} -> #{new} on "
                                              f"{hoster['name']} ({'live' if live else 'shallow'})")
        flash(f"Copying {srv['name']} to {hoster['name']}. It keeps running meanwhile.", "ok")
        return redirect(url_for("server_console", server_id=new))
    except ProvisionError as exc:
        flash(str(exc), "error")
    return redirect(url_for("server_settings", server_id=server_id))


@app.post("/servers/<int:server_id>/unlink")
@needs("manage_servers")
def server_unlink(server_id):
    srv, _ = load_server(server_id)
    try:
        flash(copies.unlink(srv), "ok")
        db.audit(actor(), "server.unlink", f"#{server_id} {srv['name']} on {srv['hoster']}")
    except CopyError as exc:
        flash(str(exc), "error")
    return redirect(url_for("server_console", server_id=server_id))


@app.post("/api/servers/<int:server_id>/<any(start, stop, kill, restart, retry, fix, eula):action>")
@login_required
def api_server_action(server_id, action):
    srv, remote = load_server(server_id)
    if srv["live"]["held"] and not srv["live"]["can"].get(action):
        abort(409, srv["live"]["phase"] or "This server stands by for another one. Unlink it first.")
    if srv["live"]["paused"] and action not in ("stop", "kill"):
        abort(409, "This server is paused because it isn't paid for. It can start again after a payment.")
    extra = {"curseforge_key": site_cfg.get("curseforge_key") or None, "broken": broken.names()} if action in ("retry", "fix", "eula") else {}
    extra["public_host"] = provisioning.public_host(remote.hoster)
    if srv["asleep"] and action not in ("stop", "kill") and not limits.sees_all(auth.current_user()):
        try:
            provisioning.wake(srv, remote.hoster, lambda: remote.action(action, **extra))
        except ProvisionError as exc:
            abort(409, str(exc))
    else:
        remote.action(action, **extra)
    db.audit(actor(), f"server.{action}", f"#{server_id} {srv['name']}")
    fleet.poll(remote.hoster)
    return jsonify(load_server(server_id)[0]["live"])


@app.post("/api/servers/<int:server_id>/fix/answer")
@login_required
def api_fix_answer(server_id):
    """What somebody thinks of the change that the pack fixer proposes."""
    srv, remote = load_server(server_id)
    yes = request.form.getlist("accept")
    remote.answer(request.form.get("question", ""), yes, site_cfg.get("curseforge_key") or None)
    asked = (srv["live"].get("question") or {}).get("text", "")
    db.audit(actor(), "fix.yes" if yes else "fix.no", f"#{server_id} {srv['name']}: {asked}"[:300])
    return jsonify(ok=True)


@app.post("/api/servers/<int:server_id>/fix/mode")
@login_required
def api_fix_mode(server_id):
    srv, remote = load_server(server_id)
    if not fleet.hoster_state(remote.hoster["id"])["capacity"].get("ask"):
        return jsonify(error=f"{srv['hoster']} runs an older version of mchoster that can't do this. Update it first."), 409
    ask = bool(request.form.get("ask"))
    remote.fix_by_asking(ask)
    db.audit(actor(), "fix.mode", f"#{server_id} {srv['name']}: {'ask first' if ask else 'automatic'}")
    fleet.poll(remote.hoster)
    return jsonify(load_server(server_id)[0]["live"])


@app.post("/servers/<int:server_id>/rename")
@login_required
def server_rename(server_id):
    srv, _ = load_server(server_id)
    try:
        name = form_name()
        db.run("UPDATE servers SET name=? WHERE id=?", name, server_id)
        db.audit(actor(), "server.rename", f"#{server_id} {srv['name']} -> {name}")
        flash("Name saved.", "ok")
    except ProvisionError as exc:
        flash(str(exc), "error")
    return redirect(url_for("server_settings", server_id=server_id))


@app.post("/servers/<int:server_id>/address")
@login_required
def server_address(server_id):
    """The owner's part of the address, if they may choose it, and an admin's own ones."""
    srv, _ = load_server(server_id)
    admin = limits.sees_all(auth.current_user())
    if srv["preset"] == "bedrock" or not (admin or names.of(server_id)["own"]):
        abort(403)
    try:
        if admin and request.form.get("custom"):
            names.give(srv, request.form.get("hosts", ""), not request.form.get("keep"))
        names.choose(srv, request.form.get("own_name", srv["own_name"]), admin)
        now = db.one("SELECT * FROM servers WHERE id=?", server_id)
        db.audit(actor(), "server.address", f"#{server_id} {srv['name']}: {', '.join(names.every(now))}"[:300])
        routing.publish()
        flash("Address saved.", "ok")
    except RoutingError as exc:
        flash(str(exc), "error")
    return redirect(url_for("server_settings", server_id=server_id) + "#address")


@app.post("/servers/<int:server_id>/managed-files")
@login_required
def server_managed_files(server_id):
    srv, _ = load_server(server_id)
    on = bool(request.form.get("unlocked"))
    db.run("UPDATE servers SET unlocked=? WHERE id=?", int(on), server_id)
    db.audit(actor(), "server.unlock" if on else "server.lock", f"#{server_id} {srv['name']}: managed files")
    flash("Managed files are unlocked." if on else "Managed files are locked.", "ok")
    return redirect(url_for("server_settings", server_id=server_id) + "#managed")


@app.post("/servers/<int:server_id>/properties")
@login_required
def server_properties(server_id):
    srv, remote = load_server(server_id)
    try:
        changes = properties.changes(remote.properties(), srv["preset"], request.form)
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("server_settings", server_id=server_id))
    if changes:
        remote.set_properties(changes)
        db.audit(actor(), "server.settings", f"#{server_id} {', '.join(changes)}")
    running = srv["live"]["status"] in ("starting", "running", "fixing")
    flash("Settings saved." + (" Restart the server to apply them." if changes and running else ""),
          "ok")
    return redirect(url_for("server_settings", server_id=server_id))


# ------------------------------------------------------------------ backups

@app.get("/servers/<int:server_id>/backups")
@login_required
def server_backups(server_id):
    srv, _ = load_server(server_id)
    return render_template("server/backups.html", srv=srv, tab="backups", text=backups.describe(srv),
                           able=backups.able(srv["hoster_id"]), may_make=bool(where_new()))


def where_new() -> str:
    """The page where this account can make a server from a backup, if there is one."""
    user = auth.current_user()
    if kinds.problem(limits.kinds(user), "import"):
        return ""
    if limits.may_create(user):
        return "server_new"
    sold = auth.can("create") and not site_cfg.homelab() and imports.sold()
    return "plans" if sold else ""


@app.post("/api/servers/<int:server_id>/backup-server")
@login_required
def api_backup_server(server_id):
    """Another server from a backup of this one: gets the file ready and says where to go on."""
    srv, remote = load_server(server_id)
    page = where_new() or abort(403)
    place, name, spec = request.form.get("place", ""), request.form.get("name", ""), dict(srv)
    if place == "site":
        backup = dict(backups.find(server_id, name))
        if not Path(backup["path"]).is_file():
            raise BackupError("The backup's file is gone, or its drive isn't connected.")
        open_it = lambda: backup["path"]
    else:
        backup = next((b for b in remote.backups()["backups"] if b["name"] == name), None)
        if not backup:
            raise BackupError("There is no such backup.")
        open_it = lambda: remote.open_backup(name)
    try:                                 # of a modpack, only the hoster knows what it turned out to need
        spec.update({k: v for k, v in (remote.info().get("spec") or {}).items() if v})
    except HosterError:
        pass
    row_id = imports.from_backup(auth.current_user(), srv, spec, backup, open_it, kept=place == "site")
    db.audit(actor(), "backup.server", f"#{server_id} {srv['name']}: {name} ({place})")
    return jsonify(url=url_for(page, **{"import": row_id}))


@app.route("/api/servers/<int:server_id>/backups", methods=["GET", "POST"])
@login_required
def api_backups(server_id):
    srv, remote = load_server(server_id)
    if request.method == "POST":
        backups.now(srv)
        db.audit(actor(), "backup.create", f"#{server_id} {srv['name']}")
        return jsonify(ok=True)
    rows = [{"place": "site", **{k: r[k] for k in ("name", "size", "at", "kind")}}
            for r in backups.on_site(server_id)]
    export, error = None, None
    try:
        found = remote.backups()
        export = found["export"]
        rows += [{"place": "server", **b} for b in found["backups"]]
    except HosterError as exc:                # the ones here can still be downloaded
        error = str(exc)
    return jsonify(backups=sorted(rows, key=lambda b: -b["at"]), export=export, error=error, live=srv["live"])


@app.route("/api/servers/<int:server_id>/backup", methods=["GET", "DELETE"])
@login_required
def api_backup(server_id):
    srv, remote = load_server(server_id)
    place, name = request.args.get("place", ""), request.args.get("name", "")
    if request.method == "DELETE":
        backups.remove(srv, place, name)
        db.audit(actor(), "backup.delete", f"#{server_id} {srv['name']}: {name} ({place})")
        return jsonify(ok=True)
    title = f"{file_name(srv)}-{name.partition('_')[2]}"
    if place != "site":
        return relay(remote.open_backup(name), title)
    row = backups.find(server_id, name)
    if not Path(row["path"]).is_file():
        raise BackupError("The backup's file is gone, or its drive isn't connected.")
    return send_file(row["path"], as_attachment=True, download_name=title)


@app.post("/api/servers/<int:server_id>/restore")
@login_required
def api_restore(server_id):
    srv, _ = load_server(server_id)
    if srv["live"]["held"]:
        abort(409, "This server stands by for another one, so it follows that one's files.")
    place, name = request.form.get("place", ""), request.form.get("name", "")
    backups.restore(srv, place, name)
    db.audit(actor(), "backup.restore", f"#{server_id} {srv['name']}: {name} ({place})")
    return jsonify(ok=True)


@app.route("/api/servers/<int:server_id>/export", methods=["GET", "POST"])
@login_required
def api_export(server_id):
    srv, remote = load_server(server_id)
    if request.method == "GET":
        return relay(remote.open_export(), f"{file_name(srv)}.zip")
    remote.start_export(request.form.get("stop") == "1")
    fleet.poll(remote.hoster)
    db.audit(actor(), "server.export", f"#{server_id} {srv['name']}")
    return jsonify(ok=True)


@app.post("/servers/<int:server_id>/backup-settings")
@login_required
def server_backup_settings(server_id):
    srv, _ = load_server(server_id)
    here = redirect(url_for("server_settings", server_id=server_id) + "#backups")
    old, changes = backups.settings(srv), {}
    every = request.form.get("every", "")
    choice = {"auto": bool(request.form.get("auto")),
              "every": int(every) if every in {str(n) for n, _ in backups.EVERY} else old["every"]}
    try:
        if has_perm("manage_servers"):
            changes["backups"] = form_int("backups", -1, 10_000, "Backups kept on the server")
        if limits.sees_all(auth.current_user()):
            changes["site_backups"] = form_int("site_backups", -1, 10_000, "Backups kept on the site's machine")
        if may_choose_folders():
            changes["backup_dir"] = backups.clean_folder(request.form.get("backup_dir", ""))
    except (ProvisionError, BackupError) as exc:
        flash(str(exc), "error")
        return here
    now = {**srv, **changes}
    for place, column in (("server", "backups"), ("site", "site_backups")):
        # A place that isn't part of the plan isn't on the form either.
        choice[place] = bool(request.form.get(f"use_{place}")) if srv[column] else old[place]
        if now[column] and not srv[column]:
            choice[place] = True
    changes["backup_cfg"] = json.dumps(choice)
    db.run(f"UPDATE servers SET {', '.join(k + '=?' for k in changes)}, backup_error='' WHERE id=?",
           *changes.values(), server_id)
    backups.forget(server_id)
    db.audit(actor(), "backup.settings", f"#{server_id} {srv['name']}: {json.dumps({**choice, **{k: v for k, v in changes.items() if k != 'backup_cfg'}})}")
    flash("Backup settings saved.", "ok")
    return here


def may_choose_folders() -> bool:
    """A path on the site's machine is only for admins without limits."""
    return has_perm("manage_settings") and limits.of(auth.current_user()) is None


def file_name(srv) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", srv["name"]).strip("-")[:60] or "server"


def relay(resp, name) -> Response:
    """Pass a download on from a hoster."""
    def stream():
        with resp:
            while chunk := resp.read(1 << 16):
                yield chunk
    return Response(stream(), mimetype="application/octet-stream", headers={
        "Content-Length": resp.headers["Content-Length"],
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})


@app.post("/servers/<int:server_id>/delete")
@login_required
def server_delete(server_id):
    srv, remote = load_server(server_id)
    if not limits.may_delete(auth.current_user(), srv):
        abort(403)
    if g.real and ordered(server_id):         # deleting would end what they pay for
        flash(NOT_AS_THEM.format(auth.current_user()["username"]) + " This server belongs to an order, so it wasn't deleted.", "error")
        return redirect(url_for("server_settings", server_id=server_id))
    status = srv["live"]["status"]
    followers = copies.followers(server_id)
    if followers or srv["copy_step"] in ("switch", "start", "failover"):
        flash("These servers are changing places. Wait until that is done." if srv["copy_step"] else
              f"{followers[0]['name']} still depends on this server. " + (
                  "Unlink it first." if followers[0]["copy_kind"] == "live"
                  else "Wait until it is copied, or delete the copy."), "error")
        return redirect(url_for("server_settings", server_id=server_id))
    # Gone already is fine. An unreachable hoster may still have the data,
    # so only someone who manages servers may drop the entry regardless.
    forced = bool(request.form.get("force")) and has_perm("manage_servers")
    try:
        order = subscriptions.delete(srv, remote, forced)
    except HosterError as exc:
        flash(f"Not deleted: {exc}", "error")
        return redirect(url_for("server_settings", server_id=server_id))
    backups.remove_all(server_id)
    db.audit(actor(), "server.delete", f"#{server_id} {srv['name']} on {srv['hoster']} ({status})")
    webhooks.emit("server.deleted", srv)
    fleet.poll(remote.hoster)
    routing.publish()
    flash(f"{srv['name']} was deleted." + (
        f" Its room stays reserved until {subscriptions.day(order['paid_until'])}." if order else ""), "ok")
    return redirect(url_for("servers"))


@app.route("/api/servers/<int:server_id>/console", methods=["GET", "POST"])
@login_required
def api_console(server_id):
    srv, remote = load_server(server_id)
    if request.method == "POST":
        remote.command(request.form.get("command", ""))
        return jsonify(ok=True)
    if srv["live"]["status"] in ("missing", "unreachable"):
        return jsonify(lines=[], live=srv["live"])
    return jsonify(lines=remote.console(500), live=srv["live"])


@app.get("/api/servers/<int:server_id>/files")
@login_required
def api_files(server_id):
    return jsonify(entries=load_server(server_id)[1].files(request.args.get("path", "")))


@app.route("/api/servers/<int:server_id>/file", methods=["GET", "POST", "DELETE"])
@login_required
def api_file(server_id):
    srv, remote = load_server(server_id)
    path = request.args.get("path", "")
    if request.method == "GET":
        return relay(remote.download(path), path.rsplit("/", 1)[-1])
    if request.method == "DELETE":
        remote.delete_file(path)
        db.audit(actor(), "file.delete", f"#{server_id} {srv['name']}: {path}")
    else:
        if "file" not in request.files:
            abort(400, "No file was sent.")
        stream = request.files["file"].stream
        size = stream.seek(0, 2)
        stream.seek(0)
        remote.upload(path, stream, size)
        db.audit(actor(), "file.write", f"#{server_id} {srv['name']}: {path}")
    return jsonify(ok=True)


@app.route("/api/servers/<int:server_id>/file/piece", methods=["POST", "PUT", "DELETE"])
@login_required
def api_file_piece(server_id):
    """A large file in pieces, which go straight on to the hoster. POST begins, PUT adds one, DELETE gives up."""
    srv, remote = load_server(server_id)
    number = lambda text: int(text) if text.isascii() and text.isdigit() and len(text) < 16 else -1
    path, uid = request.args.get("path", ""), request.args.get("id", "")
    if request.method == "POST":
        size = number(request.form.get("size", ""))
        if not fleet.hoster_state(remote.hoster["id"])["capacity"].get("pieces"):
            if size < app.config["MAX_CONTENT_LENGTH"] - (1 << 20):
                return jsonify(id=None)                  # then it has to go in one
            raise HosterError(f"{srv['hoster']} runs an older version of mchoster that can't take files this large. Update it first.", 409)
        return jsonify(id=remote.begin_file(path, size), piece=imports.PIECE)
    if request.method == "DELETE":
        remote.drop_file(uid)
        return jsonify(ok=True)
    length = request.content_length or 0
    if not 0 < length <= imports.PIECE:
        abort(400)
    answer = remote.file_piece(path, uid, number(request.args.get("at", "")), request.stream, length)
    if answer["done"]:
        db.audit(actor(), "file.write", f"#{server_id} {srv['name']}: {path}")
    return jsonify(answer)


@app.post("/api/servers/<int:server_id>/folder")
@login_required
def api_folder(server_id):
    load_server(server_id)[1].mkdir(request.args.get("path", ""))
    return jsonify(ok=True)


@app.route("/api/servers/<int:server_id>/folder-zip", methods=["GET", "POST"])
@login_required
def api_folder_zip(server_id):
    """A folder, or some files in it, as a .zip: POST starts making it, GET says how far it is."""
    srv, remote = load_server(server_id)
    path = request.args.get("path", "")
    try:
        names = json.loads(request.form.get("names") or "[]")
    except ValueError:
        abort(400)
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        abort(400)
    if request.method == "GET":
        return jsonify(remote.folder_zip(path))
    if not fleet.hoster_state(remote.hoster["id"])["capacity"].get("picking" if names else "folders"):
        raise HosterError(f"{srv['hoster']} runs an older version of mchoster that can't do this. Update it first.", 409)
    result = remote.folder_zip(path, start=True, names=names).get("result", path)
    what = f"{path or '.'}: {', '.join(names)[:500]}" if names else path
    db.audit(actor(), "folder.download", f"#{server_id} {srv['name']}: {what}")
    return jsonify(state="working", path=result)


@app.get("/servers/<int:server_id>/folder-zip")
@login_required
def folder_zip(server_id):
    srv, remote = load_server(server_id)
    path = request.args.get("path", "")
    folder = "" if path.startswith("picked:") else path.rstrip("/").rpartition("/")[2]
    if remote.folder_zip(path)["state"] != "ready":
        abort(409, "This download isn't there any more. Start it again under Files.")
    return relay(remote.open_folder_zip(), f"{file_name(srv)}-{folder or 'files'}.zip")


@app.route("/api/servers/<int:server_id>/unzip", methods=["GET", "POST"])
@login_required
def api_unzip(server_id):
    """GET with a path says what is in a .zip, and without one how the last unzipping went."""
    srv, remote = load_server(server_id)
    path, f = request.args.get("path", ""), request.form
    if request.method == "GET" and not path:
        return jsonify(remote.unzipping())
    if not fleet.hoster_state(remote.hoster["id"])["capacity"].get("unzip"):
        raise HosterError(f"{srv['hoster']} runs an older version of mchoster that can't do this. Update it first.", 409)
    if request.method == "GET":
        return jsonify(remote.look_into(path))
    here, replace, remove = (bool(f.get(k)) for k in ("here", "replace", "remove"))
    remote.unzip(path=path, folder=f.get("folder", ""), here=here, replace=replace, remove=remove)
    db.audit(actor(), "file.unzip", f"#{server_id} {srv['name']}: {path}" + (f" -> {f.get('folder', '')}" if not here else "")
             + (", replacing what was there" if replace else ""))
    return jsonify(ok=True)


@app.post("/api/servers/<int:server_id>/file/<any(rename, copy):action>")
@login_required
def api_file_move(server_id, action):
    """Renaming also moves: the new path may be in another folder."""
    srv, remote = load_server(server_id)
    path, to = request.args.get("path", ""), request.form.get("to", "")
    (remote.rename_file if action == "rename" else remote.copy_file)(path, to)
    db.audit(actor(), f"file.{action}", f"#{server_id} {srv['name']}: {path} -> {to}")
    return jsonify(ok=True)


# ----------------------------------------------------------- creating servers

@app.route("/servers/new", methods=["GET", "POST"])
@login_required
def server_new():
    if not limits.may_create(auth.current_user()):
        abort(403)
    if request.method == "POST":
        try:
            hoster = db.one("SELECT * FROM hosters WHERE id=?", request.form.get("hoster_id"))
            if not hoster:
                raise ProvisionError("Choose a hoster.")
            if not limits.may_use(auth.current_user(), hoster["id"]):
                raise ProvisionError(f"Your account can't use {hoster['name']}.")
            name = form_name()
            check_kind(limits.kinds(auth.current_user()))
            size = (form_int("vcpus", 1, 1024, "CPU threads"), form_int("ram_gb", 1, 4096, "RAM"),
                    form_int("disk_gb", 1, 100_000, "Disk"))
            upload = request.files.get("pack_file")
            if request.form.get("kind") == "modpack" and upload and upload.filename:
                chosen = uploaded_pack(hoster, upload)
            elif request.form.get("kind") == "import":
                chosen = imports.chosen(auth.current_user(), request.form, size[2])
                check_kind(limits.kinds(auth.current_user()), chosen["preset"])
            else:
                chosen = provisioning.read_type(request.form)
            chosen["autofix"], chosen["ask"] = bool(request.form.get("autofix")), request.form.get("autofix") == "ask"
            sid = provisioning.create_direct(auth.current_user(), hoster, name, chosen, *size,
                                             online_mode=bool(request.form.get("online_mode")))
            if request.form.get("shared") and auth.can("share") and (mine := groups.of(auth.current_user())) and mine["sharing"]:
                db.run("UPDATE servers SET shared=1 WHERE id=?", sid)
            return redirect(url_for("server_console", server_id=sid))
        except (ProvisionError, HosterError, ImportProblem) as exc:
            flash(str(exc), "error")
    rows = [(h, fleet.hoster_state(h["id"])) for h in usable_hosters("status!='offline'")]
    return render_template("server_new.html", hosters=rows, allowed=limits.kinds(auth.current_user()), form=request.form or filled_in(), room=room,
                           curseforge=modpacks.curseforge_enabled())


def check_kind(allowed, runs=None):
    """Whether the type picker's form asks for something this account, and this plan, can have.
    `runs`: what turned out to be in an import."""
    if problem := kinds.problem(allowed, request.form.get("kind", ""), runs):
        raise ProvisionError(problem)


def filled_in() -> dict:
    """The form as it starts out: empty, or as the backup it is about has it."""
    return request.args.get("import") and imports.filled_in(auth.current_user(), request.args["import"]) or {}


@app.post("/api/imports")
@login_required
def api_import_new():
    size = request.form.get("size", "")
    if not size.isascii() or not size.isdigit() or len(size) > 15:
        abort(400)
    return jsonify(imports.begin(auth.current_user(), request.form.get("name", ""), int(size)))


@app.route("/api/imports/<import_id>", methods=["GET", "PUT", "POST"])
@login_required
def api_import(import_id):
    """PUT adds a piece, POST looks into the finished file."""
    row = imports.find(auth.current_user(), import_id)
    if request.method == "PUT":
        at = request.args.get("at", "")
        return jsonify(got=imports.receive(row, int(at) if at.isascii() and at.isdigit() else -1, request.stream, request.content_length or 0))
    found = {"found": imports.look(row)} if request.method == "POST" else {}
    return jsonify({**imports.progress(row), **found})


def room(hoster, state) -> dict:
    """What is free on a hoster for whoever is signed in, whichever runs out first."""
    c, mine = state["capacity"], limits.left(auth.current_user(), hoster["id"])
    free = {k: c.get(f"available_{k}", 0) if state["ok"] else 0 for k in mine}
    return {"limited": any(v is not None for v in mine.values()),
            **{k: free[k] if v is None else min(free[k], v) for k, v in mine.items()}}


def uploaded_pack(hoster, upload) -> dict:
    loader = request.form.get("upload_loader", "")
    version = request.form.get("upload_version", "").strip()
    if loader and loader not in provisioning.LOADERS:
        raise ProvisionError("Choose Fabric, Forge or NeoForge.")
    if version and not re.fullmatch(r"\d+(\.\d+)+", version):
        raise ProvisionError("Choose a Minecraft version, or leave it to the pack.")
    return {"preset": "modpack", "version": version, "loader": loader, "loader_version": "",
            "modpack": {**send_pack(hoster, upload), **({"mods_from": place} if (place := mods.chosen(request.form.get("mods_from"))) else {})}}


def send_pack(hoster, upload) -> dict:
    size = upload.stream.seek(0, 2)
    upload.stream.seek(0)
    sent = hoster_api.call(hoster, "PUT", "/uploads", body=upload.stream, length=size, timeout=900)
    name = re.sub(r"\.(zip|mrpack)$", "", upload.filename.rsplit("/", 1)[-1], flags=re.I)[:80]
    return {"source": "upload", "name": name, "upload_id": sent["upload_id"]}


@app.get("/api/versions")
@login_required
def api_versions():
    kind, mc = request.args.get("kind", ""), request.args.get("mc") or None
    if kind not in provisioning.PRESETS or (mc and not re.fullmatch(r"\d+(\.\d+)+", mc)):
        abort(400)
    error = None
    for h in db.all("SELECT * FROM hosters"):
        if fleet.hoster_state(h["id"])["ok"]:
            try:
                query = {"kind": kind, **({"mc": mc} if mc else {})}
                return jsonify(hoster_api.call(h, "GET", "/versions", query))
            except HosterError as exc:
                error = exc
    raise error or HosterError("No hoster is reachable to look up versions.")


@app.get("/api/modpacks")
@login_required
def api_modpacks():
    return jsonify(modpacks.search(request.args.get("source", "modrinth"),
                                   request.args.get("q", "").strip()[:300]))


@app.get("/api/modpacks/versions")
@login_required
def api_modpack_versions():
    try:
        return jsonify(versions=modpacks.versions(request.args.get("source", "modrinth"),
                                                  request.args.get("project", ""), every=bool(request.args.get("all"))))
    except ValueError:
        abort(400)


# ---------------------------------------------------------- plans and orders

def with_stock(p, user) -> dict:
    """A plan and whether it can be ordered right now. With a slider, also each size: "slider"."""
    if p["sizes"]:
        slider = sizes.shown(p, provisioning.rooms(user, p))
        return {**dict(p), "slider": slider, "available": slider["available"]}
    return {**dict(p), "available": bool(provisioning.candidates(user, p) if user else fleet.candidates(p))}


def visible_plans() -> list[dict]:
    """The ones with a slider first: they take the whole width."""
    user = auth.current_user()
    return [{**with_stock(p, user), "limit_reached": bool(user) and provisioning.limit_reached(user, p)}
            for p in db.all("SELECT * FROM listings WHERE enabled=1 AND archived=0 "
                            "ORDER BY sizes='', price_cents, id")]


def public_only():
    if site_cfg.homelab():
        abort(404)


@app.get("/plans")
@login_required
def plans():
    public_only()
    rows, start = visible_plans(), filled_in()
    if start:
        rows = [p for p in rows if p["preset"] == "any" and not kinds.problem(kinds.of_plan(p), "import")]
    return render_template("plans.html", plans=rows, start=start)


@app.route("/plans/<int:listing_id>", methods=["GET", "POST"])
@login_required
def order_new(listing_id):
    public_only()
    user = auth.current_user()
    plan = next((p for p in visible_plans() if p["id"] == listing_id), None)
    if not plan:
        abort(404)
    size = sizes.find(plan, request.form if request.method == "POST" else request.args) if plan["sizes"] else None
    if size:
        plan.update(size)
    if request.method == "POST":
        try:
            if plan["sizes"] and not size:
                raise ProvisionError("This plan doesn't have that size any more. Choose another one.")
            if size and request.form.get("price") != str(size["price_cents"]):       # never charge what they didn't see
                raise ProvisionError(f"The price has changed. {sizes.words(size)} is now {_money(size['price_cents'])}.")
            name, chosen = form_name(), chosen_for(plan)
            with ORDER_LOCK:
                if provisioning.limit_reached(user, plan):
                    raise ProvisionError("You already have as many of this plan as it allows.")
                if not provisioning.candidates(user, plan):
                    raise ProvisionError(provisioning.FULL)
                order_id = db.run(
                    "INSERT INTO orders (user_id, listing_id, amount_cents, monthly, config) VALUES (?,?,?,?,?)",
                    user["id"], plan["id"], plan["price_cents"], int(bool(plan["price_cents"]) and site_cfg.monthly()),
                    json.dumps({"name": name, "chosen": chosen, **({"size": {k: size[k] for k in sizes.SIZE}} if size else {})})).lastrowid
            what = plan["name"] + (f" ({sizes.words(size)})" if size else "")
            db.audit(actor(), "order.create", f"order {order_id}: {what}")
            webhooks.emit("order.placed", text=f"{user['username']} ordered {what}.")
            if not plan["price_cents"]:
                try:
                    sid = provisioning.fulfil(order_id, ("pending_payment",), paid=False)
                except ProvisionError:
                    db.run("UPDATE orders SET status='cancelled' WHERE id=?", order_id)
                    raise
                return redirect(url_for("server_console", server_id=sid))
            if site_cfg.stripe_enabled():
                return redirect(checkout(order_id))
            flash("Order placed. An admin will confirm it, then your server is created.", "ok")
            return redirect(url_for("orders"))
        except (ProvisionError, RuntimeError) as exc:
            flash(str(exc), "error")
    return render_template("order_new.html", plan=plan, allowed=offered(plan), form=request.form or (filled_in() if plan["preset"] == "any" else {}),
                           curseforge=modpacks.curseforge_enabled())


def offered(plan) -> list[str] | None:
    """What the signed-in customer can choose from in this plan."""
    return kinds.both(kinds.of_plan(plan), limits.kinds(auth.current_user()))


def chosen_for(plan) -> dict:
    """What the server should run: up to the customer, or set by the plan."""
    if plan["preset"] != "any":
        if problem := kinds.problem(limits.kinds(auth.current_user()), kinds.of_server(plan)):
            raise ProvisionError(problem)
    else:
        check_kind(offered(plan))
        if request.form.get("kind") == "import":
            chosen = imports.chosen(auth.current_user(), request.form, plan["disk_gb"])
            check_kind(offered(plan), chosen["preset"])
            return chosen
        return provisioning.read_type(request.form)
    return {**{k: plan[k] for k in ("preset", "version", "loader", "loader_version")},
            "modpack": json.loads(plan["modpack"] or "null")}


@app.route("/orders/<int:order_id>/server", methods=["GET", "POST"])
@login_required
def order_server(order_id):
    """Another server for a month that is paid already."""
    public_only()
    order = next((o for o in subscriptions.of_user(auth.current_user()["id"]) if o["id"] == order_id), None)
    if not order:                                        # an old page
        return redirect(url_for("orders"))
    plan = {**dict(db.one("SELECT * FROM listings WHERE id=?", order["listing_id"])), **json.loads(order["hold"])}
    if request.method == "POST":
        try:
            name, chosen = form_name(), chosen_for(plan)
            sid = provisioning.recreate(order, name, chosen)
            db.audit(actor(), "order.server", f"order {order_id}: #{sid} {name}")
            return redirect(url_for("server_console", server_id=sid))
        except (ProvisionError, HosterError, ImportProblem) as exc:
            flash(str(exc), "error")
    return render_template("order_new.html", plan=plan, allowed=offered(plan), form=request.form, order=order,
                           curseforge=modpacks.curseforge_enabled())


def ordered_size(order) -> str:
    """What the customer picked on a plan's slider, in words."""
    size = json.loads(order["config"] or "{}").get("size")
    return sizes.words(size) if size else ""


def checkout(order_id) -> str:
    order = db.one("SELECT o.*, l.name, l.currency FROM orders o JOIN listings l "
                   "ON l.id=o.listing_id WHERE o.id=?", order_id)
    back = url_for("orders", _external=True)
    try:
        if order["stripe_session_id"]:                   # never two pages that both take money
            try:
                old = billing.checkout_session(order["stripe_session_id"])
            except billing.StripeError as exc:
                if exc.status != 404:                    # 404: from before the keys were changed
                    raise
                old = {}
            if old.get("status") == "open" and old.get("url"):
                return old["url"]
            if old.get("status") == "complete" and (order["status"] == "pending_payment"
                                                    or old.get("subscription") != order["subscription"]):
                if old.get("payment_status") == "paid":
                    try:
                        subscriptions.settle(old)
                    except ProvisionError:
                        pass                             # it says so on the order
                return back + "?paid=1"
        sess = billing.create_checkout_session(
            order_id=order_id, amount_cents=order["amount_cents"], currency=order["currency"],
            monthly=bool(order["monthly"]),
            product_name=order["name"] + (f" ({size})" if (size := ordered_size(order)) else ""), success_url=back + "?paid=1", cancel_url=back)
    except RuntimeError as exc:
        db.audit("system", "stripe.error", str(exc))
        raise ProvisionError("The payment page could not be opened. Your order is saved - "
                             "try paying again from Orders.") from exc
    db.run("UPDATE orders SET stripe_session_id=? WHERE id=?", sess["id"], order_id)
    return sess["url"]


@app.get("/orders")
@login_required
def orders():
    public_only()
    if request.args.get("paid"):
        flash("Thanks! Your server is created as soon as the payment is confirmed.", "ok")
        return redirect(url_for("orders"))
    rows = with_state(db.all("SELECT o.*, l.name plan FROM orders o LEFT JOIN listings l ON l.id=o.listing_id "
                             "WHERE o.user_id=? ORDER BY o.id DESC", auth.current_user()["id"]))
    return render_template("orders.html", orders=rows, stripe=site_cfg.stripe_enabled())


def with_state(rows) -> list[dict]:
    out = []
    for o in rows:
        o = dict(o)
        if o["status"] == "active" and not o["server_id"]:       # from before deleting said so
            o["status"] = "ended"
        out.append({**o, "sub": subscriptions.describe(o), "size": ordered_size(o)})
    return out


@app.post("/orders/<int:order_id>/<any(pay, cancel, end, keep, card):action>")
@login_required
def order_action(order_id, action):
    public_only()
    order = db.one("SELECT * FROM orders WHERE id=? AND user_id=?", order_id, auth.current_user()["id"])
    if not order:
        abort(404)
    back = redirect(url_for("orders"))
    waiting = order["status"] == "pending_payment"
    can = {"pay": site_cfg.stripe_enabled(), "cancel": True} if waiting else subscriptions.describe(order)["can"]
    if not can.get(action):                      # an old page
        return back
    try:
        if action == "cancel":
            cancel_order(order_id)
        elif action == "pay":
            due = order["sub_state"] in subscriptions.UNPAID and billing.open_invoice(order["subscription"])
            if due:
                return redirect(due)
            if order["sub_state"] in subscriptions.UNPAID:
                subscriptions.about(order["subscription"])       # perhaps just paid
            else:
                return redirect(checkout(order_id))
        elif action == "card":
            return redirect(billing.card_page(order["subscription"], url_for("orders", _external=True)))
        else:
            (subscriptions.end if action == "end" else subscriptions.keep)(order)
            db.audit(actor(), f"order.{action}", f"order {order_id}")
            flash("Cancelled. You won't be charged again." if action == "end" else "Good, it goes on.", "ok")
    except ProvisionError as exc:
        flash(str(exc), "error")
    except (billing.StripeError, HosterError) as exc:
        db.audit("system", "stripe.error", f"order {order_id}: {exc}")
        flash("That didn't work, and nothing was changed. Try again in a moment.", "error")
    return back


def cancel_order(order_id):
    if db.run("UPDATE orders SET status='cancelled', updated_at=datetime('now') WHERE id=? "
              "AND status IN ('pending_payment','paid','failed')", order_id).rowcount:
        db.audit(actor(), "order.cancel", f"order {order_id}")
        flash("Order cancelled.", "ok")


@app.post("/webhook/stripe")
def stripe_webhook():
    try:
        event = billing.verify_webhook(request.get_data(),
                                       request.headers.get("Stripe-Signature", ""))
        sess, kind = event["data"]["object"], str(event.get("type"))
        int((sess.get("metadata") or {}).get("order_id") or 0)
    except (RuntimeError, ValueError, KeyError, TypeError) as exc:
        return jsonify(error=str(exc)), 400
    try:
        if kind in ("checkout.session.completed", "checkout.session.async_payment_succeeded") \
                and sess.get("payment_status") == "paid":
            subscriptions.settle(sess)
        elif kind.startswith("customer.subscription."):
            subscriptions.about(str(sess.get("id")))
    except (ProvisionError, HosterError):
        pass      # recorded on the order, or tried again soon; answering 200 stops pointless retries
    except billing.StripeError as exc:
        return jsonify(error=str(exc)), 503              # Stripe sends it again
    return jsonify(received=True)


# -------------------------------------------------------------------- admin

@app.get("/admin/hosters")
@needs("manage_hosters")
def admin_hosters():
    by_hoster: dict = {}
    for row in db.all(SERVER_SQL + "ORDER BY s.name COLLATE NOCASE"):
        by_hoster.setdefault(row["hoster_id"], []).append(decorate(row))
    rows, user = [], auth.current_user()
    for h in usable_hosters():
        state = fleet.hoster_state(h["id"])
        known = {s["hoster_server_id"] for s in by_hoster.get(h["id"], [])}
        mine = [s for s in by_hoster.get(h["id"], []) if limits.may_control(user, s)]
        rows.append({"row": h, "state": state, "servers": mine,
                     "others": len(by_hoster.get(h["id"], [])) - len(mine),
                     "unknown": [s for s in state["servers"] if s not in known]})
    return render_template("admin/hosters.html", hosters=rows)


@app.post("/admin/hosters/save")
@needs("manage_hosters")
def admin_hoster_save():
    f = {k: request.form.get(k, "").strip() for k in
         ("id", "name", "host", "port", "token", "status", "public_host", "notes")}
    try:
        name = form_name()
        port = form_int("port", 1, 65535, "Port")
        if f["status"] not in HOSTER_STATUS:
            raise ProvisionError("Choose a status.")
        for key in ("host", "public_host"):
            if (key == "host" or f[key]) and not re.fullmatch(r"[A-Za-z0-9.\-:]{1,253}", f[key]):
                raise ProvisionError("Enter an IP address or hostname, without http:// or a path.")
        reserve = {k: form_int(f"reserve_{k}", 1, 100000, label) for k, label in
                   (("threads", "Threads for the machine"), ("ram_gb", "RAM for the machine")) if f"reserve_{k}" in request.form}
        old = db.one("SELECT * FROM hosters WHERE id=?", f["id"]) if f["id"] else None
        if limits.of(auth.current_user()) and not (
                old and limits.may_use(auth.current_user(), old["id"])):
            abort(403)
        token = f["token"] or (old["token"] if old else "")
        if not token:
            raise ProvisionError("The control token is required.")
        values = (name, f["host"], port, token, f["status"], f["public_host"], f["notes"][:500])
        if old:
            db.run("UPDATE hosters SET name=?, host=?, port=?, token=?, status=?, public_host=?, "
                   "notes=? WHERE id=?", *values, old["id"])
            hid = old["id"]
        else:
            hid = db.run("INSERT INTO hosters (name, host, port, token, status, public_host, notes)"
                         " VALUES (?,?,?,?,?,?,?)", *values).lastrowid
        db.audit(actor(), "hoster.update" if old else "hoster.create",
                 f"{name} {f['host']}:{port} ({f['status']})")
        state = fleet.poll(db.one("SELECT * FROM hosters WHERE id=?", hid))
        startup = request.form.get("startup")
        if state["ok"] and startup in STARTUP and startup != state["capacity"].get("startup"):
            hoster = db.one("SELECT * FROM hosters WHERE id=?", hid)
            try:
                hoster_api.call(hoster, "POST", "/startup", body={"mode": startup}, timeout=40)
                db.audit(actor(), "hoster.startup", f"{name}: {startup}")
                fleet.poll(hoster)
            except HosterError as exc:
                flash("What starts with the machine was not changed: " + (
                    "update this hoster's files and run ./mchoster-hoster restart there first."
                    if exc.status == 404 else str(exc)), "error")
        if state["ok"] and len(reserve) == 2 and any(n != state["capacity"].get(f"reserve_{k}") for k, n in reserve.items()):
            hoster = db.one("SELECT * FROM hosters WHERE id=?", hid)
            try:
                hoster_api.call(hoster, "POST", "/reserve", body=reserve)
                db.audit(actor(), "hoster.reserve", f"{name}: {reserve['threads']} threads, {reserve['ram_gb']} GB of RAM")
                fleet.poll(hoster)
            except HosterError as exc:
                flash(f"What stays free for the machine was not changed: {exc}", "error")
        if state["ok"]:
            flash(f"{name} is connected.", "ok")
        else:
            flash(f"{name} was saved, but isn't answering: {state['error']}", "error")
    except ProvisionError as exc:
        flash(str(exc), "error")
    return redirect(url_for("admin_hosters"))


@app.post("/admin/hosters/<int:hoster_id>/delete")
@needs("manage_hosters")
def admin_hoster_delete(hoster_id):
    hoster = db.one("SELECT * FROM hosters WHERE id=?", hoster_id) or abort(404)
    if not limits.may_use(auth.current_user(), hoster_id):
        abort(403)
    if db.one("SELECT 1 FROM servers WHERE hoster_id=?", hoster_id):
        flash(f"{hoster['name']} still has servers. Delete them first.", "error")
    else:
        for l in db.all("SELECT * FROM listings"):
            ids = json.loads(l["hoster_ids"] or "[]")
            if hoster_id in ids:
                db.run("UPDATE listings SET hoster_ids=? WHERE id=?",
                       json.dumps([i for i in ids if i != hoster_id]), l["id"])
        db.run("DELETE FROM hosters WHERE id=?", hoster_id)
        db.audit(actor(), "hoster.delete", hoster["name"])
        flash(f"{hoster['name']} was removed.", "ok")
    return redirect(url_for("admin_hosters"))


@app.get("/admin/plans")
@needs("manage_listings")
def admin_plans():
    hosters = {h["id"]: h for h in db.all("SELECT * FROM hosters")}
    rows = [{**with_stock(p, None),
             "hosters": [hosters[i]["name"] for i in json.loads(p["hoster_ids"]) if i in hosters],
             "sold": db.one("SELECT COUNT(*) c FROM servers WHERE listing_id=?", p["id"])["c"]}
            for p in db.all("SELECT * FROM listings WHERE archived=0 ORDER BY price_cents, id")]
    return render_template("admin/plans.html", plans=rows)


@app.route("/admin/plans/new", methods=["GET", "POST"], defaults={"plan_id": None})
@app.route("/admin/plans/<int:plan_id>", methods=["GET", "POST"])
@needs("manage_listings")
def admin_plan_edit(plan_id):
    plan = None
    if plan_id:
        plan = db.one("SELECT * FROM listings WHERE id=? AND archived=0", plan_id) or abort(404)
    if request.method == "POST":
        try:
            f = request.form
            name = form_name()
            valid = {h["id"] for h in db.all("SELECT id FROM hosters")}
            ids = [i for i in map(int, f.getlist("hoster_ids")) if i in valid
                   and limits.may_use(auth.current_user(), i)]
            if plan:                 # hosters this admin can't use stay as they were
                ids += [i for i in json.loads(plan["hoster_ids"]) if i in valid
                        and not limits.may_use(auth.current_user(), i)]
            if f.get("sizing") == "slider":
                size = sizes.columns(sizes.read(f))
            else:
                if not sizes.MONEY.fullmatch(f.get("price", "").strip()):
                    raise ProvisionError("Enter the price like 5 or 4.99.")
                cents = round(float(f["price"].strip().replace(",", ".")) * 100)
                if 0 < cents < 50:
                    raise ProvisionError("Stripe can't charge less than $0.50. Use 0 for a free plan.")
                size = {"vcpus": form_int("vcpus", 1, 1024, "CPU threads"), "ram_gb": form_int("ram_gb", 1, 4096, "RAM"),
                        "disk_gb": form_int("disk_gb", 1, 100_000, "Disk"), "price_cents": cents, "sizes": ""}
            ticked, some = f.getlist("kind"), ""
            fixed = len(ticked) == 1 and (ticked[0] == "bedrock" or f.get("fixed") and ticked[0] in kinds.FIXABLE)
            if plan and ticked == ["keep"]:
                t = {k: plan[k] for k in ("preset", "version", "loader", "loader_version")}
                t["modpack"] = json.loads(plan["modpack"] or "null")
            elif fixed:
                t = provisioning.read_type(f)
            else:
                chosen = None if "any" in ticked else kinds.clean(ticked)
                if chosen == []:
                    raise ProvisionError("Choose at least one thing it can run.")
                t, some = {"preset": "any", "version": "", "loader": "", "loader_version": "", "modpack": None}, json.dumps(chosen) if chosen else ""
            values = dict(
                name=name, description=f.get("description", "").strip()[:500], **{
                    **t, "modpack": json.dumps(t["modpack"]) if t["modpack"] else ""}, kinds=some,
                **size,
                per_user=form_int("per_user", 0, 1000, "Servers per customer"),
                backups=form_int("backups", -1, 10_000, "Backups on the server"),
                site_backups=form_int("site_backups", -1, 10_000, "Backups on this site's machine"),
                naming=names.read(f, plan["naming"] if plan else ""),
                enabled=int(bool(f.get("enabled"))), hoster_ids=json.dumps(ids))
            if plan:
                db.run(f"UPDATE listings SET {', '.join(k + '=?' for k in values)} WHERE id=?",
                       *values.values(), plan_id)
            else:
                db.run(f"INSERT INTO listings ({', '.join(values)}) "
                       f"VALUES ({', '.join('?' * len(values))})", *values.values())
            db.audit(actor(), "plan.update" if plan else "plan.create", name)
            flash("Plan saved." if ids else "Plan saved. It is out of stock until you select a hoster for it.", "ok")
            return redirect(url_for("admin_plans"))
        except (ProvisionError, RoutingError, ValueError) as exc:
            flash(str(exc), "error")
    rows = [(h, fleet.hoster_state(h["id"])) for h in usable_hosters()]
    picked = request.form.getlist("kind") if request.form else ["any"] if not plan else ["keep"] if plan["preset"] != "any" else \
        kinds.of_plan(plan) or ["any"]
    return render_template("admin/plan_edit.html", plan=plan, hosters=rows, form=request.form, picked_kinds=picked, sizing=sizes.fields(plan, request.form),
                           selected=json.loads(plan["hoster_ids"]) if plan else [],
                           curseforge=modpacks.curseforge_enabled())


@app.post("/admin/plans/<int:plan_id>/<any(toggle, delete, recommend):action>")
@needs("manage_listings")
def admin_plan_action(plan_id, action):
    plan = db.one("SELECT * FROM listings WHERE id=?", plan_id) or abort(404)
    if action == "toggle":
        db.run("UPDATE listings SET enabled=1-enabled WHERE id=?", plan_id)
    elif action == "recommend":              # one at most; again on the same one takes it off
        db.run("UPDATE listings SET recommended=(id=? AND NOT recommended)", plan_id)
    else:  # kept for the orders and servers that refer to it
        db.run("UPDATE listings SET archived=1, enabled=0, recommended=0 WHERE id=?", plan_id)
        flash(f"{plan['name']} was deleted. Existing servers keep running.", "ok")
    db.audit(actor(), f"plan.{action}", plan["name"])
    return redirect(url_for("admin_plans"))


@app.get("/admin/orders")
@needs("manage_billing")
def admin_orders():
    return render_template("admin/orders.html", stripe=site_cfg.stripe_enabled(), orders=with_state(db.all(
        "SELECT o.*, u.username, l.name plan FROM orders o LEFT JOIN users u ON u.id=o.user_id "
        "LEFT JOIN listings l ON l.id=o.listing_id ORDER BY o.id DESC LIMIT 200")))


@app.post("/admin/orders/<int:order_id>/<any(approve, cancel, got, pause, sleep, wake):action>")
@needs("manage_billing")
def admin_order_action(order_id, action):
    if action == "cancel":
        cancel_order(order_id)
    elif action in ("sleep", "wake"):
        order = db.one("SELECT * FROM orders WHERE id=? AND status='reserved'", order_id) or abort(404)
        mode = None if action == "wake" else "admin" if request.form.get("mode") == "admin" else "owner"
        try:
            subscriptions.set_sleep(order, mode)
            db.audit(actor(), f"order.{action}", f"order {order_id}" + (f": {mode} can wake it" if mode else ""))
            flash("This room is in deep sleep. Its CPU and RAM are free for others." if mode else "The whole room is reserved again.", "ok")
        except ProvisionError as exc:
            flash(str(exc), "error")
    elif action in ("got", "pause"):
        order = db.one("SELECT * FROM orders WHERE id=?", order_id) or abort(404)
        if subscriptions.describe(order)["can"].get(action):
            db.audit(actor(), f"order.{action}", f"order {order_id}")
            (subscriptions.got_paid if action == "got" else subscriptions.pause)(order)
            order = db.one("SELECT * FROM orders WHERE id=?", order_id)
            if action == "got":
                flash(f"Paid until {subscriptions.day(order['paid_until'])}.", "ok")
            elif order["paused"]:
                flash("The server is stopped until you mark a month as paid. Its files are kept.", "ok")
            else:
                flash("The hoster can't be reached right now, so the server was not stopped.", "error")
    else:
        try:
            db.audit(actor(), "order.approve", f"order {order_id}")
            provisioning.fulfil(order_id, ("pending_payment", "paid", "failed"), paid=True)
            db.run("UPDATE orders SET paid_until=? WHERE id=? AND monthly=1 AND subscription=''",
                   subscriptions.month_after(time.time()), order_id)
            flash("The server is being created.", "ok")
        except ProvisionError as exc:
            flash(str(exc), "error")
    return redirect(url_for("admin_orders"))


@app.get("/admin/users")
@needs("manage_users", "manage_admins")
def admin_users():
    counted = ("SELECT u.*, (SELECT COUNT(*) FROM servers s WHERE s.user_id=u.id) servers "
               "FROM users u WHERE role IN ({}) ORDER BY username COLLATE NOCASE")
    return render_template(
        "admin/users.html", permissions=site_cfg.PERMISSIONS, manageable=may_manage,
        hosters=db.all("SELECT * FROM hosters ORDER BY name COLLATE NOCASE"),
        servers=db.all(SERVER_SQL + "ORDER BY s.name COLLATE NOCASE, s.id"),
        actions=site_cfg.ACTIONS, holds_all=auth.holds_all, denied=auth.denied, taken=auth.taken, may_group=may_group(), groups=groups.every(), all_groups=groups.every(), own_limits=limits.own,
        group_members=groups.members, used=limits.used, may_sign_in=auth.may_sign_in,
        everyone=db.all("SELECT id, username, group_id FROM users WHERE role='user' ORDER BY username COLLATE NOCASE") if may_group() else [],
        may_change_role=auth.may_be_admin(auth.current_user()), may_become=lambda u: auth.may_become(auth.current_user(), u), may_share=limits.sees_all(auth.current_user()), may_take_over=may_take_over,
        users=db.all(counted.format("'user'")) if has_perm("manage_users") else [],
        admins=db.all(counted.format("'admin','superadmin'")) if has_perm("manage_admins") else [])


@app.post("/admin/users/new")
@needs("manage_users")
def admin_user_new():
    try:
        user = new_account("user", (), read_limits("", "user"), read_denied(auth.denied(auth.current_user())), read_group(0))
    except LimitError as exc:
        user = flash(str(exc), "error")
    if user:
        db.audit(actor(), "user.create", user["username"])
        flash(f"{user['username']} was created.", "ok")
    return redirect(url_for("admin_users"))


def may_group() -> bool:
    """Groups give away hosters, servers and actions, so they are for who has all of those."""
    me = auth.current_user()
    return has_perm("manage_users") and limits.sees_all(me) and not auth.denied(me)


def read_group(current) -> int:
    """The group chosen in the account form."""
    chosen = request.form.get("group", "")
    if not may_group() or not chosen:
        return current
    return chosen_group["id"] if (chosen_group := groups.get(chosen)) else 0


@app.post("/admin/groups/save")
@needs("manage_users")
def admin_group_save():
    if not may_group():
        abort(403)
    f, old = request.form, None
    if f.get("id"):
        old = groups.get(f["id"]) or abort(404)
    try:
        naming = names.read(f, old["naming"] if old else "")
        known = {u["id"] for u in db.all("SELECT id FROM users WHERE role='user'")}
        gid = groups.save(old and old["id"], f.get("name", ""), limits.read(f, "user"),
                          read_denied(auth.taken(old) if old else set()), bool(f.get("sharing")),
                          {int(i) for i in f.getlist("member") if i.isascii() and i.isdigit()} & known)
        db.run("UPDATE user_groups SET naming=? WHERE id=?", naming, gid)
        new = groups.get(gid)
        db.audit(actor(), "group.update" if old else "group.create",
                 f"{new['name']}: {new['limits']} without {new['denied']}, "
                 f"{', '.join(m['username'] for m in groups.members(gid)) or 'nobody'}")
        flash(f"{new['name']} was {'saved' if old else 'created'}.", "ok")
    except (GroupError, LimitError, RoutingError) as exc:
        flash(str(exc), "error")
    return redirect(url_for("admin_users") + "#groups")


@app.post("/admin/groups/<int:group_id>/delete")
@needs("manage_users")
def admin_group_delete(group_id):
    if not may_group():
        abort(403)
    group = groups.get(group_id) or abort(404)
    groups.delete(group_id)
    db.audit(actor(), "group.delete", group["name"])
    flash(f"{group['name']} was deleted. Its members keep their accounts and servers.", "ok")
    return redirect(url_for("admin_users") + "#groups")


def grantable_perms() -> list[str]:
    """Admins can only pass on permissions they hold themselves."""
    asked = set(request.form.getlist("perms"))
    return [p for p in site_cfg.ALL_PERMISSIONS if p in asked and has_perm(p)]


def gives_everything() -> bool:
    """"Everything" in the form of an admin: every permission, no limits, nothing taken away.
    Only who has all of that can give it."""
    return bool(request.form.get("everything")) and auth.holds_all(auth.current_user())


ALL_OF_IT = ([site_cfg.EVERYTHING, *site_cfg.ALL_PERMISSIONS], json.dumps({"all": True}), [])       # perms, limits, denied


def read_limits(current, role="admin") -> str:
    """Limits from the form. Only admins who control every server themselves can hand out
    hosters and servers, or an allowance could be passed on again and again."""
    if not limits.sees_all(auth.current_user()) or not request.form.get("limits"):
        return current
    return limits.read(request.form, role)


def read_denied(current) -> list[str]:
    """What the form takes away. Nobody can give what was taken from themselves."""
    mine, left = auth.denied(auth.current_user()), request.form.getlist("action")
    if not request.form.get("actions"):
        return sorted(current)
    return [a for a in site_cfg.ACTIONS if (a in current if a in mine else a not in left)]


@app.post("/admin/admins/new")
@needs("manage_admins")
def admin_admin_new():
    try:
        given = ALL_OF_IT if gives_everything() else (grantable_perms(), read_limits(limits.NOTHING), read_denied(auth.denied(auth.current_user())))
        if user := new_account("admin", *given):
            db.audit(actor(), "admin.create", f"{user['username']}: {user['perms']} {user['limits']} without {user['denied']}")
            flash(f"{user['username']} was created.", "ok")
    except LimitError as exc:
        flash(str(exc), "error")
    return redirect(url_for("admin_users"))


def may_manage(target) -> bool:
    """Never themselves or the superadmin, and no admin who holds more than they do."""
    me = auth.current_user()
    needed = "manage_users" if target["role"] == "user" else "manage_admins"
    return not (target["role"] == "superadmin" or target["id"] == me["id"] or not has_perm(needed)
                or auth.perms(target) - auth.perms(me)
                or (target["role"] == "admin" and limits.of(me) and limits.hands_out(target)))


def may_take_over(target) -> bool:
    """Setting someone's password is as good as being them."""
    me = auth.current_user()
    return may_manage(target) and not auth.denied(me) - auth.denied(target) and not (
        target["role"] == "user" and limits.hands_out(target) and not limits.sees_all(me))


def manageable(user_id):
    """An account the current admin may change."""
    target = db.one("SELECT * FROM users WHERE id=?", user_id) or abort(404)
    if not may_manage(target):
        abort(403)
    return target


@app.post("/admin/users/<int:user_id>/role")
@needs("manage_admins")
def admin_user_role(user_id):
    """Make an admin of a user, or a user of an admin."""
    target = manageable(user_id)
    if not auth.may_be_admin(auth.current_user()):
        abort(403)
    name = target["username"]
    # Never leave "no limits" behind by accident: for an admin, that is what an empty entry means.
    own = json.dumps(limits.own(target))
    if target["role"] == "user":
        if not may_take_over(target):
            abort(403)
        try:
            granted, limited, without = ALL_OF_IT if gives_everything() else (grantable_perms(), read_limits(own), sorted(auth.denied(target)))
        except LimitError as exc:
            flash(str(exc), "error")
            return redirect(url_for("admin_users"))
        db.together(*groups.moving(user_id, 0), ("UPDATE users SET role='admin', perms=?, limits=?, denied=? WHERE id=? AND role='user'",
                                                 json.dumps(granted), limited, json.dumps(without), user_id))
        db.audit(actor(), "user.promote", f"{name}: {json.dumps(granted)} {limited}")
        flash(f"{name} is an admin now.", "ok")
    else:
        db.run("UPDATE users SET role='user', perms='[]', limits=?, group_id=0 WHERE id=? AND role='admin'", own, user_id)
        db.audit(actor(), "user.demote", name)
        flash(f"{name} is a regular user now, and keeps their servers.", "ok")
    return redirect(url_for("admin_users"))


@app.post("/admin/users/<int:user_id>/<any(toggle, password, perms, delete):action>")
@needs("manage_users", "manage_admins")
def admin_user_action(user_id, action):
    target = manageable(user_id)
    name = target["username"]
    if action == "toggle":
        db.run("UPDATE users SET disabled=1-disabled WHERE id=?", user_id)
        flash(f"{name} was {'enabled' if target['disabled'] else 'disabled'}.", "ok")
    elif action == "password":
        if not may_take_over(target):
            abort(403)
        password = request.form.get("password", "")
        if len(password) < 8:
            flash("Passwords need at least 8 characters.", "error")
            return redirect(url_for("admin_users"))
        db.run("UPDATE users SET password_hash=? WHERE id=?", auth.hash_password(password), user_id)
        flash(f"{name} has a new password and was signed out everywhere.", "ok")
    elif action == "perms":
        try:
            granted, limited, without = ALL_OF_IT if target["role"] == "admin" and gives_everything() else (
                grantable_perms() if target["role"] == "admin" else [], read_limits(target["limits"], target["role"]), read_denied(auth.taken(target)))
            without = json.dumps(without)
            group_id, naming = read_group(target["group_id"]), names.read(request.form, target["naming"])
        except (LimitError, RoutingError) as exc:
            flash(str(exc), "error")
            return redirect(url_for("admin_users"))
        db.run("UPDATE users SET naming=?, perms=?, limits=?, denied=? WHERE id=?", naming,
               json.dumps(granted), limited, without, user_id)
        if target["role"] == "user" and group_id != target["group_id"]:
            db.together(*groups.moving(user_id, group_id))
            db.audit(actor(), "user.group", f"{name}: {(groups.get(group_id) or {'name': 'none'})['name']}")
        name_and = name + (": everything" if site_cfg.EVERYTHING in granted else f": {limited}" if limited != target["limits"] else "") + (
            f" without {without}" if without != target["denied"] else "")
        flash(f"Saved for {name}.", "ok")
        db.audit(actor(), "user.perms", name_and)
        return redirect(url_for("admin_users"))
    else:
        if db.one("SELECT 1 FROM servers WHERE user_id=?", user_id):
            flash(f"{name} still has servers. Delete those or give them to somebody else first, or disable the account.", "error")
            return redirect(url_for("admin_users"))
        if db.one("SELECT 1 FROM orders WHERE user_id=?", user_id):
            flash(f"{name} has order history, which is kept. Disable the account instead.", "error")
            return redirect(url_for("admin_users"))
        db.run("DELETE FROM users WHERE id=?", user_id)
        flash(f"{name} was deleted.", "ok")
    db.audit(actor(), f"user.{action}", name)
    return redirect(url_for("admin_users"))


@app.get("/admin/settings")
@needs("manage_settings", "manage_billing")
def admin_settings():
    cfg = site_cfg.load()
    return render_template(
        "admin/settings.html", mode=site_cfg.mode(), open=cfg.get("registration_open", True),
        captcha=site_cfg.captcha(),
        saved={k: bool(cfg.get(k)) for k in
               ("curseforge_key", "stripe_secret", "stripe_webhook_secret")},
        webhook_url=url_for("stripe_webhook", _external=True), autostart=site_cfg.autostart(),
        may_choose_folders=may_choose_folders(), backup_dir=cfg.get("backup_dir", ""),
        usual_folder=str(backups.standard_folder()), theme=theme.current(), funny=theme.funny(),
        broken=broken.current(), own_look=theme.own(auth.current_user()), **LOOK_FIELDS)


def update_secrets(*keys):
    """Saved secrets are never shown; an empty field keeps what is stored."""
    changes = {k: request.form[k].strip() for k in keys if request.form.get(k, "").strip()}
    changes.update({k: "" for k in keys if request.form.get(f"clear_{k}")})
    site_cfg.update(**changes)


@app.post("/admin/settings/<any(general, startup, curseforge, stripe, backups, theme, broken):section>")
@needs("manage_settings", "manage_billing")
def admin_settings_save(section):
    if not has_perm("manage_billing" if section == "stripe" else "manage_settings"):
        abort(403)
    if section == "general":
        mode = request.form.get("mode")
        if mode not in ("public", "homelab"):
            abort(400)
        site_cfg.update(mode=mode, registration_open=bool(request.form.get("registration_open")),
                        captcha=bool(request.form.get("captcha")),
                        billing="once" if request.form.get("billing") == "once" else "monthly")
    elif section == "startup":
        try:
            site_cfg.autostart("on" if request.form.get("autostart") else "off")
        except RuntimeError as exc:
            flash(f"Not saved. {exc}", "error")
            return redirect(url_for("admin_settings"))
    elif section == "backups":
        if not may_choose_folders():
            abort(403)
        try:
            site_cfg.update(backup_dir=backups.clean_folder(request.form.get("backup_dir", "")))
        except BackupError as exc:
            flash(f"Not saved. {exc}", "error")
            return redirect(url_for("admin_settings"))
    elif section == "theme":
        try:
            if request.form.get("reset"):
                site_cfg.update(theme={}, funny=False)
            else:
                site_cfg.update(theme=theme.read(request.form), funny=theme.read_funny(request.form))
        except theme.ThemeError as exc:
            flash(f"Not saved. {exc}", "error")
            return redirect(url_for("admin_settings"))
    elif section == "broken":
        try:
            site_cfg.update(broken_mods=broken.read(request.form))
        except broken.ListError as exc:
            flash(f"Not saved. {exc}", "error")
            return redirect(url_for("admin_settings"))
    elif section == "curseforge":
        key = request.form.get("curseforge_key", "").strip()
        if key and not request.form.get("clear_curseforge_key"):
            try:
                problem = modpacks.key_problem(key)
            except PackError as exc:
                problem = f"The key could not be checked: {exc}. Try again in a moment."
            if problem:
                flash(f"Not saved. {problem}", "error")
                return redirect(url_for("admin_settings"))
        update_secrets("curseforge_key")
    else:
        update_secrets("stripe_secret", "stripe_webhook_secret")
    db.audit(actor(), "settings.update", section)
    flash("Settings saved.", "ok")
    return redirect(url_for("admin_settings"))


@app.get("/admin/update")
@needs("manage_settings")
def admin_update():
    if not may_update_all(auth.current_user()):
        abort(403)
    return render_template("admin/update.html", machines=updates.machines(), target=updates.target(),
                           latest=updates.latest(), run=updates.progress(), pending=updates.pending(),
                           routed=routing.settings()["mode"] != "external")


@app.get("/api/update")
@needs("manage_settings")
def api_update():
    if not may_update_all(auth.current_user()):
        abort(403)
    return jsonify(run=updates.progress(), version=updates.VERSION)


@app.post("/admin/update/<any(check, start):action>")
@needs("manage_settings")
def admin_update_action(action):
    if not may_update_all(auth.current_user()):
        abort(403)
    try:
        if action == "check":
            updates.check()
            fleet.poll_all()
            if not updates.pending():
                flash("You have the newest version.", "ok")
        else:
            updates.begin(bool(request.form.get("router")), actor())
    except (UpdateError, OSError) as exc:
        flash(str(exc), "error")
    return redirect(url_for("admin_update"))


@app.get("/admin/audit")
@needs("view_audit")
def admin_audit():
    return render_template("admin/audit.html", rows=db.all(
        "SELECT * FROM audit_log ORDER BY id DESC LIMIT 300"))


# ------------------------------------------------------ public server pages

def has_pack(row) -> bool:
    return pages.settings(row)["pack"] and row["preset"] not in fleet.WITHOUT_MODS


@app.get("/<path:path>")
def server_page(path):
    """The page a server gets under Routing > Server addresses, and the parts of its map.
    Anyone with the link can see it, so it shows only what its owner chose."""
    path, part = pages.split(path.rstrip("/"))
    row = db.one(SERVER_SQL + "WHERE s.web_page!='' AND s.web_page=?",
                 f"{re.sub(r':[0-9]+$', '', request.host).lower()}/{path}")
    show = pages.settings(row)["show"] if row else "off"
    players_pack = part in ("modpack", "modpack.json")
    if show == "off" or part and (not has_pack(row) if players_pack else show != "live" if part == "live.json" else show not in pages.MAPS):
        abort(404)
    if not part:
        return render_template("server_map.html" if show in pages.MAPS else "server_page.html",
                               srv=decorate(row), path="/" + path, has_pack=has_pack(row))
    remote = Remote(db.one("SELECT * FROM hosters WHERE id=?", row["hoster_id"]), row["hoster_server_id"])
    try:
        if part == "modpack":
            return send_players_pack(decorate(row), remote)
        if players_pack:
            state = packs.players(decorate(row), remote)
            return jsonify(state=state["state"], size=state["size"], kind=state["kind"])
        if part == "map.json":
            return jsonify(**pages.world(row["id"], remote), **pages.now(decorate(row)))
        if part == "live.json":
            answer = jsonify(pages.live(decorate(row), remote))
            answer.headers["Cache-Control"] = "no-store"
            return answer
        biomes = part.startswith("biomes/")
        with remote.biomes(part[7:-5]) if biomes else remote.tile(part) as resp:
            picture = Response(resp.read(), mimetype="application/json" if biomes else "image/png")
    except HosterError as exc:
        abort(404 if exc.status == 404 else 502)
    if request.args.get("v"):                       # another one gets another address
        picture.headers["Cache-Control"] = "private, max-age=604800"
    return picture


# ---------------------------------------------------------------------- run

def main():
    port = site_cfg.port()
    fleet.start()
    routing.start()
    copies.start()
    backups.start()
    subscriptions.start()
    imports.start()
    updates.start()
    webhooks.start()
    # Read every page now: during an update the files change before this program does.
    for name in app.jinja_env.list_templates():
        app.jinja_env.get_template(name)
    try:
        from waitress import serve
    except ImportError:
        print(f"[site] waitress is missing - using the development server on :{port}", flush=True)
        app.run(host="0.0.0.0", port=port, threaded=True)
        return
    print(f"[site] serving on http://0.0.0.0:{port}", flush=True)
    serve(app, host="0.0.0.0", port=port, threads=24, ident=None,
          max_request_body_size=1 << 30, channel_timeout=900,
          clear_untrusted_proxy_headers=False)      # RealVisitor decides which to believe


if __name__ == "__main__":
    main()
