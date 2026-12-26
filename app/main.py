"""The web app. This file holds the free checker; account.py holds the paid pages."""
import logging
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import FastAPI, Form, Request
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from . import account, db, feed, jobs, mailer, status
from .licenses import MAX_LICENSES, parse_licenses
from .web import HERE, check_limit, email_limit, keep, recall, recipient_limit, reports, templates, visitor

log = logging.getLogger(__name__)
MAX_BODY = 64_000
MAX_WEBHOOK = 1_000_000


@asynccontextmanager
async def lifespan(app):
    if db.configured():
        await run_in_threadpool(db.init)
    else:
        log.warning("DATABASE_URL is not set: usage is not counted and the monitoring offer is hidden")
    if not mailer.configured():
        log.warning("email is not set up: the email option is hidden")
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
app.include_router(account.router)


@app.middleware("http")
async def guard(request: Request, call_next):
    webhook = request.url.path == "/stripe/webhook"
    length = request.headers.get("content-length", "0" if request.method in ("GET", "HEAD") else "")
    if not length.isdigit() or int(length) > (MAX_WEBHOOK if webhook else MAX_BODY):
        return PlainTextResponse("That is too much text.", 413)
    # Browsers say when a form on another site is posting to us. Cookies are SameSite as well.
    if request.method == "POST" and not webhook and \
            request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
        return PlainTextResponse("Please use the form on our site.", 403)
    response = await call_next(request)
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'self'; img-src 'self'; base-uri 'none'; frame-ancestors 'none'; "
        "form-action 'self' https://checkout.stripe.com https://billing.stripe.com")
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"     # sign-in links never leave in a referrer
    if request.url.path != "/" and not request.url.path.startswith("/static"):
        response.headers["Cache-Control"] = "no-store"
    return response


def page(request, code=200, **context):
    context = {"can_email": mailer.configured(), "can_register": db.configured(), **context}
    return templates.TemplateResponse(request, "index.html", context, status_code=code)


@app.get("/healthz")
def healthz():
    """For an uptime monitor, which can email the owner even when this whole host is down."""
    problems = []
    if db.configured():
        try:
            with db.connect() as c:
                problems = jobs.health(c, datetime.now(feed.PACIFIC))
        except Exception:
            log.exception("health check failed")
            problems = ["the database is not reachable"]
    return PlainTextResponse("; ".join(problems) or "ok", 503 if problems else 200)


@app.get("/")
def home(request: Request):
    return page(request)


@app.post("/check")
async def check(request: Request, licenses: str = Form("")):
    numbers, unread = parse_licenses(licenses)
    if not numbers:
        return page(request, 400, pasted=licenses, unread=unread,
                    error="We could not find a license number in that. They are 12 characters, like ABCDE**123AB.")
    if len(numbers) > MAX_LICENSES:
        return page(request, 400, pasted=licenses,
                    error=f"That is {len(numbers)} license numbers. The free check covers {MAX_LICENSES} at a time.")
    if not check_limit.allow(visitor(request)):
        return page(request, 429, pasted=licenses, error="That is a lot of checks. Please try again in an hour.")
    report = await feed.check(numbers)
    if db.configured():
        try:
            await run_in_threadpool(db.record_check, len(numbers))
        except Exception:
            log.exception("could not count this check")   # never fail the check itself
    return page(request, pasted=licenses, unread=unread, report=report, report_id=keep(report))


@app.post("/email")
def email_report(request: Request, report_id: str = Form(""), email: str = Form("")):
    report, address = recall(report_id), email.strip()
    if not mailer.configured() or report is None:
        return page(request, 410, error="That report is no longer available. Please run the check again.")
    shown = {"report": report, "report_id": report_id}
    if not mailer.valid_address(address):
        return page(request, 400, **shown, email=address, email_error="That does not look like an email address.")
    if not email_limit.allow(visitor(request)) or not recipient_limit.allow(address.lower()):
        return page(request, 429, **shown, email_error="Too many reports sent. Please try again tomorrow.")
    context = {"report": report}
    try:
        mailer.send(address, f"Washington license report, {status.fmt(report.checked_at)}",
                    templates.get_template("report.txt").render(context),
                    templates.get_template("report.html").render(context))
    except Exception:
        log.exception("could not send a report")
        return page(request, 502, **shown, email=address, email_error="We could not send that. Please try again.")
    return page(request, **shown, sent_to=address)


@app.post("/interest")
def interest(request: Request, report_id: str = Form(""), email: str = Form("")):
    report, address = recall(report_id), email.strip()
    if not db.configured() or report is None:
        return page(request, 410, error="That report is no longer available. Please run the check again.")
    shown = {"report": report, "report_id": report_id}
    if not mailer.valid_address(address):
        return page(request, 400, **shown, interest_email=address,
                    interest_error="That does not look like an email address.")
    if not email_limit.allow(visitor(request)):
        return page(request, 429, **shown, interest_error="Too many tries. Please try again later.")
    try:
        db.record_interest(address, len(report.rows))
    except Exception:
        log.exception("could not save monitoring interest")
        return page(request, 502, **shown, interest_email=address,
                    interest_error="We could not save that. Please try again.")
    return page(request, **shown, registered=address)
