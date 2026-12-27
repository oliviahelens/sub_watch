"""Decide what is worth telling a customer. Pure functions: no network, clock or database."""
from dataclasses import dataclass

from . import status as s

PARTS = ("license", "insurance", "bond")
REMINDER_DAYS = (3, 14, 30)


@dataclass(frozen=True)
class Change:
    kind: str       # lapse, unlisted, restored or change
    message: str


def _words(status):
    return (status.label or ("active" if s.in_force(status) else status.state)).lower()


def _ends(status):
    return f"through {s.fmt(status.until)}" if status.until else "with no end date"


def compare_license(base, now, last_policy=None):
    """(change or None, whether `now` can replace `base` as what the customer knows).

    `last_policy` is the insurance status last seen while the license was active.
    """
    if now.state == s.DATA_UNAVAILABLE:
        return None, False
    before, after = _words(base), _words(now)
    if before == after or (base.state == s.DATA_UNAVAILABLE and s.in_force(now)):
        return None, True
    text = {
        s.SUSPENDED: "State records show this license as suspended.",
        s.LAPSED: f"State records show this license expired{f' {s.fmt(now.until)}' if now.until else ''}.",
        s.NOT_FOUND: "This license is no longer in the state's open data. That can happen to old licenses.",
    }.get(now.state, f"State records show this license as {after}.")
    if now.since:
        text = f"State records show this license was suspended {s.fmt(now.since)}."
    elif now.state == s.OTHER and now.detail:
        text += f" {now.detail}"
    if base.state != s.DATA_UNAVAILABLE:
        text += f" It was {before} before."
    if now.since and last_policy and last_policy.until and last_policy.until <= now.since:
        text += f" The last insurance policy we saw listed ended {s.fmt(last_policy.until)}."
    return Change("lapse" if now.state == s.LAPSED else "change", text), True


def compare_cover(base, now, fate, license_active, noun):
    """Same result for insurance and bonds.

    `fate` is status.lost_cover for what was in force in the baseline.
    """
    if not license_active:
        return None, False      # the license change is the news; keep what we last knew
    if s.in_force(now):
        if s.in_force(base):
            return None, True
        return Change("restored", f"State records now list a {noun} in force {_ends(now)}."), True
    if not s.in_force(base):
        return None, True
    if fate is None:
        return None, False      # a record is there but its dates are unreadable
    if fate.since:
        return Change("unlisted", f"State records list no {noun} in force. {fate.detail}"), True
    if fate.state == s.LAPSED:
        return Change("lapse", f"State records show the last {noun} listed ended {s.fmt(fate.until)}, "
                               f"and no current {noun}. A renewal may have been filed late, or savings may be "
                               f"pledged instead of a {noun}."), True
    ran = f" that was in force {_ends(base)}" if base.until else ""
    return Change("unlisted", f"State records no longer list the {noun}{ran}, and list no other in force. "
                              "It may have been canceled or replaced, or savings may be pledged instead."), True


def reminder_days(status, today):
    """The smallest reminder that applies (3, 14 or 30), or None."""
    if not s.in_force(status) or not status.until:
        return None
    left = (status.until - today).days
    return next((days for days in REMINDER_DAYS if left <= days), None)


def reminder_message(part, status):
    if part == "license":
        return f"State records show this license expires {s.fmt(status.until)}."
    if part == "bond":
        return f"State records show the bond ends {s.fmt(status.until)}, with no later bond listed."
    return (f"State records show the listed insurance policy ends {s.fmt(status.until)}. A renewal may already be "
            "filed: the state's data leaves out policies until they start.")
