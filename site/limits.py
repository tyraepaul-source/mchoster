"""What an account may use: how many servers, which hosters, how much of each.

Stored as JSON on the account. For admins, no entry or {"all": true} means no limits,
and the first admin never has any. A regular user has nothing unless it is given here;
what they buy as a plan is theirs besides. Otherwise:

  {"max_servers": 3, "servers": [12],
   "hosters": {"2": {"threads": 8, "ram_gb": 32, "disk_gb": 0}},
   "kinds": ["vanilla", "paper"]}                  (see kinds.py; without it, all)

0 means "as much as you like". Hosters that aren't listed can't be used, and an
account with limits only sees the servers it made and the ones listed. Ids are
never reused, so access to a deleted server simply ends.

Somebody in a group (see groups.py) has the group's limits instead of their own, used up by
all its members together, and can use the servers given to the group besides their own.
"""
import json

import auth
import db
import groups
import kinds as server_kinds

PARTS = (("threads", "vcpus", "CPU threads"), ("ram_gb", "ram_gb", "GB of RAM"),
         ("disk_gb", "disk_gb", "GB of disk"))


NOTHING = json.dumps({"max_servers": 0, "servers": [], "hosters": {}})


class LimitError(RuntimeError):
    pass


def own(user) -> dict:
    """What a regular user was given themselves, not by their group."""
    data = json.loads(user["limits"] or "null")
    return data if data and "hosters" in data else json.loads(NOTHING)


def of(user) -> dict | None:
    """This account's limits, or None if it has none."""
    if user["role"] == "superadmin":
        return None
    if user["role"] == "user":
        mine = own(user)
        if not (group := groups.of(user)):
            return mine
        given = json.loads(group["limits"])
        return {**given, "servers": sorted({*given["servers"], *mine["servers"]})}
    data = json.loads(user["limits"] or "null")
    return None if not data or data.get("all") else data


def may_use(user, hoster_id) -> bool:
    limits = of(user)
    return limits is None or str(hoster_id) in limits["hosters"]


def kinds(user) -> list[str] | None:
    """The kinds of server this account may create, or None for all."""
    return (of(user) or {}).get("kinds")


def sees_all(user) -> bool:
    return auth.has_perm("manage_servers", user) and of(user) is None


def shared_with(user) -> list[int]:
    """Servers of others this admin was given."""
    return (of(user) or {}).get("servers", [])


def in_group(user, server) -> bool:
    """Whether its owner shares it with this user: with their whole group, or with some in it."""
    return bool(user["role"] == "user" and user["group_id"] and server["owner_group"] == user["group_id"]
                and (server["shared"] or db.one("SELECT 1 FROM server_shares WHERE server_id=? AND user_id=?", server["id"], user["id"]))
                and groups.of(user)["sharing"])


def may_control(user, server) -> bool:
    return server["user_id"] == user["id"] or sees_all(user) or server["id"] in shared_with(user) \
        or in_group(user, server)


def may_hand_over(user, server) -> bool:
    """Share it with the owner's group, or make somebody else the owner."""
    return auth.can("share", user) and (server["user_id"] == user["id"] or sees_all(user))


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


def used(hoster_id=None, user_id=None, group_id=None) -> dict:
    """What the servers of an account or a whole group take up. Plans are only counted for admins, and
    of a server in deep sleep only the disk."""
    who = "u.group_id=? AND u.role='user' AND s.listing_id IS NULL" if group_id else \
        "u.id=? AND (u.role!='user' OR s.listing_id IS NULL)"
    return dict(db.one(
        "SELECT COUNT(*) servers, COALESCE(SUM(CASE s.asleep WHEN '' THEN s.vcpus END),0) threads, "
        "COALESCE(SUM(CASE s.asleep WHEN '' THEN s.ram_gb END),0) ram_gb, "
        f"COALESCE(SUM(s.disk_gb),0) disk_gb FROM servers s JOIN users u ON u.id=s.user_id WHERE {who}"
        + (" AND s.hoster_id=?" if hoster_id else ""), group_id or user_id, *([hoster_id] if hoster_id else [])))


def _who(user) -> dict:
    group = groups.of(user)
    return {"group_id": group["id"]} if group else {"user_id": user["id"]}


def left(user, hoster_id) -> dict:
    """What remains on one hoster: {"threads": 4, "ram_gb": None (no limit), ...}"""
    limits = of(user)
    if limits is None:
        return dict.fromkeys(("threads", "ram_gb", "disk_gb"))
    allowed = limits["hosters"].get(str(hoster_id))
    if allowed is None:
        return {"threads": 0, "ram_gb": 0, "disk_gb": 0}
    taken = used(hoster_id, **_who(user))
    return {key: max(0, allowed[key] - taken[key]) if allowed.get(key) else None for key, _, _ in PARTS}


def problem(user, hoster, vcpus, ram_gb, disk_gb, plan=False, server=None) -> str | None:
    """Why this account can't add a server of this size there, or give `server` this size,
    if it can't."""
    limits = of(user)
    if limits is None or plan and user["role"] == "user":
        return None
    whose = "Your group" if groups.of(user) else "Your account"
    if not may_use(user, hoster["id"]):
        return f"{whose} can't use {hoster['name']}."
    if limits["max_servers"] and not server:
        have = used(**_who(user))["servers"]
        if have >= limits["max_servers"]:
            return f"{whose} can have {limits['max_servers']} " \
                   f"server{'s' if limits['max_servers'] > 1 else ''}, and has {have}."
    size = {"threads": vcpus, "ram_gb": ram_gb, "disk_gb": disk_gb}
    rest = left(user, hoster["id"])
    for key, column, label in PARTS:
        extra = size[key] - (server[column] if server else 0)
        if rest[key] is not None and extra > rest[key]:
            return f"{whose} has {rest[key]} {label} left on {hoster['name']}. " \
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
    chosen = server_kinds.clean(form.getlist("lim_kind")) if form.get("lim_kinds") else None
    return json.dumps({
        **({"kinds": chosen} if chosen is not None else {}),
        "max_servers": number("lim_max"), "servers": known("lim_server", "servers"),
        "hosters": {str(h): {key: number(f"lim_{key}_{h}") for key, _, _ in PARTS}
                    for h in known("lim_hoster", "hosters")}})


def hands_out(user) -> bool:
    """Whether an account has anything to use here besides plans."""
    limits = of(user)
    return limits is None or bool(limits["hosters"] or limits["servers"] or groups.of(user))


def owns(user) -> bool:
    """Whether they have a server that isn't a plan, for example because somebody gave it to them."""
    return bool(db.one("SELECT 1 FROM servers WHERE user_id=? AND listing_id IS NULL", user["id"]))
