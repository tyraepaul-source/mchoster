"""Site configuration: <project>/site/config.json (created by ./mchoster-site)."""
import json
import os
import re
import secrets
import subprocess
import threading
from pathlib import Path

SITE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = SITE_DIR.parent
CONFIG_PATH = SITE_DIR / "config.json"
DATA_DIR = PROJECT_DIR / "site-data"
DB_PATH = DATA_DIR / "mchoster.db"

DEFAULT_PORT = 24422

PERMISSIONS = {
    "manage_servers": ("Servers", "Create servers, and control the ones their limits allow"),
    "manage_hosters": ("Hosters", "Edit and remove the hosters they may use, and add new ones if they have no limits"),
    "manage_listings": ("Plans", "Create and edit the plans customers can order"),
    "manage_billing": ("Orders and payments", "Approve orders and change Stripe keys"),
    "manage_users": ("Users", "Create, disable and delete users who aren't admins"),
    "manage_admins": ("Admins", "Create admins with permissions they hold themselves. Together with Users: make admins of users, and back"),
    "manage_settings": ("Settings", "Change site mode, registration and integrations"),
    "manage_routing": ("Routing", "Send domains to any device this machine can reach"),
    "view_audit": ("Audit log", "See who did what"),
}
ALL_PERMISSIONS = list(PERMISSIONS)
EVERYTHING = "*"          # in users.perms: also the ones later versions add

# What an account can do with the servers it has access to. Everything, unless some are
# taken away (`users.denied`), so accounts from before and new actions need nothing.
ACTIONS = {
    "create": ("Create servers", "Make new ones, or order them"),
    "delete": ("Delete servers", "With the world and all backups"),
    "power": ("Start and stop", "Also restart, and accept Minecraft's terms"),
    "console": ("Use the console", "Send commands. Without this they can still read it"),
    "files": ("Files", "See, download, change and delete them. This also reaches settings, mods, plugins and data packs"),
    "mods": ("Mods, plugins and data packs", "Add, update, turn off and remove them"),
    "backups": ("Backups and export", "Make, download, delete and go back to them"),
    "settings": ("Settings", "Name, game settings, server software and public page"),
    "resources": ("Size and copies", "Change CPU, RAM and disk, duplicate, and move between hosters"),
    "share": ("Share and give away", "Share their servers with their group, and make somebody else the owner"),
}


_lock = threading.Lock()


def load() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    return json.loads(CONFIG_PATH.read_text())


def update(**changes) -> None:
    """Merge into config.json atomically, readable only by this user."""
    with _lock:
        cfg = {**load(), **changes}
        tmp = CONFIG_PATH.with_suffix(".tmp")
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump(cfg, fh, indent=2)
        os.replace(tmp, CONFIG_PATH)


def get(key, default=None):
    return load().get(key, default)


def port() -> int:
    return int(get("port", DEFAULT_PORT))


def autostart(wish="status") -> str:
    """Whether the site starts with this machine: on, off or unavailable. With
    "on" or "off" as the wish, change it; raises RuntimeError if that fails."""
    try:
        r = subprocess.run([str(PROJECT_DIR / "mchoster-site"), "autostart", wish], capture_output=True,
                           text=True, timeout=30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        if wish == "status":
            return "unavailable"
        raise RuntimeError("mchoster-site could not be run.") from exc
    if wish == "status":
        return r.stdout.strip() if r.returncode == 0 else "unavailable"
    if r.returncode:
        raise RuntimeError(re.sub(r"\x1b\[[\d;]*m|^\[site\] ", "", r.stderr).strip()[-300:])
    return wish


def secret_key() -> str:
    if not get("secret_key"):
        update(secret_key=secrets.token_hex(32))
    return get("secret_key")


def mode() -> str:
    """'public' (sell servers to registered users) or 'homelab'
    (only admins, and users with a hoster, a server or a group, can sign in at all)."""
    return get("mode", "public")


def homelab() -> bool:
    return mode() == "homelab"


def registration_open() -> bool:
    return not homelab() and bool(get("registration_open", True))


def captcha() -> bool:
    """Whether people have to type letters from a picture to sign up."""
    return bool(get("captcha", False))


def monthly() -> bool:
    """Whether new orders are paid every month, or once."""
    return get("billing", "monthly") != "once"


def stripe_enabled() -> bool:
    return bool(get("stripe_secret", "") and get("stripe_webhook_secret", ""))
