"""Pages for signed-in customers: their subs, billing and history."""
import logging
import os
from datetime import datetime

import stripe
from fastapi import APIRouter, BackgroundTasks, Form, Request
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from . import auth, billing, db, feed, history, mailer, monitor, notify, outbox, status
from .licenses import parse_licenses
from .web import check_limit, email_limit, recall, signin_limit, templates, visitor

log = logging.getLogger(__name__)
router = APIRouter()
COOKIE = "session"


def ready():
    """Monitoring is offered only when every piece of it works."""
    return (db.configured() and mailer.configured() and billing.configured()
            and all(os.environ.get(name) for name in ("APP_URL", "OWNER_EMAIL")))


templates.env.globals.update(can_monitor=ready, PRICE_TEXT=billing.PRICE_TEXT, TRIAL_DAYS=billing.TRIAL_DAYS,
                             MAX_WATCHED=monitor.MAX_WATCHED)


def now():
    return datetime.now(feed.PACIFIC)


def signed_in(request):
    if not ready():
        return None
    with db.connect() as c:
        return auth.customer_for(c, request.cookies.get(COOKIE), now())


def to(path):
    return RedirectResponse(path, 303)


def closed(request):
    return templates.TemplateResponse(request, "message.html", {
        "title": "Not open yet", "text": "Daily monitoring is not open yet. The free checker is on the front page."},
        status_code=404)


# --- signing in ----------------------------------------------------------------

@router.get("/signin")
def signin_page(request: Request):
    if not ready():
        return closed(request)
    return templates.TemplateResponse(request, "signin.html", {})


@router.post("/signin")
def signin(request: Request, email: str = Form(""), report_id: str = Form("")):
    if not ready():
        return closed(request)
    address, report = email.strip(), recall(report_id)

    def again(error, code):
        return templates.TemplateResponse(request, "signin.html", {"email": address, "error": error,
                                                                   "report_id": report_id}, status_code=code)
    if not mailer.valid_address(address):
        return again("That does not look like an email address.", 400)
    if not email_limit.allow(visitor(request)) or not signin_limit.allow(address.lower()):
        return again("Too many sign-in emails. Please try again later.", 429)
    numbers = [r.license_number for r in report.rows if r.license.state != status.NOT_FOUND] if report else []
    try:
        auth.send_link(db.connect, address, numbers, now())
    except Exception:
        log.exception("could not send a sign-in link")
        return again("We could not send that email. Please try again.", 502)
    return templates.TemplateResponse(request, "message.html", {
        "title": "Check your email", "text": f"We sent a sign-in link to {address}. It works once and lasts 15 minutes."})


@router.get("/signin/{token}")
def confirm_page(request: Request, token: str):
    """A button, because mail scanners open links and would otherwise use it up."""
    return templates.TemplateResponse(request, "confirm.html", {"token": token})


@router.post("/signin/{token}")
def confirm(request: Request, token: str):
    if not ready():
        return closed(request)
    result = auth.use_link(db.connect, token, now())
    if result is None:
        return templates.TemplateResponse(request, "signin.html", {
            "error": "That link has expired or was already used. We can send a new one."}, status_code=410)
    session, customer_id, licenses = result
    if licenses:
        monitor.add(db.connect, customer_id, licenses, now())
    response = to("/account")
    response.set_cookie(COOKIE, session, max_age=int(auth.SESSION_LIFE.total_seconds()), httponly=True,
                        samesite="lax", secure=outbox.app_url().startswith("https://"))
    return response


@router.post("/signout")
def signout(request: Request):
    if token := request.cookies.get(COOKIE):
        with db.connect() as c:
            auth.end_session(c, token)
    response = to("/")
    response.delete_cookie(COOKIE)
    return response


# --- the account page ------------------------------------------------------------

def account_page(request, customer, code=200, **extra):
    with db.connect() as c:
        watches = monitor.watched(c, customer["id"])
        current = monitor.latest(c, [w["license_number"] for w in watches])
        waiting = {(a["license_number"], a["part"]) for a in c.execute(
            "select license_number, part from alerts where customer_id = %s and status = 'pending'", (customer["id"],))}
        alerts = c.execute("""select a.*, e.sent_at from alerts a left join emails e on e.id = a.email_id
                              where a.customer_id = %s and a.status = 'emailed' order by a.id desc limit 20""",
                           (customer["id"],)).fetchall()
        last = notify.last_good_check(c)
        newest = c.execute("""select status, released_at from job_runs where job = 'daily'
                              order by id desc limit 1""").fetchone()
    subs = [{"watch": w, "snap": current.get(w["license_number"]),
             "name": notify.name_of(current.get(w["license_number"]), "Name not available"),
             "link": notify.link_of(current.get(w["license_number"]), w["license_number"])} for w in watches]
    subs.sort(key=lambda s: [not part for part in notify.rank(s["snap"])])      # problems first, then dates
    on = customer["subscription_status"] in monitor.MONITORED
    since = max(filter(None, (last, customer["monitored_since"])), default=None)
    problem = on and ("held" if newest and newest["status"] == "held" and not newest["released_at"] else
                      "down" if (newest and newest["status"] == "failed") or now() - since > notify.OVERDUE else None)
    return templates.TemplateResponse(request, "account.html", {
        "customer": customer, "subs": subs, "on": on, "waiting": waiting, "alerts": alerts, "last": last,
        "problem": problem, **extra}, status_code=code)


@router.get("/account")
def account(request: Request, tasks: BackgroundTasks, checkout: str = ""):
    if not ready():
        return closed(request)
    customer = signed_in(request)
    if customer is None:
        return to("/signin")
    if checkout:
        try:
            billing.finish_checkout(db.connect, customer, checkout, now())
            tasks.add_task(outbox.flush, db.connect, now())
        except Exception:
            log.exception("could not read a finished checkout; the webhook will bring it")
        return RedirectResponse("/account", 303, background=tasks)
    return account_page(request, customer)


@router.post("/subs")
def add_subs(request: Request, licenses: str = Form("")):
    customer = signed_in(request)
    if customer is None:
        return to("/signin")
    numbers, unread = parse_licenses(licenses)
    if not check_limit.allow(visitor(request)):
        return account_page(request, customer, 429, pasted=licenses, error="That is a lot of changes. Please try again in an hour.")
    if len(numbers) > monitor.MAX_WATCHED:
        return account_page(request, customer, 400, pasted=licenses,
                            error=f"That is {len(numbers)} license numbers. The plan covers {monitor.MAX_WATCHED}.")
    added, missing, over = monitor.add(db.connect, customer["id"], numbers, now()) if numbers else ([], [], [])
    return account_page(request, customer, added=added, missing=missing, over=over, unread=unread, tried=True,
                        already=[n for n in numbers if n not in {*added, *missing, *over}])


@router.post("/subs/remove")
def remove_sub(request: Request, watched_id: int = Form(...)):
    customer = signed_in(request)
    if customer is None:
        return to("/signin")
    with db.connect() as c:
        monitor.remove(c, customer["id"], watched_id, now())
    return to("/account")


@router.get("/history.csv")
def history_csv(request: Request):
    customer = signed_in(request)
    if customer is None:
        return to("/signin")
    with db.connect() as c:
        body = "\ufeff" + "".join(history.write_csv(c, customer["id"]))
    return Response(body, media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="sub-watch-history-{now():%Y-%m-%d}.csv"'})


# --- billing ------------------------------------------------------------------------

@router.post("/billing")
def go_to_stripe(request: Request):
    """The portal for a current subscriber, otherwise Checkout."""
    customer = signed_in(request)
    if customer is None:
        return to("/signin")
    try:
        if customer["subscription_status"] in (*monitor.MONITORED, "unpaid", "incomplete", "paused"):
            return to(billing.portal_url(customer))
        return to(billing.checkout_url(db.connect, customer))
    except (stripe.StripeError, billing.NotReady) as error:
        with db.connect() as c:
            outbox.tell_owner(c, f"checkout:{now():%Y-%m-%d}", "A customer could not reach the payment page",
                              f"{type(error).__name__}: {error}")
        return account_page(request, customer, 502, error="We could not reach the payment page. Please try again.")


@router.post("/stripe/webhook")
async def stripe_webhook(request: Request, tasks: BackgroundTasks):
    if not ready():
        return PlainTextResponse("not set up", 503)
    payload = await request.body()
    try:
        await run_in_threadpool(billing.handle_webhook, db.connect, payload,
                                request.headers.get("stripe-signature", ""), now())
    except (ValueError, stripe.SignatureVerificationError):
        return PlainTextResponse("bad signature", 400)
    tasks.add_task(outbox.flush, db.connect, now())     # Stripe retries if anything above fails
    return PlainTextResponse("ok", background=tasks)
