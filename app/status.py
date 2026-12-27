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


def _sane_start(start, today):
    """Future starts are real, but only by weeks. Further out is a typo, not a gap in cover."""
    return start is None or (start - today).days <= 366


def _insurance_cover(row, today):
    start, expires = parse_day(row.get("effectivedate")), parse_day(row.get("expirationdate"))
    cancel = parse_day(row.get("canceldate"))
    if not _sane_start(start, today) or (row.get("canceldate") and cancel is None):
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
    if not _sane_start(start, today) or any(not _believable(d, today) for d in ends):
        return _Cover(start, None, False)
    if ends:
        return _Cover(start, min(ends), True)
    return _Cover(start, None, expiry_text == "Until Canceled")


JUDGES = {"policy": _insurance_cover, "bond": _bond_cover}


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
    if license_active and (today - end).days > RECENT_LAPSE_DAYS:
        return Status(DATA_UNAVAILABLE, detail=_long_gone(noun, end))
    return Status(LAPSED, end, detail=f"The last {noun} listed ended {fmt(end)}.")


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


def lost_cover(before, before_rows, before_day, rows, today, noun):
    """What became of cover that was in force before, now that none is.

    The state deletes some records when cover ends and leaves others behind for years, so
    counting what is left says nothing. This looks for the record that was in force:
    LAPSED with a date if we know when it ended, otherwise DATA_UNAVAILABLE with a reason.
    None means a record has become unreadable, so nobody can tell.
    """
    judge = JUDGES[noun]
    old = {_key(r): judge(r, before_day) for r in before_rows}
    now = {_key(r): judge(r, today) for r in rows}
    if any(not c.readable and (k not in old or old[k].readable) for k, c in now.items()):
        return None
    starts = [c.start for c in now.values() if c.readable and c.start and c.start > today]
    if starts:
        return Status(DATA_UNAVAILABLE, detail=f"The {noun} on file does not start until {fmt(min(starts))}.",
                      since=min(starts))
    ran = {c.start for c in old.values() if c.readable and (c.start is None or c.start <= before_day)
           and (c.end is None or c.end > before_day)}
    had_ended = {k for k, c in old.items() if c.end and c.end <= before_day}
    ended = [c.end for k, c in now.items()      # the same record, now with an end date
             if c.readable and c.end and c.end <= today and c.start in ran and k not in had_ended]
    if not ended and before.until and before.until <= today:
        ended = [before.until]
    if ended:
        return Status(LAPSED, max(ended), detail=f"The {noun} last listed ended {fmt(max(ended))}, and none is in "
                      "force now. A renewal may have been filed late.")
    through = f", which ran to {fmt(before.until)}," if before.until else ""
    return Status(DATA_UNAVAILABLE, detail=f"The {noun} listed earlier{through} is no longer listed.")


def _key(row):
    return tuple(sorted((k, v) for k, v in row.items() if v is not None))


def remember(current, before, before_rows, before_day, rows, license_row, today, noun):
    """The status to show: `current`, unless what we saw last time explains it better."""
    if in_force(current) or before is None or not _is_active(license_row):
        return current
    if not in_force(before) and before.state != LAPSED:
        return current
    fate = lost_cover(before, before_rows, before_day, rows, today, noun)
    if fate is None:
        return current
    if fate.state == LAPSED and (today - fate.until).days > RECENT_LAPSE_DAYS:
        return Status(DATA_UNAVAILABLE, detail=_long_gone(noun, fate.until))
    return fate


def _long_gone(noun, end):
    return (f"The last {noun} listed ended {fmt(end)}, but the license is still active. The contractor "
            "may have pledged savings instead. Check the official record.")


def to_json(s):
    return {k: v.isoformat() if isinstance(v, date) else v for k, v in vars(s).items() if v}


def from_json(data):
    return Status(**{k: date.fromisoformat(v) if k in ("until", "since") else v for k, v in data.items()})
