"""The free checker: paste license numbers, see what state records show."""
import logging
import secrets
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from . import db, feed, mailer, status
from .licenses import MAX_LICENSES, parse_licenses
from .ratelimit import RateLimit, client_key

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
REPORT_SECONDS = 30 * 60
MAX_REPORTS = 2_000
MAX_BODY = 64_000

DISCLAIMER = ("This is not proof of coverage. State records do not show whether you are an additional insured, "
              "or whether a policy covers a given job. Ask for a certificate when it matters.")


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
templates = Jinja2Templates(HERE / "templates")
templates.env.globals.update(DISCLAIMER=DISCLAIMER, MAX_LICENSES=MAX_LICENSES)
templates.env.filters["day"] = status.fmt
templates.env.filters["clock"] = lambda t: f"{status.fmt(t)}, {t:%I:%M %p}".replace(", 0", ", ") + " Pacific"

check_limit = RateLimit((20, 3600), (100, 86400))
email_limit = RateLimit((5, 3600), (15, 86400))
recipient_limit = RateLimit((3, 86400))
reports = OrderedDict()   # id -> (time, Report). In memory, so run one worker process.


@app.middleware("http")
async def guard(request: Request, call_next):
    length = request.headers.get("content-length", "0")
    if not length.isdigit() or int(length) > MAX_BODY:
        return PlainTextResponse("That is too much text.", 413)
    response = await call_next(request)
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self'; "
        "base-uri 'none'; frame-ancestors 'none'")
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def keep(report):
    now = time.monotonic()
    while reports and (len(reports) >= MAX_REPORTS or next(iter(reports.values()))[0] < now - REPORT_SECONDS):
        reports.popitem(last=False)
    key = secrets.token_urlsafe(16)
    reports[key] = (now, report)
    return key


def recall(key):
    saved = reports.get(key)
    return saved[1] if saved and saved[0] >= time.monotonic() - REPORT_SECONDS else None


def page(request, code=200, **context):
    context = {"can_email": mailer.configured(), "can_register": db.configured(), **context}
    return templates.TemplateResponse(request, "index.html", context, status_code=code)


def visitor(request):
    return client_key(request.client.host if request.client else "unknown")


@app.get("/healthz")
def healthz():
    return PlainTextResponse("ok")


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
