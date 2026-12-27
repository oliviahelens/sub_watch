"""Sign-in, the account page, billing and history."""
import csv
import hashlib
import hmac
import io
import json
import re
import threading
import time
from datetime import datetime, timedelta
from email import message_from_bytes, policy
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import stripe
from fastapi.testclient import TestClient

from app import account, feed, jobs, mailer, main, web
from tests.conftest import NOW

FOXPL, HANDY, ENDS_27 = "FOXPLPHA644R", "HANDYCS747LQ", "AGFLOFL844OW"


class FakeStripe(BaseHTTPRequestHandler):
    """Answers the few Stripe calls we make. The real Stripe client library talks to it over HTTP."""
    calls, subscription, price, invoice, every, broken = [], {}, {}, {}, {}, False

    def answer(self):
        path = urlparse(self.path).path
        body = parse_qs(self.rfile.read(int(self.headers.get("content-length") or 0)).decode())
        self.calls.append((self.command, path, {k: v[0] for k, v in body.items()}))
        reply = {
            "/v1/customers": {"id": "cus_1", "object": "customer"},
            "/v1/prices/price_1": {"id": "price_1", "object": "price", **self.price},
            "/v1/checkout/sessions": {"id": "cs_2", "object": "checkout.session", "url": "https://checkout.stripe.com/c/2"}
            if self.command == "POST" else {"object": "list", "url": path, "has_more": False,
                                            "data": [{"id": "cs_1", "object": "checkout.session"}]},
            "/v1/checkout/sessions/cs_1/expire": {"id": "cs_1", "object": "checkout.session"},
            "/v1/checkout/sessions/cs_2": {"id": "cs_2", "object": "checkout.session", "customer": "cus_1",
                                           "subscription": self.subscription.get("id")},
            "/v1/billing_portal/sessions": {"id": "bps_1", "object": "billing_portal.session",
                                            "url": "https://billing.stripe.com/p/1"},
            "/v1/subscriptions": {"object": "list", "url": path, "has_more": False, "data": list(self.every.values())},
            "/v1/invoices/in_1": {"id": "in_1", "object": "invoice", "customer": "cus_1", **self.invoice},
        }.get(path) if not self.broken else None
        payload = json.dumps(reply or {"error": {"message": f"no such thing: {path}"}}).encode()
        self.send_response(200 if reply else 404)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = do_DELETE = answer

    def log_message(self, *args):
        pass


@pytest.fixture
def stripe_api(monkeypatch):
    server = HTTPServer(("127.0.0.1", 0), FakeStripe)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    FakeStripe.calls, FakeStripe.subscription, FakeStripe.every, FakeStripe.broken = [], {}, {}, False
    FakeStripe.invoice = {"status": "open", "next_payment_attempt": int(NOW.timestamp()) + 86400}
    FakeStripe.price = {"unit_amount": 2900, "currency": "usd", "recurring": {"interval": "month", "interval_count": 1}}
    for name, value in {"STRIPE_SECRET_KEY": "sk_test_1", "STRIPE_WEBHOOK_SECRET": "whsec_1", "STRIPE_PRICE_ID": "price_1",
                        "STRIPE_API_BASE": f"http://127.0.0.1:{server.server_port}"}.items():
        monkeypatch.setenv(name, value)
    yield FakeStripe
    server.shutdown()
    server.server_close()


@pytest.fixture
def clock(monkeypatch):
    moment = [NOW]
    monkeypatch.setattr(account, "now", lambda: moment[0])
    return moment


@pytest.fixture
def site(world, stripe_api, clock):
    for limit in (web.check_limit, web.email_limit, web.recipient_limit, web.signin_limit):
        limit.hits.clear()
    web.reports.clear()
    return TestClient(main.app, base_url="https://subwatch.example", follow_redirects=False)


def inbox(world):
    """Every message really handed to the mailer, sign-in links included."""
    if not world.folder.exists():
        return []
    files = sorted(world.folder.iterdir(), key=lambda p: p.stat().st_mtime_ns)
    return [message_from_bytes(p.read_bytes(), policy=policy.default) for p in files]


def link(world, n=-1):
    text = inbox(world)[n].get_body(("plain",)).get_content()
    return re.search(r"https://subwatch\.example(/signin/\S+)", text)[1]


def sign_in(site, world, email="gc@example.com"):
    assert site.post("/signin", data={"email": email}).status_code == 200
    response = site.post(link(world))
    assert response.status_code == 303 and response.headers["location"] == "/account"
    return world.sql("select * from customers where email = %s", email.lower())[0]


def set_subscription(status="trialing", id_="sub_1", **more):
    FakeStripe.subscription = {"id": id_, "object": "subscription", "customer": "cus_1", "status": status,
                               "trial_end": int((NOW + timedelta(days=14)).timestamp()), "cancel_at_period_end": False,
                               "items": {"object": "list", "data": [{"id": "si_1", "object": "subscription_item",
                                         "current_period_end": int((NOW + timedelta(days=14)).timestamp())}]}, **more}
    FakeStripe.subscription["created"] = FakeStripe.every.get(id_, {}).get("created", 1000 + len(FakeStripe.every))
    FakeStripe.every[id_] = FakeStripe.subscription


def webhook(site, type_, thing, secret="whsec_1", livemode=False, age=0):
    payload = json.dumps({"id": "evt_1", "object": "event", "type": type_, "livemode": livemode, "data": {"object": thing}})
    sent = int(time.time()) - age
    signature = hmac.new(secret.encode(), f"{sent}.{payload}".encode(), hashlib.sha256).hexdigest()
    return site.post("/stripe/webhook", content=payload, headers={"stripe-signature": f"t={sent},v1={signature}"})


def subscribe(site, world, **kwargs):
    customer = sign_in(site, world)
    site.post("/billing")
    set_subscription(**kwargs)
    assert webhook(site, "customer.subscription.created", FakeStripe.subscription).status_code == 200
    return customer["id"]


# --- signing in -----------------------------------------------------------------------

def test_a_link_signs_in_once(site, world):
    site.post("/signin", data={"email": "GC@Example.com"})
    path = link(world)
    for _ in range(2):      # a mail scanner opening the link does not use it up
        assert "One more click" in site.get(path).text
    response = site.post(path)
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie
    assert "Signed in as gc@example.com" in site.get("/account").text
    assert site.post(path).status_code == 410
    assert len(world.sql("select 1 from customers")) == 1


def test_a_link_expires(site, world, clock):
    site.post("/signin", data={"email": "gc@example.com"})
    clock[0] += timedelta(minutes=16)
    assert site.post(link(world)).status_code == 410
    assert world.sql("select 1 from customers") == []


def test_a_session_expires_and_sign_out_ends_it(site, world, clock):
    sign_in(site, world)
    cookie = site.cookies["session"]
    assert site.get("/account").status_code == 200
    site.post("/signout")
    site.cookies.set("session", cookie)
    assert site.get("/account").headers["location"] == "/signin"
    site.cookies.clear()
    sign_in(site, world)
    clock[0] += timedelta(days=31)
    assert site.get("/account").headers["location"] == "/signin"


def test_secrets_are_stored_hashed(site, world):
    sign_in(site, world)
    stored = str(world.sql("select * from signin_tokens") + world.sql("select * from sessions") + world.sql("select * from emails"))
    assert link(world).split("/")[-1] not in stored and site.cookies["session"] not in stored


def test_sign_in_does_not_reveal_who_has_an_account(site, world):
    world.customer("known@example.com")
    a = site.post("/signin", data={"email": "known@example.com"})
    b = site.post("/signin", data={"email": "other@example.com"})
    assert a.status_code == b.status_code and a.text.replace("known", "") == b.text.replace("other", "")


def test_one_address_cannot_be_flooded_with_links(site, world):
    codes = [site.post("/signin", data={"email": "gc@example.com"}).status_code for _ in range(6)]
    assert codes == [200] * 5 + [429]


@pytest.mark.parametrize("path", ["/subs", "/subs/remove", "/billing", "/history.csv", "/account"])
def test_pages_need_a_session(site, path):
    response = site.get(path) if path in ("/account", "/history.csv") else site.post(path, data={"watched_id": 1})
    assert response.status_code == 303 and response.headers["location"] == "/signin"


def test_forms_on_other_sites_are_refused(site, world):
    sign_in(site, world)
    assert site.post("/subs", data={"licenses": HANDY}, headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert site.post("/subs", data={"licenses": HANDY}, headers={"sec-fetch-site": "same-origin"}).status_code == 200


def test_closed_until_everything_is_set_up(site, monkeypatch):
    for name in ("STRIPE_PRICE_ID", "OWNER_EMAIL", "APP_URL", "MAIL_OUTBOX", "DATABASE_URL"):
        with monkeypatch.context() as m:
            m.delenv(name)
            assert site.get("/signin").status_code == 404 and "Sign in" not in site.get("/").text
            assert site.get("/account").status_code == 404 and site.post("/billing").status_code == 303
    assert "Sign in" in site.get("/").text


# --- the watch list -------------------------------------------------------------------------

def test_from_checker_to_watch_list(site, world, monkeypatch):
    real = feed.check

    async def check(numbers):
        async with httpx.AsyncClient(transport=httpx.MockTransport(world.state)) as client:
            return await real(numbers, client, NOW)
    monkeypatch.setattr(feed, "check", check)
    page = site.post("/check", data={"licenses": f"{HANDY} {FOXPL} ZZZZZZZ999ZZ"}).text
    assert "Start with these subs" in page and "$29 a month" in page and "14-day free trial" in page
    site.post("/signin", data={"email": "gc@example.com", "report_id": next(reversed(web.reports))})
    site.post(link(world))
    page = site.get("/account").text
    assert HANDY in page and FOXPL in page and "ZZZZZZZ999ZZ" not in page
    assert "Start free trial" in page and "Free for 14 days, then $29 a month until you cancel" in page
    assert "This is not proof of coverage" in page


def test_adding_and_removing(site, world):
    sign_in(site, world)
    page = site.post("/subs", data={"licenses": f"{HANDY}\nABCD*123\nZZZZZZZ999ZZ"}).text
    assert f"Added {HANDY}." in page and "no such license: ZZZZZZZ999ZZ" in page and "<li>ABCD*123</li>" in page
    assert "Already on your list" in site.post("/subs", data={"licenses": HANDY}).text
    (sub,) = world.sql("select id from watched_licenses")
    other = TestClient(main.app, base_url="https://subwatch.example", follow_redirects=False)
    sign_in(other, world, "other@example.com")
    other.post("/subs/remove", data={"watched_id": sub["id"]})
    assert HANDY in site.get("/account").text       # someone else cannot remove it, or see it
    assert HANDY not in other.get("/account").text
    site.post("/subs/remove", data={"watched_id": sub["id"]})
    assert HANDY not in site.get("/account").text


def test_problems_come_first(site, world):
    sign_in(site, world)
    page = site.post("/subs", data={"licenses": f"{HANDY} KENNEEL752BS RICHOHL821DT NEATPPL817KA"}).text
    order = [page.index(f'"number">{n}') for n in ("NEATPPL817KA", "RICHOHL821DT", "KENNEEL752BS", HANDY)]
    assert order == sorted(order)


def test_too_many_at_once(site, world):
    sign_in(site, world)
    many = "\n".join(f"ABCDEFG{n:03}AB" for n in range(51))
    assert site.post("/subs", data={"licenses": many}).status_code == 400


def test_the_page_marks_unconfirmed_changes_and_bad_data(site, world, clock):
    subscribe(site, world, status="active")
    site.post("/subs", data={"licenses": f"{ENDS_27} {HANDY} {FOXPL}"})
    assert "first daily check runs after 9 AM" in site.get("/account").text
    world.state.delete(feed.INSURANCE, ENDS_27)
    clock[0] = datetime(2026, 12, 27, 9, 5, tzinfo=feed.PACIFIC)
    world.tick(clock[0])
    page = site.get("/account").text
    assert "Last full check: Dec 27, 2026, 9:05 AM Pacific" in page and "not confirmed yet" in page
    world.tick(clock[0] + timedelta(hours=4))
    page = site.get("/account").text
    assert "not confirmed yet" not in page and "last policy listed ended Dec 27, 2026" in page
    world.state.fail = 503
    clock[0] += timedelta(days=1)
    world.tick(clock[0])
    assert "cannot get good data from the state" in site.get("/account").text


def test_the_page_shows_trouble_after_the_morning_check(site, world, clock):
    subscribe(site, world, status="active")
    site.post("/subs", data={"licenses": f"{ENDS_27} {HANDY} {FOXPL}"})
    world.state.delete(feed.INSURANCE, ENDS_27)
    world.day((2026, 12, 27), (9,))
    clock[0] = datetime(2026, 12, 27, 13, 30, tzinfo=feed.PACIFIC)
    world.state.fail = 503
    world.day((2026, 12, 27), (13,))
    assert "cannot get good data from the state" in site.get("/account").text
    assert "Alerts are paused" in world.owner_mail()[0]
    world.state.fail = None
    world.day((2026, 12, 27), (14,))
    assert "cannot get good data from the state" not in site.get("/account").text


def test_the_hold_notice_stays_until_release(site, world, clock):
    subscribe(site, world, status="active")
    numbers = [HANDY, FOXPL, "CUTTIEF995KD", "BRANDAC773DO"]
    site.post("/subs", data={"licenses": " ".join(numbers)})
    for number in numbers[:3]:
        world.state.delete(feed.INSURANCE, number)
    world.day((2026, 12, 27)), world.day((2026, 12, 28))
    clock[0] = datetime(2026, 12, 28, 19, tzinfo=feed.PACIFIC)
    assert "Alerts are on hold" in site.get("/account").text
    jobs.main(["release"])
    assert "Alerts are on hold" not in site.get("/account").text


# --- billing ------------------------------------------------------------------------------------

def test_checkout_starts_a_trial(site, world, stripe_api):
    sign_in(site, world)
    response = site.post("/billing")
    assert response.headers["location"] == "https://checkout.stripe.com/c/2"
    (form,) = [body for method, path, body in stripe_api.calls if (method, path) == ("POST", "/v1/checkout/sessions")]
    assert form["mode"] == "subscription" and form["customer"] == "cus_1"
    assert form["line_items[0][price]"] == "price_1" and form["subscription_data[trial_period_days]"] == "14"
    assert ("POST", "/v1/checkout/sessions/cs_1/expire", {}) in stripe_api.calls     # an older tab cannot also be paid
    set_subscription()
    assert site.get("/account?checkout=cs_2").headers["location"] == "/account"
    page = site.get("/account").text
    assert "Free trial until Jan 9, 2027" in page and "Manage billing or cancel" in page
    (sent,) = world.mail()
    assert "Sub Watch is on" in sent and "Your free trial ends Jan 9, 2027. After that it is $29 a month" in sent
    assert site.post("/billing").headers["location"] == "https://billing.stripe.com/p/1"


def test_no_second_trial(site, world, stripe_api):
    subscribe(site, world)
    set_subscription("canceled")
    webhook(site, "customer.subscription.deleted", stripe_api.subscription)
    assert "Start again" in site.get("/account").text and "charged today" in site.get("/account").text
    stripe_api.calls.clear()
    site.post("/billing")
    (form,) = [body for method, path, body in stripe_api.calls if (method, path) == ("POST", "/v1/checkout/sessions")]
    assert "subscription_data[trial_period_days]" not in form


def test_someone_elses_checkout_is_ignored(site, world):
    sign_in(site, world)
    set_subscription()
    site.get("/account?checkout=cs_2")      # cs_2 belongs to cus_1, and this customer has no Stripe id yet
    assert world.sql("select subscription_status from customers") == [{"subscription_status": "none"}]


def test_a_price_that_differs_from_the_site_stops_checkout(site, world, stripe_api):
    sign_in(site, world)
    stripe_api.price = {**stripe_api.price, "unit_amount": 4900}
    response = site.post("/billing")
    assert response.status_code == 502 and "could not reach the payment page" in response.text
    assert not [c for c in stripe_api.calls if c[1] == "/v1/checkout/sessions"]
    assert "4900" in world.sql("select body_text from emails where to_address = 'owner@example.com'")[0]["body_text"]


@pytest.mark.parametrize("key", ["sk_live_1", "rk_live_1", "nonsense"])
def test_live_keys_need_the_owners_yes(site, world, stripe_api, monkeypatch, key):
    sign_in(site, world)
    monkeypatch.setenv("STRIPE_SECRET_KEY", key)
    assert site.post("/billing").status_code == 502 and stripe_api.calls == []
    monkeypatch.setenv("STRIPE_LIVE_APPROVED_BY_OWNER", "yes")
    assert site.post("/billing").status_code == 303


def test_webhooks_must_be_signed_fresh_and_in_the_right_mode(site, world, stripe_api):
    sign_in(site, world)
    site.post("/billing")
    set_subscription()
    event = ("customer.subscription.created", stripe_api.subscription)
    assert webhook(site, *event, secret="whsec_wrong").status_code == 400
    assert webhook(site, *event, age=3600).status_code == 400
    assert site.post("/stripe/webhook", content="{}").status_code == 400
    assert webhook(site, *event, livemode=True).status_code == 200
    assert world.sql("select subscription_status from customers") == [{"subscription_status": "none"}]
    assert webhook(site, *event).status_code == 200
    assert world.sql("select subscription_status from customers") == [{"subscription_status": "trialing"}]


def test_repeated_and_late_webhooks(site, world, stripe_api):
    subscribe(site, world, status="active")
    old = {**stripe_api.subscription, "status": "trialing"}
    for _ in range(3):
        webhook(site, "customer.subscription.updated", old)     # late: Stripe itself says active
    assert world.sql("select subscription_status from customers") == [{"subscription_status": "active"}]
    assert len(world.mail()) == 1


def test_a_failed_webhook_is_answered_so_stripe_retries(site, world, stripe_api):
    sign_in(site, world)
    site.post("/billing")
    set_subscription()
    stripe_api.broken = True
    with pytest.raises(stripe.StripeError):      # a 500 outside the test client
        webhook(site, "customer.subscription.created", stripe_api.subscription)


def test_billing_emails(site, world, stripe_api):
    subscribe(site, world)
    trial = {**stripe_api.subscription}
    for _ in range(2):
        webhook(site, "customer.subscription.trial_will_end", trial)
    set_subscription("past_due")
    invoice = {"id": "in_1", "object": "invoice", "customer": "cus_1", "attempt_count": 1}
    for attempt in (1, 1, 2):
        webhook(site, "invoice.payment_failed", {**invoice, "attempt_count": attempt})
    webhook(site, "customer.subscription.updated", stripe_api.subscription)
    assert "last payment did not go through" in site.get("/account").text
    set_subscription("active", cancel_at_period_end=True)
    for _ in range(2):
        webhook(site, "customer.subscription.updated", stripe_api.subscription)
    assert "Daily checks stop on Jan 9, 2027" in site.get("/account").text
    set_subscription("canceled")
    for _ in range(2):
        webhook(site, "customer.subscription.deleted", stripe_api.subscription)
    webhook(site, "invoice.payment_failed", {**invoice, "attempt_count": 3})    # no longer true or useful
    assert [m.split("\n")[0] for m in world.mail()] == [
        "Sub Watch is on", "Your free trial ends soon", "Your payment did not go through", "Your payment did not go through",
        "Your cancellation is booked", "Sub Watch is off"]
    assert "Jan 9, 2027. Your card is then charged $29 a month" in world.mail()[1]


def test_no_trial_ending_email_after_canceling(site, world, stripe_api):
    subscribe(site, world, cancel_at=int((NOW + timedelta(days=14)).timestamp()))
    webhook(site, "customer.subscription.trial_will_end", stripe_api.subscription)
    assert not [m for m in world.mail() if "trial ends soon" in m]


def test_coming_back_starts_from_todays_records(site, world, stripe_api, clock):
    subscribe(site, world, status="active")
    site.post("/subs", data={"licenses": f"{ENDS_27} {HANDY} {FOXPL}"})
    set_subscription("canceled")
    webhook(site, "customer.subscription.deleted", stripe_api.subscription)
    world.state.delete(feed.INSURANCE, ENDS_27)
    world.day((2026, 12, 27))
    clock[0] = datetime(2026, 12, 28, 20, tzinfo=feed.PACIFIC)
    set_subscription("active", id_="sub_2")
    webhook(site, "customer.subscription.created", stripe_api.subscription)
    world.day((2026, 12, 29)), world.day((2026, 12, 30))
    assert not [m for m in world.mail() if "changed" in m.split("\n")[0]]


def test_canceling_drops_changes_still_being_checked(site, world, stripe_api):
    subscribe(site, world, status="active")
    site.post("/subs", data={"licenses": f"{ENDS_27} {HANDY} {FOXPL}"})
    world.state.delete(feed.INSURANCE, ENDS_27)
    world.day((2026, 12, 27), (9,))
    set_subscription("canceled")
    webhook(site, "customer.subscription.deleted", stripe_api.subscription)
    assert "not confirmed yet" not in site.get("/account").text


def test_late_news_about_a_replaced_subscription_is_ignored(site, world, stripe_api):
    subscribe(site, world)
    set_subscription("canceled")
    webhook(site, "customer.subscription.deleted", stripe_api.subscription)
    set_subscription("active", id_="sub_2")
    webhook(site, "customer.subscription.created", stripe_api.subscription)
    set_subscription("canceled")
    webhook(site, "customer.subscription.deleted", stripe_api.subscription)
    assert world.sql("select subscription_status, stripe_subscription_id from customers") == [
        {"subscription_status": "active", "stripe_subscription_id": "sub_2"}]


def test_two_running_subscriptions_reach_the_owner(site, world, stripe_api):
    subscribe(site, world, status="active")
    set_subscription("active", id_="sub_2")
    webhook(site, "customer.subscription.created", stripe_api.subscription)
    assert "2 running subscriptions: sub_1, sub_2" in world.owner_mail()[0]
    for ended in ("sub_2", "sub_1"):        # whichever one the owner cancels, the customer stays on
        set_subscription("active", id_="sub_1"), set_subscription("active", id_="sub_2")
        set_subscription("canceled", id_=ended)
        webhook(site, "customer.subscription.deleted", stripe_api.subscription)
        assert world.sql("select subscription_status from customers") == [{"subscription_status": "active"}]
    assert len(world.mail()) == 1       # only the welcome


def test_paying_twice_is_prevented_when_the_webhook_is_late(site, world, stripe_api):
    sign_in(site, world)
    site.post("/billing")
    set_subscription()      # they paid, then closed the tab, and no webhook has arrived
    stripe_api.calls.clear()
    assert site.post("/billing").headers["location"] == "https://billing.stripe.com/p/1"
    assert ("POST", "/v1/checkout/sessions") not in [c[:2] for c in stripe_api.calls]
    set_subscription("canceled")
    site.post("/billing")
    (form,) = [body for method, path, body in stripe_api.calls if (method, path) == ("POST", "/v1/checkout/sessions")]
    assert "subscription_data[trial_period_days]" not in form


@pytest.mark.parametrize("invoice", [{"status": "paid", "next_payment_attempt": None},      # they have since paid
                                     {"status": "open", "next_payment_attempt": None}])     # and Stripe has given up
def test_payment_emails_are_true_when_sent(site, world, stripe_api, invoice):
    subscribe(site, world, status="past_due")
    stripe_api.invoice = invoice
    webhook(site, "invoice.payment_failed", {"id": "in_1", "object": "invoice", "customer": "cus_1", "attempt_count": 4})
    assert not [m for m in world.mail() if "payment" in m.split("\n")[0]]


def test_a_late_trial_notice_is_not_sent(site, world, stripe_api, clock):
    subscribe(site, world)
    old = stripe_api.subscription
    clock[0] += timedelta(days=15)
    webhook(site, "customer.subscription.trial_will_end", old)      # late, and Stripe has not moved it on yet
    set_subscription("active")
    webhook(site, "customer.subscription.trial_will_end", old)
    assert not [m for m in world.mail() if "trial ends soon" in m]


def test_unsent_billing_mail_is_withdrawn_when_it_stops_being_true(site, world, stripe_api, monkeypatch):
    subscribe(site, world)
    with monkeypatch.context() as m:
        m.setattr(mailer, "send", lambda *a: (_ for _ in ()).throw(mailer.NotSent("outage")))
        webhook(site, "customer.subscription.trial_will_end", stripe_api.subscription)
        set_subscription("trialing", cancel_at_period_end=True)
        webhook(site, "customer.subscription.updated", stripe_api.subscription)
    world.tick(NOW)
    assert [m.split("\n")[0] for m in world.mail()] == ["Sub Watch is on", "Your cancellation is booked"]


# --- history and health ---------------------------------------------------------------------------

def test_history(site, world, clock):
    subscribe(site, world, status="active")
    site.post("/subs", data={"licenses": f"{ENDS_27} {HANDY} {FOXPL}"})
    world.state.edit(feed.GENERAL, HANDY, businessname="=HYPERLINK(1)")
    world.state.delete(feed.INSURANCE, ENDS_27)
    world.day((2026, 12, 27), (9,))
    (sub,) = world.sql("select id from watched_licenses where license_number = %s", FOXPL)
    clock[0] = datetime(2026, 12, 27, 12, tzinfo=feed.PACIFIC)
    site.post("/subs/remove", data={"watched_id": sub["id"]})
    world.customer("other@example.com", numbers=[FOXPL], at=datetime(2026, 12, 28, 8, tzinfo=feed.PACIFIC))
    response = site.get("/history.csv")
    assert response.headers["content-type"].startswith("text/csv") and "attachment" in response.headers["content-disposition"]
    rows = list(csv.DictReader(io.StringIO(response.text.removeprefix("\ufeff"))))
    assert len(rows) == 6       # three when added, three on the 27th, none after a sub was removed
    newest = {r["license number"]: r for r in rows[:3]}
    assert newest[ENDS_27]["insurance status"] == "lapsed" and newest[ENDS_27]["insurance end date"] == "2026-12-27"
    assert newest[HANDY]["contractor"] == "'=HYPERLINK(1)" and newest[HANDY]["bond end date"] == "until canceled"
    assert newest[HANDY]["insurer"] and newest[HANDY]["surety"]
    assert newest[HANDY]["checked at (Pacific)"] == "Dec 27, 2026, 9:05 AM Pacific"


def test_healthz(site, world, monkeypatch):
    assert site.get("/healthz").text == "ok"
    world.customer(numbers=[HANDY], at=NOW - timedelta(days=400))
    response = site.get("/healthz")
    assert response.status_code == 503 and response.text == "the daily check is overdue"
    monkeypatch.setenv("DATABASE_URL", "postgresql://127.0.0.1:1/none")
    assert site.get("/healthz").status_code == 503


def test_pages_are_private(site):
    response = site.get("/account")
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "same-origin"     # "no-referrer" would hide our own origin from us
    assert "https://checkout.stripe.com" in response.headers["content-security-policy"]


def test_a_body_without_a_length_is_refused(site):
    assert site.post("/check", content=iter([b"licenses=", b"A" * 100_000])).status_code == 413
