"""Stripe integration via the REST API using only the standard library.

No SDK dependency: create Checkout Sessions with form-encoded POSTs and
verify webhook signatures with HMAC-SHA256. Stripe is optional - the admin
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


def _post(path: str, params: dict, timeout=30):
    body = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(
        STRIPE_API + path, data=body, method="POST",
        headers={"Authorization": "Basic " + base64.b64encode(
            (site_cfg.get("stripe_secret", "") + ":").encode()).decode(),
            "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Stripe {path} -> HTTP {exc.code}: "
                           f"{exc.read().decode(errors='replace')[:500]}") from exc
    except OSError as exc:
        raise RuntimeError(f"Stripe {path} failed: {exc}") from exc


def create_checkout_session(*, order_id: int, amount_cents: int, currency: str,
                            product_name: str, success_url: str,
                            cancel_url: str) -> dict:
    return _post("/checkout/sessions", {
        "mode": "payment",
        "line_items[0][quantity]": "1",
        "line_items[0][price_data][currency]": currency,
        "line_items[0][price_data][unit_amount]": str(amount_cents),
        "line_items[0][price_data][product_data][name]": product_name,
        "metadata[order_id]": str(order_id),
        "client_reference_id": str(order_id),
        "success_url": success_url,
        "cancel_url": cancel_url,
    })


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
