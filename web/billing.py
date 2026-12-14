"""Dodo Payments subscription billing - one paid tier (Pro), monthly credit
allowance. Disabled unless DODO_PAYMENTS_API_KEY, DODO_PAYMENTS_WEBHOOK_KEY
and DODO_PRO_PRODUCT_ID are all set.

Dodo is a Merchant of Record: it handles tax/compliance, so there's no
reason to also run Stripe alongside it - this replaces billing.py's
earlier Stripe integration entirely.
"""
from __future__ import annotations

import os

PRO_PRODUCT_ID = os.environ.get("DODO_PRO_PRODUCT_ID", "")
PRO_PRICE_LABEL = os.environ.get("DODO_PRO_PRICE_LABEL", "$15/mo")
PRO_MONTHLY_CREDITS = int(os.environ.get("PRO_MONTHLY_CREDITS", "300"))
ENVIRONMENT = os.environ.get("DODO_ENVIRONMENT", "test_mode")  # or "live_mode"

# subscription.active fires on first charge; renewed/payment.succeeded fire
# together each cycle. past_due/on_hold mean "still subscribed, payment
# trouble" - we don't revoke access for those, only on cancel/expire.
RENEWAL_EVENTS = {"subscription.renewed", "payment.succeeded"}
CANCEL_EVENTS = {"subscription.cancelled", "subscription.expired", "subscription.failed"}
ACTIVATE_EVENTS = {"subscription.active"}


class WebhookError(Exception):
    pass


def enabled() -> bool:
    return bool(
        os.environ.get("DODO_PAYMENTS_API_KEY")
        and os.environ.get("DODO_PAYMENTS_WEBHOOK_KEY")
        and PRO_PRODUCT_ID
        and os.environ.get("PUBLIC_URL")
    )


def _client():
    from dodopayments import DodoPayments

    return DodoPayments(
        bearer_token=os.environ["DODO_PAYMENTS_API_KEY"],
        webhook_key=os.environ["DODO_PAYMENTS_WEBHOOK_KEY"],
        environment=ENVIRONMENT,
    )


def checkout_url(user_id: int, email: str) -> str:
    """Create a hosted checkout session for the Pro subscription.

    Metadata propagation to webhook payloads isn't guaranteed by Dodo's
    docs, so the webhook handler looks the user up by email (unique in our
    schema) rather than relying on metadata - metadata is still attached
    as a belt-and-suspenders extra.
    """
    base = os.environ["PUBLIC_URL"].rstrip("/")
    session = _client().checkout_sessions.create(
        product_cart=[{"product_id": PRO_PRODUCT_ID, "quantity": 1}],
        customer={"email": email},
        return_url=f"{base}/app?sub=1",
        cancel_url=f"{base}/app?sub=0",
        metadata={"user_id": str(user_id)},
    )
    return session.checkout_url


def parse_webhook(payload: bytes, headers: dict) -> dict | None:
    """Verify the Standard Webhooks signature and return a normalized event,
    or None for an event type this app doesn't act on.

    Returned dict: {"kind": "activate"|"renew"|"cancel", "email": str,
    "subscription_id": str, "event_id": str} - event_id is used as the
    ledger's unique `ref` so a retried webhook delivery is a no-op.
    """
    try:
        event = _client().webhooks.unwrap(payload, headers=headers)
    except Exception as e:  # signature invalid, expired timestamp, malformed body
        raise WebhookError("Invalid webhook") from e

    event_type = getattr(event, "type", None) or (event.get("type") if isinstance(event, dict) else None)
    data = getattr(event, "data", None) or (event.get("data") if isinstance(event, dict) else {}) or {}

    def get(key):
        return getattr(data, key, None) if not isinstance(data, dict) else data.get(key)

    # data.id is only safe as a subscription id on a subscription.* event -
    # on payment.succeeded, data.id is the *payment's* id, not the
    # subscription's. Falling back to it there bound credits/cancellation
    # to the wrong identifier. Require the explicit subscription_id field
    # for any non-subscription event instead of guessing.
    is_subscription_event = bool(event_type) and event_type.startswith("subscription.")
    subscription_id = get("subscription_id") or (get("id") if is_subscription_event else None)
    customer = get("customer") or {}
    email = (customer.get("email") if isinstance(customer, dict) else getattr(customer, "email", None)) or ""
    event_id = headers.get("webhook-id") or headers.get("Webhook-Id") or ""
    product_id = get("product_id")

    if event_type in ACTIVATE_EVENTS:
        kind = "activate"
    elif event_type in RENEWAL_EVENTS:
        kind = "renew"
    elif event_type in CANCEL_EVENTS:
        kind = "cancel"
    else:
        return None

    if not email or not subscription_id or not event_id:
        raise WebhookError("Webhook event missing required fields")
    # Only grant/renew credits for our Pro product - a cart that also held
    # another product (or a webhook for an unrelated product entirely)
    # should never top someone up. Skip the check when the payload doesn't
    # carry product_id at all (unconfirmed field) rather than block
    # legitimate events on a guess; cancel/expire act on subscription_id
    # alone and need no product check.
    if kind in ("activate", "renew") and product_id and product_id != PRO_PRODUCT_ID:
        return None
    return {"kind": kind, "email": email.lower(), "subscription_id": subscription_id, "event_id": event_id}
