"""Passwords, sessions, permissions, CSRF and login throttling."""
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from functools import wraps

from flask import abort, g, redirect, request, session, url_for

import config as site_cfg
import db
import limits

ITERATIONS = 600_000
USERNAME = re.compile(r"[A-Za-z0-9_.\-]{3,32}")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS)
    return f"pbkdf2${ITERATIONS}${salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        _, iters, salt, digest = stored.split("$")
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iters))
        return hmac.compare_digest(actual.hex(), digest)
    except ValueError:
        return False


_DUMMY = hash_password(secrets.token_hex(8))


# ----------------------------------------------------------------- sessions

def _stamp(user) -> str:
    """Changes with the password, so changing it signs out other sessions."""
    return hashlib.sha256(user["password_hash"].encode()).hexdigest()[:20]


def may_sign_in(user) -> bool:
    return not user["disabled"] and (is_admin(user) or not site_cfg.homelab() or limits.hands_out(user))


def current_user():
    if "user" not in g:
        user = db.one("SELECT * FROM users WHERE id=?", session.get("user_id") or 0)
        ok = user and may_sign_in(user) and session.get("stamp") == _stamp(user)
        g.user = user if ok else None
    return g.user


def authenticate(username: str, password: str):
    user = db.one("SELECT * FROM users WHERE username=?", username)
    # Hash either way so response time doesn't reveal which names exist.
    ok = check_password(password, user["password_hash"] if user else _DUMMY)
    return user if ok and user else None


def login(user):
    session.clear()
    session.permanent = True
    session["user_id"], session["stamp"] = user["id"], _stamp(user)
    g.pop("user", None)
    db.run("UPDATE users SET last_login=datetime('now') WHERE id=?", user["id"])


# -------------------------------------------------------------- permissions

def is_admin(user) -> bool:
    return bool(user) and user["role"] in ("admin", "superadmin")


def perms(user) -> set[str]:
    if not is_admin(user):
        return set()
    if user["role"] == "superadmin":
        return set(site_cfg.ALL_PERMISSIONS)
    return set(json.loads(user["perms"] or "[]")) & set(site_cfg.ALL_PERMISSIONS)


def has_perm(perm: str, user=None) -> bool:
    return perm in perms(user or current_user())


def denied(user) -> set[str]:
    """What was taken away from this account, of config.ACTIONS."""
    if user["role"] == "superadmin":
        return set()
    return set(json.loads(user["denied"] or "[]")) & set(site_cfg.ACTIONS)


def can(action: str, user=None) -> bool:
    return action not in denied(user or current_user())


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user():
            if request.path.startswith("/api/"):
                abort(401)
            here = request.full_path.rstrip("?") if request.method == "GET" else None
            return redirect(url_for("login", next=here))
        return view(*args, **kwargs)
    return wrapped


def needs(*any_of):
    """Require an admin holding at least one of the given permissions."""
    def decorator(view):
        @wraps(view)
        @login_required
        def wrapped(*args, **kwargs):
            if not perms(current_user()) & set(any_of):
                abort(403)
            return view(*args, **kwargs)
        return wrapped
    return decorator


# --------------------------------------------------------------------- csrf

def csrf_token() -> str:
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


def check_csrf():
    sent = request.headers.get("X-CSRF-Token") or request.form.get("csrf") or ""
    if not hmac.compare_digest(sent.encode(), session.get("csrf", "\0").encode()):
        abort(400, "This page was open for too long. Reload it and try again.")


# ----------------------------------------------------------------- throttle

class Throttle:
    """At most ``limit`` failures per key in ``window`` seconds."""

    def __init__(self, limit, window):
        self.limit, self.window = limit, window
        self._hits: dict = {}
        self._lock = threading.Lock()

    def _recent(self, key):
        cutoff = time.time() - self.window
        return [t for t in self._hits.get(key, []) if t > cutoff]

    def blocked(self, key) -> bool:
        with self._lock:
            return len(self._recent(key)) >= self.limit

    def hit(self, key):
        with self._lock:
            if len(self._hits) > 10_000:
                self._hits = {k: r for k in self._hits if (r := self._recent(k))}
            self._hits[key] = [*self._recent(key), time.time()]

    def clear(self, key):
        with self._lock:
            self._hits.pop(key, None)


login_throttle = Throttle(8, 600)
register_throttle = Throttle(5, 3600)
captcha_throttle = Throttle(20, 600)
