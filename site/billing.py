"""Stripe integration via the REST API using only the standard library.

No SDK dependency: form-encoded requests, and webhook signatures checked with
HMAC-SHA256. What a subscription means for a server is in subscriptions.py. Stripe is optional - the admin
configures keys in the admin panel; without keys, public orders require
manual admin approval instead.
"""
import base64
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.parse
import urllib.request

import config as site_cfg

STRIPE_API = "https://api.stripe.com/v1"


# Pinned, so that an account's own default can't change what the answers look like.
VERSION = "2025-03-31.basil"


class StripeError(RuntimeError):
    def __init__(self, text, status=0):
        super().__init__(text)
        self.status = status


def _call(method: str, path: str, params: dict | None = None, timeout=20) -> dict:
    req = urllib.request.Request(
        STRIPE_API + path, method=method,
        data=urllib.parse.urlencode(params or {}).encode() if method == "POST" else None,
        headers={"Authorization": "Basic " + base64.b64encode(
            (site_cfg.get("stripe_secret", "") + ":").encode()).decode(),
            "Stripe-Version": VERSION, "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        text = exc.read().decode(errors="replace")
        try:
            text = json.loads(text)["error"]["message"]
        except (ValueError, KeyError, TypeError):
            pass
        raise StripeError(f"{text[:300]} (HTTP {exc.code})", exc.code) from exc
    except (OSError, ValueError) as exc:
        raise StripeError(f"no answer: {exc}") from exc


def create_checkout_session(*, order_id: int, amount_cents: int, currency: str, monthly: bool,
                            product_name: str, success_url: str, cancel_url: str) -> dict:
    return _call("POST", "/checkout/sessions", {
        "mode": "subscription" if monthly else "payment",
        "line_items[0][quantity]": "1",
        "line_items[0][price_data][currency]": currency,
        "line_items[0][price_data][unit_amount]": str(amount_cents),
        "line_items[0][price_data][product_data][name]": product_name,
        **({"line_items[0][price_data][recurring][interval]": "month",
            "subscription_data[metadata][order_id]": str(order_id)} if monthly else {}),
        "metadata[order_id]": str(order_id),
        "client_reference_id": str(order_id),
        "success_url": success_url,
        "cancel_url": cancel_url,
    })


def _id(value: str) -> str:
    return urllib.parse.quote(value, safe="")


def checkout_session(session_id: str) -> dict:
    return _call("GET", f"/checkout/sessions/{_id(session_id)}")


def subscription(sub_id: str) -> dict:
    return _call("GET", f"/subscriptions/{_id(sub_id)}")


def end_later(sub_id: str, on: bool) -> dict:
    """Stop at the end of the paid month, or don't after all."""
    return _call("POST", f"/subscriptions/{_id(sub_id)}", {"cancel_at_period_end": "true" if on else "false"})


def cancel(sub_id: str):
    """Now. Fine if it is over already."""
    try:
        _call("DELETE", f"/subscriptions/{_id(sub_id)}")
    except StripeError as exc:
        if exc.status not in (400, 404) or subscription_over(sub_id) is False:
            raise


def subscription_over(sub_id: str) -> bool:
    try:
        return subscription(sub_id)["status"] in ("canceled", "incomplete_expired")
    except StripeError as exc:
        if exc.status == 404:
            return False                                 # another account's: someone has to look
        raise


def open_invoice(sub_id: str) -> str | None:
    """Stripe's page for paying what is due."""
    found = _call("GET", f"/invoices?{urllib.parse.urlencode({'subscription': sub_id, 'status': 'open', 'limit': 1})}")
    return next((i["hosted_invoice_url"] for i in found["data"] if i.get("hosted_invoice_url")), None)


def card_page(sub_id: str, return_url: str) -> str:
    """Stripe's page for changing the card and seeing past payments."""
    customer = subscription(sub_id)["customer"]
    for fresh in (False, True):
        setup = None if fresh else site_cfg.get("stripe_portal")
        if not setup:
            setup = _call("POST", "/billing_portal/configurations", {
                "features[payment_method_update][enabled]": "true",
                "features[invoice_history][enabled]": "true"})["id"]
            site_cfg.update(stripe_portal=setup)
        try:
            return _call("POST", "/billing_portal/sessions", {
                "customer": customer, "configuration": setup, "return_url": return_url})["url"]
        except StripeError as exc:
            if fresh or exc.status not in (400, 404):    # else: made with an earlier account's keys
                raise
    raise StripeError("no page was opened")


def verify_webhook(payload: bytes, signature_header: str) -> dict:
    """Verify `Stripe-Signature` (t=...,v1=...) and return the event dict."""
    secret = site_cfg.get("stripe_webhook_secret", "")
    if not secret:
        raise RuntimeError("stripe_webhook_secret not configured")
    # There can be several v1 entries while a webhook secret is being rolled.
    parts = [p.strip().split("=", 1) for p in signature_header.split(",") if "=" in p]
    try:
        ts = int(next(v for k, v in parts if k == "t"))
    except (StopIteration, ValueError) as exc:
        raise RuntimeError("malformed Stripe-Signature header") from exc
    if abs(time.time() - ts) > 300:
        raise RuntimeError("webhook timestamp outside tolerance")
    signed = f"{ts}.".encode() + payload
    actual = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    if not any(k == "v1" and hmac.compare_digest(actual.encode(), v.encode()) for k, v in parts):
        raise RuntimeError("webhook signature mismatch")
    return json.loads(payload.decode())
