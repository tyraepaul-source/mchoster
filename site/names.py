"""Who decides what a server's address is called.

By default an address is made from the rule under Routing > Addresses. A plan, a group or a
user can have a rule of their own, or be allowed to choose the first part of the address
themselves. The most personal one counts: the user's, then the plan's, then the group's,
then what goes for everyone. An admin can also give a server any complete addresses.

Stored as JSON in `naming`: {"own": may they choose, "pattern": the rule, '' = the usual one}.
"""
import json
import re

import db
import routing
from routing import RoutingError

CHOICES = {"": ("As usual", "Whatever goes for everyone, their group or their plan"),
           "given": ("Given by mchoster", "They can't change it"),
           "own": ("They choose the name", "Only the part before your domain")}
# Names that people would take for something official, or that a domain often needs itself.
RESERVED = set("www mail smtp imap pop ftp ssh vpn dns ns ns1 ns2 mx api app admin root support help staff team official "
               "status billing pay shop store login account accounts panel dashboard mchoster minecraft mojang".split())
NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?")

SQL = ("SELECT s.*, u.username owner, u.naming user_naming, g.name owner_group_name, g.naming group_naming, l.naming plan_naming "
       "FROM servers s JOIN users u ON u.id=s.user_id LEFT JOIN user_groups g ON g.id=u.group_id AND u.role='user' "
       "LEFT JOIN listings l ON l.id=s.listing_id ")


def read(form, current="") -> str:
    """The rule from the form of a user, group or plan."""
    if not form.get("naming"):
        return current
    mode = form.get("name_mode", "")
    if mode not in CHOICES or not mode:
        return ""
    return json.dumps({"own": mode == "own", "pattern": routing.clean_join_pattern(form.get("name_pattern", ""))})


def shown(naming) -> dict:
    """The same, for the form."""
    rule = json.loads(naming or "null")
    return {"mode": "" if rule is None else "own" if rule["own"] else "given", "pattern": rule["pattern"] if rule else ""}


def rule(row) -> dict:
    """What counts for a server from SQL above: {"own", "pattern"}"""
    usual = routing.settings()
    for key in ("user_naming", "plan_naming", "group_naming"):
        if row[key]:
            found = json.loads(row[key])
            return {"own": found["own"], "pattern": found["pattern"] or usual["join_pattern"]}
    return {"own": usual["own_names"], "pattern": usual["join_pattern"]}


def of(server_id) -> dict:
    return rule(db.one(SQL + "WHERE s.id=?", server_id))


def base(pattern) -> str:
    """The part of an address that stays the same: play.example.com"""
    return routing.dns_name(pattern)[2:] if pattern else ""


def custom(server) -> dict:
    """The addresses an admin gave it: {"hosts": [...], "only": no automatic one besides}"""
    return json.loads(server["hosts"] or "null") or {"hosts": [], "only": False}


def in_use(host, but=0) -> str | None:
    """What has this address already."""
    if db.one("SELECT 1 FROM routes WHERE kind='java' AND host=?", host):
        return "a route"
    for s in db.all("SELECT id, name, join_host, hosts FROM servers WHERE id!=? AND (join_host!='' OR hosts!='')", but):
        if host == s["join_host"] or host in custom(s)["hosts"]:
            return s["name"]
    return None


def choose(server, wish, admin=False):
    """Set the first part of a server's address, or '' for the automatic one."""
    wish, end = wish.strip().lower(), base(of(server["id"])["pattern"])
    if wish == server["own_name"]:
        return
    if wish:
        if not end:
            raise RoutingError("Set up addresses under Routing first.")
        if not NAME.fullmatch(wish) or "--" in wish:
            raise RoutingError("Use up to 40 letters, digits and dashes, such as sky-block.")
        blocked = set(re.findall(r"[a-z0-9-]+", routing.settings()["reserved_names"].lower()))
        if not admin and (len(wish) < 3 or wish in RESERVED | blocked):
            raise RoutingError(f"“{wish}” can't be used. " + ("Use at least 3 characters." if len(wish) < 3 else "Choose another name."))
        if in_use(f"{wish}.{end}", server["id"]):
            raise RoutingError(f"{wish}.{end} is taken. Choose another name.")
    db.run("UPDATE servers SET own_name=?, join_host='' WHERE id=?", wish, server["id"])
    routing.assign()


def give(server, text, only):
    """An admin's complete addresses for a server, one per line."""
    hosts = []
    for line in re.split(r"[\s,]+", text.strip()):
        if line and (host := routing.clean_host(line)) not in hosts:
            if "." not in host:
                raise RoutingError(f"“{host}” is not a complete address. Enter something like play.example.com.")
            if other := in_use(host, server["id"]):
                raise RoutingError(f"{host} already belongs to {other}.")
            hosts.append(host)
    if len(hosts) > 20:
        raise RoutingError("A server can have up to 20 addresses.")
    value = {"hosts": hosts, "only": bool(only and hosts)}
    db.run("UPDATE servers SET hosts=? WHERE id=?", json.dumps(value) if hosts else "", server["id"])
    routing.assign()


def every(server) -> list[str]:
    """All addresses of a server, the one to show first."""
    return [*custom(server)["hosts"], *([server["join_host"]] if server["join_host"] else [])]
