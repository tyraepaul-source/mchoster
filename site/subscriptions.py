"""Orders that are paid every month.

With Stripe, a subscription there is what counts: this file asks Stripe how it
stands and acts on the answer. Webhooks only make that happen sooner, so a missed
one does no harm. An order an admin approved by hand has no subscription. Then the
admin says when a month was paid, and nothing is stopped over a late payment
unless the admin (or the customer, by cancelling) says so.

A server that isn't paid for is paused: stopped, and it can't be started. Its
files stay, and it starts again when a payment arrives. Nothing is ever deleted
here. If Stripe can't be asked, nothing changes.

Deleting a server cancels its order for the end of the month that was paid. Until
then the order is `reserved`: its room is kept (holds.py) for another server.
"""
import calendar
import json
import threading
import time
from datetime import datetime, timezone

import billing
import config as site_cfg
import db
import fleet
import holds
import provisioning
from billing import StripeError
from hosters import HosterError, Remote

GRACE = 3 * 86400                       # after a failed payment
LIVE = ("active", "trialing")
UNPAID = ("past_due", "unpaid", "incomplete", "paused")
OVER = ("canceled", "incomplete_expired")

_lock = threading.Lock()


def month_after(at: float) -> float:
    """The same day and time next month, or that month's last day."""
    d = datetime.fromtimestamp(at, timezone.utc)
    year, month = d.year + d.month // 12, d.month % 12 + 1
    return d.replace(year=year, month=month,
                     day=min(d.day, calendar.monthrange(year, month)[1])).timestamp()


def day(at: float) -> str:
    d = datetime.fromtimestamp(at, timezone.utc)
    return f"{d:%b} {d.day}, {d.year}"


def _get(order_id):
    return db.one("SELECT * FROM orders WHERE id=?", order_id)


def _set(order_id, **values):
    db.run(f"UPDATE orders SET {', '.join(k + '=?' for k in values)} WHERE id=?",
           *values.values(), order_id)


# ------------------------------------------------------------------- payments

def settle(session: dict):
    """A paid checkout: create the order's server, or continue a lapsed one.
    Safe to call any number of times for the same payment."""
    order = _get(int((session.get("metadata") or {}).get("order_id") or 0))
    if not order:
        return
    sub = session.get("subscription") or ""
    # 'cancelled' too: they paid on a page opened before cancelling.
    states = ("pending_payment", "cancelled")
    if sub:
        with _lock:
            order = _get(order["id"])
            if sub == order["subscription"]:
                states = ("pending_payment",)            # told before
            elif order["subscription"] and order["sub_state"] not in OVER:
                billing.cancel(sub)                      # a second one would charge them twice
                db.audit("system", "order.paid_twice", f"order {order['id']}: {sub} was cancelled again. "
                                                       "Refund its payment in Stripe.")
                return
            else:
                _set(order["id"], subscription=sub, monthly=1, sub_state="active", ending=0, sub_error="",
                     paid_until=month_after(time.time()), sub_checked=0,
                     status="pending_payment" if order["status"] == "cancelled" else order["status"])
    if order["status"] not in ("active", "ended", "reserved"):
        provisioning.fulfil(order["id"], states, paid=True)


def refresh(order):
    """Ask Stripe how this order's subscription stands."""
    try:
        sub = billing.subscription(order["subscription"])
        item = sub["items"]["data"][0]                   # newer API versions keep the dates there
        start = item.get("current_period_start") or sub["current_period_start"]
        end = item.get("current_period_end") or sub["current_period_end"]
    except (StripeError, KeyError, IndexError, TypeError) as exc:
        _set(order["id"], sub_checked=time.time(), sub_error=f"Stripe: {exc}"[:300])
        return _get(order["id"])
    state, until = sub["status"], order["paid_until"]
    why = (sub.get("cancellation_details") or {}).get("reason")
    if state in LIVE:
        until = end
    elif state in UNPAID or why in ("payment_failed", "payment_disputed"):
        until = min(until or start, start)               # the period that began isn't paid
    _set(order["id"], sub_state=state, paid_until=until, sub_checked=time.time(), sub_error="",
         ending=int(bool(sub.get("cancel_at_period_end") or sub.get("cancel_at"))))
    if state != order["sub_state"]:
        db.audit("system", "order.subscription", f"order {order['id']}: {order['sub_state']} -> {state}")
    return _get(order["id"])


def about(subscription_id: str):
    """Stripe says something changed."""
    order = db.one("SELECT * FROM orders WHERE subscription=? AND subscription!=''", subscription_id)
    if order:
        _enforce_soon(refresh(order))


def _enforce_soon(order):
    try:
        enforce(order)
    except HosterError:
        pass                                             # tick() tries again


def end(order):
    """The customer cancels: it runs until what they paid for is over."""
    if order["subscription"]:
        if order["sub_state"] in UNPAID:                 # nothing left that was paid for
            billing.cancel(order["subscription"])
        else:
            billing.end_later(order["subscription"], True)
        _enforce_soon(refresh(order))
    else:
        _set(order["id"], ending=1)


def keep(order):
    if order["subscription"]:
        billing.end_later(order["subscription"], False)
        if refresh(order)["ending"]:                     # an end date set by hand in Stripe
            raise StripeError("the subscription still has an end date")
    else:
        _set(order["id"], ending=0)


def got_paid(order):
    """An admin received a month's payment some other way."""
    now = time.time()
    since = now if order["paused"] else order["paid_until"] or now
    _set(order["id"], subscription="", sub_state="", sub_error="", ending=0, paid_until=month_after(since))
    if order["paused"]:
        resume(_get(order["id"]))


# --------------------------------------------------- deleting a paid server

def paid_for(order) -> bool:
    """Whether there is time left that the customer has paid."""
    if order["paused"] or order["sub_state"] in UNPAID:
        return False
    return order["sub_state"] in LIVE or time.time() < order["paid_until"]


def delete(server, remote, forced=False) -> dict | None:
    """Delete the server on its hoster and here. What was paid for is kept: returns
    the order if its room is reserved now. Raises HosterError if the hoster says no."""
    order = of_server(server["id"])
    if order and order["subscription"] and order["sub_state"] not in OVER:
        order = refresh(order)                           # it may have been renewed a moment ago
    keeps = bool(order) and paid_for(order)
    hold = {"hoster_id": server["hoster_id"], **{k: server[k] for k in (
        "vcpus", "ram_gb", "disk_gb", "backups", "site_backups")}, **({"asleep": server["asleep"]} if server["asleep"] else {})}
    with holds.changing:
        if keeps:                                        # first, so nobody else gets in between
            others = holds.wanted(server["hoster_id"])
            holds.tell(remote.hoster, {**others, holds.name(order["id"]): holds.size(hold)})
        try:
            remote.delete()
        except HosterError as exc:
            if exc.status != 404 and not (exc.unreachable and forced):
                if keeps:
                    holds.tell(remote.hoster, others)
                raise
        # What isn't kept ends its subscription too, see tick().
        db.together(
            ("UPDATE orders SET server_id=NULL, status='ended', sub_checked=0 WHERE server_id=?", server["id"]),
            *([("UPDATE orders SET status='reserved', hold=?, ending=(ending OR subscription='') WHERE id=?",
                json.dumps(hold), order["id"])] if keeps else []),
            ("DELETE FROM servers WHERE id=?", server["id"]))
    if not keeps:
        return None
    db.audit("system", "order.reserve", f"order {order['id']}: room kept until {day(order['paid_until'])}")
    try:
        reserved(_get(order["id"]))
    except StripeError as exc:                           # tick() tries again
        _set(order["id"], sub_error=f"Stripe: {exc}"[:300])
    return _get(order["id"])


def set_sleep(order, mode):
    """Keep only the disk of a reserved room (`mode`: who can still create a server in it), or with
    None all of it again. Raises ProvisionError if somebody else has the room now."""
    with holds.changing:
        order = _get(order["id"])
        if order["status"] != "reserved":
            raise provisioning.ProvisionError("This room isn't reserved any more.")
        hold = json.loads(order["hold"])
        hoster = db.one("SELECT * FROM hosters WHERE id=?", hold["hoster_id"])
        state = fleet.poll(hoster) if hoster else {"ok": False}
        if not state["ok"]:
            raise provisioning.ProvisionError("Its hoster can't be reached right now, so nothing was changed.")
        if not state["capacity"].get("sleep"):
            raise provisioning.ProvisionError(f"{hoster['name']} runs an older version of mchoster that can't do this. Update it first.")
        if mode is None and hold.get("asleep") and not fleet.fits(state["capacity"], hold["vcpus"], hold["ram_gb"], 0):
            raise provisioning.ProvisionError(f"{hoster['name']} doesn't have enough CPU or RAM left to reserve this room again.")
        hold.pop("asleep", None)
        if mode:
            hold["asleep"] = mode
        _set(order["id"], hold=json.dumps(hold))
        holds.tell(hoster, holds.wanted(hoster["id"]))
    fleet.poll(hoster)


def reserved(order):
    """Without a server the order isn't renewed, and its room goes when the month is over."""
    if order["subscription"] and order["sub_state"] in LIVE and not order["ending"]:
        billing.end_later(order["subscription"], True)
        order = refresh(order)
    over = time.time() > order["paid_until"] and order["sub_state"] not in LIVE
    if (over or order["sub_state"] in UNPAID) and db.run(
            "UPDATE orders SET status='ended', hold='', sub_checked=0 WHERE id=? AND status='reserved'",
            order["id"]).rowcount:
        db.audit("system", "order.release", f"order {order['id']}: its month is over")


def of_user(user_id) -> list[dict]:
    """The orders this customer can create another server for."""
    return [{**dict(o), "until": day(o["paid_until"])} for o in db.all(
        "SELECT o.*, l.name plan FROM orders o JOIN listings l ON l.id=o.listing_id "
        "WHERE o.user_id=? AND o.status='reserved' ORDER BY o.id", user_id)]


# -------------------------------------------------------- pausing and resuming

def lapsed(order) -> bool:
    now, until = time.time(), order["paid_until"]
    if not order["subscription"]:
        return bool(order["ending"]) and now > until
    return order["sub_state"] in OVER and now > until or \
        order["sub_state"] in UNPAID and now > until + GRACE


def _server(order):
    """(live state, Remote) or None if it can't be reached or is moving."""
    srv = db.one("SELECT * FROM servers WHERE id=?", order["server_id"] or 0)
    if not srv or db.one("SELECT 1 FROM servers WHERE (id=? OR copy_of=?) AND copy_step IN "
                         "('switch','start','failover')", srv["id"], srv["id"]):
        return None
    live = fleet.describe(srv)
    if live["status"] == "unreachable":
        return None
    hoster = db.one("SELECT * FROM hosters WHERE id=?", srv["hoster_id"])
    return live, Remote(hoster, srv["hoster_server_id"])


def pause(order):
    if not (found := _server(order)):
        return
    live, remote = found
    running = live["can"]["stop"]
    if running:
        remote.action("stop")
    if db.run("UPDATE orders SET paused=? WHERE id=? AND paused=0", 2 if running else 1, order["id"]).rowcount:
        db.audit("system", "order.pause", f"order {order['id']}: server #{order['server_id']} is not paid for")


def resume(order):
    if not (found := _server(order)):
        return
    live, remote = found
    if live["busy"]:                                     # still stopping
        return
    if order["paused"] == 2 and live["can"]["start"]:
        try:
            remote.action("start", public_host=provisioning.public_host(remote.hoster))
        except HosterError as exc:
            if exc.unreachable or not live["asleep"]:
                raise                                    # else there is no room to wake it now. Its owner can try later
    _set(order["id"], paused=0)
    db.audit("system", "order.resume", f"order {order['id']}: server #{order['server_id']}")


def enforce(order):
    if order["status"] != "active" or not order["server_id"] or not order["monthly"]:
        return
    due = lapsed(order)
    by_admin = order["paused"] and not order["subscription"] and time.time() > order["paid_until"]
    if due or by_admin:
        pause(order)                                     # again, if something started it
    elif order["paused"]:
        resume(order)


def tick():
    now = time.time()
    for order in db.all("SELECT * FROM orders WHERE monthly=1 AND "
                        "status IN ('active','ended','cancelled','reserved')"):
        try:
            if order["subscription"] and order["sub_state"] not in OVER and site_cfg.get("stripe_secret"):
                wait = 600 if order["sub_state"] in UNPAID or now > order["paid_until"] else 6 * 3600
                if order["status"] not in ("active", "reserved") and now - order["sub_checked"] > 60:
                    billing.cancel(order["subscription"])            # nothing left to pay for
                    order = refresh(order)
                elif now - order["sub_checked"] > wait:
                    order = refresh(order)
            if order["status"] == "reserved":
                reserved(order)
            enforce(order)
        except StripeError as exc:
            _set(order["id"], sub_checked=now, sub_error=f"Stripe: {exc}"[:300])
        except HosterError as exc:                                   # next time, then
            print(f"[site] order {order['id']}: {exc}", flush=True)


def _loop():
    while True:
        time.sleep(30)
        try:
            tick()
        except Exception as exc:
            print(f"[site] subscriptions: {exc!r}", flush=True)


def start():
    # The site was stopped while it was creating a server in kept room.
    db.run("UPDATE orders SET status='reserved' WHERE status='provisioning' AND hold!=''")
    threading.Thread(target=_loop, daemon=True).start()


# ------------------------------------------------------------- for the pages

def describe(order) -> dict:
    """What to say about a monthly order, and what can be done:
    {"text", "tone", "can": {pay, end, keep, card, got, pause, create, sleep, wake}}"""
    if order["status"] == "reserved":
        asleep = json.loads(order["hold"] or "{}").get("asleep")
        return {"text": f"Room kept until {day(order['paid_until'])}" + (", in deep sleep" if asleep else ""), "tone": "off" if asleep else "busy",
                "can": {"create": asleep != "admin", "sleep": not asleep, "wake": bool(asleep)}}
    if not order["monthly"] or order["status"] != "active" or not order["server_id"]:
        return {"text": "", "tone": "ok", "can": {}}
    now, until, state = time.time(), order["paid_until"], order["sub_state"]
    sub, stripe = bool(order["subscription"]), site_cfg.stripe_enabled()
    over = sub and state in OVER
    late = not sub and now > until
    tone = "ok"
    if order["paused"]:
        text, tone = "Paused, not paid", "bad"
    elif sub and state in UNPAID:
        text, tone = f"Payment failed, stops on {day(until + GRACE)}", "bad"
    elif over or order["ending"]:
        text, tone = f"Ends on {day(until)}", "busy"
    elif late:
        text, tone = f"Payment due since {day(until)}", "bad"
    else:
        text = f"{'Renews' if sub else 'Paid until'} {'on ' if sub else ''}{day(until)}"
    return {"text": text, "tone": tone, "can": {
        "pay": stripe and (state in UNPAID or over if sub else bool(order["paused"]) or late),
        "end": not order["ending"] and not over and not order["paused"],
        "keep": bool(order["ending"]) and not order["paused"] and (state in LIVE if sub else True),
        "card": sub and not over and stripe,
        "got": not sub or over,
        "pause": late and not order["paused"]}}


def of_server(server_id):
    return db.one("SELECT * FROM orders WHERE server_id=? AND status='active' AND monthly=1", server_id)


def overlay(server, live) -> dict:
    """A paused server can't be started, by anyone."""
    order = of_server(server["id"]) if server["listing_id"] else None
    live["paused"] = bool(order and order["paused"])
    if live["paused"]:
        for name in ("start", "restart", "retry", "fix", "eula"):
            live["can"][name] = False
        if live["status"] in ("stopped", "crashed"):
            live.update(label="Paused", tone="bad")
    return live


def note(server) -> str:
    """For the server's page, when something is wrong with the payment."""
    order = of_server(server["id"]) if server["listing_id"] else None
    if not order:
        return ""
    if order["paused"]:
        return "This server is paused because it isn't paid for. Its files are kept, and it can start again after a payment."
    if order["subscription"] and order["sub_state"] in UNPAID:
        return f"The last payment didn't go through. Without one, this server is stopped on {day(order['paid_until'] + GRACE)}. Its files are kept."
    if order["ending"] or order["sub_state"] in OVER:
        return f"This server is cancelled and runs until {day(order['paid_until'])}. Until then you can still keep it. Its files are kept after that until someone deletes it, so export it if you want them."
    return ""
