"""Turn L&I records into statuses. Pure functions: no network, no clock.

The six states are never merged. OTHER covers L&I statuses that fit none of them
(re-licensed, out of business, ...) and is always shown in L&I's own words.

Missing or unreadable data is always DATA_UNAVAILABLE: never a lapse, never fine.
"""
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")

ACTIVE = "active"
EXPIRING = "expiring"
LAPSED = "lapsed"
SUSPENDED = "suspended"
NOT_FOUND = "not found"
DATA_UNAVAILABLE = "data unavailable"
OTHER = "other"

EXPIRING_DAYS = 30
# L&I has typos such as the year 5023. A date this far out is not believable.
MAX_YEARS_AHEAD = 10
# L&I suspends a license within about a day of its cover ending. If the license is
# still active well after that, something else (usually pledged savings) is in place.
RECENT_LAPSE_DAYS = 7

OTHER_LICENSE_STATUSES = {   # L&I's word -> (label, explanation)
    "RE-LICENSED": ("Re-licensed", "The contractor may now hold a different license number."),
    "OUT OF BUSINESS": ("Out of business", ""),
    "INACTIVE": ("Inactive", ""),
    "SUPERCEDED": ("Superseded", "The contractor may now hold a different license number."),
    "PASSED AWAY": ("Closed", "State records show the license holder has died."),
    "REVOKED DUE DEPT ERR": ("Revoked", "State records say this was due to a department error."),
    "RESTORED FROM ARCHIVED": ("Restored from archive", ""),
}

UNKNOWN_LICENSE_STATUS = "The state lists a status we do not recognize."
FEED_DOWN = "We could not read this from the state's data just now. Try again shortly."


@dataclass(frozen=True)
class Status:
    state: str
    until: date | None = None   # the day cover or the license ends, if known
    until_canceled: bool = False
    detail: str = ""
    label: str = ""             # shown instead of the state's name when it is OTHER
    since: date | None = None   # when a suspension began, or when cover on file will start


def parse_day(value):
    """ISO timestamps and MM/DD/YYYY. None if blank or unreadable."""
    value = (value or "").strip()
    for text, fmt in ((value[:10], "%Y-%m-%d"), (value, "%m/%d/%Y")):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return None


def fmt(day):
    return f"{day:%b} {day.day}, {day.year}"


def clock(moment):
    moment = moment.astimezone(PACIFIC)
    return f"{fmt(moment)}, {moment:%I:%M %p}".replace(", 0", ", ") + " Pacific"


def _believable(day, today):
    return day is not None and day.year - today.year <= MAX_YEARS_AHEAD


def in_force(s):
    return s.state in (ACTIVE, EXPIRING)


def license_status(row, today):
    """`row` is the General record, or None when the number is not in the data."""
    if row is None:
        return Status(NOT_FOUND, detail="This number is not in the state's open data. "
                      "Check for typos. Very old licenses are also left out.")
    text = (row.get("contractorlicensestatus") or "").strip().upper()
    expires = parse_day(row.get("licenseexpirationdate"))
    if text == "SUSPENDED":
        since = parse_day(row.get("contractorlicensesuspenddate"))
        return Status(SUSPENDED, expires, detail=f"Suspended {fmt(since)}." if since else "Suspended.",
                      since=since)
    if text == "EXPIRED":
        return Status(LAPSED, expires, detail="The license has expired.")
    if text in OTHER_LICENSE_STATUSES:
        label, detail = OTHER_LICENSE_STATUSES[text]
        return Status(OTHER, expires, detail=detail, label=label)
    if text != "ACTIVE":
        return Status(DATA_UNAVAILABLE, detail=UNKNOWN_LICENSE_STATUS)
    # L&I keeps a license ACTIVE through its expiration date.
    if not _believable(expires, today) or expires < today:
        return Status(DATA_UNAVAILABLE, detail="Listed as active, but its expiration date does not fit.")
    return Status(EXPIRING if (expires - today).days <= EXPIRING_DAYS else ACTIVE, expires)


@dataclass(frozen=True)
class _Cover:
    start: date | None
    end: date | None          # None means open-ended
    readable: bool


def _insurance_cover(row, today):
    start, expires = parse_day(row.get("effectivedate")), parse_day(row.get("expirationdate"))
    cancel = parse_day(row.get("canceldate"))
    if row.get("canceldate") and cancel is None:
        return _Cover(start, None, False)
    if cancel and (cancel <= today or expires is None):
        return _Cover(start, cancel, True)
    if not _believable(expires, today):
        return _Cover(start, None, False)
    return _Cover(start, min(expires, cancel) if cancel else expires, True)


def _bond_cover(row, today):
    start = parse_day(row.get("bondeffectivedate"))
    expiry_text, cancel_text = (row.get("bondexpirationdate") or "").strip(), row.get("bondcanceldate")
    ends = [parse_day(t) for t in (expiry_text, cancel_text) if t and t != "Until Canceled"]
    if any(not _believable(d, today) for d in ends):
        return _Cover(start, None, False)
    if ends:
        return _Cover(start, min(ends), True)
    return _Cover(start, None, expiry_text == "Until Canceled")


def _cover_status(covers, today, noun, missing, license_active, expiring_note=""):
    """Best cover on file wins. Cover ends at the start of its end date, as L&I treats it."""
    if not covers:
        return Status(DATA_UNAVAILABLE, detail=missing)
    readable = [c for c in covers if c.readable]
    started = [c for c in readable if c.start is None or c.start <= today]
    current = [c for c in started if c.end is None or c.end > today]
    plural = {"policy": "policies", "bond": "bonds"}[noun]
    extra = f"{len(current)} {plural} in force; showing the one that runs longest." if len(current) > 1 else ""
    if any(c.end is None for c in current):
        return Status(ACTIVE, until_canceled=True, detail=extra)
    if current:
        end = max(c.end for c in current)
        soon = end - today <= timedelta(days=EXPIRING_DAYS)
        return Status(EXPIRING, end, detail=f"{expiring_note} {extra}".strip()) if soon else Status(ACTIVE, end, detail=extra)
    if len(readable) < len(covers):
        return Status(DATA_UNAVAILABLE, detail=f"A {noun} is listed, but its dates are missing or unreadable.")
    if len(started) < len(readable):
        start = min(c.start for c in readable if c.start and c.start > today)
        return Status(DATA_UNAVAILABLE, detail=f"The {noun} on file does not start until {fmt(start)}.", since=start)
    end = max(c.end for c in covers)
    ended = f"The last {noun} listed ended {fmt(end)}"
    if license_active and (today - end).days > RECENT_LAPSE_DAYS:
        return Status(DATA_UNAVAILABLE, detail=f"{ended}, but the license is still active. The contractor "
                      "may have pledged savings instead. Check the official record.")
    return Status(LAPSED, end, detail=f"{ended}.")


def _is_active(license_row):
    return (license_row or {}).get("contractorlicensestatus", "").upper() == "ACTIVE"


def _not_published(license_row, noun):
    """The state drops insurance and bond records for these licenses."""
    if license_row is None:
        return Status(DATA_UNAVAILABLE, detail="No license record to match.")
    if not _is_active(license_row):
        return Status(DATA_UNAVAILABLE, detail=f"The state usually drops {noun} records once a license is not active.")
    return None


def insurance_status(license_row, rows, today):
    if not rows and (closed := _not_published(license_row, "insurance")):
        return closed
    kind = (license_row or {}).get("contractorlicensetypecode")
    if kind == "EC":
        missing = "Not filed with L&I. Most electrical contractors do not file insurance there, so ask for a certificate."
    elif kind == "LC":
        missing = "The state does not list insurance for elevator contractors."
    else:
        missing = ("No policy is listed. It may have just ended, or the contractor may have "
                   "pledged savings instead. Check the official record.")
    # Seen on a real record: L&I's own page showed a renewal a week before the open data did.
    note = "A renewal may already be filed: the state's data leaves out policies until they start."
    return _cover_status([_insurance_cover(r, today) for r in rows], today, "policy", missing,
                         _is_active(license_row), note)


def bond_status(license_row, rows, today):
    if not rows and (closed := _not_published(license_row, "bond")):
        return closed
    if (license_row or {}).get("contractorlicensetypecode") == "LC":
        missing = "The state does not list bonds for elevator contractors."
    else:
        missing = ("No bond is listed. The contractor may have pledged savings instead. "
                   "Check the official record.")
    return _cover_status([_bond_cover(r, today) for r in rows], today, "bond", missing,
                         _is_active(license_row))


def remember(current, previous, rows, license_row, today, noun):
    """Explain an empty list using what the last check saw.

    The state deletes a policy's record when it ends, so on its own an empty list means
    nothing. But if we saw a policy ending on a date that has now passed, and the license
    is still active, the record we hold is the evidence of a lapse.
    """
    if rows or previous is None or not _is_active(license_row):
        return current
    if in_force(previous):
        if previous.until and previous.until <= today:
            return Status(LAPSED, previous.until, detail=f"The {noun} last listed ended {fmt(previous.until)}, "
                          "and none is listed now. A renewal may have been filed late.")
        through = f", which ran to {fmt(previous.until)}," if previous.until else ""
        return Status(DATA_UNAVAILABLE, detail=f"The {noun} listed earlier{through} is no longer listed.")
    if previous.state == LAPSED and (today - previous.until).days <= RECENT_LAPSE_DAYS:
        return previous
    return current


def to_json(s):
    return {k: v.isoformat() if isinstance(v, date) else v for k, v in vars(s).items() if v}


def from_json(data):
    return Status(**{k: date.fromisoformat(v) if k in ("until", "since") else v for k, v in data.items()})
