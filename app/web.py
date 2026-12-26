"""Shared by the checker and the account pages: templates, limits and short-lived reports."""
import secrets
import time
from collections import OrderedDict
from pathlib import Path

from fastapi.templating import Jinja2Templates

from . import outbox, status
from .licenses import MAX_LICENSES
from .ratelimit import RateLimit, client_key

HERE = Path(__file__).parent
REPORT_SECONDS = 30 * 60
MAX_REPORTS = 2_000

templates = Jinja2Templates(HERE / "templates")
templates.env.globals.update(DISCLAIMER=outbox.DISCLAIMER, MAX_LICENSES=MAX_LICENSES)
templates.env.filters.update(day=status.fmt, clock=status.clock)

check_limit = RateLimit((20, 3600), (100, 86400))
email_limit = RateLimit((5, 3600), (15, 86400))
recipient_limit = RateLimit((3, 86400))
signin_limit = RateLimit((5, 3600))     # per address
reports = OrderedDict()   # id -> (time, Report). In memory, so run one worker process.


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


def visitor(request):
    return client_key(request.client.host if request.client else "unknown")
