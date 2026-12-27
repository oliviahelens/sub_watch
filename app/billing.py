"""Stripe Checkout, the customer portal and webhooks.

Card details never reach us: customers type them on Stripe's pages. What Stripe says about a
subscription is always fetched fresh, so late or out-of-order webhooks cannot leave us wrong.
"""
import logging
import os
from datetime import datetime, timezone

import stripe

from . import feed, monitor, outbox, status

log = logging.getLogger(__name__)
TRIAL_DAYS = 14
PRICE_TEXT = "$29 a month"
PRICE = (2900, "usd", "month", 1)   # what PRICE_TEXT promises; Checkout refuses to open if Stripe differs
NAMES = ("STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET", "STRIPE_PRICE_ID")


class NotReady(Exception):
    """Something only the owner can fix."""


def configured():
    return all(os.environ.get(name) for name in NAMES)


def is_live():
    return "_live_" in os.environ["STRIPE_SECRET_KEY"]


def client():
    """Refuses a live key until the owner has said yes, separately from pasting the key."""
    key = os.environ["STRIPE_SECRET_KEY"]
    if not key.startswith(("sk_test_", "rk_test_")) and os.environ.get("STRIPE_LIVE_APPROVED_BY_OWNER") != "yes":
        raise NotReady("This is not a Stripe test key. The owner must set STRIPE_LIVE_APPROVED_BY_OWNER=yes.")
    base = os.environ.get("STRIPE_API_BASE")    # only for testing against stripe-mock
    return stripe.StripeClient(key, base_addresses={"api": base} if base else {}, max_network_retries=2)


def start_url(connect, customer, now):
    """Where the billing button leads: the portal if there is a plan to manage, otherwise Checkout."""
    if customer["stripe_customer_id"]:      # the webhook may be late, so never rely on it here
        customer = sync(connect, customer["stripe_customer_id"], now) or customer
    if customer["subscription_status"] in (*monitor.MONITORED, "unpaid", "incomplete", "paused"):
        return client().v1.billing_portal.sessions.create(
            {"customer": customer["stripe_customer_id"], "return_url": f"{outbox.app_url()}/account"}).url
    return checkout_url(connect, customer)


def checkout_url(connect, customer):
    """Start a subscription. A returning customer does not get a second free trial."""
    api = client()
    price = api.v1.prices.retrieve(os.environ["STRIPE_PRICE_ID"])
    actual = (price.unit_amount, price.currency, *((price.recurring.interval, price.recurring.interval_count)
                                                   if price.recurring else ()))
    if actual != PRICE:
        raise NotReady(f"The price in Stripe is {actual}, but the site says {PRICE}.")
    if not customer["stripe_customer_id"]:
        made = api.v1.customers.create({"email": customer["email"], "metadata": {"customer_id": str(customer["id"])}},
                                       {"idempotency_key": f"customer-{customer['id']}-{customer['created_at'].timestamp()}"})
        with connect() as c:
            customer = c.execute("update customers set stripe_customer_id = %s where id = %s returning *",
                                 (made.id, customer["id"])).fetchone()
    # An older tab could otherwise be finished too, and start a second subscription.
    for old in api.v1.checkout.sessions.list({"customer": customer["stripe_customer_id"], "status": "open"}).data:
        api.v1.checkout.sessions.expire(old.id)
    params = {
        "mode": "subscription",
        "customer": customer["stripe_customer_id"],
        "line_items": [{"price": os.environ["STRIPE_PRICE_ID"], "quantity": 1}],
        "success_url": f"{outbox.app_url()}/account?checkout={{CHECKOUT_SESSION_ID}}",
        "cancel_url": f"{outbox.app_url()}/account",
    }
    if not customer["stripe_subscription_id"]:
        params["subscription_data"] = {"trial_period_days": TRIAL_DAYS}
    return api.v1.checkout.sessions.create(params).url


def finish_checkout(connect, customer, session_id, now):
    """Read the result as the customer returns, so they do not wait for the webhook."""
    session = client().v1.checkout.sessions.retrieve(session_id)
    if session.customer and session.customer == customer["stripe_customer_id"]:
        sync(connect, session.customer, now)


def _moment(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc) if seconds else None


def sync(connect, stripe_customer_id, now):
    """Copy a customer's subscription from Stripe, and queue the email a change calls for.

    Looks at all their subscriptions, so the end of one never hides another that is still running.
    Returns the customer, or None if we do not know them.
    """
    with connect() as c:
        # Ask Stripe only once we hold the lock, so the last writer always has the latest answer.
        customer = c.execute("select * from customers where stripe_customer_id = %s for update",
                             (stripe_customer_id,)).fetchone()
        if customer is None:
            log.error("no customer here for Stripe customer %s", stripe_customer_id)
            return None
        subs = client().v1.subscriptions.list({"customer": stripe_customer_id, "status": "all", "limit": 100}).data
        if not subs:
            return customer
        running = [s for s in subs if s.status in monitor.MONITORED]
        known = customer["stripe_subscription_id"]
        sub = max(running or subs, key=lambda s: (s.id == known, s.created) if running else s.created)
        if len(running) > 1:
            ids = sorted(s.id for s in running)
            outbox.tell_owner(c, f"double:{':'.join(ids)}", "A customer may be paying twice",
                              f"{customer['email']} has {len(ids)} running subscriptions: {', '.join(ids)}. "
                              "Check in Stripe. If so, cancel and refund the extra one.")
        on, was_on = bool(running), customer["subscription_status"] in monitor.MONITORED
        trial_end = _moment(getattr(sub, "trial_end", None))
        ends_at = _moment(getattr(sub, "cancel_at", None))
        if ends_at is None and getattr(sub, "cancel_at_period_end", False):
            ends_at = _moment(sub["items"].data[0].current_period_end)
        updated = c.execute("""update customers set stripe_subscription_id = %s, subscription_status = %s,
                               trial_ends_at = %s, ends_at = %s,
                               monitored_since = case when %s then %s else monitored_since end
                               where id = %s returning *""",
                            (sub.id, sub.status, trial_end, ends_at, on and not was_on, now, customer["id"])).fetchone()
        if any(updated[k] != customer[k] for k in ("subscription_status", "ends_at", "trial_ends_at")):
            # Anything still unsent about the old state may no longer be true.
            c.execute("""update emails set status = 'withdrawn' where customer_id = %s and status = 'queued'
                         and split_part(dedupe_key, ':', 1) in ('trial', 'payment', 'ending')""", (customer["id"],))
        if on != was_on:
            c.execute("update alerts set status = 'dropped' where customer_id = %s and status in ('pending', 'confirmed')",
                      (customer["id"],))
        if on and not was_on and known:
            # Back after a gap: start from today's records instead of alerting on old changes.
            c.execute("""update watched_licenses set license_baseline = null, insurance_baseline = null,
                         bond_baseline = null where customer_id = %s and removed_at is null""", (customer["id"],))
        moment = f"{sub.id}:{now:%Y%m%d}"
        if on and not was_on:
            trial = [f"Your free trial ends {_day(trial_end)}. After that it is {PRICE_TEXT} until you cancel, which you "
                     "can do any time from your account."] if sub.status == "trialing" else []
            _mail(c, customer, f"on:{moment}", "Sub Watch is on",
                  "We now check your subs against Washington state records every day. We write when a license, bond or "
                  "insurance record changes, and 30, 14 and 3 days before a date on file.",
                  "Every Monday you get a summary, even if nothing changed. If one does not arrive, something is wrong: "
                  "please tell us.", *trial, outbox.DISCLAIMER)
        if on and ends_at and ends_at != customer["ends_at"]:
            _mail(c, customer, f"ending:{moment}:{ends_at:%Y%m%d}", "Your cancellation is booked",
                  f"Daily checks and alerts stop on {_day(ends_at)}. You will not be charged again.",
                  "Changed your mind? You can undo this from your account before then.")
        if was_on and not on:
            why = ("Your subscription has ended." if sub.status == "canceled"
                   else "We could not take a payment for your subscription.")
            _mail(c, customer, f"off:{moment}", "Sub Watch is off",
                  f"{why} We have stopped checking your subs and will not send more alerts.",
                  "You can still sign in to download your history or start again.")
        return updated


def _day(moment):
    return status.fmt(moment.astimezone(feed.PACIFIC))


def _mail(c, customer, key, subject, *paragraphs):
    outbox.queue(c, key, customer["email"], subject, "simple", customer["id"], paragraphs=paragraphs,
                 button=("Open your account", f"{outbox.app_url()}/account"))


def handle_webhook(connect, payload, signature, now):
    """Raises ValueError or stripe.SignatureVerificationError if this is not from Stripe."""
    event = client().construct_event(payload, signature, os.environ["STRIPE_WEBHOOK_SECRET"])
    if event.livemode != is_live():
        log.warning("ignored a %s event in the other mode", event.type)
        return
    thing = event.data.object
    if not event.type.startswith("customer.subscription.") and event.type not in (
            "checkout.session.completed", "invoice.payment_failed"):
        return
    customer = sync(connect, thing.customer, now)
    if customer is None or customer["subscription_status"] not in monitor.MONITORED:
        return
    # Events can arrive late, so each email checks that it is still true.
    if event.type == "invoice.payment_failed":
        invoice = client().v1.invoices.retrieve(thing.id)
        if invoice.status == "open" and invoice.next_payment_attempt:
            with connect() as c:
                _mail(c, customer, f"payment:{invoice.id}:{thing.attempt_count}", "Your payment did not go through",
                      "Stripe could not charge your card for Sub Watch. We are still checking your subs while it tries again.",
                      "Please update your card from your account so the checks do not stop.")
    elif event.type == "customer.subscription.trial_will_end":
        ends = customer["trial_ends_at"]
        if customer["subscription_status"] == "trialing" and customer["ends_at"] is None and ends and ends > now:
            with connect() as c:
                _mail(c, customer, f"trial:{thing.id}:{ends:%Y%m%d}", "Your free trial ends soon",
                      f"Your trial ends {_day(ends)}. Your card is then charged {PRICE_TEXT}, until you cancel.",
                      "If you would rather not continue, cancel from your account before then and pay nothing.")
