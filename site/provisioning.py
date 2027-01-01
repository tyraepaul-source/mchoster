"""Placing servers on hosters, and taking orders through to a server.

The server's row (with its hoster-side id) is written before the hoster is
asked, and creation on the hoster is idempotent for that id. So a lost reply
leaves something the poller can sort out, never a server nobody knows about.
"""
import json
import re
import secrets
import threading

import auth
import backups
import broken
import config as site_cfg
import copies
import db
import fleet
import holds
import kinds
import hosters as hoster_api
import limits
import modpacks
import webhooks
from hosters import HosterError

LOADERS = {"fabric": "Fabric", "forge": "Forge", "neoforge": "NeoForge"}
PRESETS = {"vanilla": "Vanilla", "paper": "Paper", "folia": "Folia", **LOADERS, "modpack": "Modpack", "bedrock": "Bedrock"}
FULL = "This plan is out of stock right now. Please try again later."


_place = threading.Lock()      # so two requests can't both take the last of an allowance


class ProvisionError(RuntimeError):
    pass


def type_label(row) -> str:
    pack = json.loads(row["modpack"] or "{}")
    if pack.get("name"):
        return f"{pack['name']} {pack.get('version_name', '')}".strip()
    if row["preset"] == "any":
        some = kinds.of_plan(row)
        return "Customer's choice" + (": " + ", ".join(kinds.KINDS[k] for k in some) if some else "")
    return f"{PRESETS.get(row['preset'], row['preset'])} {row['version']}".strip()


def read_type(form) -> dict:
    """Preset, version, loader and modpack from the shared type picker."""
    kind = form.get("kind", "")
    out = {"preset": kind, "version": form.get("version", "").strip(), "loader": "",
           "loader_version": form.get("loader_version", "").strip(), "modpack": None}
    if kind == "modded":
        out["preset"] = form.get("loader", "")
        if out["preset"] not in LOADERS:
            raise ProvisionError("Choose Fabric, Forge or NeoForge.")
        out["loader"] = out["preset"]
    elif kind == "modpack":
        out["version"] = out["loader_version"] = ""
        project, version = form.get("pack_project", ""), form.get("pack_version", "")
        if not project or not version:
            raise ProvisionError("Pick a modpack and a version.")
        try:
            out["modpack"] = modpacks.resolve(form.get("pack_source", "modrinth"), project, version)
        except modpacks.PackError as exc:
            raise ProvisionError(f"Modpack problem: {exc}") from exc
        return out
    elif kind == "bedrock":              # always the newest, because players' games are too
        out["version"] = out["loader_version"] = ""
        return out
    elif kind in ("vanilla", "paper", "folia"):
        out["loader_version"] = ""
    else:
        raise ProvisionError("Choose what the server should run.")
    if not re.fullmatch(r"\d+(\.\d+)+", out["version"]):
        raise ProvisionError("Choose a Minecraft version.")
    return out


def public_host(hoster) -> str:
    """The name or address players reach this machine at, if it isn't this one."""
    host = hoster["public_host"] or hoster["host"]
    return "" if host in ("localhost", "::1") or host.startswith("127.") else host


def _send(user, hoster, name, chosen, vcpus, ram_gb, disk_gb, listing_id=None,
          online_mode=True, hold=None, **more) -> int:
    pack, brought = chosen.get("modpack"), chosen.get("import")
    if brought:
        online_mode = chosen["online_mode"]
        if not fleet.hoster_state(hoster["id"])["capacity"].get("imports"):
            raise ProvisionError(f"{hoster['name']} runs an older version of mchoster that can't import "
                                 "servers. Update it first.")
        if not db.one("SELECT 1 FROM imports WHERE id=?", brought["id"]):
            raise ProvisionError("The uploaded file is gone. Import it again.")
    if chosen["preset"] == "bedrock" and not backups.able(hoster["id"]):
        raise ProvisionError(f"{hoster['name']} runs an older version of mchoster that can't run Bedrock "
                             "servers. Update it first.")
    return _add(user, hoster, dict(
        **more,
        listing_id=listing_id, name=name, preset=chosen["preset"], version=chosen["version"],
        loader=chosen["loader"], loader_version=chosen["loader_version"],
        modpack=json.dumps(pack) if pack else "", vcpus=vcpus, ram_gb=ram_gb, disk_gb=disk_gb,
        online_mode=int(online_mode), status="provisioning", **({"import": brought["id"]} if brought else {})), {
            "public_host": public_host(hoster), "listing_id": listing_id, "hold": hold, "import": brought, "curseforge_key": site_cfg.get("curseforge_key") or None,
            "broken": broken.names(),
            "spec": {"autofix": True, **chosen, "vcpus": vcpus, "ram_gb": ram_gb, "disk_gb": disk_gb,
                     "online_mode": online_mode, "motd": name}})


def _add(user, hoster, row, request) -> int:
    sid = "srv_" + secrets.token_hex(6)
    row = {**row, "user_id": user["id"], "hoster_id": hoster["id"], "hoster_server_id": sid}
    name, vcpus, ram_gb = row["name"], row["vcpus"], row["ram_gb"]
    with _place:
        if problem := limits.problem(user, hoster, vcpus, ram_gb, row["disk_gb"], plan=bool(row.get("listing_id"))):
            raise ProvisionError(problem)
        server_id = db.run(f"INSERT INTO servers ({', '.join(row)}) VALUES "
                           f"({', '.join('?' * len(row))})", *row.values()).lastrowid
    try:
        hoster_api.call(hoster, "POST", "/servers", body={
            "id": sid, "owner": str(user["id"]), **request})
    except HosterError as exc:
        if not exc.unreachable:      # a definite no; a timeout may still have worked
            db.run("DELETE FROM servers WHERE id=?", server_id)
            raise
    fleet.poll(hoster)
    db.audit(auth.named(user["username"]), "server.create",
             f"#{server_id} {name} on {hoster['name']} ({vcpus} vCPU, {ram_gb} GiB)")
    webhooks.emit("server.created", (hoster["id"], sid))
    return server_id


def create_direct(user, hoster, name, chosen, vcpus, ram_gb, disk_gb, online_mode) -> int:
    """A server on a specific hoster, by an admin or somebody who was given that hoster."""
    if hoster["status"] == "offline":
        raise ProvisionError(f"{hoster['name']} is set to offline.")
    state = fleet.poll(hoster)
    if not state["ok"]:
        raise ProvisionError(f"{hoster['name']} can't be reached.")
    if user["role"] == "user" and not state["capacity"].get("isolated"):
        raise ProvisionError(f"{hoster['name']} doesn't isolate servers from its network, so only admins can create servers there.")
    try:
        return _send(user, hoster, name, chosen, vcpus, ram_gb, disk_gb, online_mode=online_mode)
    except HosterError as exc:
        raise ProvisionError(f"{hoster['name']}: {exc}") from exc


def resize(user, server, hoster, vcpus, ram_gb, disk_gb) -> bool:
    """Whether the server restarts for it."""
    if copies.live_copy(server["id"]):
        raise ProvisionError("It has a live copy. Unlink that first.")
    if server["copy_kind"]:
        raise ProvisionError("This is a copy that isn't finished or unlinked yet.")
    state = fleet.poll(hoster)
    if not state["ok"]:
        raise ProvisionError(f"{hoster['name']} can't be reached.")
    if not state["capacity"].get("resize"):
        raise ProvisionError(f"{hoster['name']} runs an older version of mchoster that can't do this. Update it first.")
    was = (state["servers"].get(server["hoster_server_id"]) or {}).get("status")
    new = {"vcpus": vcpus, "ram_gb": ram_gb, "disk_gb": disk_gb}
    with _place:
        if problem := limits.problem(user, hoster, **new, server=server):
            raise ProvisionError(problem)
        try:
            hoster_api.Remote(hoster, server["hoster_server_id"]).resize(new)
        except HosterError as exc:
            raise ProvisionError(f"{hoster['name']}: {exc}") from exc
        db.run("UPDATE servers SET vcpus=?, ram_gb=?, disk_gb=? WHERE id=?", *new.values(), server["id"])
    fleet.poll(hoster)
    return was == "running" and (vcpus, ram_gb) != (server["vcpus"], server["ram_gb"])


def hand_over(server, hoster, to, by_admin=False):
    """Make `to` the owner. Only an admin who controls everything can give somebody more than
    their limits allow, or people could get around their own with a second account."""
    if server["listing_id"]:
        raise ProvisionError("This server belongs to a plan, and those stay with the account that got them.")
    if server["copy_kind"] or copies.followers(server["id"]):
        raise ProvisionError("It has a copy, or is one. Unlink that first.")
    if to["id"] == server["user_id"]:
        raise ProvisionError(f"{to['username']} already owns this server.")
    owner = db.one("SELECT * FROM users WHERE id=?", server["user_id"])
    same_group = to["role"] == owner["role"] == "user" and bool(to["group_id"]) and to["group_id"] == owner["group_id"]
    if to["role"] == "user" and owner["role"] != "user" and not fleet.hoster_state(hoster["id"])["capacity"].get("isolated"):
        raise ProvisionError(f"{hoster['name']} doesn't isolate servers from its network, or can't be reached right now, "
                             "so only admins can own servers there.")
    with _place:
        if not same_group and not by_admin and limits.problem(
                to, hoster, server["vcpus"], server["ram_gb"], server["disk_gb"]):
            raise ProvisionError(f"{to['username']} doesn't have enough room of their own on {hoster['name']} for this "
                                 "server. An admin can give them some, or give them the server.")
        if not db.run("UPDATE servers SET user_id=?, shared=? WHERE id=? AND user_id=?", to["id"],
                      server["shared"] if same_group else 0, server["id"], server["user_id"]).rowcount:
            raise ProvisionError("This server has just changed owner.")
        db.run("DELETE FROM server_shares WHERE server_id=?" + (" AND user_id=?" if same_group else ""),
               server["id"], *([to["id"]] if same_group else []))


def sleep(server, remote, mode):
    """Deep sleep, or with None the end of it. See set_sleep on the hoster."""
    if server["copy_kind"] or copies.live_copy(server["id"]):
        raise ProvisionError("It has a live copy, or is one. Unlink that first.")
    if not fleet.hoster_state(remote.hoster["id"])["capacity"].get("sleep"):
        raise ProvisionError(f"{remote.hoster['name']} runs an older version of mchoster that can't do this. Update it first.")
    try:
        remote.sleep(mode)
    except HosterError as exc:
        raise ProvisionError(f"{remote.hoster['name']}: {exc}") from exc
    db.run("UPDATE servers SET asleep=? WHERE id=?", mode or "", server["id"])
    fleet.poll(remote.hoster)


def wake(server, hoster, start):
    """`start()` a server that is in deep sleep, if its owner still has room for it: meanwhile
    it didn't count towards their limits."""
    owner = db.one("SELECT * FROM users WHERE id=?", server["user_id"])
    with _place:
        if problem := limits.problem(owner, hoster, server["vcpus"], server["ram_gb"], server["disk_gb"], plan=bool(server["listing_id"]),
                                     server={"vcpus": 0, "ram_gb": 0, "disk_gb": server["disk_gb"]}):
            raise ProvisionError(f"It is in deep sleep and can't be woken. {problem}")
        start()
        db.run("UPDATE servers SET asleep='' WHERE id=?", server["id"])


def candidates(user, listing) -> list:
    """Hosters with room for this plan that this account may use."""
    return [h for h in fleet.candidates(listing) if not limits.problem(
        user, h, listing["vcpus"], listing["ram_gb"], listing["disk_gb"], plan=True)]


def rooms(user, listing) -> list[tuple]:
    """(threads, RAM, disk) that this account can have on each hoster of this plan."""
    out = []
    for h, cap in fleet.usable(listing):
        room = [cap.get(f"available_{k}", 0) for k in ("threads", "ram_gb", "disk_gb")]
        if user and user["role"] != "user":
            if limits.problem(user, h, 0, 0, 0, plan=True):
                continue
            room = [n if most is None else min(n, most) for n, most in zip(room, limits.left(user, h["id"]).values())]
        out.append(tuple(room))
    return out


def duplicate(user, server, hoster, live, vcpus, ram_gb, disk_gb) -> int:
    """Set up a copy of a server. copies.py then brings the files over."""
    source = db.one("SELECT * FROM hosters WHERE id=?", server["hoster_id"])
    if hoster["status"] == "offline":
        raise ProvisionError(f"{hoster['name']} is set to offline.")
    if server["copy_kind"]:
        raise ProvisionError(f"{server['name']} is a copy that isn't finished or unlinked yet.")
    if problem := kinds.problem(limits.kinds(user), kinds.of_server(server)):
        raise ProvisionError(f"Your account can't create this kind of server. {problem}")
    if live and server["asleep"]:
        raise ProvisionError(f"{server['name']} is in deep sleep. Start it first.")
    if live and copies.live_copy(server["id"]):
        raise ProvisionError(f"{server['name']} already has a live copy. Unlink that one first.")
    if live and limits.of(user) and server["user_id"] != user["id"]:
        raise ProvisionError("You can only make live copies of your own servers. A shallow copy works.")
    for h in (source, hoster):
        state = fleet.poll(h)
        if not state["ok"]:
            raise ProvisionError(f"{h['name']} can't be reached.")
        if not copies.able(h["id"]):
            raise ProvisionError(f"{h['name']} runs an older version of mchoster that can't copy "
                                 "servers. Update its files and run ./mchoster-hoster restart there.")
    if server["listing_id"] and not state["capacity"].get("isolated"):
        raise ProvisionError(f"{hoster['name']} doesn't isolate servers, so customers' servers can't "
                             "be put there.")
    try:
        spec = hoster_api.Remote(source, server["hoster_server_id"]).export()["spec"]
        row = {k: server[k] for k in ("preset", "version", "loader", "loader_version", "modpack",
                                      "online_mode", "backups", "site_backups", "backup_cfg", "backup_dir")}
        kind = "live" if live else "shallow"
        return _add(user, hoster, {
            **row, "name": server["name"][:53] + " (copy)", "vcpus": vcpus, "ram_gb": ram_gb,
            "disk_gb": disk_gb, "status": "copying", "copy_of": server["id"], "copy_kind": kind,
            "copy_step": "sync"}, {
                "copy": True, "public_host": public_host(hoster), "standby": live, "listing_id": server["listing_id"] if live else None,
                "spec": {**spec, "vcpus": vcpus, "ram_gb": ram_gb, "disk_gb": disk_gb}})
    except HosterError as exc:
        raise ProvisionError(str(exc)) from exc


def create_from_listing(user, listing, name, chosen) -> int:
    for hoster in candidates(user, listing):
        try:
            return _send(user, hoster, name, chosen, listing["vcpus"], listing["ram_gb"],
                         listing["disk_gb"], listing_id=listing["id"], backups=listing["backups"],
                         site_backups=listing["site_backups"])
        except HosterError as exc:
            if exc.status != 409:    # 409: someone else took the room; try the next
                raise ProvisionError(f"The server could not be created: {exc}") from exc
    raise ProvisionError(FULL)


# ------------------------------------------------------------------- orders

def limit_reached(user, listing) -> bool:
    if not listing["per_user"]:
        return False
    have = db.one("SELECT COUNT(*) c FROM servers WHERE user_id=? AND listing_id=?",
                  user["id"], listing["id"])["c"]
    waiting = db.one("SELECT COUNT(*) c FROM orders WHERE user_id=? AND listing_id=? AND "
                     "status IN ('pending_payment','paid','provisioning','reserved')",
                     user["id"], listing["id"])["c"]
    return have + waiting >= listing["per_user"]


def fulfil(order_id: int, from_states: tuple, paid: bool) -> int:
    """Create the server for an order, exactly once. The conditional UPDATE is
    the lock: a repeated webhook or a double click finds the state changed."""
    marks = ",".join("?" * len(from_states))
    if not db.run(f"UPDATE orders SET status='provisioning', updated_at=datetime('now') "
                  f"WHERE id=? AND status IN ({marks})", order_id, *from_states).rowcount:
        raise ProvisionError("This order has already been handled.")
    order = db.one("SELECT * FROM orders WHERE id=?", order_id)
    listing = db.one("SELECT * FROM listings WHERE id=?", order["listing_id"])
    user = db.one("SELECT * FROM users WHERE id=?", order["user_id"])
    config = json.loads(order["config"] or "{}")
    try:
        if "chosen" not in config:
            raise ProvisionError("This order does not say what to install.")
        server_id = create_from_listing(user, {**dict(listing), **config.get("size", {})}, config["name"], config["chosen"])
    except Exception as exc:
        # Money may have changed hands, so never fall back to "unpaid".
        db.run("UPDATE orders SET status=?, note=?, updated_at=datetime('now') WHERE id=?",
               "paid" if paid else "pending_payment", str(exc), order_id)
        db.audit("system", "order.stuck", f"order {order_id}: {exc}")
        raise exc if isinstance(exc, ProvisionError) else ProvisionError("Unexpected error") from exc
    db.run("UPDATE orders SET status='active', note='', server_id=?, updated_at=datetime('now') "
           "WHERE id=?", server_id, order_id)
    return server_id


def recreate(order, name, chosen) -> int:
    """Another server in the room kept for a customer who deleted theirs."""
    order_id = order["id"]
    if json.loads(order["hold"] or "{}").get("asleep") == "admin":
        raise ProvisionError("An admin put this room into deep sleep. Ask them to wake it first.")
    if not db.run("UPDATE orders SET status='provisioning', updated_at=datetime('now') "
                  "WHERE id=? AND status='reserved'", order_id).rowcount:
        raise ProvisionError("This order has already been handled.")
    try:
        with holds.changing:
            server_id = _into_hold(order, name, chosen)
            db.run("UPDATE orders SET status='active', hold='', server_id=?, config=?, updated_at=datetime('now') "
                   "WHERE id=?", server_id, json.dumps({**json.loads(order["config"] or "{}"), "name": name, "chosen": chosen}), order_id)
    except BaseException:
        db.run("UPDATE orders SET status='reserved' WHERE id=?", order_id)
        raise
    return server_id


def _into_hold(order, name, chosen) -> int:
    user = db.one("SELECT * FROM users WHERE id=?", order["user_id"])
    listing = db.one("SELECT * FROM listings WHERE id=?", order["listing_id"])
    hold = json.loads(order["hold"])
    plan = {**dict(listing), **{k: v for k, v in hold.items() if k != "hoster_id"}}
    kept = db.one("SELECT * FROM hosters WHERE id=? AND status!='offline'", hold["hoster_id"])
    if kept and (state := fleet.poll(kept))["ok"] and state["capacity"].get("isolated"):
        try:
            return _send(user, kept, name, chosen, plan["vcpus"], plan["ram_gb"], plan["disk_gb"],
                         listing_id=listing["id"], backups=plan["backups"], site_backups=plan["site_backups"],
                         hold=holds.name(order["id"]))
        except HosterError as exc:
            if exc.status != 409:
                raise ProvisionError(f"The server could not be created: {exc}") from exc
    # That machine is away. Any other this plan may use will do.
    try:
        return create_from_listing(user, plan, name, chosen)
    except ProvisionError as exc:
        raise ProvisionError("The machine your server's room is kept on can't take servers right now. "
                             "Please try again later." if str(exc) == FULL else str(exc)) from exc
