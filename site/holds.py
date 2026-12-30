"""Room kept for customers who deleted their server in a month they had paid for.

They can create another server of the same size until the month is over, so its
share of the hoster stays theirs. The order remembers what was kept (`hold`, JSON),
and the hoster counts it as used. Hosters are told whenever their list differs
from ours, so a missed message does no harm.
"""
import json
import threading

import db
import hosters as hoster_api
from hosters import HosterError

# Held while a server gives way to a hold or the other way round, so that nobody
# tells a hoster about the moment in between.
changing = threading.Lock()


def name(order_id) -> str:
    return f"order-{order_id}"


def wanted(hoster_id) -> dict:
    out = {}
    for o in db.all("SELECT id, hold FROM orders WHERE hold!='' AND status IN ('reserved','provisioning')"):
        hold = json.loads(o["hold"])
        if hold["hoster_id"] == hoster_id:
            out[name(o["id"])] = size(hold)
    return out


def size(hold) -> dict:
    """What the hoster keeps for it. In deep sleep ("asleep": who can wake it) that is only the disk."""
    return {**({"vcpus": 0, "ram_gb": 0} if hold.get("asleep") else {k: hold[k] for k in ("vcpus", "ram_gb")}), "disk_gb": hold["disk_gb"]}


def tell(hoster, holds):
    try:
        hoster_api.call(hoster, "POST", "/holds", body={"holds": holds})
    except HosterError:
        pass                                             # sync() repeats it


def sync(hoster, capacity):
    """After a hoster's overview arrived. Older ones don't know about holds."""
    if "holds" not in capacity or not changing.acquire(blocking=False):
        return
    try:
        if capacity["holds"] != (want := wanted(hoster["id"])):
            tell(hoster, want)
    finally:
        changing.release()
