"""What an account may use: how many servers, which hosters, how much of each.

Stored as JSON on the account. For admins, no entry or {"all": true} means no limits,
and the first admin never has any. A regular user has nothing unless it is given here;
what they buy as a plan is theirs besides. Otherwise:

  {"max_servers": 3, "servers": [12],
   "hosters": {"2": {"threads": 8, "ram_gb": 32, "disk_gb": 0}}}

0 means "as much as you like". Hosters that aren't listed can't be used, and an
account with limits only sees the servers it made and the ones listed. Ids are
never reused, so access to a deleted server simply ends.
"""
import json

import auth
import db

PARTS = (("threads", "vcpus", "CPU threads"), ("ram_gb", "ram_gb", "GB of RAM"),
         ("disk_gb", "disk_gb", "GB of disk"))


NOTHING = json.dumps({"max_servers": 0, "servers": [], "hosters": {}})


class LimitError(RuntimeError):
    pass


def of(user) -> dict | None:
    """This account's limits, or None if it has none."""
    if user["role"] == "superadmin":
        return None
    data = json.loads(user["limits"] or "null")
    if user["role"] == "user":
        return data if data and "hosters" in data else json.loads(NOTHING)
    return None if not data or data.get("all") else data


def may_use(user, hoster_id) -> bool:
    limits = of(user)
    return limits is None or str(hoster_id) in limits["hosters"]


def sees_all(user) -> bool:
    return auth.has_perm("manage_servers", user) and of(user) is None


def shared_with(user) -> list[int]:
    """Servers of others this admin was given."""
    return (of(user) or {}).get("servers", [])


def may_control(user, server) -> bool:
    return server["user_id"] == user["id"] or sees_all(user) or server["id"] in shared_with(user)


def may_create(user) -> bool:
    """Make servers without a plan."""
    return auth.can("create", user) and (
        auth.has_perm("manage_servers", user) or user["role"] == "user" and bool(of(user)["hosters"]))


def may_delete(user, server) -> bool:
    """A regular user who was given access to someone's server can't delete it."""
    return auth.can("delete", user) and (user["role"] != "user" or server["user_id"] == user["id"])


def may_resize(user, server) -> bool:
    """With limits, only their own ones, and not what was bought as a plan."""
    return auth.can("resources", user) and (sees_all(user) or (
        server["user_id"] == user["id"] and not server["listing_id"] and may_use(user, server["hoster_id"])
        and (user["role"] == "user" or auth.has_perm("manage_servers", user))))


def _counted(user) -> str:
    return "user_id=?" + (" AND listing_id IS NULL" if user["role"] == "user" else "")


def left(user, hoster_id) -> dict:
    """What remains on one hoster: {"threads": 4, "ram_gb": None (no limit), ...}"""
    limits = of(user)
    if limits is None:
        return dict.fromkeys(("threads", "ram_gb", "disk_gb"))
    allowed = limits["hosters"].get(str(hoster_id))
    if allowed is None:
        return {"threads": 0, "ram_gb": 0, "disk_gb": 0}
    used = db.one("SELECT COALESCE(SUM(vcpus),0) vcpus, COALESCE(SUM(ram_gb),0) ram_gb, "
                  f"COALESCE(SUM(disk_gb),0) disk_gb FROM servers WHERE {_counted(user)} AND hoster_id=?",
                  user["id"], hoster_id)
    return {key: max(0, allowed[key] - used[column]) if allowed.get(key) else None
            for key, column, _ in PARTS}


def problem(user, hoster, vcpus, ram_gb, disk_gb, plan=False, server=None) -> str | None:
    """Why this account can't add a server of this size there, or give `server` this size,
    if it can't."""
    limits = of(user)
    if limits is None or plan and user["role"] == "user":
        return None
    if not may_use(user, hoster["id"]):
        return f"Your account can't use {hoster['name']}."
    if limits["max_servers"] and not server:
        have = db.one(f"SELECT COUNT(*) c FROM servers WHERE {_counted(user)}", user["id"])["c"]
        if have >= limits["max_servers"]:
            return f"Your account can have {limits['max_servers']} " \
                   f"server{'s' if limits['max_servers'] > 1 else ''}, and has {have}."
    size = {"threads": vcpus, "ram_gb": ram_gb, "disk_gb": disk_gb}
    rest = left(user, hoster["id"])
    for key, column, label in PARTS:
        extra = size[key] - (server[column] if server else 0)
        if rest[key] is not None and extra > rest[key]:
            return f"Your account has {rest[key]} {label} left on {hoster['name']}. " \
                   f"This needs {extra}{' more' if server else ''}."
    return None


def read(form, role="admin") -> str:
    """The limits from the account form, as stored."""
    if form.get("lim_all") and role == "admin":
        return json.dumps({"all": True})

    def number(name):
        text = form.get(name, "").strip() or "0"
        if not text.isascii() or not text.isdigit() or int(text) > 100_000:
            raise LimitError("Limits are whole numbers, and 0 means no limit.")
        return int(text)

    def known(name, table):
        ids = {r["id"] for r in db.all(f"SELECT id FROM {table}")}
        return [int(i) for i in form.getlist(name) if i.isdigit() and int(i) in ids]
    return json.dumps({
        "max_servers": number("lim_max"), "servers": known("lim_server", "servers"),
        "hosters": {str(h): {key: number(f"lim_{key}_{h}") for key, _, _ in PARTS}
                    for h in known("lim_hoster", "hosters")}})


def hands_out(user) -> bool:
    """Whether an account's limits give it anything beyond its own servers."""
    limits = of(user)
    return limits is None or bool(limits["hosters"] or limits["servers"])
